"""Tests for exiting when a backend's session is lost, so a supervisor restarts the bot."""

from unittest.mock import patch

import pytest
from chatom import BackendSessionError, Message

from csp_bot import Bot, BotConfig


@pytest.fixture
def exits():
    with patch("csp_bot.bot.os._exit") as exit_, patch("csp_bot.bot.logging.shutdown"):
        yield exit_


def test_a_lost_session_exits_with_tempfail(exits):
    Bot(config=BotConfig())._on_send_error("symphony", Message(content="hi"), BackendSessionError("still failing"))

    exits.assert_called_once_with(75)


def test_other_send_errors_do_not_exit(exits):
    Bot(config=BotConfig())._on_send_error("symphony", Message(content="hi"), RuntimeError("Failed to send message"))

    exits.assert_not_called()


def test_exiting_can_be_turned_off(exits):
    Bot(config=BotConfig(exit_on_lost_session=False))._on_send_error("symphony", Message(content="hi"), BackendSessionError("lost"))

    exits.assert_not_called()


def test_adapters_get_both_send_callbacks(exits):
    class Adapter:
        def set_message_callback(self, callback):
            self.on_sent = callback

        def set_error_callback(self, callback):
            self.on_error = callback

    class OlderAdapter:
        def set_message_callback(self, callback):
            self.on_sent = callback

    bot = Bot(config=BotConfig())
    adapter, older = Adapter(), OlderAdapter()
    bot._observe_sends("symphony", adapter)
    bot._observe_sends("slack", older)

    adapter.on_error(Message(content="hi"), BackendSessionError("lost"))

    exits.assert_called_once_with(75)
    assert older.on_sent.args == ("slack",)
