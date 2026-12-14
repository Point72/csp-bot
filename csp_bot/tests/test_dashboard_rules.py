"""Who may see and change what on the dashboard."""

from datetime import UTC, datetime

import pytest
from chatom import Channel, Message
from csp_gateway.server.middleware.principals import Principal

from csp_bot.audit import AuditEntry
from csp_bot.dashboard.rules import (
    audit_visible,
    can_approve,
    can_create_principal,
    can_delete,
    can_edit,
    can_manage_keys,
    can_see_message,
    is_global_admin,
)
from csp_bot.grants import Grant, GrantStore
from csp_bot.sent_messages import SentMessage

TIM = Principal(id="tim")
LEAD = Principal(id="lead")
SVC = Principal(id="svc", kind="service")


@pytest.fixture
def grants() -> GrantStore:
    return GrantStore(
        [
            Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]),
            Grant(subjects=["lead"], verbs=["admin"], rooms=["slack:team-*"]),
            Grant(subjects=["svc"], verbs=["read", "post", "edit:own", "delete:own", "approve"], rooms=["slack:team-ops"]),
        ],
        {},
    )


def _record(owner: str = "", room: str = "team-ops", backend: str = "slack") -> SentMessage:
    return SentMessage(
        id="r1", backend=backend, channel_id=room, channel_name="", native_id="n1", posted_at=datetime.now(UTC), preview="", owner=owner
    )


def _entry(principal: str, room: str) -> AuditEntry:
    return AuditEntry(at=datetime.now(UTC), principal=principal, action="post", room=room)


def test_see_message_needs_read(grants):
    assert can_see_message(grants, SVC, _record())
    assert can_see_message(grants, LEAD, _record())
    assert not can_see_message(grants, SVC, _record(room="team-dev"))
    assert not can_see_message(grants, LEAD, _record(room="general"))


def test_own_verbs_need_matching_owner(grants):
    assert can_edit(grants, SVC, _record(owner="svc"))
    assert can_delete(grants, SVC, _record(owner="svc"))
    assert not can_edit(grants, SVC, _record(owner="other"))
    assert not can_delete(grants, SVC, _record(owner="other"))
    assert not can_edit(grants, SVC, _record(owner=""))
    assert not can_delete(grants, SVC, _record(owner=""))


def test_any_verbs_ignore_owner(grants):
    assert can_edit(grants, LEAD, _record(owner=""))
    assert can_delete(grants, TIM, _record(owner="svc", room="general"))
    assert not can_edit(grants, LEAD, _record(owner="", room="general"))


def test_approve_own_submission_needs_admin(grants):
    message = Message(content="hi", channel=Channel(id="team-ops"), backend="slack")
    assert can_approve(grants, SVC, message, submitter="other")
    assert not can_approve(grants, SVC, message, submitter="svc")
    assert can_approve(grants, LEAD, message, submitter="lead")
    assert not can_approve(grants, SVC, Message(content="hi", channel=Channel(id="team-dev"), backend="slack"), submitter="other")


def test_create_principal_needs_admin_somewhere(grants):
    assert can_create_principal(grants, LEAD, "svc-new")[0]
    allowed, reason = can_create_principal(grants, SVC, "svc-new")
    assert not allowed and reason


def test_create_principal_refused_when_named_in_wider_grant(grants):
    grants.add(Grant(subjects=["ghost"], verbs=["admin"], rooms=["*"]), by=TIM)
    allowed, reason = can_create_principal(grants, LEAD, "ghost")
    assert not allowed and "ghost" in reason
    assert can_create_principal(grants, TIM, "ghost")[0]


def test_create_principal_refused_when_linked(grants):
    grants.link("ghost", "someone", by=TIM)
    assert not can_create_principal(grants, LEAD, "ghost")[0]
    assert can_create_principal(grants, TIM, "ghost")[0]


def test_keys_manageable_by_creator_within_scope(grants):
    created = Principal(id="svc-a", kind="service", attributes={"created_by": "lead"})
    grants.add(Grant(subjects=["svc-a"], verbs=["post"], rooms=["slack:team-ops"]), by=LEAD)
    assert can_manage_keys(grants, LEAD, created)
    assert can_manage_keys(grants, TIM, created)
    assert not can_manage_keys(grants, LEAD, Principal(id="svc-b", kind="service", attributes={"created_by": "tim"}))


def test_keys_unmanageable_after_grant_widens(grants):
    created = Principal(id="svc-a", kind="service", attributes={"created_by": "lead"})
    grants.add(Grant(subjects=["svc-a"], verbs=["post"], rooms=["*"]), by=TIM)
    assert not can_manage_keys(grants, LEAD, created)
    assert can_manage_keys(grants, TIM, created)


def test_keys_unmanageable_after_creator_loses_admin():
    grants = GrantStore([Grant(subjects=["tim"], verbs=["admin"], rooms=["*"])], {})
    created = Principal(id="svc-a", kind="service", attributes={"created_by": "lead"})
    assert not can_manage_keys(grants, LEAD, created)


def test_is_global_admin(grants):
    assert is_global_admin(grants, TIM)
    assert not is_global_admin(grants, LEAD)
    assert not is_global_admin(grants, SVC)


def test_audit_visible_to_actor(grants):
    assert audit_visible(grants, SVC, _entry("svc", "*"))
    assert not audit_visible(grants, SVC, _entry("other", "slack:team-ops"))


def test_audit_visible_to_room_admins(grants):
    assert audit_visible(grants, LEAD, _entry("svc", "slack:team-ops"))
    assert audit_visible(grants, LEAD, _entry("svc", "slack:team-ops,slack:team-dev"))
    assert not audit_visible(grants, LEAD, _entry("svc", "slack:team-ops,slack:general"))
    assert not audit_visible(grants, LEAD, _entry("svc", "*"))
    assert not audit_visible(grants, LEAD, _entry("svc", ""))
    assert audit_visible(grants, TIM, _entry("svc", "*"))
