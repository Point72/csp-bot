"""Echo command for csp-bot.

A simple command that echoes back messages using FormattedMessage.
"""

from logging import getLogger

from chatom import Message, mention_user_for_backend
from chatom.format import FormattedMessage, Text
from chatom.format.text import Raw

from csp_bot.structs import BotCommand

from .base import BaseCommand, BaseCommandModel, ReplyToOtherCommand

log = getLogger(__name__)


class EchoCommand(ReplyToOtherCommand):
    """Echo a message back to the channel."""

    def command(self) -> str:
        return "echo"

    def name(self) -> str:
        return "Echo"

    def help(self) -> str:
        return "Echo a message."

    def usage(self) -> str:
        return "/echo <message> [/channel <channel>]"

    def execute(self, command: BotCommand) -> Message | None:
        log.info(f"Echo command: {command.command}")

        text = " ".join(command.args) if command.args else ""
        has_targets = bool(command.targets)

        if not text and not has_targets:
            return None

        msg = FormattedMessage(metadata={"backend": command.backend})
        if text:
            msg.content.append(Text(content=text))
        for target in command.targets:
            if msg.content:
                msg.content.append(Text(content=" "))
            # The backend's own mention syntax; Zulip needs @**name|id**, which no chatom format renders.
            msg.content.append(Raw(content=mention_user_for_backend(target, command.backend)))

        return Message(
            content=msg.render_for(command.backend),
            channel=command.channel,
            metadata={"backend": command.backend},
        )


class EchoCommandModel(BaseCommandModel):
    command: type[BaseCommand] = EchoCommand
