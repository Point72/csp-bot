"""What each dashboard page shows each viewer."""

from datetime import UTC, datetime, timedelta

import pytest
from chatom import Account, Channel, Message
from csp_gateway.server.middleware.principals import Principal, PrincipalStore

from csp_bot import Bot, BotConfig, BotDashboard, Grant
from csp_bot.audit import AuditEntry
from csp_bot.dashboard.views import access_view, approvals_view, audit_view, messages_view
from csp_bot.directory import RoomList
from csp_bot.identities import add_account
from csp_bot.persistence import InMemoryStateStore

TIM, LEAD, SVC = {"id": "tim"}, {"id": "lead"}, {"id": "svc"}


class FakeChannels:
    def __init__(self, staged: dict[str, list[Message]]):
        self.staged = staged

    def stage_lookup(self, field: str) -> dict[str, list[Message]]:
        return self.staged


def _staged(room: str, owner: str) -> Message:
    return Message(content="<b>ship</b>", channel=Channel(id=room), backend="slack", metadata={"owner": owner})


@pytest.fixture
def dashboard() -> BotDashboard:
    grants = [
        Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]),
        Grant(subjects=["lead"], verbs=["admin"], rooms=["slack:team-*"]),
        Grant(subjects=["svc"], verbs=["read", "edit:own", "approve", "stage"], rooms=["slack:team-a"]),
    ]
    bot = Bot(config=BotConfig(grants=grants))
    for native, room, owner in (("m1", "team-a", "svc"), ("m2", "team-b", "tim"), ("m3", "general", "tim")):
        channel = Channel(id=room)
        bot._record_sent_message("slack", Message(channel=channel, content=native, metadata={"owner": owner}), Message(id=native, channel=channel))
    store = PrincipalStore(
        principals=[
            Principal(id="tim"),
            Principal(id="lead"),
            Principal(id="svc", kind="service"),
        ]
    )
    store.add_principal(Principal(id="svc-lead", kind="service", attributes={"created_by": "lead"}))
    dashboard = BotDashboard()
    dashboard._bot, dashboard._store, dashboard._grants = bot, store, bot.grants
    dashboard._channels = FakeChannels({"s1": [_staged("team-a", "tim")], "s2": [_staged("general", "tim")], "s3": [_staged("team-a", "svc")]})
    bot.audit.append(AuditEntry(at=_at(1), principal="svc", action="post", room="slack:team-a"))
    bot.audit.append(AuditEntry(at=_at(2), principal="tim", action="link", room="*"))
    bot.audit.flush()
    return dashboard


def _at(seconds: int):
    return datetime(2026, 12, 8, tzinfo=UTC) + timedelta(seconds=seconds)


def test_views_filter_per_viewer(dashboard):
    assert {row.staging_id for row in approvals_view(dashboard, TIM).rows} == {"s1", "s2", "s3"}
    assert {row.staging_id for row in approvals_view(dashboard, LEAD).rows} == {"s1", "s3"}
    assert {row.staging_id for row in approvals_view(dashboard, SVC).rows} == {"s1", "s3"}

    assert {row.id for row in access_view(dashboard, TIM).principals} == {"tim", "lead", "svc", "svc-lead"}
    assert {row.id for row in access_view(dashboard, LEAD).principals} == {"svc-lead"}
    assert access_view(dashboard, SVC).principals == []
    assert access_view(dashboard, TIM).global_admin and not access_view(dashboard, LEAD).global_admin
    assert access_view(dashboard, LEAD).can_create and not access_view(dashboard, SVC).can_create
    assert [room.room for room in access_view(dashboard, LEAD).rooms] == ["slack:team-*", "slack:team-a"]


def test_message_and_audit_views_carry_only_a_revision(dashboard):
    # Their rows come from the search routes, which filter for the caller
    assert messages_view(dashboard, TIM).model_dump() == {"revision": 0}
    assert audit_view(dashboard, SVC).model_dump() == {"revision": 0}
    dashboard.republish()
    assert messages_view(dashboard, SVC).revision == audit_view(dashboard, SVC).revision == 1


