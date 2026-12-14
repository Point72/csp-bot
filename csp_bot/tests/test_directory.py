"""What the bot can tell about each backend: who it is there, its rooms, and lookups."""

import asyncio
import threading
import time
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from chatom import Channel, LinkedIdentity, Message, User

from csp_bot import Bot, BotConfig, directory
from csp_bot.audit import AuditEntry


class FakeBackend:
    connected = True

    def __init__(self, channels=None, users=None, rooms=None, error=None, delay=0.0):
        self._channels, self._users, self._rooms = channels, users or {}, rooms or {}
        self.error, self.delay = error, delay
        self.list_calls, self.user_calls = 0, []

    async def list_channels(self):
        self.list_calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return list(self._channels or [])

    async def fetch_user(self, identifier=None, **kwargs):
        ((kind, value),) = kwargs.items()
        self.user_calls.append(kind)
        if kind == "id" and not value.startswith("U"):
            raise ValueError("not an id")
        return self._users.get((kind, value))

    async def fetch_channel(self, identifier=None, *, id=None, name=None):
        return self._rooms.get(("id", id) if id else ("name", name))


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


def _bot(loop, backend: str = "slack", fake: FakeBackend | None = None, **config) -> Bot:
    bot = Bot(config=BotConfig(**config))
    bot._adapters[backend] = MagicMock()
    bot._connected_backends[backend] = (fake or FakeBackend(), loop)
    return bot


def test_backend_info_reports_bot_identity_and_activity(loop):
    bot = _bot(loop)
    bot._bot_user_ids["slack"], bot._bot_names["slack"], bot._bot_handles["slack"] = "U0BOT", "Bot", "botty"
    channel = Channel(id="C1", name="general")
    bot._record_sent_message("slack", Message(channel=channel, content="hi"), Message(id="m1", channel=channel))
    (info,) = directory.backend_info(bot)
    assert (info.name, info.connected, info.bot_id, info.bot_name, info.bot_handle) == ("slack", True, "U0BOT", "Bot", "botty")
    assert info.last_sent is not None and info.last_received is None


def test_list_rooms_caches_for_a_minute(loop, monkeypatch):
    fake = FakeBackend(channels=[Channel(id="C1", name="general")])
    bot = _bot(loop, fake=fake)
    now = [1000.0]
    monkeypatch.setattr(directory, "_now", lambda: now[0])
    directory.list_rooms(bot, "slack")
    directory.list_rooms(bot, "slack")
    assert fake.list_calls == 1
    now[0] += 61
    assert [room.id for room in directory.list_rooms(bot, "slack").rooms] == ["C1"]
    assert fake.list_calls == 2


def test_list_rooms_caps_at_1000(loop):
    bot = _bot(loop, fake=FakeBackend(channels=[Channel(id=f"C{n}", name=f"r{n}") for n in range(1001)]))
    rooms = directory.list_rooms(bot, "slack")
    assert len(rooms.rooms) == 1000 and rooms.truncated and rooms.listed


def test_list_rooms_falls_back_to_used_rooms(loop):
    bot = _bot(loop, fake=FakeBackend(error=NotImplementedError()))
    channel = Channel(id="C1", name="general")
    bot._record_sent_message("slack", Message(channel=channel, content="hi"), Message(id="m1", channel=channel))
    bot.audit.append(AuditEntry(at=datetime.now(UTC), principal="svc", action="post", room="slack:C2"))
    bot.audit.append(AuditEntry(at=datetime.now(UTC), principal="svc", action="post", room="discord:D1"))
    bot.audit.flush()
    rooms = directory.list_rooms(bot, "slack")
    assert {room.id for room in rooms.rooms} == {"C1", "C2"}
    assert not rooms.listed
    assert next(room for room in rooms.rooms if room.id == "C1").name == "general"


def test_list_rooms_reports_errors(loop):
    rooms = directory.list_rooms(_bot(loop, fake=FakeBackend(error=RuntimeError("boom"))), "slack")
    assert rooms.rooms == [] and rooms.error == "boom"


