"""Messages with a key: a later one with the same key edits, replaces or deletes the earlier one."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from chatom.base import Channel
from chatom.format import ComponentContainer, Format

from csp_bot import Bot, BotConfig, Message
from csp_bot.bot_config import SlackConfig


class _Deferred:
    """Stands in for the push adapter a waiting message is sent back through."""

    def __init__(self):
        self.pushed = []

    def push_tick(self, items):
        self.pushed += items
        return True


@pytest.fixture
def bot():
    bot = Bot(config=BotConfig(slack=SlackConfig()))
    backend = SimpleNamespace(
        capabilities=SimpleNamespace(supports=lambda capability: True),
        edit_message=AsyncMock(side_effect=lambda message, content, channel, **options: SimpleNamespace(id=message)),
        delete_message=AsyncMock(),
        get_format=lambda: Format.SYMPHONY_MESSAGEML,
    )
    bot._adapters["slack"] = SimpleNamespace(backend=backend)
    bot._connected_backends["slack"] = (backend, asyncio.new_event_loop())
    bot._deferred = _Deferred()
    yield bot
    bot.shutdown()


def _keyed(content: str, action: str | None = None, key: str = "issue-7", **kwargs) -> Message:
    metadata = {"backend": "slack", "key": key, "listener": "monitor"} | ({"key_action": action} if action else {})
    return Message(content=content, channel=Channel(id="C1"), backend="slack", metadata=metadata, **kwargs)


def _send(bot: Bot, message: Message, native_id: str) -> None:
    """Route a message that is to be sent, and report it sent as the adapter does."""
    assert bot._route_keyed("slack", message)
    bot._record_sent_message("slack", message, Message(id=native_id, content=message.content, channel=Channel(id="C1")))


def _changes(bot: Bot) -> SimpleNamespace:
    """The backend, once the changes queued so far have been made."""
    bot._keyed_worker.submit(lambda: None).result(5)
    return bot._connected_backends["slack"][0]


def test_first_message_with_a_key_is_sent_and_the_next_edits_it(bot):
    _send(bot, _keyed("waiting"), "ts1")

    assert not bot._route_keyed("slack", _keyed("acknowledged"))
    backend = _changes(bot)

    assert backend.edit_message.await_args.kwargs["message"] == "ts1"
    assert backend.edit_message.await_args.kwargs["content"] == "acknowledged"
    record = bot._sent_messages.keyed("slack", "C1", "issue-7")
    assert (record.native_id, record.content, record.key) == ("ts1", "acknowledged", "issue-7")
    bot.audit.flush()
    assert [(e.principal, e.action, e.room, e.allowed) for e in bot.audit.entries()] == [("monitor", "edit", "slack:C1", True)]


def test_keys_are_separate_by_key_and_by_room(bot):
    _send(bot, _keyed("waiting"), "ts1")

    assert bot._route_keyed("slack", _keyed("other issue", key="issue-8"))
    elsewhere = _keyed("other room")
    elsewhere.channel = Channel(id="C2")
    assert bot._route_keyed("slack", elsewhere)
    _changes(bot).edit_message.assert_not_awaited()


def test_replace_sends_a_new_message_and_deletes_the_earlier_one(bot):
    _send(bot, _keyed("waiting"), "ts1")
    _send(bot, _keyed("needs attention again", "replace"), "ts2")
    backend = _changes(bot)

    assert backend.delete_message.await_args.kwargs["message"] == "ts1"
    assert bot._sent_messages.keyed("slack", "C1", "issue-7").native_id == "ts2"


def test_delete_removes_the_message_and_sends_nothing(bot):
    _send(bot, _keyed("waiting"), "ts1")

    assert not bot._route_keyed("slack", _keyed("", "delete"))
    assert _changes(bot).delete_message.await_args.kwargs["message"] == "ts1"
    assert bot._sent_messages.keyed("slack", "C1", "issue-7") is None
    # With nothing left to delete, a delete does nothing
    assert not bot._route_keyed("slack", _keyed("", "delete"))


def test_message_waits_for_the_one_being_sent_and_only_the_latest_waits(bot):
    first, second, third = _keyed("waiting"), _keyed("raised"), _keyed("acknowledged")
    assert bot._route_keyed("slack", first)
    assert not bot._route_keyed("slack", second)
    assert not bot._route_keyed("slack", third)
    assert bot._deferred.pushed == []

    bot._record_sent_message("slack", first, Message(id="ts1", content="waiting", channel=Channel(id="C1")))

    assert bot._deferred.pushed == [third]
    assert not bot._route_keyed("slack", third)
    assert _changes(bot).edit_message.await_args.kwargs["content"] == "acknowledged"


def test_failed_send_lets_the_next_message_be_sent(bot):
    first = _keyed("waiting")
    assert bot._route_keyed("slack", first)
    bot._on_send_error("slack", first, RuntimeError("refused"))
    assert bot._route_keyed("slack", _keyed("waiting"))


def test_unknown_key_action_is_not_sent(bot, caplog):
    assert not bot._route_keyed("slack", _keyed("waiting", "upsert"))
    assert "key_action 'upsert' is not edit, replace or delete" in caplog.text


def test_edit_gives_the_backend_the_components(bot):
    _send(bot, _keyed("waiting"), "ts1")
    buttons = ComponentContainer(form_id="issue-7").add_button("Reopen", "reopen")

    assert not bot._route_keyed("slack", _keyed("acknowledged", components=buttons))

    assert _changes(bot).edit_message.await_args.kwargs["content"] == 'acknowledged\n<form id="issue-7"><button name="reopen" >Reopen</button></form>'


def test_failed_edit_is_logged(bot, caplog):
    _send(bot, _keyed("waiting"), "ts1")
    bot._connected_backends["slack"][0].edit_message.side_effect = RuntimeError("gone")

    assert not bot._route_keyed("slack", _keyed("acknowledged"))
    _changes(bot)

    assert "Could not edit the message with key 'issue-7' in slack:C1" in caplog.text
