"""Echo command for csp-bot.

A simple command that echoes back messages using FormattedMessage.
"""

from logging import getLogger

from chatom import Message, User, mention_user_for_backend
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

        args = list(command.args or ())
        targets = list(command.targets or ())
        if not args and not targets:
            return None

        # Put each mention back where it was written; without positions, mentions follow the text.
        positions = list(command.target_positions or ())
        if len(positions) != len(targets):
            positions = [len(args)] * len(targets)
        mentions_at: dict[int, list[User]] = {}
        for target, position in zip(targets, positions):
            mentions_at.setdefault(min(max(position, 0), len(args)), []).append(target)

        msg = FormattedMessage(metadata={"backend": command.backend})
        words: list[str] = []

        def add(node: Text | Raw) -> None:
            if msg.content:
                msg.content.append(Text(content=" "))
            msg.content.append(node)

        for index in range(len(args) + 1):
            if index in mentions_at:
                if words:
                    add(Text(content=" ".join(words)))
                    words = []
                for target in mentions_at[index]:
                    # The backend's own mention syntax; Zulip needs @**name|id**, which no chatom format renders.
                    add(Raw(content=mention_user_for_backend(target, command.backend)))
            if index < len(args):
                words.append(args[index])
        if words:
            add(Text(content=" ".join(words)))

        return Message(
            content=msg.render_for(command.backend),
            channel=command.channel,
            metadata={"backend": command.backend},
        )


class EchoCommandModel(BaseCommandModel):
    command: type[BaseCommand] = EchoCommand
