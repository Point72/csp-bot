"""The dashboard's routes for backends, rooms, lookups, and identities."""

import asyncio
import socket
import threading

import pytest
from chatom import Channel, ChannelType, LinkedIdentity, Message, User
from csp_gateway import MountPrincipalMiddleware, MountRestRoutes
from csp_gateway.server.middleware.principals import ApiKey, Principal, PrincipalStore
from fastapi.testclient import TestClient

from csp_bot import Bot, BotAuthorizer, BotConfig, BotDashboard, CspBotGateway, GatewayChannels, GatewaySettings, Grant
from csp_bot.persistence import InMemoryStateStore


class FakeBackend:
    connected = True

    async def list_channels(self):
        return [
            Channel(id="team-a", name="team a", channel_type=ChannelType.PUBLIC),
            Channel(id="general", name="general", channel_type=ChannelType.PUBLIC),
            Channel(id="D1", name="tim", channel_type=ChannelType.DIRECT),
        ]

    async def fetch_user(self, identifier=None, **kwargs):
        ((kind, value),) = kwargs.items()
        return User(id="U1", name="Alice", handle="alice", email="alice@example.com") if (kind, value) == ("name", "Alice") else None

    async def fetch_channel(self, identifier=None, *, id=None, name=None):
        if name == "general":
            return Channel(id="general-2", name="general-2")
        return None


def _port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


@pytest.fixture
def bot() -> Bot:
    grants = [
        Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]),
        Grant(subjects=["lead"], verbs=["admin"], rooms=["slack:team-*"]),
        Grant(id="team-post", subjects=["svc"], verbs=["post"], rooms=["slack:team-a"]),
    ]
    bot = Bot(config=BotConfig(grants=grants, identities={"bob": LinkedIdentity(refs=["slack:U9"])}))
    bot.set_state_store(InMemoryStateStore())
    return bot


@pytest.fixture
def client(bot, loop):
    store = PrincipalStore(
        principals=[Principal(id="tim"), Principal(id="lead")],
        api_keys=[ApiKey(principal_id="tim", token="tim-key"), ApiKey(principal_id="lead", token="lead-key")],
    )
    gateway = CspBotGateway(
        modules=[bot, MountRestRoutes(force_mount_all=True), MountPrincipalMiddleware(store=store, authorizer=BotAuthorizer()), BotDashboard()],
        channels=GatewayChannels(),
        settings=GatewaySettings(PORT=_port()),
    )
    gateway.start(rest=True, _in_test=True)
    bot._adapters["slack"] = object()
    bot._connected_backends["slack"] = (FakeBackend(), loop)
    bot._bot_user_ids["slack"], bot._bot_names["slack"] = "U0BOT", "Bot"
    channel = Channel(id="general", name="general")
    bot._record_sent_message("slack", Message(channel=channel, content="hi"), Message(id="m1", channel=channel))
    try:
        yield TestClient(gateway.web_app.get_fastapi())
    finally:
        gateway.stop()


TIM, LEAD = {"token": "tim-key"}, {"token": "lead-key"}


def test_backends_hide_counts_from_scoped_admins(client):
    (slack,) = client.get("/api/v1/bot/backends", headers=TIM).json()
    assert (slack["name"], slack["bot_id"], slack["bot_name"], slack["connected"], slack["sent"]) == ("slack", "U0BOT", "Bot", True, 1)
    assert slack["last_sent"] is not None
    (scoped,) = client.get("/api/v1/bot/backends", headers=LEAD).json()
    assert scoped["bot_id"] == "U0BOT"
    assert scoped["sent"] is scoped["staged"] is scoped["last_sent"] is scoped["last_received"] is None


def test_rooms_filtered_to_scope(client):
    everything = client.get("/api/v1/bot/backends/slack/rooms", headers=TIM).json()
    assert [room["id"] for room in everything["rooms"]] == ["team-a", "general", "D1"]
    assert everything["listed"] and not everything["truncated"] and everything["error"] == ""
    assert [room["kind"] for room in everything["rooms"]] == ["channel", "channel", "dm"]
    team_a = everything["rooms"][0]
    assert [grant["subjects"] for grant in team_a["grants"]] == ["tim", "lead", "svc"]
    scoped = client.get("/api/v1/bot/backends/slack/rooms", headers=LEAD).json()
    assert [room["id"] for room in scoped["rooms"]] == ["team-a"]
    assert [grant["subjects"] for grant in scoped["rooms"][0]["grants"]] == ["lead", "svc"]


def test_user_lookup_and_identity_routes_need_global_admin(client):
    assert client.post("/api/v1/bot/backends/slack/users/lookup", json={"q": "Alice"}, headers=LEAD).status_code == 403
    assert client.get("/api/v1/bot/identities", headers=LEAD).status_code == 403
    assert (
        client.post("/api/v1/bot/identities/accounts", json={"name": "alice", "backend": "slack", "user_id": "U1"}, headers=LEAD).status_code == 403
    )
    assert (
        client.request(
            "DELETE", "/api/v1/bot/identities/accounts", json={"name": "bob", "backend": "slack", "user_id": "U9"}, headers=LEAD
        ).status_code
        == 403
    )
    found = client.post("/api/v1/bot/backends/slack/users/lookup", json={"q": "Alice"}, headers=TIM).json()
    assert (found["id"], found["name"], found["email"], found["identity"], found["seen_only"]) == ("U1", "Alice", "alice@example.com", "", False)
    assert client.post("/api/v1/bot/backends/slack/users/lookup", json={"q": "Nobody"}, headers=TIM).status_code == 404