def test_list_rooms_times_out(loop, monkeypatch):
    monkeypatch.setattr(directory, "LIST_TIMEOUT", 0.1)
    rooms = directory.list_rooms(_bot(loop, fake=FakeBackend(delay=1.0)), "slack")
    assert rooms.rooms == [] and "timed out" in rooms.error


def test_lookup_user_tries_id_then_email_then_handle_then_name(loop):
    fake = FakeBackend(users={("name", "Alice"): User(id="U1", name="Alice")})
    match = directory.lookup_user(_bot(loop, fake=fake), "slack", "Alice")
    assert match.user.id == "U1"
    assert fake.user_calls == ["id", "handle", "name"]
    fake.user_calls.clear()
    assert directory.lookup_user(_bot(loop, fake=fake), "slack", "a@example.com") is None
    assert fake.user_calls == ["id", "email", "handle", "name"]


def test_lookup_user_reports_identity_and_principal(loop):
    fake = FakeBackend(users={("id", "U1"): User(id="U1", name="Alice")})
    bot = _bot(
        loop,
        fake=fake,
        identities={"alice": LinkedIdentity(refs=["slack:U1"])},
        principal_links={"alice-p": "alice"},
    )
    match = directory.lookup_user(bot, "slack", "U1")
    assert (match.identity, match.principal, match.seen_only) == ("alice", "alice-p", False)


def test_lookup_user_finds_a_csp_bot_identity_by_name_or_email(loop):
    fake = FakeBackend(users={("id", "U7"): User(id="U7", name="Tim Paine")})
    identities = {"tim": LinkedIdentity(refs=["slack:U7", "telegram:55"], email="tim@example.com")}
    bot = _bot(loop, fake=fake, identities=identities, principal_links={"tim-p": "tim"})
    match = directory.lookup_user(bot, "slack", "Tim")
    assert (match.user.id, match.user.name, match.identity, match.principal) == ("U7", "Tim Paine", "tim", "tim-p")
    # The identity is checked before the backend's own name and handle search
    assert fake.user_calls == ["id"]
    assert directory.lookup_user(bot, "slack", "TIM@example.com").user.id == "U7"


def test_identity_account_is_returned_when_the_backend_cannot_fetch_it(loop):
    # Telegram only knows users it has seen, so an identity's account may not be fetchable
    bot = _bot(loop, backend="telegram", identities={"tim": LinkedIdentity(refs=["telegram:55"])})
    match = directory.lookup_user(bot, "telegram", "tim")
    assert (match.user.id, match.identity) == ("55", "tim")


def test_identity_without_an_account_on_the_backend_falls_back_to_the_backend_search(loop):
    fake = FakeBackend(users={("name", "tim"): User(id="U9", name="tim")})
    bot = _bot(loop, fake=fake, identities={"tim": LinkedIdentity(refs=["zulip:1"])})
    assert directory.lookup_user(bot, "slack", "tim").user.id == "U9"


def test_lookup_room_requires_exact_name(loop):
    near = FakeBackend(rooms={("name", "general"): Channel(id="C2", name="general-2")})
    assert directory.lookup_room(_bot(loop, fake=near), "slack", "general") is None
    exact = FakeBackend(rooms={("name", "general"): Channel(id="C1", name="general")})
    assert directory.lookup_room(_bot(loop, fake=exact), "slack", "general").id == "C1"
    by_id = FakeBackend(rooms={("id", "C1"): Channel(id="C1", name="general")})
    assert directory.lookup_room(_bot(loop, fake=by_id), "slack", "C1").name == "general"


def test_lookup_room_on_irc_checks_joined_channels(loop):
    class IRC(FakeBackend):
        async def fetch_channel(self, identifier=None, *, id=None, name=None):
            return Channel(id=id or name, name=id or name)

    bot = _bot(loop, backend="irc", fake=IRC(channels=[Channel(id="#ops", name="#ops")]))
    assert directory.lookup_room(bot, "irc", "#nope") is None
    assert directory.lookup_room(bot, "irc", "#ops").id == "#ops"


