"""What the bot can tell about each backend: who it is there, the rooms it is in, and user and room lookups.

Backend calls run on the backend's own event loop, as the bot's other API calls do, and give up after a timeout
so a slow backend cannot hold up a request. A backend that is not connected is reported as such at once; nothing
here connects one on demand.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from logging import getLogger
from threading import Thread
from typing import TYPE_CHECKING, Any

from chatom import Channel, User

if TYPE_CHECKING:
    from csp_bot import Bot

__all__ = (
    "BackendInfo",
    "NotConnected",
    "RoomList",
    "UserMatch",
    "backend_info",
    "is_connected",
    "known_room_names",
    "known_user_name",
    "list_rooms",
    "lookup_room",
    "lookup_user",
    "seen_only_note",
)

log = getLogger(__name__)

LIST_TIMEOUT = 15.0
LOOKUP_TIMEOUT = 10.0
LOOKUP_BUDGET = 15.0
"""Seconds one lookup may spend across all the calls it makes."""
CACHE_SECONDS = 60.0
MAX_ROOMS = 1000
_GLOB_CHARS = set("*?[")


@dataclass
class BackendInfo:
    name: str
    connected: bool
    connected_since: datetime | None
    bot_id: str
    bot_name: str
    bot_handle: str
    last_received: datetime | None
    last_sent: datetime | None


@dataclass
class RoomList:
    rooms: list[Channel]
    listed: bool
    """False when the backend cannot list its rooms, so these are the rooms the bot has used."""
    truncated: bool
    error: str = ""


@dataclass
class UserMatch:
    user: User
    identity: str
    """The csp-bot identity the user belongs to, or empty."""
    principal: str
    """The principal linked to that identity, or empty."""
    seen_only: bool
    """True where the backend only knows users the bot has seen (IRC and Telegram)."""


class NotConnected(LookupError):
    """The backend has no live connection."""


_SEEN_ONLY = {
    "irc": "IRC only finds users in the bot's channels.",
    "telegram": "Telegram only finds users who have messaged the bot.",
}


def seen_only_note(backend: str) -> str:
    """Which users a backend can find, where it cannot search all of them; empty otherwise."""
    return _SEEN_ONLY.get(backend, "")


def _now() -> float:
    return time.monotonic()


def _connection(bot: "Bot", backend: str) -> tuple[Any, asyncio.AbstractEventLoop]:
    connection = bot._connected_backends.get(backend)
    if connection is None or not getattr(connection[0], "connected", False):
        raise NotConnected(f"{backend} is not connected")
    return connection


def is_connected(bot: "Bot", backend: str) -> bool:
    try:
        _connection(bot, backend)
    except NotConnected:
        return False
    return True


def _run(bot: "Bot", backend: str, call: Callable[[Any], Awaitable[Any]], timeout: float) -> Any:
    """Run `call(connected_backend)` on the backend's loop. Raises NotConnected if the backend is not connected."""
    connected, loop = _connection(bot, backend)
    future = asyncio.run_coroutine_threadsafe(call(connected), loop)
    try:
        return future.result(timeout=timeout)
    except TimeoutError:
        future.cancel()
        raise


def backend_info(bot: "Bot") -> list[BackendInfo]:
    """Every configured backend, by name."""
    infos = []
    for name in sorted(bot._adapters):
        infos.append(
            BackendInfo(
                name=name,
                connected=is_connected(bot, name),
                connected_since=bot._connected_since.get(name),
                bot_id=bot._bot_user_ids.get(name, ""),
                bot_name=bot._bot_names.get(name, ""),
                bot_handle=bot._bot_handles.get(name, ""),
                last_received=bot._last_received.get(name),
                last_sent=bot._last_sent.get(name),
            )
        )
    return infos


def _used_rooms(bot: "Bot", backend: str) -> list[Channel]:
    """Rooms the bot has sent to, or that appear in the audit log, for backends that cannot list theirs."""
    names: dict[str, str] = {}
    for record in bot._sent_messages.records():
        if record.backend == backend and record.channel_id:
            names[record.channel_id] = names.get(record.channel_id) or record.channel_name
    for entry in bot.audit.entries():
        # A grant's audit entry lists all its rooms, comma-separated
        for pattern in entry.room.split(","):
            room_backend, _, room = pattern.partition(":")
            if room_backend == backend and room and not _GLOB_CHARS & set(room):
                names.setdefault(room, "")
    return [Channel(id=room_id, name=name or room_id) for room_id, name in names.items()]


def _fetch_rooms(bot: "Bot", backend: str) -> RoomList:
    try:
        channels = _run(bot, backend, lambda connected: connected.list_channels(), LIST_TIMEOUT)
    except NotImplementedError:
        rooms = _used_rooms(bot, backend)
        return RoomList(rooms=rooms[:MAX_ROOMS], listed=False, truncated=len(rooms) > MAX_ROOMS)
    except NotConnected as exc:
        return RoomList(rooms=[], listed=True, truncated=False, error=str(exc))
    except TimeoutError:
        return RoomList(rooms=[], listed=True, truncated=False, error=f"Listing rooms timed out after {LIST_TIMEOUT:g}s")
    except Exception as exc:
        log.warning("Listing rooms on %s failed", backend, exc_info=True)
        return RoomList(rooms=[], listed=True, truncated=False, error=str(exc) or type(exc).__name__)
    return RoomList(rooms=channels[:MAX_ROOMS], listed=True, truncated=len(channels) > MAX_ROOMS)


