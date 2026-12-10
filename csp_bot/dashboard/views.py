"""What each dashboard page shows a viewer, recomputed from the current grants on every publish."""

from typing import TYPE_CHECKING, Any

from csp_gateway.server.middleware.principals import Principal
from pydantic import BaseModel

from csp_bot.directory import known_room_names, known_user_name
from csp_bot.identities import IdentityRow, identity_rows

from .routes import Snapshot, api_path, approvals_for, display_time, path_segment, principal_json, room_label
from .rules import can_create_principal, can_manage_keys, is_global_admin

if TYPE_CHECKING:
    from .module import BotDashboard

__all__ = (
    "AccessView",
    "ApprovalsView",
    "AuditView",
    "MessagesView",
    "access_view",
    "approvals_view",
    "audit_view",
    "messages_view",
    "viewer_for",
)


class MessagesView(BaseModel):
    revision: int = 0
    """Goes up on every publish, so the page fetches its rows again from `/bot/messages/search`."""


class ApprovalRow(BaseModel):
    id: str
    staging_id: str
    submitter: str
    backend: str
    room: str
    room_name: str = ""
    """The room's name, where the message or a listing of the backend's rooms has it."""
    content: str
    preview: str
    staged_at: str
    staged_time: str = ""
    can_approve: bool
    approve_url: str
    reject_url: str


class ApprovalsView(BaseModel):
    empty: bool = True
    rows: list[ApprovalRow] = []


class KeyRow(BaseModel):
    key_id: str
    name: str
    created: str
    expires: str
    last_used: str
    revoked: bool
    rotate_url: str
    revoke_url: str


class AccessRow(BaseModel):
    """A grant that applies to one principal."""

    id: str
    verbs: str
    rooms: str
    rooms_label: str = ""
    """The rooms, each id followed by its name where a listing of the backend's rooms has it."""
    via: str
    """Empty when the grant names the principal, else the `group:` or `identity:` subject it matched."""
    configured: bool
    url: str


class PrincipalRow(BaseModel):
    id: str
    name: str
    kind: str
    groups: str
    created_by: str
    keys: list[KeyRow] = []
    identity: str = ""
    identity_accounts: str = ""
    link_url: str = ""
    access: list[AccessRow] = []
    can_manage_keys: bool
    keys_url: str
    groups_url: str
    url: str


class GrantRow(BaseModel):
    id: str
    subjects: str
    verbs: str
    rooms: str
    rooms_label: str = ""
    """The rooms, each id followed by its name where a listing of the backend's rooms has it."""
    configured: bool
    url: str


class RoomRow(BaseModel):
    """The grants on one room pattern."""

    room: str
    backend: str = ""
    """The backend the pattern is on, or `*` for every backend."""
    name: str = ""
    """The room's name, where a listing of the backend's rooms has it."""
    grants: list[GrantRow] = []


class AccountRow(BaseModel):
    account: str
    name: str = ""
    """The user's name, where the backend has already seen them."""
    backend: str
    user_id: str
    configured: bool


class IdentityView(BaseModel):
    name: str
    email: str
    principal: str
    accounts: list[AccountRow] = []
    accounts_text: str


class Subject(BaseModel):
    subject: str


class AccessView(BaseModel):
    global_admin: bool = False
    can_create: bool = False
    principals: list[PrincipalRow] = []
    rooms: list[RoomRow] = []
    who: list[Subject] = []
    """Subjects a grant can name: principal ids, then `group:` and `identity:` subjects."""
    identities: list[IdentityView] = []
    """Every chat identity, for global admins, who manage them."""


class AuditView(BaseModel):
    revision: int = 0
    """Goes up on every publish, so the page fetches its rows again from `/bot/audit/search`."""


def viewer_for(dashboard: "BotDashboard", identity: dict[str, Any] | None) -> Principal | None:
    """The principal behind a viewer's identity, as `authorize_identity` finds it, or None."""
    if not identity or "id" not in identity or dashboard._store is None:
        return None
    principal = dashboard._store.get(identity["id"])
    if principal is not None:
        principal.groups = list(identity.get("groups", principal.groups))
    return principal


def messages_view(dashboard: "BotDashboard", identity: dict[str, Any] | None, data: Snapshot | None = None) -> MessagesView:
    return MessagesView(revision=dashboard._revision)


def approvals_view(dashboard: "BotDashboard", identity: dict[str, Any] | None, data: Snapshot | None = None) -> ApprovalsView:
    viewer = viewer_for(dashboard, identity)
    if viewer is None:
        return ApprovalsView()
    stage = api_path(dashboard, "/stage/messages_out")
    rows = [
        ApprovalRow(
            **item,
            id=item["staging_id"],
            approve_url=f"{stage}?id={path_segment(item['staging_id'])}",
            reject_url=f"{stage}/reject?id={path_segment(item['staging_id'])}",
        )
        for item in approvals_for(dashboard, viewer, data)
    ]
    return ApprovalsView(empty=not rows, rows=rows)