def test_a_disconnected_backend_is_never_connected_on_demand(loop, monkeypatch):
    def refuse(self, backend):
        raise AssertionError("must not connect on demand")

    monkeypatch.setattr(Bot, "_ensure_backend_connected", refuse)
    bot = _bot(loop)
    bot._adapters["discord"] = MagicMock()
    down = FakeBackend()
    down.connected = False
    bot._adapters["zulip"] = MagicMock()
    bot._connected_backends["zulip"] = (down, loop)
    for backend in ("discord", "zulip"):
        assert directory.list_rooms(bot, backend).error == f"{backend} is not connected"
        with pytest.raises(directory.NotConnected, match=f"{backend} is not connected"):
            directory.lookup_user(bot, backend, "alice")
        with pytest.raises(directory.NotConnected):
            directory.lookup_room(bot, backend, "general")
    assert [info.connected for info in directory.backend_info(bot)] == [False, True, False]


def test_used_rooms_reads_each_room_of_a_grant(loop):
    bot = _bot(loop, backend="telegram")
    bot.audit.append(AuditEntry(at=datetime.now(UTC), principal="tim", action="grant", room="telegram:1,telegram:2,telegram:*,slack:C1"))
    bot.audit.append(AuditEntry(at=datetime.now(UTC), principal="tim", action="grant", room="telegram:team-*"))
    bot.audit.flush()

    class NoListing(FakeBackend):
        async def list_channels(self):
            raise NotImplementedError

    bot._connected_backends["telegram"] = (NoListing(), loop)
    assert [room.id for room in directory.list_rooms(bot, "telegram").rooms] == ["1", "2"]


def test_a_lookup_has_one_time_budget(loop, monkeypatch):
    class Slow(FakeBackend):
        async def fetch_user(self, identifier=None, **kwargs):
            await asyncio.sleep(0.3)

    monkeypatch.setattr(directory, "LOOKUP_BUDGET", 0.5)
    started = time.monotonic()
    assert directory.lookup_user(_bot(loop, fake=Slow()), "slack", "a@example.com") is None
    assert time.monotonic() - started < 1.0


def test_telegram_matches_are_marked_seen_only(loop):
    bot = _bot(loop, backend="telegram", identities={"tim": LinkedIdentity(refs=["telegram:55"])})
    assert directory.lookup_user(bot, "telegram", "tim").seen_only


def test_room_names_are_listed_in_the_background_once(loop):
    fake = FakeBackend(channels=[Channel(id="C1", name="general")], delay=0.2)
    bot = _bot(loop, fake=fake)
    listed = threading.Event()
    started = time.monotonic()
    assert directory.known_room_names(bot, on_listed=listed.set) == {}
    directory.known_room_names(bot, on_listed=listed.set)
    assert time.monotonic() - started < 0.15
    assert listed.wait(5)
    assert directory.known_room_names(bot) == {"slack:C1": "general"}
    assert fake.list_calls == 1


def test_room_names_never_list_a_disconnected_backend(loop):
    fake = FakeBackend(channels=[Channel(id="C1", name="general")])
    fake.connected = False
    bot = _bot(loop, fake=fake)
    assert directory.known_room_names(bot) == {}
    time.sleep(0.1)
    assert fake.list_calls == 0


def test_known_user_name_reads_the_backend_cache(loop):
    fake = FakeBackend()
    fake.users = MagicMock()
    fake.users.get_by_id.side_effect = lambda user_id: User(id=user_id, name="Tim") if user_id == "U1" else None
    bot = _bot(loop, fake=fake)
    assert directory.known_user_name(bot, "slack", "U1") == "Tim"
    assert directory.known_user_name(bot, "slack", "U2") == ""
    assert directory.known_user_name(bot, "zulip", "U1") == ""