def list_rooms(bot: "Bot", backend: str) -> RoomList:
    """The rooms the bot is in on `backend`, cached for a minute. Errors are reported in the result, never raised."""
    cached = bot._directory_cache.get(backend)
    if cached is not None and _now() - cached[0] < CACHE_SECONDS:
        return cached[1]
    rooms = _fetch_rooms(bot, backend)
    if not rooms.error:
        bot._directory_cache[backend] = (_now(), rooms)
    return rooms


def known_room_names(bot: "Bot", on_listed: Callable[[], None] | None = None) -> dict[str, str]:
    """Room names by `backend:id`, from rooms already listed, so building a page never waits on a backend.

    A connected backend whose rooms have not been listed is listed in the background, at most once a minute,
    and `on_listed` is called when that listing succeeds so the caller can show the names.
    """
    for backend in list(bot._adapters):
        attempted = bot._directory_warming.get(backend)
        if backend in bot._directory_cache or not is_connected(bot, backend) or (attempted is not None and _now() - attempted < CACHE_SECONDS):
            continue
        bot._directory_warming[backend] = _now()
        Thread(target=_list_in_background, args=(bot, backend, on_listed), name=f"csp-bot-rooms-{backend}", daemon=True).start()
    return {f"{backend}:{room.id}": room.name for backend, (_, rooms) in bot._directory_cache.items() for room in rooms.rooms if room.name}


def _list_in_background(bot: "Bot", backend: str, on_listed: Callable[[], None] | None) -> None:
    if not list_rooms(bot, backend).error and on_listed is not None:
        on_listed()


def known_user_name(bot: "Bot", backend: str, user_id: str) -> str:
    """The name of a user the backend has already seen, or "" without asking the backend."""
    connected = bot._connected_backends.get(backend)
    users = getattr(connected[0], "users", None) if connected is not None else None
    user = users.get_by_id(user_id) if users is not None else None
    return (user.name or getattr(user, "handle", "") or "") if user is not None else ""


def _try(bot: "Bot", backend: str, call: Callable[[Any], Awaitable[Any]], deadline: float) -> Any:
    """One lookup call, given what is left of the lookup's time budget. None when it fails or time is up."""
    remaining = deadline - _now()
    if remaining <= 0:
        return None
    try:
        return _run(bot, backend, call, min(LOOKUP_TIMEOUT, remaining))
    except Exception:
        log.debug("Lookup on %s failed", backend, exc_info=True)
        return None


def _identity_account(bot: "Bot", backend: str, query: str) -> str | None:
    """The account id on `backend` of the csp-bot identity named `query` or with that email, ignoring case."""
    folded = query.casefold()
    identity = next((identity for identity in bot.identities().identities if folded in (identity.name.casefold(), identity.email.casefold())), None)
    return identity.get_ref(backend) if identity is not None else None


def _search(bot: "Bot", backend: str, query: str, deadline: float) -> User | None:
    kinds = ["id", *(["email"] if "@" in query else []), "handle", "name"]
    for kind in kinds:
        user = _try(bot, backend, lambda connected, kind=kind: connected.fetch_user(**{kind: query}), deadline)
        if user is not None:
            return user
    return None


def lookup_user(bot: "Bot", backend: str, query: str) -> UserMatch | None:
    """Find a user by csp-bot identity name or email, then by id, email, handle, or name on the backend.

    None when nothing matches. Raises NotConnected when the backend is not connected.
    """
    _connection(bot, backend)
    query = query.strip()
    if not query:
        return None
    deadline = _now() + LOOKUP_BUDGET
    account = _identity_account(bot, backend, query)
    user = _try(bot, backend, lambda connected: connected.fetch_user(id=account), deadline) if account else None
    if user is None:
        user = _search(bot, backend, query, deadline)
        if account and (user is None or user.id != account):
            # The identity names the account; some backends, such as Telegram, only fetch users they have seen
            user = User(id=account)
    if user is None:
        return None
    identity = bot.identities().identity_for(backend, user.id)
    name = identity.name if identity is not None else ""
    principal = (bot.grants.principal_for_identity(name) or "") if name else ""
    return UserMatch(user=user, identity=name, principal=principal, seen_only=backend in _SEEN_ONLY)


def lookup_room(bot: "Bot", backend: str, query: str) -> Channel | None:
    """Find a room by id, or by its exact name. None when nothing matches exactly; raises NotConnected when the backend is not connected."""
    _connection(bot, backend)
    query = query.strip()
    if not query:
        return None
    deadline = _now() + LOOKUP_BUDGET
    room = _try(bot, backend, lambda connected: connected.fetch_channel(id=query), deadline)
    if room is None or room.id != query:
        names = [query, query.removeprefix("#")] if backend != "irc" else [query]
        room = None
        for name in dict.fromkeys(names):
            found = _try(bot, backend, lambda connected, name=name: connected.fetch_channel(name=name), deadline)
            # A lookup by name can fall back to a near match, which must not count
            if found is not None and name in (found.name, found.id):
                room = found
                break
    if room is not None and backend == "irc":
        # IRC makes up a channel for any #name, so only a channel the bot has joined counts
        joined = {channel.id.casefold() for channel in list_rooms(bot, backend).rooms}
        if room.id.casefold() not in joined:
            return None
    return room
