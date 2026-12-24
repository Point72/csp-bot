"""An append-only record of what principals did, and were refused, through the bot."""

import itertools
import logging
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from csp_bot.persistence import InMemoryStateStore, StateStore

__all__ = ("AuditEntry", "AuditLog")

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class AuditEntry:
    at: datetime
    principal: str
    action: str
    """One of post, stage, remove, release, reject, grant, revoke, link, or webhook."""
    room: str
    """``backend:channel_id``, or ``*`` for actions that are not about one room."""
    allowed: bool = True
    ref: str = ""
    """The message or staging id the action was about."""
    detail: str = ""


class AuditLog:
    """Entries are written to the state store by a background thread, so appending never waits on storage."""

    namespace = "csp_bot.audit"
    ttl_seconds = 365 * 24 * 60 * 60

    def __init__(self, store: StateStore | None = None):
        self._store = store if store is not None else InMemoryStateStore()
        self._queue: queue.Queue[AuditEntry] = queue.Queue()
        self._sequence = itertools.count()
        self._lock = threading.Lock()
        self._writer: threading.Thread | None = None
        self._listeners: list[Callable[[], None]] = []

    def add_listener(self, callback: Callable[[], None]) -> None:
        """Call ``callback()`` after each entry is stored, from the writer thread."""
        self._listeners.append(callback)

    def append(self, entry: AuditEntry) -> None:
        with self._lock:
            if self._writer is None:
                self._writer = threading.Thread(target=self._write, name="csp-bot-audit", daemon=True)
                self._writer.start()
        self._queue.put(entry)

    def entries(self) -> list[AuditEntry]:
        """Every stored entry, oldest first."""
        return [record.value for record in self._store.records(self.namespace)]

    def keyed(self) -> list[tuple[str, AuditEntry]]:
        """Every stored entry with its key, oldest first. Keys sort in the order entries were made."""
        return sorted(((record.key, record.value) for record in self._store.records(self.namespace)), key=lambda pair: pair[0])

    def flush(self, timeout: float = 5.0) -> None:
        """Wait up to ``timeout`` seconds for queued entries to be written."""
        done = threading.Event()
        threading.Thread(target=lambda: (self._queue.join(), done.set()), daemon=True).start()
        done.wait(timeout)

    def _write(self) -> None:
        while True:
            entry = self._queue.get()
            try:
                # The counter keeps entries made in the same microsecond in the order they were appended
                key = f"{entry.at.isoformat()}-{next(self._sequence):012d}"
                self._store.put(self.namespace, key, entry, ttl_seconds=self.ttl_seconds)
                for callback in self._listeners:
                    callback()
            except Exception:
                log.exception("Cannot write audit entry action=%s principal=%s room=%s", entry.action, entry.principal, entry.room)
            finally:
                self._queue.task_done()
