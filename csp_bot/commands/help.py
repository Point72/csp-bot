"""Help command for csp-bot."""

from collections.abc import Callable, Mapping
from logging import getLogger
from typing import Any

from chatom import Message
from chatom.format import Bold, Code, FormattedMessage, LineBreak, ListItem, Span, Text, UnorderedList
from pydantic import BaseModel

from csp_bot.structs import BotCommand

from .base import BaseCommand, BaseCommandModel, ReplyCommand
from .describe import CommandInfo, command_help_message, command_info

log = getLogger(__name__)


def _detail(name: str, runner: Any) -> FormattedMessage:
    """Return a command's detailed help: its own help_message(), or one built from its metadata."""
    help_message = getattr(runner, "help_message", None)
    return help_message() if callable(help_message) else command_help_message(command_info(name, runner))


def _bold_literals(node: Any) -> Any:
    """Return ``node`` with each inline Code node replaced by bold text.

    Symphony draws inline code as a full-width block, so a help listing with a
    code span per command name becomes a column of blocks.
    """
    if isinstance(node, Code):
        return Bold(child=Text(content=node.content))
    if isinstance(node, list):
        return [_bold_literals(item) for item in node]
    if isinstance(node, BaseModel):
        updates = {name: _bold_literals(value) for name in type(node).model_fields if isinstance(value := getattr(node, name), (BaseModel, list))}
        return node.model_copy(update=updates)
    return node


def _listing(commands: dict[str, Any]) -> FormattedMessage:
    """Return one line per command, grouped by category, General first."""
    groups: dict[str, list[CommandInfo]] = {}
    for name in sorted(commands):
        info = command_info(name, commands[name])
        groups.setdefault(info.category or "General", []).append(info)
    content: list[Any] = [Bold(child=Text(content="Bot Commands"))]
    for category in sorted(groups, key=lambda category: (category != "General", category.lower())):
        items = []
        for info in groups[category]:
            children: list[Any] = [Code(content=f"/{info.name}")]
            for alias in info.aliases:
                children += [Text(content=", "), Code(content=f"/{alias}")]
            if info.summary:
                children.append(Text(content=f": {info.summary}"))
            items.append(ListItem(child=Span(children=children)))
        content += [LineBreak(), Bold(child=Text(content=category)), UnorderedList(items=items)]
    content.append(Span(children=[Text(content="Send "), Code(content="/help <command>"), Text(content=" for details.")]))
    return FormattedMessage(content=content)


class HelpCommand(ReplyCommand):
    """Display help for available commands."""

    def command(self) -> str:
        return "help"

    def name(self) -> str:
        return "Help"

    def help(self) -> str:
        return "List the commands you can use, or show the details of one."

    def usage(self) -> str:
        return "/help [command]"

    def execute(
        self,
        command: BotCommand,
        commands: Mapping[str, Any] | None = None,
        may_run: Callable[[str, str, str, Any], bool] | None = None,
    ) -> Message | None:
        log.info(f"Help command: {command.command}")
        visible = {}
        for name, runner in (commands or {}).items():
            if name.startswith("_"):
                continue
            backends = command_info(name, runner).backends
            if backends and command.backend not in backends:
                continue
            # Commands are listed only for users allowed to run them.
            if may_run is not None and not may_run(command.backend, command.source.id, name, runner):
                continue
            if may_run is None and getattr(runner, "admin", False):
                continue
            visible[name] = runner

        if not command.args:
            message = _listing(visible)
        else:
            message = FormattedMessage()
            aliases = {alias: name for name, runner in (commands or {}).items() for alias in getattr(runner, "aliases", ())}
            requested = (arg.lstrip("/!").lower() for arg in command.args)
            for index, name in enumerate(dict.fromkeys(aliases.get(arg, arg) for arg in requested)):
                if index:
                    message.content.append(LineBreak())
                if name in visible:
                    message.content += _detail(name, visible[name]).content
                else:
                    message.content.append(
                        Span(children=[Text(content=f"Unknown command /{name}. Send "), Code(content="/help"), Text(content=" to see commands.")])
                    )

        if command.backend == "symphony":
            message = _bold_literals(message)
        return Message(
            content=message.render_for(command.backend),
            channel=command.channel,
            metadata={"backend": command.backend},
        )


class HelpCommandModel(BaseCommandModel):
    command: type[BaseCommand] = HelpCommand