def test_access_lists_each_principals_grants_and_how_they_apply(dashboard):
    tim = Principal(id="tim")
    dashboard._store.set_groups("svc-lead", ["ops"])
    dashboard._grants.add(Grant(subjects=["svc-lead"], verbs=["stage"], rooms=["slack:team-a"]), by=tim)
    dashboard._grants.add(Grant(subjects=["group:ops"], verbs=["post"], rooms=["slack:general"]), by=tim)
    dashboard._grants.link("svc-lead", "deploy-bot", by=tim)
    dashboard._grants.add(Grant(subjects=["identity:deploy-bot"], verbs=["read"], rooms=["slack:*"]), by=tim)

    svc_lead = next(row for row in access_view(dashboard, TIM).principals if row.id == "svc-lead")
    assert svc_lead.identity == "deploy-bot"
    assert svc_lead.link_url.endswith("/bot/links/svc-lead")
    assert [(row.verbs, row.rooms, row.via, row.configured) for row in svc_lead.access] == [
        ("stage", "slack:team-a", "", False),
        ("post", "slack:general", "group:ops", False),
        ("read", "slack:*", "identity:deploy-bot", False),
    ]
    svc = next(row for row in access_view(dashboard, TIM).principals if row.id == "svc")
    assert [(row.verbs, row.via, row.configured) for row in svc.access] == [("read, edit:own, approve, stage", "", True)]
    assert svc.identity == ""


def test_access_shows_only_grants_within_the_viewers_scope(dashboard):
    dashboard._grants.add(Grant(subjects=["svc-lead"], verbs=["post"], rooms=["slack:team-b"]), by=Principal(id="tim"))
    dashboard._grants.add(Grant(subjects=["svc-lead"], verbs=["post"], rooms=["slack:general"]), by=Principal(id="tim"))
    (svc_lead,) = access_view(dashboard, LEAD).principals
    assert [row.rooms for row in svc_lead.access] == ["slack:team-b"]


def test_access_groups_grants_by_room(dashboard):
    dashboard._grants.add(Grant(subjects=["svc", "group:ops"], verbs=["post"], rooms=["slack:team-a", "slack:general"]), by=Principal(id="tim"))
    rooms = {room.room: [(row.subjects, row.verbs, row.configured) for row in room.grants] for room in access_view(dashboard, TIM).rooms}
    assert list(rooms) == ["*", "slack:general", "slack:team-*", "slack:team-a"]
    assert rooms["*"] == [("tim", "admin", True)]
    assert rooms["slack:general"] == [("svc, group:ops", "post", False)]
    assert rooms["slack:team-a"] == [("svc", "read, edit:own, approve, stage", True), ("svc, group:ops", "post", False)]


def test_view_recomputes_after_grant_change(dashboard):
    assert {row.staging_id for row in approvals_view(dashboard, LEAD).rows} == {"s1", "s3"}
    dashboard._grants.add(Grant(subjects=["lead"], verbs=["approve"], rooms=["slack:general"]), by=Principal(id="tim"))
    assert {row.staging_id for row in approvals_view(dashboard, LEAD).rows} == {"s1", "s2", "s3"}


def test_removed_principal_sees_empty_view(dashboard):
    dashboard._store.remove_principal("svc-lead")
    identity = {"id": "svc-lead"}
    assert approvals_view(dashboard, identity).rows == []
    assert access_view(dashboard, identity).principals == []


def test_own_staged_card_has_no_approve(dashboard):
    rows = {row.staging_id: row for row in approvals_view(dashboard, SVC).rows}
    assert rows["s1"].can_approve
    assert not rows["s3"].can_approve
    assert rows["s3"].approve_url.endswith("/stage/messages_out?id=s3")


class FakeHandle:
    def __init__(self):
        self.published = []

    def publish(self, value):
        self.published.append(value)


def test_changes_republish_at_most_once_per_interval(dashboard, monkeypatch):
    import time

    from csp_bot.dashboard import module

    monkeypatch.setattr(module, "REPUBLISH_SECONDS", 0.05)
    handle = FakeHandle()
    dashboard._handles = [(handle, messages_view)]
    for _ in range(5):
        dashboard._changed()
    time.sleep(0.2)
    assert len(handle.published) == 1
    assert handle.published[0](SVC).revision == 1
    dashboard._changed()
    time.sleep(0.2)
    assert len(handle.published) == 2


def test_one_publish_reads_the_store_at_most_once_for_every_viewer(dashboard, monkeypatch):
    calls = {"records": 0, "keyed": 0}
    records, keyed = dashboard._bot._sent_messages.records, dashboard._bot.audit.keyed

    def count(name, fn):
        def wrapper():
            calls[name] += 1
            return fn()

        return wrapper

    monkeypatch.setattr(dashboard._bot._sent_messages, "records", count("records", records))
    monkeypatch.setattr(dashboard._bot.audit, "keyed", count("keyed", keyed))
    handles = [(FakeHandle(), view) for view in (messages_view, approvals_view, access_view, audit_view)]
    dashboard._handles = handles
    dashboard.republish()
    for handle, _ in handles:
        for viewer in (TIM, LEAD, SVC):
            handle.published[0](viewer)
    assert calls == {"records": 0, "keyed": 1}


