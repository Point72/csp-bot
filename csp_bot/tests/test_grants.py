"""Tests for room grants."""

import threading
import time

import pytest
from csp_gateway.server.middleware.principals import Principal
from pydantic import ValidationError

from csp_bot.audit import AuditLog
from csp_bot.grants import Grant, GrantStore
from csp_bot.persistence import InMemoryStateStore

ALL_VERBS = ["read", "post", "stage", "approve", "edit:own", "delete:own", "edit:any", "delete:any", "admin"]


def _store(*grants: Grant, links: dict[str, str] | None = None, **kwargs) -> GrantStore:
    return GrantStore(list(grants), links or {}, **kwargs)


def _admin(rooms: list[str], principal_id: str = "lead") -> tuple[Grant, Principal]:
    return Grant(subjects=[principal_id], verbs=["admin"], rooms=rooms), Principal(id=principal_id)


def test_room_patterns():
    grants = _store(
        Grant(subjects=["a"], verbs=["post"], rooms=["symphony:ops-alerts"]),
        Grant(subjects=["b"], verbs=["post"], rooms=["symphony:*"]),
        Grant(subjects=["c"], verbs=["post"], rooms=["*"]),
        Grant(subjects=["d"], verbs=["post"], rooms=["symphony:team-*"]),
    )
    assert grants.allows({"a"}, "post", "symphony", "ops-alerts")
    assert not grants.allows({"a"}, "post", "symphony", "S1")
    assert not grants.allows({"a"}, "post", "slack", "ops-alerts")
    assert grants.allows({"b"}, "post", "symphony", "S9")
    assert not grants.allows({"b"}, "post", "slack", "C1")
    assert grants.allows({"c"}, "post", "discord", "123")
    assert grants.allows({"d"}, "post", "symphony", "team-ops")
    assert not grants.allows({"d"}, "post", "symphony", "S4")


def test_subjects():
    grants = _store(links={"svc": "tim"})
    assert grants.subjects_for(Principal(id="svc", groups=["ops"])) == {"svc", "group:ops", "identity:tim"}
    assert grants.subjects_for(Principal(id="other")) == {"other"}


def test_group_and_identity_subjects_are_granted():
    grants = _store(
        Grant(subjects=["group:ops"], verbs=["post"], rooms=["slack:ops"]),
        Grant(subjects=["identity:tim"], verbs=["read"], rooms=["*"]),
        links={"svc": "tim"},
    )
    subjects = grants.subjects_for(Principal(id="svc", groups=["ops"]))
    assert grants.allows(subjects, "post", "slack", "ops")
    assert grants.allows(subjects, "read", "discord", "1")
    assert not grants.allows({"svc"}, "post", "slack", "ops")


def test_verb_implications():
    grants = _store(
        Grant(subjects=["admin"], verbs=["admin"], rooms=["*"]),
        Grant(subjects=["editor"], verbs=["edit:any", "delete:any"], rooms=["*"]),
        Grant(subjects=["poster"], verbs=["post"], rooms=["*"]),
    )
    for verb in ALL_VERBS:
        assert grants.allows({"admin"}, verb, "slack", "C1")
    assert grants.allows({"editor"}, "edit:own", "slack", "C1")
    assert grants.allows({"editor"}, "delete:own", "slack", "C1")
    assert not grants.allows({"poster"}, "stage", "slack", "C1")
    assert not grants.allows({"poster"}, "edit:own", "slack", "C1")


@pytest.mark.parametrize("room", ["ops-alerts", "symphony:", ":ops", "sym*:ops", ""])
def test_invalid_room_pattern_rejected(room):
    with pytest.raises(ValidationError):
        Grant(subjects=["x"], verbs=["post"], rooms=[room])


def test_scoped_admin_grants_within_scope():
    admin_grant, lead = _admin(["symphony:team-*"])
    grants = _store(admin_grant)

    for verbs in (["post"], ["admin"]):
        added = grants.add(Grant(subjects=["anyone"], verbs=verbs, rooms=["symphony:team-ops"]), by=lead)
        assert added in grants.grants()

    for rooms in (["symphony:*"], ["*"], ["slack:team-ops"], ["symphony:team-ops", "symphony:dev"]):
        with pytest.raises(PermissionError):
            grants.add(Grant(subjects=["anyone"], verbs=["post"], rooms=rooms), by=lead)

    # Equal patterns are within scope, including a glob
    grants.add(Grant(subjects=["anyone"], verbs=["read"], rooms=["symphony:team-*"]), by=lead)


