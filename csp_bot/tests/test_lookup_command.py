"""/lookup finds users and rooms on a backend for bot admins."""

import asyncio
import threading
import time

import pytest
from chatom import Channel, ChannelType, LinkedIdentity, Message, User

from csp_bot import Bot, BotCommand, BotConfig, Grant, Permissions
from csp_bot.commands.management import LookupCommandModel


class FakeBackend:
    connected = True

    def __init__(self, users=None, rooms=None):
        self.users, self.rooms = users or {}, rooms or {}

    async def fetch_user(self, identifier=None, **kwargs):
        ((kind, value),) = kwargs.items()
        return self.users.get((kind, value))

    async def fetch_channel(self, identifier=None, *, id=None, name=None):
        return self.rooms.get(("id", id) if id else ("name", name))

    async def list_channels(self):
        return []


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


def _command(args, *, user="boss", backend="slack", direct=True):
    channel = Channel(id="room", channel_type=ChannelType.DIRECT if direct else ChannelType.UNKNOWN)
    return BotCommand.model_validate(
        {
            "command": "lookup",
            "args": args,
            "backend": backend,
            "channel_id": "room",
            "channel_name": "room",
            "source": User(id=user, handle=user),
            "message": Message(content="/lookup", channel=channel, author=User(id=user)),
        }
    )


def _bot(loop, **config) -> Bot:
    bot = Bot(config=BotConfig(permissions=Permissions(admins=["slack:boss"]), **config))
    bot.load_commands([LookupCommandModel()])
    users = {("name", "Alice"): User(id="U1", name="Alice", handle="alice", email="alice@example.com")}
    rooms = {("name", "general"): Channel(id="C1", name="general", channel_type=ChannelType.PUBLIC)}
    for backend in ("slack", "discord"):
        bot._adapters[backend] = object()
        bot._connected_backends[backend] = (FakeBackend(users=users, rooms=rooms), loop)
    return bot


def _content(bot, command) -> str:
    """Run /lookup the way the bot does: prepare it, then execute it again until it replies."""
    command = bot._prepare_command(command)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        result = bot._execute_command(command)
        items = result if isinstance(result, list) else [result]
        replies = [item for item in items if isinstance(item, Message)]
        if replies:
            return replies[0].content
        (command,) = [item for item in items if isinstance(item, BotCommand)]
        time.sleep(0.01)
    raise AssertionError("no reply")


def test_lookup_runs_off_the_command_thread(loop):
    release = threading.Event()

    class Blocking(FakeBackend):
        async def fetch_user(self, identifier=None, **kwargs):
            await asyncio.get_running_loop().run_in_executor(None, release.wait, 5)
            return User(id="U1", name="Alice") if kwargs.get("name") == "Alice" else None

    bot = _bot(loop)
    bot._connected_backends["slack"] = (Blocking(), loop)
    command = bot._prepare_command(_command(("user", "Alice")))
    started = time.monotonic()
    result = bot._execute_command(command)
    assert time.monotonic() - started < 0.5
    assert isinstance(result, list) and isinstance(result[0], BotCommand) and result[0].delay is not None
    release.set()
    assert "U1" in _content(bot, _command(("user", "Alice")))


def test_lookup_on_a_disconnected_backend_says_so(loop):
    bot = _bot(loop)
    bot._adapters["zulip"] = object()
    assert _content(bot, _command(("user", "zulip:Alice"))) == "zulip is not connected."


def test_telegram_miss_explains_who_it_can_find(loop):
    bot = _bot(loop)
    bot._adapters["telegram"] = object()
    bot._connected_backends["telegram"] = (FakeBackend(), loop)
    reply = _content(bot, _command(("user", "telegram:Nobody")))
    assert reply == "No user matches Nobody on telegram. Telegram only finds users who have messaged the bot."


def test_lookup_needs_admin(loop):
    assert _content(_bot(loop), _command(("user", "Alice"), user="member")) == "Only a bot admin can look up users and rooms."


def test_lookup_only_in_direct_message(loop):
    reply = _content(_bot(loop), _command(("user", "Alice"), direct=False))
    assert reply == "Use a direct message with the bot or a configured log channel to look up users and rooms."


def test_lookup_user_reply(loop):
    bot = _bot(loop, identities={"alice": LinkedIdentity(refs=["slack:U1"])})
    reply = _content(bot, _command(("user", "Alice")))
    assert "U1" in reply and "Alice" in reply and "alice@example.com" in reply
    assert "Identity" in reply and "| alice" in reply


def test_lookup_user_on_other_backend(loop):
    bot = _bot(loop)
    bot._connected_backends["discord"][0].users = {("name", "Alice"): User(id="999", name="Alice")}
    assert "999" in _content(bot, _command(("user", "discord:Alice")))


def test_lookup_nothing_found(loop):
    assert _content(_bot(loop), _command(("user", "Nobody"))) == "No user matches Nobody on slack."


def test_lookup_room_grants_need_linked_principal(loop):
    grants = [Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]), Grant(subjects=["svc"], verbs=["post"], rooms=["slack:C1"])]
    bot = _bot(loop, grants=grants)
    reply = _content(bot, _command(("room", "general")))
    assert "C1" in reply and "No principal is linked to you, so grants are not shown." in reply
    linked = _bot(loop, grants=grants, identities={"tim": LinkedIdentity(refs=["slack:boss"])}, principal_links={"tim": "tim"})
    reply = _content(linked, _command(("room", "general")))
    assert "svc: post" in reply
