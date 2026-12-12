"""Tests for the csp-gateway authorizer that applies room grants to messages_out."""

import pytest
from chatom import Channel, Message
from csp_gateway.server.middleware.principals import Principal

from csp_bot.audit import AuditLog
from csp_bot.authorizer import BotAuthorizer, message_room
from csp_bot.grants import Grant, GrantStore

SVC = Principal(id="svc")


def _authorizer(*grants: Grant) -> tuple[BotAuthorizer, GrantStore, AuditLog]:
    store = GrantStore(list(grants), {})
    audit = AuditLog()
    authorizer = BotAuthorizer()
    authorizer.bind(store, audit)
    return authorizer, store, audit


def _message(channel_id: str = "S1", channel_name: str = "", backend: str = "symphony", **metadata) -> Message:
    return Message(content="hi", channel=Channel(id=channel_id, name=channel_name), backend=backend, metadata=metadata)


def test_post_needs_post_on_the_room():
    authorizer, _, _ = _authorizer(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:S1"]))
    assert authorizer.authorize(SVC, "send", "messages_out", _message("S1")).allowed
    refused = authorizer.authorize(SVC, "send", "messages_out", _message("S2"))
    assert not refused.allowed
    assert refused.reason == "svc may not post to symphony:S2"


def test_stage_only_sender_is_told_to_stage():
    authorizer, _, _ = _authorizer(Grant(subjects=["svc"], verbs=["stage"], rooms=["symphony:S1"]))
    refused = authorizer.authorize(SVC, "send", "messages_out", _message())
    assert not refused.allowed
    assert "/stage/messages_out" in refused.reason
    assert authorizer.authorize(SVC, "stage", "messages_out", _message()).allowed


def test_allowed_records_are_stamped():
    authorizer, _, _ = _authorizer(Grant(subjects=["svc"], verbs=["post", "stage"], rooms=["symphony:S1"]))
    sent = _message(owner="someone-else", source="command")
    assert authorizer.authorize(SVC, "send", "messages_out", sent).allowed
    assert (sent.metadata["owner"], sent.metadata["source"]) == ("svc", "api")

    staged = _message()
    assert authorizer.authorize(SVC, "stage", "messages_out", staged).allowed
    assert (staged.metadata["owner"], staged.metadata["source"]) == ("svc", "staged")

    refused = _message("S2", owner="someone-else")
    assert not authorizer.authorize(SVC, "send", "messages_out", refused).allowed
    assert refused.metadata == {"owner": "someone-else"}


def test_backend_from_metadata_or_field():
    assert message_room(_message(backend="slack"))[0] == "slack"
    assert message_room(Message(content="hi", channel=Channel(id="C1")))[0] == ""
    only_metadata = Message(content="hi", channel=Channel(id="C1"), metadata={"backend": "slack"})
    assert message_room(only_metadata) == ("slack", "C1", "")
    both = Message(content="hi", channel=Channel(id="C1"), backend="discord", metadata={"backend": "slack"})
    assert message_room(both)[0] == "slack"

    authorizer, _, _ = _authorizer(Grant(subjects=["svc"], verbs=["post"], rooms=["slack:C1"]))
    assert authorizer.authorize(SVC, "send", "messages_out", only_metadata).allowed
    assert not authorizer.authorize(SVC, "send", "messages_out", _message("C1", backend="discord")).allowed


def test_resolved_room_name():
    authorizer, store, _ = _authorizer(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:ops-alerts"]))
    store.resolve(lambda backend, room: "S1")
    assert authorizer.authorize(SVC, "send", "messages_out", Message(content="hi", channel=Channel(id="S1"), backend="symphony")).allowed
    assert not authorizer.authorize(
        SVC, "send", "messages_out", Message(content="hi", channel=Channel(name="ops-alerts"), backend="symphony")
    ).allowed
    assert not authorizer.authorize(SVC, "send", "messages_out", Message(content="hi", channel=Channel(id="S2"), backend="symphony")).allowed


@pytest.mark.parametrize("channel", ["messages_out", "*", "commands"])
def test_raw_reads_need_read_on_star(channel):
    authorizer, _, _ = _authorizer(
        Grant(subjects=["svc"], verbs=["read"], rooms=["symphony:*"]),
        Grant(subjects=["reader"], verbs=["read"], rooms=["*"]),
    )
    assert not authorizer.authorize(SVC, "read", channel).allowed
    assert authorizer.authorize(Principal(id="reader"), "read", channel).allowed


def test_other_channels_and_itemless_requests_need_the_verb_on_star():
    authorizer, _, _ = _authorizer(
        Grant(subjects=["svc"], verbs=["post", "approve"], rooms=["symphony:*"]),
        Grant(subjects=["root"], verbs=["admin"], rooms=["*"]),
    )
    assert not authorizer.authorize(SVC, "send", "controls", object()).allowed
    assert not authorizer.authorize(SVC, "approve", "messages_out").allowed
    assert authorizer.authorize(Principal(id="root"), "send", "controls", object()).allowed
    assert authorizer.authorize(Principal(id="root"), "approve", "messages_out").allowed


def test_approve_own_needs_admin():
    authorizer, _, _ = _authorizer(
        Grant(subjects=["approver"], verbs=["approve"], rooms=["symphony:S1"]),
        Grant(subjects=["lead"], verbs=["admin"], rooms=["symphony:S1"]),
    )
    approver, lead = Principal(id="approver"), Principal(id="lead")
    assert authorizer.authorize(approver, "approve", "messages_out", _message()).allowed
    assert not authorizer.authorize(approver, "approve_own", "messages_out", _message()).allowed
    assert authorizer.authorize(lead, "approve_own", "messages_out", _message()).allowed


def test_unbound_authorizer_refuses():
    authorizer = BotAuthorizer()
    for verb in ("read", "send", "stage", "approve", "approve_own"):
        decision = authorizer.authorize(SVC, verb, "messages_out", _message())
        assert not decision.allowed
        assert decision.reason == "csp-bot is not ready"


def test_no_principal_refused():
    authorizer, _, _ = _authorizer(Grant(subjects=["svc"], verbs=["admin"], rooms=["*"]))
    assert not authorizer.authorize(None, "send", "messages_out", _message()).allowed
    assert not authorizer.authorize(None, "read", "messages_out").allowed


def test_decisions_are_audited():
    authorizer, _, audit = _authorizer(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:S1"]))
    authorizer.authorize(SVC, "send", "messages_out", _message("S1"))
    authorizer.authorize(SVC, "send", "messages_out", _message("S2"))
    authorizer.authorize(SVC, "stage", "messages_out", _message("S1"))
    authorizer.authorize(SVC, "approve_own", "messages_out", _message("S1"))
    authorizer.authorize(SVC, "read", "messages_out", _message("S1"))
    authorizer.authorize(SVC, "read", "messages_out")
    audit.flush()
    assert [(entry.action, entry.principal, entry.room, entry.allowed) for entry in audit.entries()] == [
        ("post", "svc", "symphony:S1", True),
        ("post", "svc", "symphony:S2", False),
        ("stage", "svc", "symphony:S1", False),
        ("approve", "svc", "symphony:S1", False),
    ]


@pytest.mark.parametrize("verb", ["send", "stage"])
def test_channel_name_cannot_redirect_a_grant(verb):
    authorizer, store, _ = _authorizer(Grant(subjects=["svc"], verbs=["post", "stage"], rooms=["symphony:ops"]))
    store.resolve(lambda backend, room: "S-OPS")
    message = Message(content="hi", channel=Channel(id="S-SECRET", name="ops"), backend="symphony")
    assert not authorizer.authorize(SVC, verb, "messages_out", message).allowed
