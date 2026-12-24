"""Which principals may do what in which rooms.

A grant gives subjects a set of verbs on a set of rooms. Subjects are written:

- ``principal-id``, a csp-gateway principal;
- ``group:<name>``, everyone in that group;
- ``identity:<name>``, the principal linked to that csp-bot identity.

A room pattern is ``*`` (every room), ``backend:*`` (every room on a backend),
or ``backend:<room>``, where ``<room>`` is a glob matched against the
channel id. A pattern without glob characters can also be a room name: the bot
looks up its channel id when it starts. The channel name a message carries is
never matched, since the backend delivers by id.

Grants in configuration are fixed. Grants and identity links made at runtime
live in the bot's state store, on top of them.
"""

import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from threading import Lock, Thread
from typing import Any, Literal
from uuid import uuid4

from ccflow import BaseModel
from csp_gateway.server.middleware.principals import Principal
from pydantic import Field, field_validator, model_validator

from csp_bot.audit import AuditEntry, AuditLog
from csp_bot.persistence import StateStore

__all__ = ("LEGACY_VERBS", "ROOM_ACTIONS", "BotVerb", "Grant", "GrantStore", "Tier", "agent_tool_tier")

BotVerb = Literal["read", "post", "stage", "approve", "edit:own", "delete:own", "edit:any", "delete:any", "admin"]

Tier = Literal["read", "write", "admin"]

ROOM_ACTIONS: dict[str, Tier] = {
    "room.read": "read",
    "room.post": "write",
    "room.stage": "write",
    "room.edit:own": "write",
    "room.delete:own": "write",
    "room.approve": "admin",
    "room.edit:any": "admin",
    "room.delete:any": "admin",
}

# The action each verb of earlier configurations names
LEGACY_VERBS: dict[str, str] = {verb: "admin" if verb == "admin" else f"room.{verb}" for verb in BotVerb.__args__}

# Actions that also allow others, besides the admin actions
_IMPLIES: dict[str, set[str]] = {"room.edit:any": {"room.edit:own"}, "room.delete:any": {"room.delete:own"}}

# Agent tools that only read. delete_message is an admin tool, and every other tool,
# including any a newer chatom adds, writes.
_READ_TOOLS = frozenset(
    {
        "download_attachment",
        "get_bot_info",
        "get_channel_members",
        "get_presence",
        "list_recent_attachments",
        "lookup_channel",
        "lookup_user",
        "read_channel_history",
        "read_file",
        "search_messages",
    }
)
_ADMIN_TOOLS = frozenset({"delete_message"})

_GLOB_CHARS = set("*?[")
_COMMAND_ACTION = re.compile(r"^command\.[^.\s]+\.(run|admin|tool\.[A-Za-z0-9_]+)$")
_WEBHOOK_ACTION = re.compile(r"^webhook\.[^.\s]+\.send$")
_TOOL_ACTION = re.compile(r"^command\.([^.\s]+)\.tool\.([A-Za-z0-9_]+)$")
_RESERVED_SUBJECT_KINDS = {"group", "identity", "access"}


def agent_tool_tier(tool: str) -> Tier:
    """The tier of the action `command.<name>.tool.<tool>`."""
    if tool in _ADMIN_TOOLS:
        return "admin"
    return "read" if tool in _READ_TOOLS else "write"


def _split(pattern: str) -> tuple[str, str]:
    backend, _, room = pattern.partition(":")
    return backend, room


def _is_glob(room: str) -> bool:
    return bool(_GLOB_CHARS & set(room))


def _within(pattern: str, admin_pattern: str) -> bool:
    """Whether every room `pattern` matches is also matched by `admin_pattern`."""
    if admin_pattern == "*":
        return True
    if pattern == "*":
        return False
    backend, room = _split(pattern)
    admin_backend, admin_room = _split(admin_pattern)
    if backend != admin_backend:
        return False
    return admin_room == "*" or admin_room == room or (not _is_glob(room) and fnmatchcase(room, admin_room))


