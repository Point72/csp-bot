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

from collections.abc import Callable
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from threading import Lock, Thread
from typing import Literal
from uuid import uuid4

from ccflow import BaseModel
from csp_gateway.server.middleware.principals import Principal
from pydantic import Field, field_validator

from csp_bot.audit import AuditEntry, AuditLog
from csp_bot.persistence import StateStore

__all__ = ("BotVerb", "Grant", "GrantStore")

BotVerb = Literal["read", "post", "stage", "approve", "edit:own", "delete:own", "edit:any", "delete:any", "admin"]

# Verbs that also allow others, besides admin, which allows everything
_IMPLIES: dict[str, set[str]] = {"edit:any": {"edit:own"}, "delete:any": {"delete:own"}}

_GLOB_CHARS = set("*?[")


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


class Grant(BaseModel):
    """Verbs that subjects hold on rooms."""

    id: str = Field(default_factory=lambda: uuid4().hex, description="Identifies the grant, for removing it.")
    subjects: list[str] = Field(description="Principal ids, `group:<name>`, or `identity:<name>`.")
    verbs: list[BotVerb] = Field(description="What the subjects may do.")
    rooms: list[str] = Field(description="Room patterns: `*`, `backend:*`, or `backend:<room>`, where `<room>` may be a glob.")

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
        with self._lock:
            return self._fixed + list(self._runtime.values())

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

    def allows(self, subjects: set[str], verb: BotVerb, backend: str, channel_id: str) -> bool:
        return any(self._room_matches(pattern, backend, channel_id) for pattern in self._rooms_with(subjects, verb))

    def add(self, grant: Grant, by: Principal) -> Grant:
        """Add a runtime grant. Raises PermissionError unless `by` administers every room in it, and ValueError if its id is taken."""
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
        """Remove a runtime grant. Raises PermissionError for config grants, or unless `by` administers its rooms."""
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
        """Whether a grant comes from configuration, so it cannot be removed at runtime."""
        return grant_id in self._fixed_ids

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

    def _rooms_with(self, subjects: set[str], verb: str) -> list[str]:
        return [
            pattern
            for grant in self.grants()
            if subjects & set(grant.subjects)
            and (verb in grant.verbs or "admin" in grant.verbs or any(verb in _IMPLIES.get(v, ()) for v in grant.verbs))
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
        return f"subjects={','.join(grant.subjects)} verbs={','.join(grant.verbs)}"