def access_view(dashboard: "BotDashboard", identity: dict[str, Any] | None, data: Snapshot | None = None) -> AccessView:
    viewer = viewer_for(dashboard, identity)
    if viewer is None:
        return AccessView()
    grants, store = dashboard._grants, dashboard._store
    everyone = is_global_admin(grants, viewer)
    bot = dashboard._bot
    listed = dashboard._changed
    names = data.once("room_names", lambda: known_room_names(bot, on_listed=listed)) if data is not None else known_room_names(bot, on_listed=listed)
    identities = data.once("identities", lambda: identity_rows(bot)) if data is not None else identity_rows(bot)

    def label(rooms: list[str]) -> str:
        return ", ".join(room_label(room, names) for room in rooms)

    accounts_text = {row.name: ", ".join(account for account, _ in row.accounts) for row in identities}
    grant_rows = []
    for grant in grants.grants():
        if not grants.within_scope(grant.rooms, viewer):
            continue
        grant_rows.append(
            GrantRow(
                id=grant.id,
                subjects=", ".join(grant.subjects),
                verbs=", ".join(grant.verbs),
                rooms=", ".join(grant.rooms),
                rooms_label=label(grant.rooms),
                configured=grants.is_configured(grant.id),
                url=api_path(dashboard, f"/bot/grants/{path_segment(grant.id)}"),
            )
        )
    visible = {row.id: row for row in grant_rows}
    links = grants.links()
    principals = []
    for principal in store.list_principals():
        if not everyone and principal.attributes.get("created_by") != viewer.id:
            continue
        fields = principal_json(principal, store.keys_for(principal.id))
        base = f"/bot/principals/{path_segment(principal.id)}"
        keys = [
            KeyRow(
                **{
                    **key,
                    "created": display_time(key["created"]),
                    "expires": display_time(key["expires"]) or "never",
                    "last_used": display_time(key["last_used"]) or "never",
                },
                rotate_url=api_path(dashboard, f"/bot/keys/{path_segment(key['key_id'])}/rotate"),
                revoke_url=api_path(dashboard, f"/bot/keys/{path_segment(key['key_id'])}"),
            )
            for key in fields.pop("keys")
        ]
        subjects = grants.subjects_for(principal)
        access = []
        for grant in grants.grants():
            matched = [subject for subject in grant.subjects if subject in subjects]
            if grant.id not in visible or not matched:
                continue
            row = visible[grant.id]
            via = "" if principal.id in matched else matched[0]
            access.append(
                AccessRow(id=row.id, verbs=row.verbs, rooms=row.rooms, rooms_label=row.rooms_label, via=via, configured=row.configured, url=row.url)
            )
        principals.append(
            PrincipalRow(
                **{**fields, "groups": ", ".join(fields["groups"])},
                keys=keys,
                identity=links.get(principal.id, ""),
                identity_accounts=accounts_text.get(links.get(principal.id, ""), "") if everyone else "",
                link_url=api_path(dashboard, f"/bot/links/{path_segment(principal.id)}"),
                access=access,
                can_manage_keys=can_manage_keys(grants, viewer, principal),
                keys_url=api_path(dashboard, f"{base}/keys"),
                groups_url=api_path(dashboard, f"{base}/groups"),
                url=api_path(dashboard, base),
            )
        )
    rooms: dict[str, list[GrantRow]] = {}
    for grant in grants.grants():
        if grant.id in visible:
            for room in grant.rooms:
                rooms.setdefault(room, []).append(visible[grant.id])
    return AccessView(
        global_admin=everyone,
        can_create=can_create_principal(grants, viewer, "")[0],
        principals=principals,
        rooms=[
            RoomRow(
                room=room,
                backend=room.partition(":")[0] if ":" in room else "*",
                name=names.get(room, "") or (room_label(room, names) if room == "*" or room.endswith(":*") else ""),
                grants=rows,
            )
            for room, rows in sorted(rooms.items())
        ],
        who=[
            Subject(subject=subject)
            for subject in [
                *sorted(row.id for row in principals),
                *sorted({f"group:{group}" for row in principals for group in row.groups.split(", ") if group}),
                *(f"identity:{row.name}" for row in identities if everyone),
            ]
        ],
        identities=[_identity_view(bot, row, accounts_text[row.name]) for row in identities] if everyone else [],
    )


def _identity_view(bot: Any, row: IdentityRow, accounts_text: str) -> IdentityView:
    accounts = []
    for account, configured in row.accounts:
        backend, _, user_id = account.partition(":")
        name = known_user_name(bot, backend, user_id)
        accounts.append(AccountRow(account=account, name=name, backend=backend, user_id=user_id, configured=configured))
    return IdentityView(name=row.name, email=row.email, principal=row.principal, accounts=accounts, accounts_text=accounts_text)


def audit_view(dashboard: "BotDashboard", identity: dict[str, Any] | None, data: Snapshot | None = None) -> AuditView:
    return AuditView(revision=dashboard._revision)