def _implying(action: str) -> set[str]:
    """The admin actions that allow `action`, even where it is denied."""
    if action == "admin" or action.startswith(("room.", "webhook.")):
        return {"admin"}
    if action.startswith("bot."):
        return {"bot.admin"}
    if action.startswith("command."):
        name = action.split(".")[1]
        return {"bot.admin", f"command.{name}.admin"}
    return set()


def _room_selector(selector: str) -> bool:
    """Whether a selector can only select room actions and `admin`."""
    return selector == "admin" or selector in ROOM_ACTIONS or (_is_glob(selector) and selector.startswith("room."))


def _valid_selector(selector: str) -> bool:
    if (
        selector in ("admin", "bot.use", "bot.admin")
        or selector in ROOM_ACTIONS
        or _COMMAND_ACTION.match(selector)
        or _WEBHOOK_ACTION.match(selector)
    ):
        return True
    if selector.startswith("tier:"):
        return selector.removeprefix("tier:") in Tier.__args__
    return _is_glob(selector) and selector.split(".", 1)[0] in ("bot", "room", "command", "webhook")


def _valid_subject(subject: str) -> bool:
    if subject == "*" or ":" not in subject:
        return bool(subject)
    kind, rest = _split(subject)
    if not kind or not rest or _is_glob(kind):
        return False
    return kind not in _RESERVED_SUBJECT_KINDS or not _is_glob(rest)


class Grant(BaseModel):
    """Actions that subjects are allowed, or denied, in rooms."""

    id: str = Field(default_factory=lambda: uuid4().hex, description="Identifies the grant, for removing it.")
    effect: Literal["allow", "deny"] = Field(default="allow", description="Whether the grant allows or denies its actions.")
    subjects: list[str] = Field(
        description="Principal ids, `group:<name>`, `identity:<name>`, `backend:user_id`, `backend:*`, `access:<backend>`, or `*`."
    )
    actions: list[str] = Field(description="Action names, globs over them, or `tier:<tier>`.")
    rooms: list[str] = Field(
        default_factory=lambda: ["*"], description="Room patterns: `*`, `backend:*`, or `backend:<room>`, where `<room>` may be a glob."
    )

    @model_validator(mode="before")
    @classmethod
    def _from_verbs(cls, data: Any) -> Any:
        if not isinstance(data, dict) or "verbs" not in data:
            return data
        if "actions" in data:
            raise ValueError(f"Grant {data.get('id', '')} has both verbs and actions; use actions")
        data = dict(data)
        verbs = data.pop("verbs")
        data["actions"] = [LEGACY_VERBS.get(verb, verb) for verb in verbs]
        return data

    @field_validator("subjects")
    @classmethod
    def _check_subjects(cls, subjects: list[str]) -> list[str]:
        for subject in subjects:
            if not _valid_subject(subject):
                raise ValueError(f"Subject {subject!r} is not a principal id, `kind:<name>`, `backend:user_id`, `backend:*`, or `*`")
        return subjects

    @field_validator("actions")
    @classmethod
    def _check_actions(cls, actions: list[str]) -> list[str]:
        for selector in actions:
            if not _valid_selector(selector):
                raise ValueError(f"Action {selector!r} is not a known action, a glob over bot., room., or command. actions, or tier:<tier>")
        return actions

    @field_validator("rooms")
    @classmethod
    def _check_rooms(cls, rooms: list[str]) -> list[str]:
        for pattern in rooms:
            if pattern == "*":
                continue
            backend, room = _split(pattern)
            if ":" not in pattern or not backend or not room or _is_glob(backend):
                raise ValueError(f"Room {pattern!r} must be '*', 'backend:*', or 'backend:<room>'")
        return rooms

    @model_validator(mode="after")
    def _check_deny(self) -> "Grant":
        if self.effect == "deny":
            admin = [selector for selector in self.actions if selector in ("admin", "tier:admin") or selector.endswith(".admin")]
            if admin:
                raise ValueError(f"Grant {self.id} denies {', '.join(admin)}, but admins are exempt from deny")
        return self

    @property
    def verbs(self) -> list[str]:
        """The actions, with the `room.` prefix removed, as earlier configurations named them."""
        return [action.removeprefix("room.") for action in self.actions]


