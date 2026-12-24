"""Recent successful bot sends, indexed independently of platform history."""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from threading import Lock
from uuid import NAMESPACE_URL, uuid5

from chatom import Message

from csp_bot.persistence import InMemoryStateStore, StateStore


def _preview(content: str) -> str:
    """The first 80 characters of `content` on one line, ending in an ellipsis when cut."""
    text = " ".join(content.split())
    return text[:80] + "…" if len(text) > 80 else text


@dataclass(frozen=True)
class SentMessage:
    id: str
    backend: str
    channel_id: str
    channel_name: str
    native_id: str
    posted_at: datetime
    preview: str
    deleted: bool = False
    requested_by: str = ""
    """User ID of whoever ran the command that produced the message, if a command did."""
    recipients: tuple[str, ...] = ()
    """User IDs the command mentioned."""
    owner: str = ""
    """The principal that caused the send: the API caller, the submitter of a staged message, or the command author's linked principal."""
    source: str = ""
    """How the message came to be sent: command, api, or staged."""
    content: str = ""
    """The full message text as the bot sent it, in the backend's native markup."""
    key: str = ""
    """The key its sender gave the message, by which a later message with the same key changes it."""


class SentMessageStore:
    namespace = "csp_bot.sent_messages"

    def __init__(self, store: StateStore | None = None):
        self._store = store if store is not None else InMemoryStateStore()
        self._lock = Lock()
        self._listeners: list[Callable[[], None]] = []

    def add_listener(self, callback: Callable[[], None]) -> None:
        """Call ``callback()`` after each record is added or changed."""
        self._listeners.append(callback)

    def _changed(self) -> None:
        for callback in self._listeners:
            callback()

    def record(self, backend: str, original: Message, sent: Message) -> SentMessage | None:
        channel_id = sent.channel_id or original.channel_id
        if not sent.id or not channel_id:
            return None
        key = uuid5(NAMESPACE_URL, json.dumps([backend, channel_id, sent.id])).hex
        with self._lock:
            existing = self.get(key, backend)
            if existing is not None:
                return existing
            content = sent.content or original.content
            if not content:
                filenames = [attachment.filename for attachment in sent.attachments or original.attachments if attachment.filename]
                content = ", ".join(filenames) or original.metadata.get("filename") or "[attachment]"
            record = SentMessage(
                id=key,
                backend=backend,
                channel_id=channel_id,
                channel_name=" ".join((sent.channel_name or original.channel_name).split())[:50],
                native_id=sent.id,
                posted_at=datetime.now(UTC),
                preview=_preview(content),
                requested_by=str(original.metadata.get("requested_by", "")),
                recipients=tuple(original.metadata.get("recipients", ())),
                owner=str(original.metadata.get("owner", "")),
                source=str(original.metadata.get("source", "")),
                content=original.content or "",
                key=str(original.metadata.get("key", "")),
            )
            self._store.put(self.namespace, key, record)
            records = sorted(self._store.records(self.namespace), key=lambda item: (item.value.posted_at, item.key), reverse=True)
            for expired in records[1000:]:
                self._store.delete(self.namespace, expired.key)
        self._changed()
        return record

    def get(self, message_id: str, backend: str) -> SentMessage | None:
        record = self._store.get(self.namespace, message_id)
        return record if isinstance(record, SentMessage) and record.backend == backend else None

    def keyed(self, backend: str, channel_id: str, key: str) -> SentMessage | None:
        """The newest message in the channel that was sent with ``key`` and is not deleted."""
        return next((r for r in self.records() if r.key == key and r.backend == backend and r.channel_id == channel_id and not r.deleted), None)

    def page(
        self,
        backend: str,
        before: str = "",
        *,
        sender: str = "",
        recipient: str = "",
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 5,
    ) -> tuple[list[SentMessage], str]:
        """Return up to ``limit`` records, newest first, and the cursor for the next page.

        ``sender`` and ``recipient`` keep records whose command was run by, or
        mentioned, that user ID. Records written before these fields existed
        match neither. ``since`` and ``until`` keep records posted at or after
        ``since`` and before ``until``.
        """
        records = [item.value for item in self._store.records(self.namespace) if item.value.backend == backend]
        if sender:
            records = [item for item in records if getattr(item, "requested_by", "") == sender]
        if recipient:
            records = [item for item in records if recipient in getattr(item, "recipients", ())]
        if since is not None:
            records = [item for item in records if item.posted_at >= since]
        if until is not None:
            records = [item for item in records if item.posted_at < until]
        records.sort(key=lambda item: (item.posted_at, item.id), reverse=True)
        if before:
            cursor = self.get(before, backend)
            if cursor is None:
                raise ValueError("Unknown or expired page cursor. Start again with /messages list.")
            records = [item for item in records if (item.posted_at, item.id) < (cursor.posted_at, cursor.id)]
        page = records[:limit]
        return page, page[-1].id if len(records) > limit else ""

    def records(self) -> list[SentMessage]:
        """Every record, across backends, newest first."""
        records = [item.value for item in self._store.records(self.namespace) if isinstance(item.value, SentMessage)]
        records.sort(key=lambda item: (item.posted_at, item.id), reverse=True)
        return records

    def update(self, record: SentMessage, *, content: str | None = None, native_id: str = "", deleted: bool = False) -> None:
        updated = replace(
            record,
            preview=_preview(content) if content is not None else record.preview,
            content=content if content is not None else record.content,
            native_id=native_id or record.native_id,
            deleted=deleted,
        )
        self._store.put(self.namespace, record.id, updated)
        self._changed()