def test_who_lists_principals_groups_and_identities(dashboard):
    tim = Principal(id="tim")
    dashboard._store.set_groups("svc-lead", ["ops", "build"])
    dashboard._bot.set_state_store(InMemoryStateStore())
    dashboard._grants = dashboard._bot.grants
    dashboard._bot.set_state_store(InMemoryStateStore())
    dashboard._grants = dashboard._bot.grants
    add_account(dashboard._bot, "alice", Account(backend="slack", id="U1"), by="tim")
    add_account(dashboard._bot, "alice", Account(backend="zulip", id="7"), by="tim")
    dashboard._grants.link("svc-lead", "alice", by=tim)

    view = access_view(dashboard, TIM)
    assert [row.subject for row in view.who] == ["lead", "svc", "svc-lead", "tim", "group:build", "group:ops", "identity:alice"]
    assert [(row.name, row.accounts_text, row.principal) for row in view.identities] == [("alice", "slack:U1, zulip:7", "svc-lead")]
    assert [(account.backend, account.user_id) for account in view.identities[0].accounts] == [("slack", "U1"), ("zulip", "7")]
    assert next(row for row in view.principals if row.id == "svc-lead").identity_accounts == "slack:U1, zulip:7"
    # Identities are managed by global admins only, so scoped admins see none of them
    scoped = access_view(dashboard, LEAD)
    assert [row.subject for row in scoped.who] == ["svc-lead", "group:build", "group:ops"]
    assert scoped.identities == []
    assert scoped.principals[0].identity == "alice" and scoped.principals[0].identity_accounts == ""


def test_room_names_shown_beside_ids(dashboard):
    dashboard._grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["slack:C1", "slack:*"]), by=Principal(id="tim"))
    rooms = RoomList(rooms=[Channel(id="C1", name="general")], listed=True, truncated=False)
    dashboard._bot._directory_cache["slack"] = (0.0, rooms)

    view = access_view(dashboard, TIM)
    room = next(room for room in view.rooms if room.room == "slack:C1")
    assert (room.name, room.backend) == ("general", "slack")
    every = next(room for room in view.rooms if room.room == "*")
    assert (every.backend, every.name) == ("*", "every room")
    assert room.grants[0].rooms_label == "general (slack:C1), every slack room"
    svc = next(row for row in view.principals if row.id == "svc")
    assert [row.rooms_label for row in svc.access] == ["slack:team-a", "general (slack:C1), every slack room"]


def test_one_publish_reads_identities_and_room_names_once(dashboard, monkeypatch):
    from csp_bot.dashboard import views

    calls = {"identity_rows": 0, "known_room_names": 0}
    for name in calls:
        original = getattr(views, name)

        def counted(bot, *args, name=name, original=original, **kwargs):
            calls[name] += 1
            return original(bot, *args, **kwargs)

        monkeypatch.setattr(views, name, counted)
    handle = FakeHandle()
    dashboard._handles = [(handle, access_view)]
    dashboard.republish()
    for viewer in (TIM, LEAD, SVC):
        handle.published[0](viewer)
    assert calls == {"identity_rows": 1, "known_room_names": 1}


def test_times_read_the_same_everywhere():
    from datetime import timezone

    from csp_bot.dashboard.routes import display_time

    assert display_time(datetime(2026, 12, 8, 1, 2, 3, 456, tzinfo=UTC)) == "2026-12-08 01:02:03"
    assert display_time("2026-12-08T01:02:03.456+00:00") == "2026-12-08 01:02:03"
    assert display_time("2026-12-08T01:02:03.456Z") == "2026-12-08 01:02:03"
    assert display_time(datetime(2026, 12, 8, 6, tzinfo=timezone(timedelta(hours=5)))) == "2026-12-08 01:00:00"
    assert display_time(None) == display_time("") == ""


def test_keys_show_plain_times_and_never(dashboard):
    dashboard._store.create_key("tim", name="laptop")
    (key,) = next(row for row in access_view(dashboard, TIM).principals if row.id == "tim").keys
    assert len(key.created) == len("2026-12-08 01:02:03") and "T" not in key.created
    assert (key.expires, key.last_used) == ("never", "never")


def test_every_room_is_spelled_out(dashboard):
    tim = next(row for row in access_view(dashboard, TIM).principals if row.id == "tim")
    assert tim.access[0].rooms_label == "every room"


