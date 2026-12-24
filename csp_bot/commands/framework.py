"""New command framework for csp-bot.

Provides two APIs for defining commands:

1. ``@command`` decorator for stateless function-based commands
2. ``Command`` BaseModel subclass for stateful class-based commands

Both support four execution signatures: sync, async, generator, async generator.
The framework detects the signature automatically and handles async bridging,
generator draining, and error handling transparently.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import (
    Any,
)

from ccflow import BaseModel
from chatom.format import FormattedMessage
from pydantic import BaseModel as PydanticBaseModel, Field

from csp_bot.commands.context import CommandContext
from csp_bot.commands.describe import command_help_message, command_info

log = logging.getLogger(__name__)

_COMMAND_REGISTRY: dict[str, CommandEntry] = {}


class CommandEntry:
    """Internal registry entry for a command."""

    __slots__ = ("aliases", "args_model", "backends", "background", "category", "examples", "handler", "help", "is_class", "name", "summary", "usage")

    def __init__(
        self,
        name: str,
        help: str,
        handler: Any,
        backends: list[str] | None = None,
        is_class: bool = False,
        usage: str = "",
        aliases: tuple[str, ...] = (),
        summary: str = "",
        category: str = "",
        examples: tuple[str, ...] = (),
        args_model: type[PydanticBaseModel] | None = None,
        background: bool = False,
    ):
        self.background = background
        self.aliases = aliases
        self.summary = summary
        self.category = category
        self.examples = examples
        self.args_model = args_model
        self.name = name
        self.help = help
        self.handler = handler
        self.backends = backends or []
        self.is_class = is_class
        self.usage = usage


def command(
    name: str,
    help: str = "",
    backends: list[str] | None = None,
    *,
    usage: str = "",
    aliases: tuple[str, ...] = (),
    summary: str = "",
    category: str = "",
    examples: tuple[str, ...] = (),
    args_model: type[PydanticBaseModel] | None = None,
    background: bool = False,
) -> Callable:
    """Decorator to register a function as a bot command.

    The decorated function receives a ``CommandContext`` and returns
    a response. Four signatures are supported:

    - ``def f(ctx) -> T``: sync, single response
    - ``async def f(ctx) -> T``: async, single response
    - ``def f(ctx)``: sync generator, yields multiple responses
    - ``async def f(ctx)``: async generator, yields multiple responses

    Args:
        name: The command name (e.g. "echo" for /echo).
        help: Help text shown by the /help command.
        backends: List of backends this command supports. Empty = all.
        usage: Optional command syntax, without a label.
        aliases: Other names that run the command, without the leading slash.
        summary: One line for the /help listing.
        category: Heading the command is listed under in /help.
        examples: Example invocations shown by /help <command>.
        args_model: Model the arguments are parsed into, read as ``ctx.params``.
        background: Run the function on a worker thread and send its replies as it
            produces them, for work too slow for the bot's event loop.

    Returns:
        The original function, registered in the global command registry.

    Example::

        @command(name="echo", help="Echoes your message")
        def echo(ctx: CommandContext) -> str:
            return f"{ctx.mention(ctx.target)}: {ctx.args_text}"
    """

    def decorator(fn: Callable) -> Callable:
        entry = CommandEntry(
            name=name,
            help=help,
            handler=fn,
            backends=backends,
            is_class=False,
            usage=usage,
            aliases=tuple(aliases),
            summary=summary,
            category=category,
            examples=tuple(examples),
            args_model=args_model,
            background=background,
        )
        _COMMAND_REGISTRY[name] = entry
        # Stash metadata on the function for introspection
        fn._command_name = name
        fn._command_help = help
        fn._command_backends = backends or []
        fn._command_usage = usage
        return fn

    return decorator


def get_registered_commands() -> dict[str, CommandEntry]:
    """Return a copy of the global command registry."""
    return dict(_COMMAND_REGISTRY)


def clear_registry() -> None:
    """Clear the global command registry. Intended for testing."""
    _COMMAND_REGISTRY.clear()


class Command(BaseModel):
    """Base class for stateful commands.

    Subclass this and implement ``execute`` to create a command that
    retains state across invocations. Fields are Pydantic-validated
    and composable with Hydra's ``_target_`` instantiation.

    ``execute`` supports all four signatures: sync, async, generator,
    async generator.

    Example::

        class MetsCommand(Command):
            name: str = "mets"
            help: str = "Show MLB standings"
            api_url: str = "https://..."

            def execute(self, ctx: CommandContext) -> str:
                return f"Standings from {self.api_url}"
    """

    name: str = ""
    """The command name (e.g. "mets" for /mets)."""

    help: str = ""
    """Help text shown by the /help command."""

    usage: str = ""
    """Optional command syntax, without a label."""

    backends: list[str] = Field(default_factory=list)
    """Backends this command supports. Empty = all."""

    admin: bool = False
    """Only management admins may run the command, and only they see it in /help."""

    aliases: tuple[str, ...] = ()
    """Other names that run the command, without the leading slash."""

    summary: str = ""
    """One line for the /help listing. Empty uses the first sentence of help."""

    category: str = ""
    """Heading the command is listed under in /help. Empty lists it under General."""

    examples: tuple[str, ...] = ()
    """Example invocations shown by /help <command>."""

    args_model: type[PydanticBaseModel] | None = None
    """If set, arguments are parsed into this model before execute(), which reads it as ``ctx.params``."""

    background: bool = False
    """Run execute() on a worker thread and send its replies as it produces them, for work too slow for
    the bot's event loop. Invocations of the command run one at a time, in order."""

    def help_message(self) -> FormattedMessage:
        """Return the detailed help that ``/help <command>`` shows. Override it for a custom page."""
        return command_help_message(command_info(self.name, self))

    def execute(self, ctx: CommandContext) -> Any:
        """Execute the command. Override in subclasses.

        Supports sync return, async return, sync generator (yield),
        and async generator (async yield).
        """
        raise NotImplementedError(f"{type(self).__name__} must implement execute()")


class CommandModel(BaseModel):
    """Hydra model for registering a Command subclass via config.

    Example YAML::

        mets:
          _target_: mypackage.MetsCommandModel
          command:
            _target_: mypackage.MetsCommand
            api_url: "https://..."
    """

    command: type[Command] = Command
    admin: bool | None = None
    """Override the command's ``admin`` flag. None keeps the command's own default."""
    aliases: tuple[str, ...] | None = None
    """Override the command's aliases. None keeps the command's own."""
    category: str | None = None
    """Override the command's /help category. None keeps the command's own."""

    def create_command(self) -> Command:
        """Create the configured command."""
        return self.command()