def test_non_admin_cannot_grant():
    grants = _store(Grant(subjects=["poster"], verbs=["post"], rooms=["*"]))
    with pytest.raises(PermissionError):
        grants.add(Grant(subjects=["poster"], verbs=["post"], rooms=["slack:ops"]), by=Principal(id="poster"))


def test_only_global_admin_links():
    scoped_grant, scoped = _admin(["symphony:*"], "scoped")
    global_grant, root = _admin(["*"], "root")
    grants = _store(scoped_grant, global_grant)

    with pytest.raises(PermissionError):
        grants.link("svc", "tim", by=scoped)
    assert grants.principal_for_identity("tim") is None

    grants.link("svc", "tim", by=root)
    assert grants.principal_for_identity("tim") == "svc"
    assert "identity:tim" in grants.subjects_for(Principal(id="svc"))


def test_runtime_grants_persist():
    admin_grant, root = _admin(["*"], "root")
    state = InMemoryStateStore()
    grants = _store(admin_grant, store=state)
    added = grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["slack:ops"]), by=root)
    grants.link("svc", "tim", by=root)

    reloaded = _store(admin_grant, store=state)
    assert added in reloaded.grants()
    assert reloaded.principal_for_identity("tim") == "svc"

    with pytest.raises(PermissionError):
        reloaded.remove(admin_grant.id, by=root)
    reloaded.remove(added.id, by=root)
    assert added not in _store(admin_grant, store=state).grants()


def test_scoped_admin_cannot_remove_wider_grant():
    scoped_grant, scoped = _admin(["symphony:team-*"], "scoped")
    global_grant, root = _admin(["*"], "root")
    grants = _store(scoped_grant, global_grant)
    wide = grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:*"]), by=root)
    with pytest.raises(PermissionError):
        grants.remove(wide.id, by=scoped)


def test_grant_changes_are_audited():
    admin_grant, root = _admin(["*"], "root")
    audit = AuditLog()
    grants = _store(admin_grant, audit=audit)

    added = grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["slack:ops"]), by=root)
    grants.remove(added.id, by=root)
    grants.link("svc", "tim", by=root)
    with pytest.raises(PermissionError):
        grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["slack:ops"]), by=Principal(id="svc"))
    audit.flush()

    assert [(entry.action, entry.principal, entry.allowed) for entry in audit.entries()] == [
        ("grant", "root", True),
        ("revoke", "root", True),
        ("link", "root", True),
        ("grant", "svc", False),
    ]
    assert audit.entries()[0].ref == added.id


