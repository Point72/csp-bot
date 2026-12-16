"""REST routes under `/api/v1/bot`. Each route checks the signed-in principal against the dashboard rules."""

from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from functools import cached_property
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from chatom import Message
from csp_gateway.server.middleware.principals import ApiKey, Principal
from csp_gateway.utils import NoProviderException
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, ValidationError, field_validator

from csp_bot.audit import AuditEntry
from csp_bot.authorizer import message_room
from csp_bot.directory import known_room_names
from csp_bot.grants import Grant
from csp_bot.message_actions import MessageChangeError, change_message, fetch_content
from csp_bot.sent_messages import SentMessage

from .preview import message_preview_html, preview_html
from .rules import audit_visible, can_approve, can_create_principal, can_delete, can_edit, can_manage_keys, can_see_message, is_global_admin

if TYPE_CHECKING:
    from .module import BotDashboard

__all__ = (
    "add_access_routes",
    "add_approval_routes",
    "add_audit_routes",
    "add_message_routes",
    "approvals_for",
    "audit_json",
    "audit_row",
    "display_time",
    "grant_json",
    "message_row",
    "principal_json",
    "record_json",
    "room_label",
    "viewer_of",
)


def viewer_of(request: Request) -> Principal:
    return request.state.principal


def record_json(record: SentMessage, content: bool = False) -> dict[str, Any]:
    data = asdict(record)
    data["posted_at"] = record.posted_at.isoformat()
    data["recipients"] = list(record.recipients)
    if not content:
        data.pop("content")
    return data


PAGE = 100
"""Rows a search returns at first, and how many more each `next_limit` asks for."""


def api_path(dashboard: "BotDashboard", path: str) -> str:
    return f"{dashboard._api_base}{path}"


def path_segment(value: str) -> str:
    return quote(value, safe="")


def display_time(value: datetime | str | None) -> str:
    """A time as `YYYY-MM-DD HH:MM:SS` in UTC, the one form the dashboard shows; "" for no time."""
    if not value:
        return ""
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def room_label(pattern: str, names: dict[str, str]) -> str:
    """A grant's room pattern for people: `*` and `backend:*` spelled out, and a room's name, where known, followed by its id."""
    if pattern == "*":
        return "every room"
    backend, _, room = pattern.partition(":")
    if room == "*":
        return f"every {backend} room"
    return f"{names[pattern]} ({pattern})" if pattern in names else pattern


def _room_name(backend: str, room_id: str, name: str, names: dict[str, str]) -> str:
    """A room's name from the message, else from a listing of the backend's rooms; "" when only the id is known."""
    if name and name != room_id:
        return name
    return names.get(f"{backend}:{room_id}", "")


ROOMLESS = "—"
"""What the audit log shows for an action not tied to a room, such as a key or identity change."""


def room_names(dashboard: "BotDashboard") -> dict[str, str]:
    """Known room names; rooms not listed yet are listed in the background and the pages refreshed."""
    return known_room_names(dashboard._bot, on_listed=dashboard._changed)


def message_row(dashboard: "BotDashboard", viewer: Principal, record: SentMessage, names: dict[str, str] | None = None) -> dict[str, Any]:
    """A message as a table row for ``viewer``: no content, but up to 300 characters of it and what the viewer may do."""
    grants = dashboard._grants
    editable, deletable = can_edit(grants, viewer, record), can_delete(grants, viewer, record)
    names = room_names(dashboard) if names is None else names
    text = " ".join(record.content.split())
    return {
        **record_json(record),
        "room": _room_name(record.backend, record.channel_id, record.channel_name, names) or record.channel_id,
        "time": display_time(record.posted_at),
        # Previews from before they were marked when cut are exactly 80 characters
        "text": (text[:300] + "…" if len(text) > 300 else text) or (record.preview + "…" if len(record.preview) == 80 else record.preview),
        "url": api_path(dashboard, f"/bot/messages/{path_segment(record.backend)}/{path_segment(record.id)}"),
        "can_edit": editable and not record.deleted,
        "can_delete": deletable and not record.deleted,
        "edit_reason": "Deleted" if record.deleted else "" if editable else "You may not edit this message",
        "delete_reason": "Deleted" if record.deleted else "" if deletable else "You may not delete this message",
    }


