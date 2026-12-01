"""Collect what /help shows about a command, for every kind of command."""

import re
from dataclasses import dataclass, field
from typing import Any

from chatom.format import Bold, Code, FormattedMessage, LineBreak, ListItem, Span, Text, TextNode, UnorderedList
from pydantic import BaseModel

from .arguments import describe_arguments, usage_from_model

__all__ = ("CommandInfo", "command_help_message", "command_info")


@dataclass
class CommandInfo:
    """What /help shows about one command."""

    name: str
    title: str = ""
    description: str = ""
    summary: str = ""
    usage: str = ""
    category: str = ""
    examples: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    admin: bool = False
    args_model: type[BaseModel] | None = None
    backends: list[str] = field(default_factory=list)


def _first_sentence(text: str) -> str:
    match = re.match(r"(.+?[.!?])(?:\s|$)", text.strip(), re.DOTALL)
    return (match.group(1) if match else text).strip()


def command_info(name: str, runner: Any) -> CommandInfo:
    """Return the help metadata of ``runner``, registered as ``name``.

    Works for ``BaseCommand`` subclasses, ``Command`` subclasses, and
    functions registered with ``@command``.
    """
    from .base import BaseCommand

    if isinstance(runner, BaseCommand):
        title, description, usage, backends = runner.name(), runner.help(), runner.usage(), runner.backends()
    else:
        title = getattr(runner, "name", "") or ""
        description = getattr(runner, "help", "") or ""
        usage = getattr(runner, "usage", "") or ""
        backends = getattr(runner, "backends", []) or []
    args_model = getattr(runner, "args_model", None)
    if not usage and args_model is not None:
        usage = usage_from_model(name, args_model)
    return CommandInfo(
        name=name,
        title="" if title == name else title,
        description=description,
        summary=getattr(runner, "summary", "") or _first_sentence(description),
        usage=usage,
        category=getattr(runner, "category", "") or "",
        examples=tuple(getattr(runner, "examples", ()) or ()),
        aliases=tuple(getattr(runner, "aliases", ()) or ()),
        admin=bool(getattr(runner, "admin", False)),
        args_model=args_model,
        backends=list(backends),
    )


def command_help_message(info: CommandInfo) -> FormattedMessage:
    """Build the detailed help page that ``/help <command>`` shows by default."""
    heading: list[TextNode] = [Bold(child=Text(content=f"/{info.name}"))]
    if info.title:
        heading.append(Text(content=f" ({info.title})"))
    content: list[Any] = [Span(children=heading)]
    if info.description:
        content += [LineBreak(), Text(content=info.description)]
    if info.usage:
        content += [LineBreak(), Text(content="Usage: "), Code(content=info.usage)]
    if info.args_model is not None and info.args_model.model_fields:
        items = []
        for label, details, description in describe_arguments(info.args_model):
            children: list[TextNode] = [Code(content=label), Text(content=f" ({details})")]
            if description:
                children.append(Text(content=f": {description}"))
            items.append(ListItem(child=Span(children=children)))
        content += [LineBreak(), Text(content="Arguments:"), UnorderedList(items=items)]
    if info.aliases:
        aliases: list[TextNode] = [Text(content="Also: ")]
        for index, alias in enumerate(info.aliases):
            aliases += [Text(content=", ")] if index else []
            aliases.append(Code(content=f"/{alias}"))
        content += [LineBreak(), Span(children=aliases)]
    if info.examples:
        content += [LineBreak(), Text(content="Examples:"), UnorderedList(items=[ListItem(child=Code(content=example)) for example in info.examples])]
    if info.admin:
        content += [LineBreak(), Text(content="Admins only.")]
    return FormattedMessage(content=content)