def test_resolved_name_matches_id():
    grants = _store(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:ops-alerts", "symphony:team-*", "*"]))
    asked = []

    def resolver(backend, room):
        asked.append((backend, room))
        return "S1"

    grants.resolve(resolver)
    assert asked == [("symphony", "ops-alerts")]
    restricted = _store(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:ops-alerts"]))
    assert not restricted.allows({"svc"}, "post", "symphony", "S1")
    restricted.resolve(lambda backend, room: "S1")
    assert restricted.allows({"svc"}, "post", "symphony", "S1")
    assert not restricted.allows({"svc"}, "post", "symphony", "S2")


def test_only_the_channel_id_matches():
    grants = _store(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:ops"]))
    grants.resolve(lambda backend, room: "S-OPS")
    assert grants.allows({"svc"}, "post", "symphony", "S-OPS")
    assert not grants.allows({"svc"}, "post", "symphony", "S-SECRET")
    assert not grants.allows({"svc"}, "post", "symphony", "")


def test_add_refuses_an_existing_grant_id():
    lead_grant, lead = _admin(["symphony:team-*"])
    root_grant, root = _admin(["*"], principal_id="root")
    fixed = Grant(id="cfg", subjects=["x"], verbs=["post"], rooms=["symphony:team-a"])
    grants = _store(lead_grant, root_grant, fixed)
    wide = grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:*"]), by=root)
    with pytest.raises(ValueError):
        grants.add(Grant(id=wide.id, subjects=["svc"], verbs=["post"], rooms=["symphony:team-a"]), by=lead)
    with pytest.raises(ValueError):
        grants.add(Grant(id="cfg", subjects=["svc"], verbs=["post"], rooms=["symphony:team-a"]), by=lead)
    assert wide in grants.grants()
    assert grants.allows({"svc"}, "post", "symphony", "S1")


def test_grant_added_after_startup_matches_by_resolved_id():
    root_grant, root = _admin(["*"], principal_id="root")
    grants = _store(root_grant)
    grants.resolve(lambda backend, room: "C9" if room == "ops" else None)
    grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["slack:ops"]), by=root)
    assert _eventually(lambda: grants.allows({"svc"}, "post", "slack", "C9"))
    assert not grants.allows({"svc"}, "post", "slack", "C8")


def _eventually(check, seconds: float = 2.0) -> bool:
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def test_adding_a_grant_does_not_wait_for_room_resolution():
    root_grant, root = _admin(["*"], principal_id="root")
    grants = _store(root_grant)
    release = threading.Event()

    def resolver(backend, room):
        release.wait(5)
        return "C9" if room == "ops" else None

    grants.resolve(resolver)
    started = time.monotonic()
    grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["slack:ops"]), by=root)
    assert time.monotonic() - started < 1
    release.set()
    assert _eventually(lambda: grants.allows({"svc"}, "post", "slack", "C9"))


def test_admin_scoped_by_room_name_administers_that_rooms_id():
    lead_grant, lead = _admin(["slack:ops"])
    grants = _store(lead_grant)
    grants.resolve(lambda backend, room: "C9" if room == "ops" else None)
    assert grants.within_scope(["slack:C9"], lead)
    assert not grants.within_scope(["slack:C8"], lead)
    grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["slack:C9"]), by=lead)

    by_id_grant, by_id = _admin(["slack:C9"])
    by_id_grants = _store(by_id_grant, Grant(subjects=["ops-team"], verbs=["read"], rooms=["slack:ops"]))
    by_id_grants.resolve(lambda backend, room: "C9" if room == "ops" else None)
    assert by_id_grants.within_scope(["slack:ops"], by_id)


def test_grants_covering_lists_matching_grants():
    everywhere = Grant(subjects=["a"], verbs=["read"], rooms=["*"])
    all_slack = Grant(subjects=["b"], verbs=["read"], rooms=["slack:*"])
    one_room = Grant(subjects=["c"], verbs=["read"], rooms=["slack:C1"])
    discord = Grant(subjects=["d"], verbs=["read"], rooms=["discord:*"])
    other = Grant(subjects=["e"], verbs=["read"], rooms=["slack:C2"])
    grants = _store(everywhere, all_slack, one_room, discord, other)
    assert grants.grants_covering("slack", "C1") == [everywhere, all_slack, one_room]


def test_unlink_needs_global_admin_and_is_audited():
    audit = AuditLog()
    grant, lead = _admin(["slack:*"])
    grants = _store(Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]), grant, audit=audit)
    tim = Principal(id="tim")
    grants.link("svc", "alice", by=tim)
    with pytest.raises(PermissionError):
        grants.unlink("svc", by=lead)
    grants.unlink("svc", by=tim)
    assert "identity:alice" not in grants.subjects_for(Principal(id="svc"))
    audit.flush()
    assert ("link", "tim", "unlink svc") in [(entry.action, entry.principal, entry.detail) for entry in audit.entries()]


def test_unlink_refuses_config_links():
    grants = _store(Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]), links={"svc": "alice"})
    with pytest.raises(PermissionError):
        grants.unlink("svc", by=Principal(id="tim"))