class MessageSearch(BaseModel):
    room: str = ""
    owner: str = ""
    source: str = ""
    text: str = ""
    """Case-insensitive text the message must contain."""
    limit: int = Field(PAGE, ge=1)


class AuditSearch(BaseModel):
    room: str = ""
    principal: str = ""
    action: str = ""
    limit: int = Field(PAGE, ge=1)


class MessageEdit(BaseModel):
    content: str


class PreviewRequest(BaseModel):
    backend: str
    content: str


class NewPrincipal(BaseModel):
    id: str
    name: str = ""

    @field_validator("id")
    @classmethod
    def _plain_id(cls, value: str) -> str:
        # Grants name principals by bare id beside `group:` and `identity:` subjects, so an id
        # with `:` or `*` could later match a grant meant for a group, an identity, or a pattern.
        if not value.strip() or value != value.strip() or ":" in value or "*" in value:
            raise ValueError("A principal id must not be empty or contain ':', '*', or surrounding spaces")
        return value


class NewKey(BaseModel):
    name: str = ""
    expires: datetime | None = None


def _split_commas(value: Any) -> Any:
    """A comma-separated string as a list, for forms that cannot send one."""
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


class Groups(BaseModel):
    groups: list[str]

    @field_validator("groups", mode="before")
    @classmethod
    def _from_form(cls, value: Any) -> Any:
        return _split_commas(value)


class GrantRequest(BaseModel):
    """A grant to add; subjects, verbs, and rooms may also be comma-separated strings."""

    subjects: list[str] = Field(min_length=1)
    verbs: list[str] = Field(min_length=1)
    rooms: list[str] = Field(min_length=1)

    @field_validator("subjects", "verbs", "rooms", mode="before")
    @classmethod
    def _from_form(cls, value: Any) -> Any:
        return _split_commas(value)


class Link(BaseModel):
    identity: str


def key_json(key: ApiKey) -> dict[str, Any]:
    """A key's metadata. Never its hash or secret."""
    return key.model_dump(mode="json", include={"key_id", "name", "created", "expires", "last_used", "revoked"})


def principal_json(principal: Principal, keys: list[ApiKey]) -> dict[str, Any]:
    return {
        "id": principal.id,
        "name": principal.name,
        "kind": principal.kind,
        "groups": list(principal.groups),
        "created_by": principal.attributes.get("created_by", ""),
        "keys": [key_json(key) for key in keys],
    }


def grant_json(grant: Grant, configured: bool) -> dict[str, Any]:
    return {**grant.model_dump(mode="json"), "verbs": grant.verbs, "configured": configured}


