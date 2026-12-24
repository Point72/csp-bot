"""Base command classes for csp-bot.

This module provides the abstract base classes for bot commands.
Commands can leverage chatom's cross-platform features.
"""

from abc import ABC, abstractmethod
from typing import Literal, Union

from ccflow import BaseModel
from chatom import Message
from chatom.format import FormattedMessage, LineBreak, Text
from pydantic import BaseModel as PydanticBaseModel

from csp_bot.structs import Backend, BotCommand, BotMessage, CommandVariant

from .describe import command_help_message, command_info


def render_text(command: BotCommand, content: str) -> str:
    """Render plain text for the command's backend, escaped for its format, with each newline kept as a line break."""
    message = FormattedMessage()
    for index, line in enumerate(content.split("\n")):
        if index:
            message.content.append(LineBreak())
        message.content.append(Text(content=line))
    return message.render_for(command.backend)


class BaseCommand(ABC):
    """Abstract base class for bot commands.

    Commands should implement the abstract methods to define
    their behavior and response type.
    """

    raw_args: bool = False
    """Receive the argument text as one token, preserving quotes and internal whitespace."""

    admin: bool = False
    """Only management admins may run the command, and only they see it in /help."""

    background: bool = False
    """Run execute() on a worker thread and send its replies when it returns, for work too slow for
    the bot's event loop."""

    tier: Literal["read", "write", "admin"] = "read"
    """How much running the command can change, for `tier:` grant selectors. Admin-only commands are `admin`."""

    aliases: tuple[str, ...] = ()
    """Other names that run the command, without the leading slash."""

    summary: str = ""
    """One line for the /help listing. Empty uses the first sentence of help()."""

    category: str = ""
    """Heading the command is listed under in /help. Empty lists it under General."""

    examples: tuple[str, ...] = ()
    """Example invocations shown by /help <command>."""

    args_model: type[PydanticBaseModel] | None = None
    """If set, arguments are parsed into this model before execute(), which reads it as command.params.
    Arguments that do not validate are answered with the errors and the usage line instead."""

    @staticmethod
    @abstractmethod
    def kind() -> CommandVariant:
        """Return the command's response variant."""
        ...

    @staticmethod
    def backends() -> list[Backend]:
        """Return supported backends. Empty means all backends."""
        return []

    @abstractmethod
    def command(self) -> str:
        """Return the command signature (e.g., 'help' for /help)."""
        ...

    @abstractmethod
    def name(self) -> str:
        """Return the human-readable command name."""
        ...

    @abstractmethod
    def help(self) -> str:
        """Return the help text for the command."""
        ...

    def usage(self) -> str:
        """Return optional command syntax, without a label."""
        return ""

    def help_message(self) -> FormattedMessage:
        """Return the detailed help that ``/help <command>`` shows.

        The default is built from name(), help(), usage(), args_model,
        aliases, examples, and admin. Override it for a custom page.
        """
        return command_help_message(command_info(self.command(), self))

    @abstractmethod
    def num_recipients(self) -> int:
        """Return how many users this command can tag.

        Returns:
            0: No tagging
            1: Single target
            -1: Any number of tags
        """
        ...

    def preexecute(self, command: BotCommand) -> BotCommand:
        """Pre-execution hook for command modification."""
        return command

    @abstractmethod
    def execute(
        self,
        command: BotCommand,
    ) -> Union[Message, BotMessage, BotCommand, list[Message | BotCommand], list[BotMessage], "BaseCommand", list["BaseCommand"], None]:
        """Execute the command and return response(s).

        Commands can return:
        - Message or BotMessage: Sent to the user
        - BotCommand or mixed Message/BotCommand list: Commands queued for the next cycle
        - BaseCommand: Queued for next cycle
        - List of above: Multiple items
        - None: No response
        """
        return None


class NoResponseCommand(BaseCommand):
    """Command that produces no response."""

    @staticmethod
    def kind() -> CommandVariant:
        return CommandVariant.NO_RESPONSE

    def num_recipients(self) -> int:
        return 0


class ReplyCommand(BaseCommand):
    """Command that replies in the channel."""

    @staticmethod
    def kind() -> CommandVariant:
        return CommandVariant.REPLY

    def num_recipients(self) -> int:
        return 0


class ReplyToAuthorCommand(BaseCommand):
    """Command that replies mentioning the author."""

    @staticmethod
    def kind() -> CommandVariant:
        return CommandVariant.REPLY_TO_AUTHOR

    def num_recipients(self) -> int:
        return 1


class ReplyToOtherCommand(BaseCommand):
    """Command that replies mentioning a tagged user."""

    @staticmethod
    def kind() -> CommandVariant:
        return CommandVariant.REPLY_TO_OTHER

    def num_recipients(self) -> int:
        return 1


class ReplyToAllCommand(BaseCommand):
    """Command that replies mentioning all tagged users."""

    @staticmethod
    def kind() -> CommandVariant:
        return CommandVariant.REPLY_TO_ALL

    def num_recipients(self) -> int:
        return -1


class BaseCommandModel(BaseModel):
    """Model for registering commands via configuration."""

    command: type[BaseCommand]
    admin: bool | None = None
    """Override the command's ``admin`` flag. None keeps the command's own default."""
    aliases: tuple[str, ...] | None = None
    """Override the command's aliases. None keeps the command's own."""
    category: str | None = None
    """Override the command's /help category. None keeps the command's own."""

    def create_command(self) -> BaseCommand:
        """Create the configured command."""
        return self.command()