def test_forget_principal_cleans_runtime_grants_and_link():
    state = InMemoryStateStore()
    fixed = Grant(subjects=["gone", "other"], verbs=["read"], rooms=["*"])
    grants = _store(Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]), fixed, store=state)
    tim = Principal(id="tim")
    alone = grants.add(Grant(subjects=["gone"], verbs=["post"], rooms=["slack:ops"]), by=tim)
    shared = grants.add(Grant(subjects=["gone", "keep"], verbs=["post"], rooms=["slack:ops"]), by=tim)
    grants.link("gone", "someone", by=tim)
    assert grants.forget_principal("gone", by=tim) == [fixed.id]
    ids = {grant.id: grant for grant in grants.grants()}
    assert alone.id not in ids
    assert ids[shared.id].subjects == ["keep"]
    assert grants.subjects_for(Principal(id="gone")) == {"gone"}
    reloaded = _store(Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]), fixed, store=state)
    assert {grant.id: grant.subjects for grant in reloaded.grants()}[shared.id] == ["keep"]
    assert alone.id not in {grant.id for grant in reloaded.grants()}


def test_forget_principal_needs_global_admin():
    grant, lead = _admin(["slack:*"])
    with pytest.raises(PermissionError):
        _store(grant).forget_principal("svc", by=lead)


def test_within_scope_and_grants_naming():
    grant, lead = _admin(["slack:team-*"])
    grants = _store(grant, Grant(subjects=["svc", "group:ops"], verbs=["post"], rooms=["slack:team-a"]))
    assert grants.within_scope(["slack:team-a"], lead)
    assert not grants.within_scope(["slack:general"], lead)
    assert not grants.within_scope(["*"], lead)
    assert [g.subjects for g in grants.grants_naming("svc")] == [["svc", "group:ops"]]
    assert grants.grants_naming("nobody") == []


def test_legacy_verbs_map_to_actions():
    grant = Grant(subjects=["svc"], verbs=["post", "admin"], rooms=["*"])
    assert grant.actions == ["room.post", "admin"]
    assert grant.verbs == ["post", "admin"]
    assert grant.effect == "allow"


def test_legacy_verbs_round_trip():
    grant = Grant.model_validate({"id": "g", "subjects": ["s"], "verbs": ["read"], "rooms": ["*"]})
    dumped = grant.model_dump(mode="json")
    assert dumped["actions"] == ["room.read"]
    assert Grant.model_validate(dumped) == grant


def test_verbs_and_actions_together_rejected():
    with pytest.raises(ValidationError, match="g1"):
        Grant(id="g1", subjects=["s"], verbs=["read"], actions=["room.read"])


def test_rooms_default_star():
    assert Grant(subjects=["*"], actions=["bot.use"]).rooms == ["*"]


@pytest.mark.parametrize(
    "selector",
    ["room.post", "admin", "bot.use", "bot.admin", "command.ask.run", "command.ask.admin", "command.*.run", "room.*", "tier:read"],
)
def test_valid_selectors(selector):
    assert Grant(subjects=["*"], actions=[selector]).actions == [selector]


@pytest.mark.parametrize("selector", ["room.fly", "tier:root", "post", "command.ask", "nope.x"])
def test_invalid_selectors(selector):
    with pytest.raises(ValidationError):
        Grant(subjects=["*"], actions=[selector])


@pytest.mark.parametrize("subject", ["svc", "group:eng", "identity:alice", "slack:U1", "slack:*", "*", "access:slack"])
def test_valid_subjects(subject):
    assert Grant(subjects=[subject], actions=["bot.use"]).subjects == [subject]


@pytest.mark.parametrize("subject", ["group:", "slack:", ":U1", "access:*"])
def test_invalid_subjects(subject):
    with pytest.raises(ValidationError):
        Grant(subjects=[subject], actions=["bot.use"])


@pytest.mark.parametrize("selector", ["admin", "bot.admin", "command.ask.admin", "command.*.admin", "tier:admin"])
def test_deny_admin_rejected(selector):
    with pytest.raises(ValidationError, match="admins are exempt from deny"):
        Grant(effect="deny", subjects=["*"], actions=[selector])


def _allow(subjects, actions, rooms=("*",), effect="allow"):
    return Grant(subjects=list(subjects), actions=list(actions), rooms=list(rooms), effect=effect)


def test_deny_beats_allow():
    grants = _store(_allow(["*"], ["command.ask.run"]), _allow(["slack:U1"], ["command.ask.run"], effect="deny"))
    assert not grants.allows({"slack:U1", "*"}, "command.ask.run", "slack", "C1")
    assert grants.allows({"slack:U2", "*"}, "command.ask.run", "slack", "C1")


