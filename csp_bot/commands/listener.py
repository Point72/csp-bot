"""Listeners: handlers that receive messages not addressed to the bot."""

from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Any

from ccflow import BaseModel
from pydantic import Field, field_validator

from csp_bot.commands.context import CommandContext


class Listener(BaseModel):
    """Base class for a handler that receives every message in its rooms.

    Subclass this and implement ``on_message``. It is called for each message
    in a matching room, whether or not the message is addressed to the bot,
    and whoever wrote it: the bot's access rules do not apply. The bot's own
    messages and system messages are not delivered. Implement
    ``on_interaction`` to receive the presses of buttons and choices from
    menus in those rooms, on Slack, Discord, Telegram and Symphony, ``on_webhook`` for the
    payloads posted to the webhooks in ``webhooks``, and ``on_start`` to catch
    up when the bot starts.

    Both support the same four signatures as ``Command.execute`` and return
    the same things. A returned message without a channel goes to
    the room the message came from. A returned ``BotCommand`` runs without an
    access check, since the author of the message did not ask for it.

    Example::

        class Greeter(Listener):
            name: str = "greeter"

            def on_message(self, ctx: CommandContext) -> str | None:
                if "hello" in ctx.args_text.lower():
                    return f"Hello, {ctx.mention(ctx.source)}"
    """

    name: str = ""
    """Name of the listener, for logs and as ``ctx.command_name``."""

    rooms: list[str] = Field(default_factory=lambda: ["*"])
    """Room patterns, as grants write them: ``*``, ``backend:*``, or ``backend:<room>``,
    where ``<room>`` is a glob matched against the channel's id and name."""

    webhooks: list[str] = Field(default_factory=list)
    """Names of the webhooks whose payloads ``on_webhook`` receives. A name may be a glob."""

    background: bool = False
    """Run on_message() on a worker thread and send its answers as it produces them, for work too slow
    for the bot's event loop. The listener's messages are handled one at a time, in order."""

    @field_validator("rooms")
    @classmethod
    def _check_rooms(cls, rooms: list[str]) -> list[str]:
        for pattern in rooms:
            backend, _, room = pattern.partition(":")
            if pattern != "*" and not (backend and room):
                raise ValueError(f"Room {pattern!r} must be '*', 'backend:*', or 'backend:<room>'")
        return rooms

    def listens_to(self, backend: str, channel_id: str, channel_name: str = "") -> bool:
        """Whether a message in the channel is delivered to this listener."""
        for pattern in self.rooms:
            if pattern == "*":
                return True
            pattern_backend, _, room = pattern.partition(":")
            if pattern_backend == backend and any(fnmatchcase(value, room) for value in (channel_id, channel_name) if value):
                return True
        return False

    def on_message(self, ctx: CommandContext) -> Any:
        """Handle one message. Override in subclasses.

        ``ctx.args_text`` is the message's plain text and ``ctx.message`` the message itself.
        """
        return None

    def on_interaction(self, ctx: CommandContext) -> Any:
        """Handle one button press or form submission. Override in subclasses.

        ``ctx.interaction`` is the interaction, ``ctx.source`` who made it, and ``ctx.args`` its values.
        ``ctx.message`` is None.
        """
        return None

    def on_webhook(self, ctx: CommandContext) -> Any:
        """Handle one payload posted to a webhook in ``webhooks``. Override in subclasses.

        ``ctx.webhook`` is the ``WebhookEvent``. The payload came from no chat backend, so ``ctx.backend``
        is empty, ``ctx.call`` is unavailable, and a message returned needs its ``backend`` and channel set.
        """
        return None

    def on_start(self, ctx: CommandContext) -> Any:
        """Called once for each backend the listener has rooms on, when the bot starts. Override in subclasses.

        It runs on the listener's worker thread, for catching up on what was said while the bot was
        down: ``ctx.call`` reads history. A ``background`` listener gets no message until it returns.
        ``ctx.message`` is None and ``ctx.channel`` is empty, so a message returned needs its channel set.
        """
        return None

    def on_backend(self, backend: str) -> bool:
        """Whether any of the listener's rooms can be on the backend."""
        return any(pattern == "*" or pattern.partition(":")[0] == backend for pattern in self.rooms)

    def handles(self, hook: str) -> bool:
        """Whether the subclass implements the hook, such as ``on_message``."""
        return getattr(type(self), hook) is not getattr(Listener, hook)


class ListenerModel(BaseModel):
    """Model for registering a Listener subclass in the gateway's ``commands``.

    Example::

        class GreeterModel(ListenerModel):
            listener: type[Listener] = Greeter

    and in YAML::

        - _target_: mypackage.GreeterModel
          rooms: ["slack:general"]
    """

    listener: type[Listener] = Listener
    rooms: list[str] | None = None
    """Override the listener's rooms. None keeps the listener's own."""
    webhooks: list[str] | None = None
    """Override the listener's webhooks. None keeps the listener's own."""

    def create_command(self) -> Listener:
        """Create the configured listener."""
        return self.listener(**self.model_dump(include={"rooms", "webhooks"}, exclude_none=True))
