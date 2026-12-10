"""Status command for csp-bot.

Displays system and bot status information using FormattedMessage.
"""

import platform
from datetime import UTC, datetime, timedelta
from getpass import getuser
from logging import getLogger
from socket import gethostname
from threading import active_count
from typing import TYPE_CHECKING, ClassVar

import chatom
import psutil
from chatom import Message
from chatom.format import Bold, FormattedMessage, Table, Text

import csp_bot
from csp_bot.structs import BotCommand

from .base import BaseCommand, BaseCommandModel, ReplyCommand

if TYPE_CHECKING:
    from csp_bot import Bot

log = getLogger(__name__)

_HOSTNAME = gethostname()
_USER = getuser()


class StatusCommand(ReplyCommand):
    """Display bot and system status."""

    _adapters: ClassVar[list[str]] = []
    _backend_states: ClassVar[dict[str, str]] = {}

    def command(self) -> str:
        return "status"

    def name(self) -> str:
        return "Status"

    def help(self) -> str:
        return "Display system status."

    def usage(self) -> str:
        return "/status [/channel <channel>]"

    def preexecute(self, command: BotCommand, bot_instance: "Bot") -> BotCommand:
        self._adapters = list(bot_instance._adapters.keys())
        self._backend_states = {name: _backend_state(bot_instance, name) for name in self._adapters}
        return command

    def execute(self, command: BotCommand) -> Message | None:
        log.info("Status command")

        mem = psutil.virtual_memory()
        proc = psutil.Process()

        now = datetime.now(UTC)
        rows = [
            {"Metric": "Now", "Value": str(now)},
            {"Metric": "Uptime", "Value": _duration(now - datetime.fromtimestamp(proc.create_time(), UTC))},
            {"Metric": "Versions", "Value": f"csp-bot {csp_bot.__version__}, chatom {chatom.__version__}, Python {platform.python_version()}"},
            {"Metric": "Backends", "Value": ", ".join(self._adapters)},
            *({"Metric": name.capitalize(), "Value": state} for name, state in sorted(self._backend_states.items())),
            {"Metric": "CPU", "Value": f"{psutil.cpu_percent()}%"},
            {"Metric": "Memory", "Value": f"{mem.percent}%"},
            {"Metric": "Memory Available", "Value": f"{round(mem.available * 100 / mem.total, 2)}%"},
            {"Metric": "Host", "Value": _HOSTNAME},
            {"Metric": "User", "Value": _USER},
            {"Metric": "PID", "Value": str(proc.pid)},
            {"Metric": "Active Threads", "Value": str(active_count())},
        ]

        msg = FormattedMessage(metadata={"backend": command.backend})
        msg.content.append(Bold(child=Text(content="Bot Status")))
        msg.content.append(Table.from_dict_list(rows, columns=["Metric", "Value"]))

        return Message(
            content=msg.render_for(command.backend),
            channel=command.channel,
            metadata={"backend": command.backend},
        )


def _backend_state(bot: "Bot", name: str) -> str:
    """Describe whether the bot's API connection to a backend is up, and who the bot is there."""
    connection = bot._connected_backends.get(name)
    if connection is None or not getattr(connection[0], "connected", False):
        return "not connected"
    who = bot._bot_handles.get(name) or bot._bot_names.get(name) or ""
    bot_id = bot._bot_user_ids.get(name) or ""
    if who and bot_id:
        return f"connected as {who} ({bot_id})"
    return f"connected as {who or bot_id}" if who or bot_id else "connected"


def _duration(elapsed: timedelta) -> str:
    """Format a duration as days, hours, and minutes, such as 2d 3h 15m."""
    minutes = int(elapsed.total_seconds()) // 60
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    parts = [f"{amount}{unit}" for amount, unit in ((days, "d"), (hours, "h")) if amount]
    return " ".join([*parts, f"{minutes}m"])


class StatusCommandModel(BaseCommandModel):
    command: type[BaseCommand] = StatusCommand