def test_room_lookup_404_on_near_match(client):
    response = client.post("/api/v1/bot/backends/slack/rooms/lookup", json={"q": "general"}, headers=TIM)
    assert response.status_code == 404
    assert response.json()["detail"] == "No room named general on slack"


def test_add_and_remove_identity_account(client, bot):
    added = client.post("/api/v1/bot/identities/accounts", json={"name": "alice", "backend": "slack", "user_id": "U1"}, headers=TIM)
    assert added.status_code == 200
    assert added.json()["accounts"] == [{"account": "slack:U1", "configured": False}]
    names = {row["name"]: row for row in client.get("/api/v1/bot/identities", headers=TIM).json()}
    assert set(names) == {"alice", "bob"} and names["bob"]["accounts"] == [{"account": "slack:U9", "configured": True}]
    assert (
        client.request(
            "DELETE", "/api/v1/bot/identities/accounts", json={"name": "alice", "backend": "slack", "user_id": "U1"}, headers=TIM
        ).status_code
        == 200
    )
    assert "alice" not in {row["name"] for row in client.get("/api/v1/bot/identities", headers=TIM).json()}
    bot.audit.flush()
    assert [(entry.action, entry.detail) for entry in bot.audit.entries() if entry.action == "identity"] == [
        ("identity", "add slack:U1"),
        ("identity", "remove slack:U1"),
    ]


def test_removing_config_account_is_409(client):
    response = client.request("DELETE", "/api/v1/bot/identities/accounts", json={"name": "bob", "backend": "slack", "user_id": "U9"}, headers=TIM)
    assert response.status_code == 409


def test_unknown_backend_is_404(client):
    assert client.get("/api/v1/bot/backends/nope/rooms", headers=TIM).status_code == 404
    assert client.post("/api/v1/bot/backends/nope/users/lookup", json={"q": "x"}, headers=TIM).status_code == 404


def test_fresh_room_listing_republishes_so_access_shows_room_names(client, monkeypatch):
    calls = []
    monkeypatch.setattr(BotDashboard, "_changed", lambda self, *_: calls.append(1))
    client.get("/api/v1/bot/backends/slack/rooms", headers=TIM)
    client.get("/api/v1/bot/backends/slack/rooms", headers=TIM)
    assert calls == [1]


def test_identity_names_with_any_characters(client):
    body = {"name": "ops/on-call #1", "backend": "slack", "user_id": "U/1"}
    assert client.post("/api/v1/bot/identities/accounts", json=body, headers=TIM).json()["accounts"] == [
        {"account": "slack:U/1", "configured": False}
    ]
    assert client.request("DELETE", "/api/v1/bot/identities/accounts", json=body, headers=TIM).status_code == 200


def test_adding_an_account_on_an_unknown_backend_is_404(client):
    response = client.post("/api/v1/bot/identities/accounts", json={"name": "alice", "backend": "nope", "user_id": "U1"}, headers=TIM)
    assert (response.status_code, response.json()["detail"]) == (404, "Unknown backend nope")


def test_a_disconnected_backend_answers_at_once(client, bot):
    bot._adapters["zulip"] = object()
    assert client.get("/api/v1/bot/backends/zulip/rooms", headers=TIM).json()["error"] == "zulip is not connected"
    for kind in ("users", "rooms"):
        response = client.post(f"/api/v1/bot/backends/zulip/{kind}/lookup", json={"q": "x"}, headers=TIM)
        assert (response.status_code, response.json()["detail"]) == (409, "zulip is not connected")
    (zulip,) = [row for row in client.get("/api/v1/bot/backends", headers=TIM).json() if row["name"] == "zulip"]
    assert zulip["connected"] is False


def test_telegram_user_miss_explains_who_it_can_find(client, bot, loop):
    bot._adapters["telegram"] = object()
    bot._connected_backends["telegram"] = (FakeBackend(), loop)
    response = client.post("/api/v1/bot/backends/telegram/users/lookup", json={"q": "Nobody"}, headers=TIM)
    assert response.json()["detail"] == "No user matches Nobody on telegram. Telegram only finds users who have messaged the bot."


def test_a_room_without_a_name_is_named_by_its_id(client, bot, loop):
    class Unnamed(FakeBackend):
        async def list_channels(self):
            return [Channel(id="D7", name="", channel_type=ChannelType.DIRECT)]

    bot._connected_backends["slack"] = (Unnamed(), loop)
    bot._directory_cache.clear()
    (room,) = client.get("/api/v1/bot/backends/slack/rooms", headers=TIM).json()["rooms"]
    assert (room["id"], room["name"], room["kind"]) == ("D7", "D7", "dm")


def test_backends_show_plain_times_and_one_at_sign(client, bot):
    bot._bot_handles["slack"] = "@bot:example.org"
    (slack,) = client.get("/api/v1/bot/backends", headers=TIM).json()
    assert slack["handle_label"] == "@bot:example.org"
    assert len(slack["sent_time"]) == len("2026-12-08 01:02:03") and "T" not in slack["sent_time"]
    bot._bot_handles["slack"] = "bot"
    (slack,) = client.get("/api/v1/bot/backends", headers=TIM).json()
    assert slack["handle_label"] == "@bot"


def test_last_sent_falls_back_to_the_newest_recorded_message(client, bot):
    bot._last_sent.pop("slack", None)
    (slack,) = client.get("/api/v1/bot/backends", headers=TIM).json()
    assert slack["sent_time"] and slack["received_time"] == ""