def test_admin_exempt_from_deny():
    grants = _store(
        _allow(["*"], ["command.ask.run"]),
        _allow(["slack:U1"], ["command.ask.run"], effect="deny"),
        _allow(["slack:U1"], ["command.ask.admin"]),
    )
    assert grants.allows({"slack:U1", "*"}, "command.ask.run", "slack", "C1")


def test_bot_admin_implies_commands_and_bot_use():
    grants = _store(_allow(["a"], ["bot.admin"]))
    assert grants.allows({"a"}, "command.ask.run", "slack", "C1")
    assert grants.allows({"a"}, "command.ask.admin", "slack", "C1")
    assert grants.allows({"a"}, "bot.use", "slack", "C1")


def test_command_admin_implies_bot_use():
    grants = _store(_allow(["a"], ["command.ask.admin"]))
    assert grants.allows({"a"}, "bot.use", "slack", "C1")
    assert not grants.allows({"a"}, "command.other.run", "slack", "C1")


def test_room_admin_not_bot_admin():
    grants = _store(_allow(["a"], ["admin"]))
    assert grants.allows({"a"}, "room.post", "slack", "C1")
    assert not grants.allows({"a"}, "bot.use", "slack", "C1")
    assert not grants.allows({"a"}, "command.x.run", "slack", "C1")


def test_bot_admin_not_room_admin():
    grants = _store(_allow(["a"], ["bot.admin"]))
    assert not grants.allows({"a"}, "room.post", "slack", "C1")
    assert not grants.within_scope(["*"], Principal(id="a"))


def test_edit_any_implies_own():
    grants = _store(_allow(["a"], ["room.edit:any"]))
    assert grants.allows({"a"}, "room.edit:own", "slack", "C1")


def test_glob_selector():
    grants = _store(_allow(["a"], ["command.*.run"]))
    assert grants.allows({"a"}, "command.ask.run", "slack", "C1")
    assert not grants.allows({"a"}, "command.ask.admin", "slack", "C1")


def test_tier_selector():
    grants = _store(_allow(["a"], ["tier:read"]))
    grants.set_command_tiers({"ask": "read", "deploy": "write"})
    assert grants.allows({"a"}, "command.ask.run", "slack", "C1")
    assert grants.allows({"a"}, "room.read", "slack", "C1")
    assert not grants.allows({"a"}, "command.deploy.run", "slack", "C1")
    assert not grants.allows({"a"}, "room.post", "slack", "C1")


def test_command_grant_room_scoped():
    grants = _store(_allow(["*"], ["command.ask.run"], rooms=["slack:C1*"]))
    assert grants.allows({"*"}, "command.ask.run", "slack", "C12")
    assert not grants.allows({"*"}, "command.ask.run", "slack", "D9")


def test_derived_grants_evaluated_but_not_listed_or_removable():
    grants = _store()
    derived = _allow(["*"], ["bot.use"])
    grants.set_derived([derived])
    assert grants.allows({"*"}, "bot.use", "slack", "C1")
    assert derived not in grants.grants()
    assert grants.is_configured(derived.id)
    with pytest.raises(PermissionError, match="/perms"):
        grants.remove(derived.id, by=Principal(id="x"))
    grants.set_derived([])
    assert not grants.allows({"*"}, "bot.use", "slack", "C1")


def test_deny_ignored_for_delegation():
    grants = _store(_allow(["lead"], ["admin"]), _allow(["lead"], ["room.post"], effect="deny"))
    assert grants.within_scope(["*"], Principal(id="lead"))
    assert not _store(Grant(subjects=["lead"], actions=["room.post"], effect="deny")).within_scope(["*"], Principal(id="lead"))


def test_subjects_for_account():
    grants = _store()
    assert grants.subjects_for_account("slack", "U1", "alice", True) == {"slack:U1", "slack:*", "*", "identity:alice", "access:slack"}
    assert grants.subjects_for_account("slack", "U1", None, False) == {"slack:U1", "slack:*", "*"}
    assert grants.subjects_for_account("slack", "", "alice", True) == set()