class GrantStore:
    """Config grants and links, plus runtime ones kept in a state store."""

    grants_namespace = "csp_bot.grants"
    links_namespace = "csp_bot.principal_links"

    def __init__(self, grants: list[Grant], links: dict[str, str], store: StateStore | None = None, audit: AuditLog | None = None):
        self._fixed = list(grants)
        self._fixed_ids = {grant.id for grant in grants}
        self._fixed_links = dict(links)
        self._store = store
        self._audit = audit
        self._lock = Lock()
        self._runtime: dict[str, Grant] = {}
        self._derived: list[Grant] = []
        self._command_tiers: dict[str, Tier] = {}
        self._runtime_links: dict[str, str] = {}
        self._resolved: dict[tuple[str, str], str] = {}
        self._resolver: Callable[[str, str], str | None] | None = None
        self._listeners: list[Callable[[], None]] = []
        if store is not None:
            self._runtime = {record.key: Grant.model_validate(record.value) for record in store.records(self.grants_namespace)}
            self._runtime_links = {record.key: record.value for record in store.records(self.links_namespace)}

    def add_listener(self, callback: Callable[[], None]) -> None:
        """Call ``callback()`` after each grant or link change."""
        self._listeners.append(callback)

    def grants(self) -> list[Grant]:
        """Grants from configuration and those added at runtime; grants translated from permissions are shown through /perms."""
        with self._lock:
            return self._fixed + list(self._runtime.values())

    def _evaluated(self) -> list[Grant]:
        with self._lock:
            return self._fixed + self._derived + list(self._runtime.values())

    def set_derived(self, grants: list[Grant], command_tiers: Mapping[str, Tier] | None = None) -> None:
        """Replace the grants translated from the bot's permissions, and the command tiers with them when given."""
        with self._lock:
            self._derived = list(grants)
            if command_tiers is not None:
                self._command_tiers = dict(command_tiers)

    def set_command_tiers(self, tiers: Mapping[str, Tier]) -> None:
        """Set the tier of each command's `run` action, for `tier:` selectors."""
        with self._lock:
            self._command_tiers = dict(tiers)

    def subjects_for_account(self, backend: str, user_id: str, identity: str | None, access_member: bool) -> set[str]:
        """The subjects a chat account matches: the account, its backend, its identity, access channel membership, and `*`."""
        if not user_id:
            return set()
        subjects = {f"{backend}:{user_id}", f"{backend}:*", "*"}
        if identity:
            subjects.add(f"identity:{identity}")
        if access_member:
            subjects.add(f"access:{backend}")
        return subjects

    def subjects_for(self, principal: Principal) -> set[str]:
        """The subjects a principal matches: its id, its groups, and its linked identity."""
        subjects = {principal.id} | {f"group:{group}" for group in principal.groups}
        with self._lock:
            identity = self._runtime_links.get(principal.id) or self._fixed_links.get(principal.id)
        if identity:
            subjects.add(f"identity:{identity}")
        return subjects

    def principal_for_identity(self, identity: str) -> str | None:
        with self._lock:
            links = {**self._fixed_links, **self._runtime_links}
        return next((principal_id for principal_id, name in links.items() if name == identity), None)

    def allows(self, subjects: set[str], action: str, backend: str, channel_id: str) -> bool:
        """Whether the subjects may take the action in the room.

        An admin of the action is allowed even when denied; otherwise a deny wins over any allow.
        `action` may also be a verb of earlier configurations, such as `post`.
        """
        action = LEGACY_VERBS.get(action, action)
        matching = [
            grant
            for grant in self._evaluated()
            if subjects & set(grant.subjects) and any(self._room_matches(pattern, backend, channel_id) for pattern in grant.rooms)
        ]
        allows = [grant for grant in matching if grant.effect == "allow"]
        implying = _implying(action)
        if any(self._grants_admin(grant, action, implying) for grant in allows):
            return True
        if any(self._selects_any(grant, {action}) for grant in matching if grant.effect == "deny"):
            return False
        implied_by = {action} | {wider for wider, narrower in _IMPLIES.items() if action in narrower}
        # Running a command allows its agent tools, except the admin ones
        tool = _TOOL_ACTION.match(action)
        if tool is not None and agent_tool_tier(tool.group(2)) != "admin":
            implied_by.add(f"command.{tool.group(1)}.run")
        return any(self._selects_any(grant, implied_by) for grant in allows)

    def _grants_admin(self, grant: Grant, action: str, implying: set[str]) -> bool:
        if self._selects_any(grant, implying):
            return True
        # Any command admin may use the bot
        return action == "bot.use" and any(selector.startswith("command.") and selector.endswith(".admin") for selector in grant.actions)

    def _selects_any(self, grant: Grant, actions: set[str]) -> bool:
        return any(self._selects(selector, action) for selector in grant.actions for action in actions)

    def _selects(self, selector: str, action: str) -> bool:
        if selector == action:
            return True
        if selector.startswith("tier:"):
            return self._tier(action) == selector.removeprefix("tier:")
        return _is_glob(selector) and fnmatchcase(action, selector)

    def _tier(self, action: str) -> Tier | None:
        if action in ROOM_ACTIONS:
            return ROOM_ACTIONS[action]
        if action == "bot.use":
            return "read"
        if _WEBHOOK_ACTION.match(action):
            return "write"
        if tool := _TOOL_ACTION.match(action):
            return agent_tool_tier(tool.group(2))
        if action in ("admin", "bot.admin") or action.endswith(".admin"):
            return "admin"
        if action.startswith("command.") and action.endswith(".run"):
            with self._lock:
                return self._command_tiers.get(action.removeprefix("command.").removesuffix(".run"))
        return None

    def add(self, grant: Grant, by: Principal) -> Grant:
        """Add a runtime grant. Raises PermissionError unless `by` administers every room in it, and ValueError if its id is taken.

        Runtime grants give only room actions and `admin`: who may use the bot and its commands comes from configuration and /perms.
        """
        outside = [selector for selector in grant.actions if not _room_selector(selector)]
        if outside:
            self._record(by, "grant", grant.rooms, ref=grant.id, allowed=False)
            raise PermissionError(f"Runtime grants may only give room actions and admin, not {', '.join(outside)}")
        self._check_admin(by, grant.rooms, "grant", grant.id)
        with self._lock:
            if grant.id in self._fixed_ids or grant.id in self._runtime:
                raise ValueError(f"Grant {grant.id} already exists")
            self._runtime[grant.id] = grant
            if self._store is not None:
                self._store.put(self.grants_namespace, grant.id, grant.model_dump(mode="json"))
        self._record(by, "grant", grant.rooms, ref=grant.id, detail=self._describe(grant))
        # Startup resolved the names known then; resolve this grant's names now, so it matches without a restart.
        # A backend can be slow to answer, so this runs off the caller's thread.
        if self._resolver is not None:
            Thread(target=self._resolve_rooms, args=(grant.rooms, self._resolver), name="csp-bot-grant-rooms", daemon=True).start()
        return grant

    def remove(self, grant_id: str, by: Principal) -> None:
        """Remove a runtime grant. Raises PermissionError for config and permissions grants, or unless `by` administers its rooms."""
        with self._lock:
            derived = any(grant.id == grant_id for grant in self._derived)
        if derived:
            self._record(by, "revoke", ["*"], ref=grant_id, allowed=False)
            raise PermissionError(f"Grant {grant_id} comes from permissions; change it with /perms")
        if grant_id in self._fixed_ids:
            self._record(by, "revoke", ["*"], ref=grant_id, allowed=False)
            raise PermissionError("Grants from configuration cannot be removed")
        with self._lock:
            grant = self._runtime.get(grant_id)
        if grant is None:
            raise KeyError(grant_id)
        self._check_admin(by, grant.rooms, "revoke", grant_id)
        with self._lock:
            self._runtime.pop(grant_id, None)
            if self._store is not None:
                self._store.delete(self.grants_namespace, grant_id)
        self._record(by, "revoke", grant.rooms, ref=grant_id, detail=self._describe(grant))

    def link(self, principal_id: str, identity: str, by: Principal) -> None:
        """Link a principal to a csp-bot identity. Needs `admin` on `*`."""
        self._check_admin(by, ["*"], "link", principal_id)
        with self._lock:
            self._runtime_links[principal_id] = identity
            if self._store is not None:
                self._store.put(self.links_namespace, principal_id, identity)
        self._record(by, "link", ["*"], ref=principal_id, detail=identity)

    def unlink(self, principal_id: str, by: Principal) -> None:
        """Remove a principal's runtime identity link. Needs `admin` on `*`; links from configuration stay."""
        self._check_admin(by, ["*"], "link", principal_id)
        with self._lock:
            if principal_id not in self._runtime_links:
                fixed = principal_id in self._fixed_links
            else:
                fixed = False
                del self._runtime_links[principal_id]
                if self._store is not None:
                    self._store.delete(self.links_namespace, principal_id)
        if fixed:
            self._record(by, "link", ["*"], ref=principal_id, detail=f"unlink {principal_id}", allowed=False)
            raise PermissionError("Links from configuration cannot be removed")
        self._record(by, "link", ["*"], ref=principal_id, detail=f"unlink {principal_id}")

    def forget_principal(self, principal_id: str, by: Principal) -> list[str]:
        """Remove what the runtime grants and links say about a removed principal. Needs `admin` on `*`.

        Runtime grants whose only subject it is are removed, it is dropped from the subjects of the others,
        and its runtime link is removed. Returns the ids of grants from configuration that still name it.
        """
        self._check_admin(by, ["*"], "revoke", principal_id)
        removed, narrowed = [], []
        with self._lock:
            for grant_id, grant in list(self._runtime.items()):
                if principal_id not in grant.subjects:
                    continue
                subjects = [subject for subject in grant.subjects if subject != principal_id]
                if subjects:
                    self._runtime[grant_id] = grant.model_copy(update={"subjects": subjects})
                    narrowed.append(self._runtime[grant_id])
                    if self._store is not None:
                        self._store.put(self.grants_namespace, grant_id, self._runtime[grant_id].model_dump(mode="json"))
                else:
                    removed.append(self._runtime.pop(grant_id))
                    if self._store is not None:
                        self._store.delete(self.grants_namespace, grant_id)
            linked = self._runtime_links.pop(principal_id, None)
            if linked is not None and self._store is not None:
                self._store.delete(self.links_namespace, principal_id)
            fixed = [grant.id for grant in self._fixed if principal_id in grant.subjects]
        for grant in removed:
            self._record(by, "revoke", grant.rooms, ref=grant.id, detail=self._describe(grant))
        for grant in narrowed:
            self._record(by, "revoke", grant.rooms, ref=grant.id, detail=f"remove subject {principal_id}")
        if linked is not None:
            self._record(by, "link", ["*"], ref=principal_id, detail=f"unlink {principal_id}")
        return fixed

    def is_configured(self, grant_id: str) -> bool:
        """Whether a grant comes from configuration or permissions, so it cannot be removed at runtime."""
        with self._lock:
            return grant_id in self._fixed_ids or any(grant.id == grant_id for grant in self._derived)

    def within_scope(self, rooms: list[str], by: Principal) -> bool:
        """Whether `by` administers every room pattern in `rooms`."""
        admin_rooms = self._rooms_with(self.subjects_for(by), "admin")
        return all(any(self._covers(admin, pattern) for admin in admin_rooms) for pattern in rooms)

    def _covers(self, admin_pattern: str, pattern: str) -> bool:
        """Whether `admin_pattern` covers `pattern`, where one names by room name the room the other names by id."""
        if _within(pattern, admin_pattern):
            return True
        if "*" in (pattern, admin_pattern):
            return False
        backend, room = _split(pattern)
        admin_backend, admin_room = _split(admin_pattern)
        if backend != admin_backend or _is_glob(room) or _is_glob(admin_room):
            return False
        with self._lock:
            return self._resolved.get((backend, admin_room)) == room or self._resolved.get((backend, room)) == admin_room

    def grants_naming(self, subject: str) -> list[Grant]:
        """The grants that list `subject` among their subjects."""
        return [grant for grant in self.grants() if subject in grant.subjects]

    def links(self) -> dict[str, str]:
        """Every link, principal id to identity name; runtime links override configuration."""
        with self._lock:
            return {**self._fixed_links, **self._runtime_links}

    def resolve(self, resolver: Callable[[str, str], str | None]) -> None:
        """Resolve each named room to its channel id with `resolver(backend, room)`, and keep `resolver` for grants added later.

        Call it off the request path.
        """
        self._resolver = resolver
        self._resolve_rooms([pattern for grant in self.grants() for pattern in grant.rooms], resolver)

    def _resolve_rooms(self, patterns: list[str], resolver: Callable[[str, str], str | None]) -> None:
        resolved = {}
        for pattern in sorted(set(patterns) - {"*"}):
            backend, room = _split(pattern)
            if room == "*" or _is_glob(room):
                continue
            channel_id = resolver(backend, room)
            if channel_id:
                resolved[(backend, room)] = channel_id
        with self._lock:
            self._resolved.update(resolved)

    def grants_covering(self, backend: str, channel_id: str) -> list[Grant]:
        """The grants with a room pattern that matches the channel."""
        return [grant for grant in self.grants() if any(self._room_matches(pattern, backend, channel_id) for pattern in grant.rooms)]

    def _rooms_with(self, subjects: set[str], action: str) -> list[str]:
        """Room patterns of the allow grants that give the subjects the action, directly or as its admin."""
        action = LEGACY_VERBS.get(action, action)
        actions = {action} | _implying(action)
        return [
            pattern
            for grant in self.grants()
            if grant.effect == "allow" and subjects & set(grant.subjects) and self._selects_any(grant, actions)
            for pattern in grant.rooms
        ]

    def _room_matches(self, pattern: str, backend: str, channel_id: str) -> bool:
        if pattern == "*":
            return True
        pattern_backend, room = _split(pattern)
        if pattern_backend != backend:
            return False
        if room == "*":
            return True
        if channel_id and fnmatchcase(channel_id, room):
            return True
        with self._lock:
            resolved = self._resolved.get((backend, room))
        return bool(channel_id) and resolved == channel_id

    def _check_admin(self, by: Principal, rooms: list[str], action: str, ref: str) -> None:
        outside = [pattern for pattern in rooms if not self.within_scope([pattern], by)]
        if outside:
            self._record(by, action, rooms, ref=ref, allowed=False)
            raise PermissionError(f"{by.id} does not administer {', '.join(outside)}")

    def _record(self, by: Principal, action: str, rooms: list[str], ref: str, detail: str = "", allowed: bool = True) -> None:
        if allowed:
            for callback in self._listeners:
                callback()
        if self._audit is not None:
            self._audit.append(
                AuditEntry(at=datetime.now(UTC), principal=by.id, action=action, room=",".join(rooms), allowed=allowed, ref=ref, detail=detail)
            )

    @staticmethod
    def _describe(grant: Grant) -> str:
        return f"subjects={','.join(grant.subjects)} actions={','.join(grant.actions)}"
