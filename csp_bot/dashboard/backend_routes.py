"""REST routes for what the bot sees on each backend, user and room lookups, and identity accounts.

Backends and rooms are open to any admin, limited to the rooms in their scope. User lookups and identity changes
read and change who people are across backends, so they need `admin` on every room.
"""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from chatom import Account, Channel, ChannelType
from csp_gateway.server.middleware.principals import Principal
from csp_gateway.utils import NoProviderException
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from csp_bot import directory
from csp_bot.audit import AuditEntry
from csp_bot.authorizer import message_room
from csp_bot.identities import IdentityRow, add_account, identity_rows, remove_account

from .routes import display_time, viewer_of
from .rules import is_any_admin, is_global_admin

if TYPE_CHECKING:
    from .module import BotDashboard

__all__ = ("add_backend_routes", "add_identity_routes", "room_json")


class Query(BaseModel):
    q: str = Field(min_length=1)


class IdentityAccount(BaseModel):
    """An account of an identity. The identity name is in the body, so it can hold any character."""

    name: str = Field(min_length=1)
    backend: str
    user_id: str = Field(min_length=1)


def _time(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def room_json(dashboard: "BotDashboard", viewer: Principal, backend: str, room: Channel) -> dict[str, Any]:
    """A room with the grants on it that the viewer administers."""
    grants = dashboard._grants
    covering = [grant for grant in grants.grants_covering(backend, room.id) if grants.within_scope(grant.rooms, viewer)]
    kind = "dm" if room.channel_type in (ChannelType.DIRECT, ChannelType.GROUP) else "channel"
    return {
        "id": room.id,
        # DMs often have no name; the id at least tells them apart
        "name": room.name or room.id,
        "kind": kind,
        "topic": room.topic or "",
        "member_count": room.member_count,
        "grants": [{"id": grant.id, "subjects": ", ".join(grant.subjects), "verbs": ", ".join(grant.verbs)} for grant in covering],
    }


def identity_json(row: IdentityRow) -> dict[str, Any]:
    return {
        "name": row.name,
        "email": row.email,
        "accounts": [{"account": account, "configured": configured} for account, configured in row.accounts],
        "principal": row.principal,
    }


def _refuse(dashboard: "BotDashboard", viewer: Principal, action: str, ref: str, reason: str) -> HTTPException:
    dashboard._bot.audit.append(AuditEntry(at=datetime.now(UTC), principal=viewer.id, action=action, room="*", allowed=False, ref=ref))
    return HTTPException(403, reason)


def add_backend_routes(router: APIRouter, dashboard: "BotDashboard") -> None:
    def require_admin(viewer: Principal) -> None:
        if not is_any_admin(dashboard._grants, viewer):
            raise HTTPException(403, f"{viewer.id} does not administer any room")

    def require_backend(backend: str) -> None:
        if backend not in dashboard._bot._adapters:
            raise HTTPException(404, f"Unknown backend {backend}")

    @router.get("/bot/backends", tags=["Bot"])
    def backends(request: Request) -> list[dict[str, Any]]:
        """Each backend: connection, who the bot is there, and, for global admins, its activity."""
        viewer = viewer_of(request)
        require_admin(viewer)
        everyone = is_global_admin(dashboard._grants, viewer)
        bot = dashboard._bot
        staged: dict[str, int] = {}
        if everyone:
            try:
                areas = dashboard._channels.stage_lookup("messages_out")
            except (NoProviderException, AttributeError):
                areas = {}
            for items in areas.values():
                for item in items:
                    backend = message_room(item)[0]
                    staged[backend] = staged.get(backend, 0) + 1
        sent: dict[str, int] = {}
        newest: dict[str, datetime] = {}
        for record in bot._sent_messages.records() if everyone else []:
            sent[record.backend] = sent.get(record.backend, 0) + 1
            # Records come newest first; they reach back before the bot's last restart
            newest.setdefault(record.backend, record.posted_at)
        rows = []
        for info in directory.backend_info(bot):
            handle = info.bot_handle
            last_sent = (info.last_sent or newest.get(info.name)) if everyone else None
            last_received = info.last_received if everyone else None
            rows.append(
                {
                    "name": info.name,
                    "connected": info.connected,
                    "connected_since": _time(info.connected_since),
                    "bot_id": info.bot_id,
                    "bot_name": info.bot_name,
                    "bot_handle": handle,
                    "handle_label": handle if not handle or handle.startswith("@") else f"@{handle}",
                    "last_received": _time(last_received),
                    "last_sent": _time(last_sent),
                    "since_time": display_time(info.connected_since),
                    "received_time": display_time(last_received),
                    "sent_time": display_time(last_sent),
                    "sent": sent.get(info.name, 0) if everyone else None,
                    "staged": staged.get(info.name, 0) if everyone else None,
                }
            )
        return rows

    @router.get("/bot/backends/{backend}/rooms", tags=["Bot"])
    def rooms(request: Request, backend: str) -> dict[str, Any]:
        """The rooms the bot is in on a backend, within the caller's scope."""
        viewer = viewer_of(request)
        require_admin(viewer)
        require_backend(backend)
        cached = dashboard._bot._directory_cache.get(backend)
        listing = directory.list_rooms(dashboard._bot, backend)
        if dashboard._bot._directory_cache.get(backend) is not cached:
            # The Access page shows room names from the newest listing
            dashboard._changed()
        grants = dashboard._grants
        visible = [room for room in listing.rooms if grants.within_scope([f"{backend}:{room.id}"], viewer)]
        return {
            "rooms": [room_json(dashboard, viewer, backend, room) for room in visible],
            "listed": listing.listed,
            "truncated": listing.truncated,
            "error": listing.error,
        }

    @router.post("/bot/backends/{backend}/rooms/lookup", tags=["Bot"])
    def lookup_room(request: Request, backend: str, body: Query) -> dict[str, Any]:
        """A room by id or exact name."""
        viewer = viewer_of(request)
        require_admin(viewer)
        require_backend(backend)
        try:
            room = directory.lookup_room(dashboard._bot, backend, body.q)
        except directory.NotConnected as exc:
            raise HTTPException(409, str(exc)) from exc
        if room is None:
            raise HTTPException(404, f"No room named {body.q} on {backend}")
        return room_json(dashboard, viewer, backend, room)

    @router.post("/bot/backends/{backend}/users/lookup", tags=["Bot"])
    def lookup_user(request: Request, backend: str, body: Query) -> dict[str, Any]:
        """A user by id, email, handle, or name, with their csp-bot identity and its principal."""
        viewer = viewer_of(request)
        if not is_global_admin(dashboard._grants, viewer):
            raise _refuse(dashboard, viewer, "lookup", f"{backend}:{body.q}", f"{viewer.id} does not administer every room")
        require_backend(backend)
        try:
            match = directory.lookup_user(dashboard._bot, backend, body.q)
        except directory.NotConnected as exc:
            raise HTTPException(409, str(exc)) from exc
        if match is None:
            raise HTTPException(404, " ".join(filter(None, [f"No user matches {body.q} on {backend}.", directory.seen_only_note(backend)])))
        user = match.user
        return {
            "id": user.id,
            "name": user.name,
            "handle": user.handle,
            "email": user.email,
            "identity": match.identity,
            "principal": match.principal,
            "seen_only": match.seen_only,
        }


def add_identity_routes(router: APIRouter, dashboard: "BotDashboard") -> None:
    def require_global_admin(viewer: Principal, ref: str) -> None:
        if not is_global_admin(dashboard._grants, viewer):
            raise _refuse(dashboard, viewer, "identity", ref, f"{viewer.id} does not administer every room")

    @router.get("/bot/identities", tags=["Bot"])
    def identities(request: Request) -> list[dict[str, Any]]:
        """Every csp-bot identity with its accounts and linked principal."""
        require_global_admin(viewer_of(request), "")
        return [identity_json(row) for row in identity_rows(dashboard._bot)]

    def row_for(name: str) -> dict[str, Any]:
        row = next((row for row in identity_rows(dashboard._bot) if row.name == name), None)
        return identity_json(row) if row is not None else {"name": name, "email": "", "accounts": [], "principal": ""}

    @router.post("/bot/identities/accounts", tags=["Bot"])
    def add(request: Request, body: IdentityAccount) -> dict[str, Any]:
        """Link an account to an identity, creating the identity."""
        viewer = viewer_of(request)
        require_global_admin(viewer, body.name)
        if body.backend not in dashboard._bot._adapters:
            raise HTTPException(404, f"Unknown backend {body.backend}")
        try:
            add_account(dashboard._bot, body.name, Account(backend=body.backend, id=body.user_id), by=viewer.id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return row_for(body.name)

    @router.delete("/bot/identities/accounts", tags=["Bot"])
    def remove(request: Request, body: IdentityAccount) -> dict[str, Any]:
        """Unlink an account from an identity. Accounts from configuration stay."""
        viewer = viewer_of(request)
        require_global_admin(viewer, body.name)
        try:
            remove_account(dashboard._bot, body.name, Account(backend=body.backend, id=body.user_id), by=viewer.id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return row_for(body.name)