def test_approvals_name_rooms_and_show_plain_times(dashboard):
    rooms = RoomList(rooms=[Channel(id="team-a", name="Team A")], listed=True, truncated=False)
    dashboard._bot._directory_cache["slack"] = (0.0, rooms)
    dashboard._bot.audit.append(AuditEntry(at=_at(3), principal="tim", action="stage", room="slack:team-a", ref="s1"))
    dashboard._bot.audit.flush()
    rows = {row.id: row for row in approvals_view(dashboard, TIM).rows}
    assert (rows["s1"].room, rows["s1"].room_name, rows["s1"].staged_time) == ("team-a", "Team A", "2026-12-08 00:00:03")
    assert (rows["s2"].room_name, rows["s2"].staged_time) == ("", "")
    # A name that is only the id is not shown twice
    dashboard._channels.staged["s4"] = [Message(content="x", channel=Channel(id="C9", name="C9"), backend="slack", metadata={"owner": "svc"})]
    assert next(row for row in approvals_view(dashboard, TIM).rows if row.id == "s4").room_name == ""


def test_message_rows_name_rooms_and_mark_cut_text(dashboard):
    from csp_bot.dashboard.routes import message_row

    rooms = RoomList(rooms=[Channel(id="!r", name="ops")], listed=True, truncated=False)
    dashboard._bot._directory_cache["matrix"] = (0.0, rooms)
    channel = Channel(id="!r")
    bot = dashboard._bot
    bot._record_sent_message("matrix", Message(channel=channel, content="word " * 100), Message(id="long", channel=channel))
    record = next(record for record in bot._sent_messages.records() if record.native_id == "long")
    row = message_row(dashboard, Principal(id="tim"), record)
    assert row["room"] == "ops"
    assert row["text"].endswith("…") and len(row["text"]) <= 301
    # A record whose room name is only its id still shows the listed name
    bot._record_sent_message(
        "matrix", Message(channel=Channel(id="!r", name="!r"), content="hi"), Message(id="named", channel=Channel(id="!r", name="!r"))
    )
    named = next(record for record in bot._sent_messages.records() if record.native_id == "named")
    assert message_row(dashboard, Principal(id="tim"), named)["room"] == "ops"


def test_old_previews_cut_at_80_characters_are_marked(dashboard):
    from dataclasses import replace

    from csp_bot.dashboard.routes import message_row

    bot = dashboard._bot
    channel = Channel(id="C1")
    bot._record_sent_message("slack", Message(channel=channel, content="x"), Message(id="old", channel=channel))
    record = next(record for record in bot._sent_messages.records() if record.native_id == "old")
    old = replace(record, content="", preview="a" * 80)
    assert message_row(dashboard, Principal(id="tim"), old)["text"] == "a" * 80 + "…"


def test_audit_rows_show_plain_times_and_room_names(dashboard):
    from csp_bot.dashboard.routes import audit_row

    rooms = RoomList(rooms=[Channel(id="team-a", name="Team A")], listed=True, truncated=False)
    dashboard._bot._directory_cache["slack"] = (0.0, rooms)
    key, entry = next((key, entry) for key, entry in dashboard._bot.audit.keyed() if entry.action == "post")
    row = audit_row(dashboard, key, entry)
    assert (row["time"], row["room_label"], row["room"]) == ("2026-12-08 00:00:01", "Team A (slack:team-a)", "slack:team-a")
    # Changes to principals, keys, links, and identities are not tied to a room
    key, entry = next((key, entry) for key, entry in dashboard._bot.audit.keyed() if entry.action == "link")
    assert audit_row(dashboard, key, entry)["room_label"] == "—"
    grant = AuditEntry(at=_at(5), principal="tim", action="grant", room="*", ref="g1")
    assert audit_row(dashboard, "k", grant)["room_label"] == "every room"


def test_identity_accounts_carry_known_user_names(dashboard, monkeypatch):
    from csp_bot.dashboard import views

    dashboard._bot.set_state_store(InMemoryStateStore())
    dashboard._grants = dashboard._bot.grants
    add_account(dashboard._bot, "alice", Account(backend="slack", id="U1"), by="tim")
    monkeypatch.setattr(views, "known_user_name", lambda bot, backend, user_id: "Alice A" if user_id == "U1" else "")
    (alice,) = access_view(dashboard, TIM).identities
    assert [(row.account, row.name) for row in alice.accounts] == [("slack:U1", "Alice A")]
