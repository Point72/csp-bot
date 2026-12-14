"""Who may see and change what on the dashboard. Used by both the REST routes and the page views."""

from chatom import Message
from csp_gateway.server.middleware.principals import Principal

from csp_bot.audit import AuditEntry
from csp_bot.authorizer import message_room
from csp_bot.grants import GrantStore, _split
from csp_bot.sent_messages import SentMessage

__all__ = (
    "audit_visible",
    "can_approve",
    "can_create_principal",
    "can_delete",
    "can_edit",
    "can_manage_keys",
    "can_see_message",
    "is_any_admin",
    "is_global_admin",
)


def _allows(grants: GrantStore, viewer: Principal, verb: str, backend: str, channel_id: str) -> bool:
    return grants.allows(grants.subjects_for(viewer), verb, backend, channel_id)


def can_see_message(grants: GrantStore, viewer: Principal, record: SentMessage) -> bool:
    return _allows(grants, viewer, "read", record.backend, record.channel_id)


def _can_change(grants: GrantStore, viewer: Principal, record: SentMessage, verb: str) -> bool:
    if _allows(grants, viewer, f"{verb}:any", record.backend, record.channel_id):
        return True
    # A message with no owner is nobody's own
    return bool(record.owner) and record.owner == viewer.id and _allows(grants, viewer, f"{verb}:own", record.backend, record.channel_id)


def can_edit(grants: GrantStore, viewer: Principal, record: SentMessage) -> bool:
    return _can_change(grants, viewer, record, "edit")


def can_delete(grants: GrantStore, viewer: Principal, record: SentMessage) -> bool:
    return _can_change(grants, viewer, record, "delete")


def can_approve(grants: GrantStore, viewer: Principal, message: Message, submitter: str) -> bool:
    """`approve` on the message's room, and `admin` there too for the viewer's own submissions."""
    verb = "admin" if submitter == viewer.id else "approve"
    backend, channel_id, _ = message_room(message)
    return _allows(grants, viewer, verb, backend, channel_id)


def is_global_admin(grants: GrantStore, viewer: Principal) -> bool:
    return grants.within_scope(["*"], viewer)


def is_any_admin(grants: GrantStore, viewer: Principal) -> bool:
    """`admin` on at least one room."""
    return _admin_somewhere(grants, viewer)


def _admin_somewhere(grants: GrantStore, viewer: Principal) -> bool:
    return any("admin" in grant.verbs and grants.subjects_for(viewer) & set(grant.subjects) for grant in grants.grants())


def can_create_principal(grants: GrantStore, viewer: Principal, principal_id: str) -> tuple[bool, str]:
    """Whether the viewer may create a service principal with this id, and the reason if not."""
    if not _admin_somewhere(grants, viewer):
        return False, f"{viewer.id} does not administer any room"
    if is_global_admin(grants, viewer):
        return True, ""
    if principal_id in grants.links():
        return False, f"{principal_id} is linked to an identity, so only an admin of every room may create it"
    for subject in (principal_id, f"identity:{principal_id}"):
        for grant in grants.grants_naming(subject):
            if not grants.within_scope(grant.rooms, viewer):
                return False, f"{principal_id} is named in grant {grant.id}, which {viewer.id} does not administer"
    return True, ""


def can_manage_keys(grants: GrantStore, viewer: Principal, principal: Principal) -> bool:
    """`admin` on `*`, or the viewer created the principal and still administers every grant that applies to it."""
    if is_global_admin(grants, viewer):
        return True
    if principal.attributes.get("created_by") != viewer.id or not _admin_somewhere(grants, viewer):
        return False
    subjects = grants.subjects_for(principal)
    return all(grants.within_scope(grant.rooms, viewer) for grant in grants.grants() if subjects & set(grant.subjects))


def audit_visible(grants: GrantStore, viewer: Principal, entry: AuditEntry) -> bool:
    """The viewer made the change, or administers each room the entry is about (`*` or none needs every room)."""
    if entry.principal == viewer.id:
        return True
    rooms = [room for room in entry.room.split(",") if room] or ["*"]
    return all(_administers(grants, viewer, room) for room in rooms)


def _administers(grants: GrantStore, viewer: Principal, room: str) -> bool:
    if grants.within_scope([room], viewer):
        return True
    if room == "*":
        return False
    backend, channel_id = _split(room)
    # A message's room is a channel id, which an admin grant may name by room name
    return _allows(grants, viewer, "admin", backend, channel_id)
