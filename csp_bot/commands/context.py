"""Command context for the new command framework.

Provides a typed, read-only view of a command invocation that both
decorator-based and class-based commands receive.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from typing import Any, Generic, TypeVar

from chatom import Channel, Message, User
from chatom.base import Interaction
from chatom.format import (
    FormattedAttachment,
    FormattedImage,
    FormattedMessage,
    Table,
    Text,
    TextNode,
    UserMention,
)

Deps = TypeVar("Deps")
T = TypeVar("T")


class BotInfo:
    """Metadata about the bot instance."""

    __slots__ = ("id", "name", "version")

    def __init__(self, id: str = "", name: str = "", version: str = ""):
        self.id = id
        self.name = name
        self.version = version


class CommandContext(Generic[Deps]):
    """Typed, read-only view of a command invocation.

    Both ``@command`` decorated functions and ``Command`` subclasses
    receive this as their primary interface to the invocation.

    Attributes:
        command_name: The name of the command being executed.
        source: The user who invoked the command.
        targets: Users mentioned in the command arguments.
        target_positions: For each target, the number of args written before it. Empty when unknown.
        channel: The channel where the command was issued.
        message: The original chatom Message.
        args: Parsed argument tokens (mentions stripped).
        args_text: Raw argument string.
        backend: Backend identifier ("slack", "symphony", etc.).
        bot: Bot metadata.
        deps: Injected dependencies.
        is_admin: Whether the source is a bot admin or an admin of this command.
        params: The arguments parsed into the command's args_model, or None.
        interaction: For a listener's ``on_interaction``, the button press or form submission. Otherwise None.
        webhook: For a listener's ``on_webhook``, the ``WebhookEvent``. Otherwise None.
    """

    __slots__ = (
        "_call",
        "args",
        "args_text",
        "backend",
        "bot",
        "channel",
        "command_name",
        "deps",
        "interaction",
        "is_admin",
        "message",
        "params",
        "source",
        "target_positions",
        "targets",
        "webhook",
    )

    def __init__(
        self,
        *,
        command_name: str,
        source: User,
        targets: list[User],
        channel: Channel,
        message: Message,
        args: list[str],
        args_text: str,
        backend: str,
        bot: BotInfo,
        deps: Any = None,
        is_admin: bool = False,
        params: Any = None,
        target_positions: tuple[int, ...] = (),
        interaction: Interaction | None = None,
        webhook: Any = None,
        call: Callable[[Callable[[Any], Awaitable[Any]]], Future] | None = None,
    ):
        self.command_name = command_name
        self.source = source
        self.targets = targets
        self.channel = channel
        self.message = message
        self.args = args
        self.args_text = args_text
        self.backend = backend
        self.bot = bot
        self.deps = deps
        self.is_admin = is_admin
        self.params = params
        self.target_positions = target_positions
        self.interaction = interaction
        self.webhook = webhook
        self._call = call

    def call(self, fn: Callable[[Any], Awaitable[T]]) -> Future[T]:
        """Run ``fn(backend)`` on the bot's connection to this context's backend.

        ``fn`` is a coroutine function given the connected chatom backend, for
        reading history, users, reactions or channels, or for sending and editing
        messages directly. Returns a future: call ``.result(timeout)`` on it, or
        in a coroutine ``await asyncio.wrap_future(...)``. Waiting blocks the
        bot's event loop unless the handler is a ``background`` one.

        Example:
            >>> history = ctx.call(lambda backend: backend.fetch_messages(ctx.channel.id, limit=50)).result(30)
        """
        if self._call is None:
            raise RuntimeError("This context has no backend connection")
        return self._call(fn)

    @property
    def target(self) -> User | None:
        """First mentioned user, or None."""
        return self.targets[0] if self.targets else None

    def mention(self, user: User | None) -> UserMention:
        """Create a mention node for a user.

        Args:
            user: The user to mention. Returns empty Text if None.

        Returns:
            A UserMention TextNode that renders correctly per backend.
        """
        if user is None:
            return UserMention(user_id="", display_name="")
        return UserMention(
            user_id=user.id,
            display_name=getattr(user, "display_name", "") or getattr(user, "name", "") or "",
        )

    def reply(self, *content: TextNode | str | Table | FormattedImage | FormattedAttachment) -> FormattedMessage:
        """Build a FormattedMessage from content nodes.

        Args:
            *content: Text nodes, strings, tables, images, or attachments.

        Returns:
            A FormattedMessage ready for rendering.

        Example:
            >>> ctx.reply(Bold(child=Text(content="Hello")), " world")
        """
        msg = FormattedMessage(metadata={"backend": self.backend})
        for item in content:
            if isinstance(item, str):
                msg.content.append(Text(content=item))
            else:
                msg.content.append(item)
        return msg

    def table(
        self,
        data: Any,
        headers: list[str] | None = None,
        alignment: str | list[str] | None = None,
    ) -> Table:
        """Build a Table node from data.

        Args:
            data: List of dicts, list of lists, or a pandas DataFrame.
            headers: Column headers (inferred from dicts/DataFrame if omitted).
            alignment: Column alignment ("left", "right", "center") or list per column.

        Returns:
            A Table node.
        """
        # Handle pandas DataFrame
        try:
            import pandas as pd

            if isinstance(data, pd.DataFrame):
                headers = headers or list(data.columns)
                data = data.values.tolist()
                return Table.from_data(data, headers=headers)
        except ImportError:
            pass

        # Handle list of dicts
        if data and isinstance(data[0], dict):
            return Table.from_dict_list(data, columns=headers)

        # Handle list of lists
        return Table.from_data(data, headers=headers)

    def image(
        self,
        url: str = "",
        alt: str = "",
        title: str = "",
        *,
        data: bytes | None = None,
        filename: str = "",
        content_type: str = "",
    ) -> FormattedImage:
        """Create an image node.

        Provide either a ``url`` (the image is linked/unfurled) or raw
        ``data`` bytes (the image is uploaded to the chat via the backend's
        file-upload API).
        """
        return FormattedImage(
            url=url,
            alt_text=alt,
            title=title,
            data=data,
            filename=filename,
            content_type=content_type,
        )

    def attachment(
        self,
        url: str = "",
        filename: str = "",
        content_type: str = "",
        *,
        data: bytes | None = None,
    ) -> FormattedAttachment:
        """Create an attachment node.

        Provide either a ``url`` or raw ``data`` bytes. When ``data`` is
        given the file is uploaded to the chat rather than linked.
        """
        return FormattedAttachment(url=url, filename=filename, content_type=content_type, data=data)