def add_message_routes(router: APIRouter, dashboard: "BotDashboard") -> None:
    def lookup(request: Request, backend: str, message_id: str) -> tuple[Principal, SentMessage]:
        viewer = viewer_of(request)
        record = dashboard._bot._sent_messages.get(message_id, backend)
        if record is None:
            raise HTTPException(404, f"Unknown message {backend}/{message_id}")
        if not can_see_message(dashboard._grants, viewer, record):
            raise HTTPException(403, f"{viewer.id} may not read messages in {backend}:{record.channel_id}")
        return viewer, record

    def change(request: Request, backend: str, message_id: str, action: str, content: str = "") -> dict[str, Any]:
        viewer, record = lookup(request, backend, message_id)
        allowed = can_edit if action == "edit" else can_delete
        if not allowed(dashboard._grants, viewer, record):
            room = f"{backend}:{record.channel_id}"
            dashboard._bot.audit.append(AuditEntry(at=datetime.now(UTC), principal=viewer.id, action=action, room=room, allowed=False, ref=record.id))
            raise HTTPException(403, f"{viewer.id} may not {action} this message in {room}")
        try:
            updated = change_message(dashboard._bot, record, action, viewer.id, content)
        except MessageChangeError as exc:
            raise HTTPException(exc.status, exc.reason) from exc
        return record_json(updated, content=True)

    @router.get("/bot/messages", tags=["Bot"])
    def list_messages(
        request: Request,
        backend: str = "",
        room: str = "",
        owner: str = "",
        source: str = "",
        before: str = "",
        limit: int = Query(100, ge=1, le=1000),
    ) -> dict[str, Any]:
        """Messages the bot sent that the caller may read, newest first, without their content."""
        viewer = viewer_of(request)
        records = [
            record
            for record in dashboard._bot._sent_messages.records()
            if (not backend or record.backend == backend)
            and (not room or room in (record.channel_id, record.channel_name))
            and (not owner or record.owner == owner)
            and (not source or record.source == source)
            and can_see_message(dashboard._grants, viewer, record)
        ]
        if before:
            index = next((i for i, record in enumerate(records) if record.id == before), None)
            if index is None:
                raise HTTPException(400, "Unknown or expired page cursor")
            records = records[index + 1 :]
        page = records[:limit]
        return {"messages": [record_json(record) for record in page], "next": page[-1].id if len(records) > limit else ""}

    @router.post("/bot/messages/search", tags=["Bot"])
    def search_messages(request: Request, body: MessageSearch) -> dict[str, Any]:
        """The newest ``limit`` messages the caller may read that match every filter, as table rows.

        ``next_limit`` is the limit that asks for one more page.
        """
        viewer = viewer_of(request)
        text = body.text.casefold()
        names = room_names(dashboard)
        records = (
            record
            for record in dashboard._bot._sent_messages.records()
            if (not body.room or body.room in (record.channel_id, record.channel_name, names.get(f"{record.backend}:{record.channel_id}")))
            and (not body.owner or record.owner == body.owner)
            and (not body.source or record.source == body.source)
            and (not text or text in (record.content or record.preview).casefold())
            and can_see_message(dashboard._grants, viewer, record)
        )
        rows = []
        for record in records:
            if len(rows) == body.limit:
                return {"rows": rows, "empty": False, "more": True, "next_limit": body.limit + PAGE}
            rows.append(message_row(dashboard, viewer, record, names))
        return {"rows": rows, "empty": not rows, "more": False, "next_limit": body.limit}

    @router.get("/bot/messages/{backend}/{message_id}", tags=["Bot"])
    def get_message(request: Request, backend: str, message_id: str) -> dict[str, Any]:
        """One message, with its full content in the backend's own markup.

        ``content_source`` is ``catalog`` when the bot recorded the text it sent, ``backend`` when the
        text was not recorded and comes from the backend's copy, and empty when neither has it.
        """
        record = lookup(request, backend, message_id)[1]
        data = record_json(record, content=True)
        if record.content:
            data["content_source"] = "catalog"
        else:
            data["content"] = "" if record.deleted else fetch_content(dashboard._bot, record)
            data["content_source"] = "backend" if data["content"] else ""
        return data

    @router.patch("/bot/messages/{backend}/{message_id}", tags=["Bot"])
    def edit_message(request: Request, backend: str, message_id: str, body: MessageEdit) -> dict[str, Any]:
        """Replace a message's content, sent to the backend as written."""
        if not body.content.strip():
            raise HTTPException(400, "Content is empty")
        return change(request, backend, message_id, "edit", body.content)

    @router.delete("/bot/messages/{backend}/{message_id}", tags=["Bot"])
    def delete_message(request: Request, backend: str, message_id: str) -> dict[str, Any]:
        """Delete a message on its backend and mark it deleted."""
        return change(request, backend, message_id, "delete")

    @router.post("/bot/preview", tags=["Bot"])
    def preview(body: PreviewRequest) -> dict[str, str]:
        """Content as sanitized HTML, roughly as the backend would show it."""
        return {"html": preview_html(body.backend, body.content)}


