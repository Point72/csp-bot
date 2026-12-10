"""Tests for the append-only audit log."""

import time
from datetime import UTC, datetime, timedelta

from csp_bot.audit import AuditEntry, AuditLog
from csp_bot.persistence import InMemoryStateStore


def _entry(action: str, principal: str = "tim") -> AuditEntry:
    return AuditEntry(at=datetime.now(UTC), principal=principal, action=action, room="symphony:S1")


class SlowStore(InMemoryStateStore):
    def put(self, namespace, key, value, ttl_seconds=None):
        time.sleep(1)
        return super().put(namespace, key, value, ttl_seconds)


class FailingOnceStore(InMemoryStateStore):
    failed = False

    def put(self, namespace, key, value, ttl_seconds=None):
        if not self.failed:
            self.failed = True
            raise OSError("disk full")
        return super().put(namespace, key, value, ttl_seconds)


def test_entries_are_kept_in_order():
    store = InMemoryStateStore()
    log = AuditLog(store)
    for action in ("post", "stage", "release"):
        log.append(_entry(action))
    log.flush()

    assert [entry.action for entry in log.entries()] == ["post", "stage", "release"]
    records = store.records("csp_bot.audit")
    assert len(records) == 3
    for record in records:
        assert timedelta(days=364) < record.expires_at - record.created_at <= timedelta(days=365)


def test_append_does_not_block():
    log = AuditLog(SlowStore())
    start = time.monotonic()
    log.append(_entry("post"))
    assert time.monotonic() - start < 0.1
    log.flush()
    assert [entry.action for entry in log.entries()] == ["post"]


def test_store_failure_keeps_writer_running():
    log = AuditLog(FailingOnceStore())
    log.append(_entry("post"))
    log.append(_entry("stage"))
    log.flush()
    assert [entry.action for entry in log.entries()] == ["stage"]


def test_without_a_store_entries_are_kept_in_memory():
    log = AuditLog()
    log.append(_entry("post"))
    log.flush()
    assert [entry.action for entry in log.entries()] == ["post"]
