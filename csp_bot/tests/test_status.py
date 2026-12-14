from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from chatom import Message, User

from csp_bot.commands.status import StatusCommand, _duration
from csp_bot.structs import BotCommand


def _command() -> BotCommand:
    return BotCommand(
        backend="slack",
        command="status",
        args=(),
        channel_id="C1",
        channel_name="general",
        source=User(id="U1"),
        targets=(),
        message=Message(content="/status"),
    )


def test_status_preexecute_records_instance_adapters():
    command = StatusCommand()
    bot = MagicMock()
    bot._adapters = {"slack": object(), "symphony": object()}

    bot_command = _command()
    assert command.preexecute(bot_command, bot) is bot_command
    assert command._adapters == ["slack", "symphony"]


def test_status_execute_uses_aware_utc_timestamp():
    result = StatusCommand().execute(_command())

    assert result is not None
    assert "+00:00" in result.content


def test_status_shows_versions_uptime_and_each_backend():
    from types import SimpleNamespace

    import chatom

    import csp_bot

    bot = MagicMock()
    bot._adapters = {"slack": object(), "telegram": object(), "discord": object()}
    bot._connected_backends = {"slack": (SimpleNamespace(connected=True), None), "telegram": (SimpleNamespace(connected=False), None)}
    bot._bot_handles = {"slack": "chatombot"}
    bot._bot_user_ids = {"slack": "U0BOT"}
    bot._bot_names = {"telegram": "chatom-bot"}
    command = StatusCommand()
    bot_command = command.preexecute(_command(), bot)

    result = command.execute(bot_command)
    assert result is not None
    content = result.content

    assert f"csp-bot {csp_bot.__version__}, chatom {chatom.__version__}" in content
    assert "Uptime" in content
    assert "Slack            | connected as chatombot (U0BOT)" in content
    assert "Telegram         | not connected" in content
    assert "Discord          | not connected" in content


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [
        (timedelta(seconds=59), "0m"),
        (timedelta(hours=3, minutes=2), "3h 2m"),
        (timedelta(days=2, minutes=7), "2d 7m"),
        (timedelta(days=1, hours=4), "1d 4h 0m"),
    ],
)
def test_uptime_format(elapsed, expected):
    assert _duration(elapsed) == expected