def add_access_routes(router: APIRouter, dashboard: "BotDashboard") -> None:
    def audit(viewer: Principal, action: str, detail: str, ref: str, allowed: bool = True) -> None:
        dashboard._bot.audit.append(
            AuditEntry(at=datetime.now(UTC), principal=viewer.id, action=action, room="*", allowed=allowed, ref=ref, detail=detail)
        )

    def refuse(viewer: Principal, action: str, detail: str, ref: str, reason: str) -> HTTPException:
        audit(viewer, action, detail, ref, allowed=False)
        return HTTPException(403, reason)

    def require_global_admin(viewer: Principal, action: str, detail: str, ref: str) -> None:
        if not is_global_admin(dashboard._grants, viewer):
            raise refuse(viewer, action, detail, ref, f"{viewer.id} does not administer every room")

    def principal_of(principal_id: str) -> Principal:
        principal = dashboard._store.get(principal_id)
        if principal is None:
            raise HTTPException(404, f"Unknown principal {principal_id}")
        return principal

    def key_owner(key_id: str) -> Principal:
        for principal in dashboard._store.list_principals():
            if any(key.key_id == key_id for key in dashboard._store.keys_for(principal.id)):
                return principal
        raise HTTPException(404, f"Unknown key {key_id}")

    def require_keys(viewer: Principal, principal: Principal, detail: str, ref: str) -> None:
        if not can_manage_keys(dashboard._grants, viewer, principal):
            raise refuse(viewer, "key", detail, ref, f"{viewer.id} may not manage the keys of {principal.id}")

    @router.get("/bot/principals", tags=["Bot"])
    def list_principals(request: Request) -> list[dict[str, Any]]:
        """Principals the caller may manage, with key metadata."""
        viewer = viewer_of(request)
        everyone = is_global_admin(dashboard._grants, viewer)
        return [
            principal_json(principal, dashboard._store.keys_for(principal.id))
            for principal in dashboard._store.list_principals()
            if everyone or principal.attributes.get("created_by") == viewer.id
        ]

    @router.post("/bot/principals", tags=["Bot"])
    def create_principal(request: Request, body: NewPrincipal) -> dict[str, Any]:
        """Create a service principal owned by the caller."""
        viewer = viewer_of(request)
        allowed, reason = can_create_principal(dashboard._grants, viewer, body.id)
        if not allowed:
            raise refuse(viewer, "principal", f"create {body.id}", body.id, reason)
        principal = Principal(id=body.id, name=body.name, kind="service", attributes={"created_by": viewer.id})
        try:
            dashboard._store.add_principal(principal)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        audit(viewer, "principal", f"create {body.id}", body.id)
        return principal_json(principal, [])

    @router.delete("/bot/principals/{principal_id}", tags=["Bot"])
    def remove_principal(request: Request, principal_id: str) -> dict[str, Any]:
        """Remove a principal and its keys, and the runtime grants and link that name it."""
        viewer = viewer_of(request)
        require_global_admin(viewer, "principal", f"remove {principal_id}", principal_id)
        principal_of(principal_id)
        try:
            dashboard._store.remove_principal(principal_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        config_grants = dashboard._grants.forget_principal(principal_id, by=viewer)
        audit(viewer, "principal", f"remove {principal_id}", principal_id)
        return {"removed": principal_id, "config_grants": config_grants}

    @router.put("/bot/principals/{principal_id}/groups", tags=["Bot"])
    def set_groups(request: Request, principal_id: str, body: Groups) -> dict[str, Any]:
        """Replace a principal's groups."""
        viewer = viewer_of(request)
        detail = f"groups {principal_id} {','.join(body.groups)}"
        require_global_admin(viewer, "principal", detail, principal_id)
        principal_of(principal_id)
        try:
            principal = dashboard._store.set_groups(principal_id, body.groups)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        audit(viewer, "principal", detail, principal_id)
        return principal_json(principal, dashboard._store.keys_for(principal_id))

    @router.post("/bot/principals/{principal_id}/keys", tags=["Bot"])
    def create_key(request: Request, principal_id: str, body: NewKey) -> dict[str, Any]:
        """Create a key. The secret is in this response only."""
        viewer = viewer_of(request)
        principal = principal_of(principal_id)
        require_keys(viewer, principal, f"create {principal_id}", principal_id)
        key, secret = dashboard._store.create_key(principal_id, name=body.name, expires=body.expires)
        audit(viewer, "key", f"create {principal_id} {key.key_id}", key.key_id)
        return {"key": key_json(key), "secret": secret}

    @router.post("/bot/keys/{key_id}/rotate", tags=["Bot"])
    def rotate_key(request: Request, key_id: str) -> dict[str, Any]:
        """Revoke a key and create its replacement. The new secret is in this response only."""
        viewer = viewer_of(request)
        principal = key_owner(key_id)
        require_keys(viewer, principal, f"rotate {principal.id} {key_id}", key_id)
        try:
            key, secret = dashboard._store.rotate_key(key_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        audit(viewer, "key", f"rotate {principal.id} {key_id}", key.key_id)
        return {"key": key_json(key), "secret": secret}

    @router.delete("/bot/keys/{key_id}", tags=["Bot"])
    def revoke_key(request: Request, key_id: str) -> dict[str, Any]:
        """Revoke a key."""
        viewer = viewer_of(request)
        principal = key_owner(key_id)
        require_keys(viewer, principal, f"revoke {principal.id} {key_id}", key_id)
        try:
            dashboard._store.revoke_key(key_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        audit(viewer, "key", f"revoke {principal.id} {key_id}", key_id)
        return {"revoked": key_id}

    @router.get("/bot/grants", tags=["Bot"])
    def list_grants(request: Request) -> list[dict[str, Any]]:
        """Grants whose every room the caller administers."""
        viewer = viewer_of(request)
        grants = dashboard._grants
        return [grant_json(grant, grants.is_configured(grant.id)) for grant in grants.grants() if grants.within_scope(grant.rooms, viewer)]

    @router.post("/bot/grants", tags=["Bot"])
    def add_grant(request: Request, body: GrantRequest) -> dict[str, Any]:
        """Add a grant on rooms the caller administers."""
        try:
            grant = Grant(subjects=body.subjects, verbs=body.verbs, rooms=body.rooms)
        except ValidationError as exc:
            raise HTTPException(422, str(exc)) from exc
        try:
            grant = dashboard._grants.add(grant, by=viewer_of(request))
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return grant_json(grant, False)

    @router.delete("/bot/grants/{grant_id}", tags=["Bot"])
    def remove_grant(request: Request, grant_id: str) -> dict[str, Any]:
        """Remove a runtime grant on rooms the caller administers."""
        try:
            dashboard._grants.remove(grant_id, by=viewer_of(request))
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(404, f"Unknown grant {grant_id}") from exc
        return {"removed": grant_id}

    @router.put("/bot/links/{principal_id}", tags=["Bot"])
    def link(request: Request, principal_id: str, body: Link) -> dict[str, str]:
        """Link a principal to a csp-bot identity."""
        try:
            dashboard._grants.link(principal_id, body.identity, by=viewer_of(request))
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        return {"principal": principal_id, "identity": body.identity}

    @router.delete("/bot/links/{principal_id}", tags=["Bot"])
    def unlink(request: Request, principal_id: str) -> dict[str, str]:
        """Remove a principal's runtime identity link."""
        try:
            dashboard._grants.unlink(principal_id, by=viewer_of(request))
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        return {"unlinked": principal_id}


class Snapshot:
    """The stored data the views read, each part read at most once, so one publish reads the store once for every viewer."""

    def __init__(self, dashboard: "BotDashboard"):
        self._dashboard = dashboard
        self._once: dict[str, Any] = {}

    def once(self, key: str, compute: Callable[[], Any]) -> Any:
        """`compute()`, run at most once per publish however many viewers ask."""
        if key not in self._once:
            self._once[key] = compute()
        return self._once[key]

    @cached_property
    def records(self) -> list[SentMessage]:
        return self._dashboard._bot._sent_messages.records()

    @cached_property
    def audit(self) -> list[tuple[str, AuditEntry]]:
        return self._dashboard._bot.audit.keyed()

    @cached_property
    def staged(self) -> dict[str, list[Any]]:
        try:
            return self._dashboard._channels.stage_lookup("messages_out")
        except (NoProviderException, AttributeError):
            return {}

    @cached_property
    def staged_times(self) -> dict[str, str]:
        """When each staging area was staged, from the audit log's `stage` entries."""
        return {entry.ref: entry.at.isoformat() for _, entry in self.audit if entry.action == "stage" and entry.allowed}


def approvals_for(dashboard: "BotDashboard", viewer: Principal, data: Snapshot | None = None) -> list[dict[str, Any]]:
    """Staged messages the viewer has `approve` on, oldest first, each saying whether the viewer may approve it."""
    data = data or Snapshot(dashboard)
    staged = data.staged
    if not staged:
        return []
    times = data.staged_times
    names = data.once("room_names", lambda: room_names(dashboard))
    approvals = []
    for staging_id, items in staged.items():
        for item in items:
            if not isinstance(item, Message):
                continue
            backend, channel_id, channel_name = message_room(item)
            submitter = str((item.metadata or {}).get("owner", ""))
            if not dashboard._grants.allows(dashboard._grants.subjects_for(viewer), "approve", backend, channel_id):
                continue
            approvals.append(
                {
                    "staging_id": staging_id,
                    "submitter": submitter,
                    "backend": backend,
                    "room": channel_id or channel_name,
                    "room_name": _room_name(backend, channel_id, channel_name, names),
                    "content": item.content or "",
                    "preview": message_preview_html(item.model_copy(update={"backend": backend})),
                    "staged_at": times.get(staging_id, ""),
                    "staged_time": display_time(times.get(staging_id)),
                    "can_approve": can_approve(dashboard._grants, viewer, item, submitter),
                }
            )
    return approvals


def add_approval_routes(router: APIRouter, dashboard: "BotDashboard") -> None:
    @router.get("/bot/approvals", tags=["Bot"])
    def list_approvals(request: Request) -> dict[str, Any]:
        """Staged messages the caller may approve. Approve and reject them through `/stage/messages_out`."""
        return {"approvals": approvals_for(dashboard, viewer_of(request))}


def audit_json(key: str, entry: AuditEntry) -> dict[str, Any]:
    return {**asdict(entry), "at": entry.at.isoformat(), "key": key}


def audit_row(dashboard: "BotDashboard", key: str, entry: AuditEntry, names: dict[str, str] | None = None) -> dict[str, Any]:
    """An audit entry as a table row, with its time and rooms written for people."""
    names = room_names(dashboard) if names is None else names
    # Only grants mean every room by `*`; other changes record `*` because they have no room
    if not entry.room or (entry.room == "*" and entry.action not in ("grant", "revoke")):
        label = ROOMLESS
    else:
        label = ", ".join(room_label(room, names) for room in entry.room.split(","))
    return {**audit_json(key, entry), "id": key, "time": display_time(entry.at), "room_label": label}


def add_audit_routes(router: APIRouter, dashboard: "BotDashboard") -> None:
    @router.post("/bot/audit/search", tags=["Bot"])
    def search_audit(request: Request, body: AuditSearch) -> dict[str, Any]:
        """The newest ``limit`` audit entries the caller may see that match every filter, as table rows.

        ``next_limit`` is the limit that asks for one more page.
        """
        viewer = viewer_of(request)
        entries = (
            (key, entry)
            for key, entry in reversed(dashboard._bot.audit.keyed())
            if (not body.room or body.room in entry.room.split(","))
            and (not body.principal or entry.principal == body.principal)
            and (not body.action or entry.action == body.action)
            and audit_visible(dashboard._grants, viewer, entry)
        )
        rows = []
        names = room_names(dashboard)
        for key, entry in entries:
            if len(rows) == body.limit:
                return {"rows": rows, "empty": False, "more": True, "next_limit": body.limit + PAGE}
            rows.append(audit_row(dashboard, key, entry, names))
        return {"rows": rows, "empty": not rows, "more": False, "next_limit": body.limit}

    @router.get("/bot/audit", tags=["Bot"])
    def list_audit(
        request: Request,
        room: str = "",
        principal: str = "",
        action: str = "",
        before: str = "",
        limit: int = Query(100, ge=1, le=1000),
    ) -> dict[str, Any]:
        """Audit entries the caller may see, newest first."""
        viewer = viewer_of(request)
        entries = [
            (key, entry)
            for key, entry in reversed(dashboard._bot.audit.keyed())
            if (not room or room in entry.room.split(","))
            and (not principal or entry.principal == principal)
            and (not action or entry.action == action)
            and audit_visible(dashboard._grants, viewer, entry)
        ]
        if before:
            index = next((i for i, (key, _) in enumerate(entries) if key == before), None)
            if index is None:
                raise HTTPException(400, "Unknown or expired page cursor")
            entries = entries[index + 1 :]
        page = entries[:limit]
        return {"entries": [audit_json(key, entry) for key, entry in page], "next": page[-1][0] if len(entries) > limit else ""}
