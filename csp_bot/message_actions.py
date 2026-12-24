"""Edit and delete messages the bot sent, for chat commands and the REST API alike."""

import asyncio
from datetime import UTC, datetime, timedelta
from logging import getLogger
from typing import TYPE_CHECKING, Any, Literal

from chatom import Channel
from chatom.base.capabilities import Capability

from csp_bot.audit import AuditEntry
from csp_bot.sent_messages import SentMessage

if TYPE_CHECKING:
    from csp_bot.bot import Bot

__all__ = ("MessageChangeError", "change_message", "fetch_content")

log = getLogger(__name__)


class MessageChangeError(Exception):
    """A change that was not made. ``status`` is the HTTP status for it: 409 when the backend cannot make
    it, 422 when the backend rejected the content, 503 when the backend is not connected, 502 when the
    backend failed, 500 when the backend made it but the catalog could not be updated."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def change_message(
    bot: "Bot", record: SentMessage, action: Literal["edit", "delete"], principal: str, content: str = "", options: dict[str, Any] | None = None
) -> SentMessage:
    """Edit or delete ``record`` on its backend, update the catalog, and audit the attempt.

    ``content`` is sent as is, in the backend's native markup, and ``options`` are given to the backend's
    ``edit_message`` with it. Returns the updated record.
    """
    room = f"{record.backend}:{record.channel_id}"

    def audit(allowed: bool, detail: str = "") -> None:
        bot.audit.append(
            AuditEntry(at=datetime.now(UTC), principal=principal, action=action, room=room, allowed=allowed, ref=record.id, detail=detail)
        )

    def refuse(status: int, reason: str) -> MessageChangeError:
        audit(False, reason)
        return MessageChangeError(status, reason)

    if record.deleted:
        raise refuse(409, "That message is already marked deleted.")
    connection = bot._ensure_backend_connected(record.backend)
    if connection is None:
        raise refuse(503, "Backend is unavailable.")
    backend, loop = connection
    capability = Capability.DELETING if action == "delete" else Capability.EDITING
    if not backend.capabilities or not backend.capabilities.supports(capability):
        raise refuse(409, f"This backend does not support {action} for messages.")
    log.info(
        "Message action=%s backend=%s principal=%s channel=%s message=%s", action, record.backend, principal, record.channel_id, record.native_id
    )
    operation = asyncio.wait_for(_call(backend, record, action, content, options or {}), timeout=30)
    try:
        if loop.is_running():
            native_id = asyncio.run_coroutine_threadsafe(operation, loop).result()
        else:
            native_id = loop.run_until_complete(operation)
    except ValueError as exc:
        # chatom raises ValueError when the backend refuses the request itself, such as MessageML that does not parse
        log.warning("Message action rejected backend=%s channel=%s message=%s: %s", record.backend, record.channel_id, record.native_id, exc)
        raise refuse(422, str(exc) or f"The backend rejected this {action}.") from exc
    except Exception as exc:
        log.exception("Message action failed backend=%s channel=%s message=%s", record.backend, record.channel_id, record.native_id)
        raise refuse(502, "Message action failed. Check bot logs for the backend error.") from exc
    try:
        bot._sent_messages.update(record, content=content if action == "edit" else None, native_id=native_id, deleted=action == "delete")
    except Exception as exc:
        log.exception("Backend action succeeded but catalog update failed for %s", record.id)
        audit(True, "catalog not updated")
        raise MessageChangeError(500, f"Message {action} succeeded, but the local catalog could not be updated.") from exc
    audit(True)
    return bot._sent_messages.get(record.id, record.backend)


async def _call(backend, record: SentMessage, action: str, content: str, options: dict[str, Any]) -> str:
    channel = Channel(id=record.channel_id)
    if action == "delete":
        await backend.delete_message(message=record.native_id, channel=channel)
        return record.native_id
    edited = await backend.edit_message(message=record.native_id, content=content, channel=channel, **options)
    return edited.id or record.native_id


def fetch_content(bot: "Bot", record: SentMessage) -> str:
    """The message's text as its backend has it now, or "" if the backend cannot return it.

    Looks in the minutes around when the bot recorded the send, because not every backend
    accepts a message id as a history bound.
    """
    connection = bot._ensure_backend_connected(record.backend)
    if connection is None:
        return ""
    backend, loop = connection
    window = timedelta(minutes=5)
    fetch = backend.fetch_messages(channel=record.channel_id, limit=100, before=record.posted_at + window, after=record.posted_at - window)
    operation = asyncio.wait_for(fetch, timeout=30)
    try:
        if loop.is_running():
            messages = asyncio.run_coroutine_threadsafe(operation, loop).result()
        else:
            messages = loop.run_until_complete(operation)
    except Exception:
        log.exception("Cannot fetch message backend=%s channel=%s message=%s", record.backend, record.channel_id, record.native_id)
        return ""
    return next((message.content or "" for message in messages if message.id == record.native_id), "")
