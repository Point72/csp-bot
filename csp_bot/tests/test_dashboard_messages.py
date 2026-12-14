"""The dashboard's message routes."""

import asyncio
import socket
from unittest.mock import AsyncMock, MagicMock

import pytest
from chatom import Channel, Message
from chatom.base.capabilities import BackendCapabilities, Capability
from csp_gateway import MountPrincipalMiddleware, MountRestRoutes
from csp_gateway.server.middleware.principals import ApiKey, Principal, PrincipalStore
from fastapi.testclient import TestClient

from csp_bot import Bot, BotAuthorizer, BotConfig, BotDashboard, CspBotGateway, GatewayChannels, GatewaySettings, Grant


def _port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


def _bot() -> Bot:
    grants = [
        Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]),
        Grant(subjects=["svc"], verbs=["read", "edit:own", "delete:own"], rooms=["slack:C1"]),
    ]
    return Bot(config=BotConfig(grants=grants))


def _seed(bot: Bot) -> dict[str, str]:
    ids = {}
    for name, room, owner in (("svc-c1", "C1", "svc"), ("tim-c1", "C1", "tim"), ("tim-c2", "C2", "tim")):
        channel = Channel(id=room)
        bot._record_sent_message(
            "slack", Message(channel=channel, content=f"full {name} text", metadata={"owner": owner}), Message(id=name, channel=channel)
        )
        ids[name] = next(record.id for record in bot._sent_messages.records() if record.native_id == name)
    return ids


def _start(modules) -> CspBotGateway:
    gateway = CspBotGateway(modules=modules, channels=GatewayChannels(), settings=GatewaySettings(PORT=_port()))
    gateway.start(rest=True, _in_test=True)
    return gateway


@pytest.fixture
def bot() -> Bot:
    return _bot()


@pytest.fixture
def ids(bot) -> dict[str, str]:
    return _seed(bot)


@pytest.fixture
def backend(bot):
    backend = MagicMock()
    backend.capabilities = BackendCapabilities(capabilities=frozenset({Capability.DELETING, Capability.EDITING}))
    backend.delete_message = AsyncMock()
    backend.edit_message = AsyncMock(return_value=Message(id="edited"))
    loop = asyncio.new_event_loop()
    bot._connected_backends["slack"] = (backend, loop)
    yield backend
    loop.close()


@pytest.fixture
def client(bot):
    store = PrincipalStore(
        principals=[Principal(id="tim"), Principal(id="svc", kind="service")],
        api_keys=[ApiKey(principal_id="tim", token="tim-key"), ApiKey(principal_id="svc", token="svc-key")],
    )
    gateway = _start([bot, MountRestRoutes(force_mount_all=True), MountPrincipalMiddleware(store=store, authorizer=BotAuthorizer()), BotDashboard()])
    try:
        yield TestClient(gateway.web_app.get_fastapi())
    finally:
        gateway.stop()


def test_list_filters_by_read(client, ids):
    listed = client.get("/api/v1/bot/messages?token=svc-key").json()
    assert {record["id"] for record in listed["messages"]} == {ids["svc-c1"], ids["tim-c1"]}
    assert all("content" not in record for record in listed["messages"])
    assert len(client.get("/api/v1/bot/messages?token=tim-key").json()["messages"]) == 3


def test_list_filters_and_pages(client, ids):
    page = client.get("/api/v1/bot/messages?token=tim-key&limit=2").json()
    assert len(page["messages"]) == 2 and page["next"]
    rest = client.get(f"/api/v1/bot/messages?token=tim-key&limit=2&before={page['next']}").json()
    assert len(rest["messages"]) == 1 and not rest["next"]
    owned = client.get("/api/v1/bot/messages?token=tim-key&owner=svc").json()["messages"]
    assert [record["id"] for record in owned] == [ids["svc-c1"]]
    room = client.get("/api/v1/bot/messages?token=tim-key&room=C2").json()["messages"]
    assert [record["id"] for record in room] == [ids["tim-c2"]]


def test_get_includes_content(client, ids):
    record = client.get(f"/api/v1/bot/messages/slack/{ids['svc-c1']}?token=svc-key").json()
    assert record["content"] == "full svc-c1 text"
    assert client.get(f"/api/v1/bot/messages/slack/{ids['tim-c2']}?token=svc-key").status_code == 403
    assert client.get("/api/v1/bot/messages/slack/unknown?token=svc-key").status_code == 404


def test_edit_own_allowed_other_refused(client, ids, backend):
    own = client.patch(f"/api/v1/bot/messages/slack/{ids['svc-c1']}?token=svc-key", json={"content": "*new*"})
    assert own.status_code == 200, own.text
    assert own.json()["content"] == "*new*"
    backend.edit_message.assert_awaited_once_with(message="svc-c1", content="*new*", channel=Channel(id="C1"))
    other = client.patch(f"/api/v1/bot/messages/slack/{ids['tim-c1']}?token=svc-key", json={"content": "x"})
    assert other.status_code == 403


def test_edit_without_capability_is_409(client, ids, backend):
    backend.capabilities = BackendCapabilities(capabilities=frozenset())
    assert client.patch(f"/api/v1/bot/messages/slack/{ids['svc-c1']}?token=svc-key", json={"content": "x"}).status_code == 409


def test_edit_the_backend_rejects_is_422_with_its_reason(client, bot, ids, backend):
    # chatom raises ValueError with Symphony's reason for MessageML such as `<removed>` that does not parse
    reason = 'Symphony rejected the message: Failed to parse MessageML: The element type "removed" must be terminated'
    backend.edit_message.side_effect = ValueError(reason)
    response = client.patch(f"/api/v1/bot/messages/slack/{ids['svc-c1']}?token=svc-key", json={"content": "<removed>"})
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == reason
    assert client.get(f"/api/v1/bot/messages/slack/{ids['svc-c1']}?token=svc-key").json()["content"] == "full svc-c1 text"
    bot.audit.flush()
    assert [(e.action, e.allowed, e.detail) for e in bot.audit.entries() if e.ref == ids["svc-c1"]] == [("edit", False, reason)]


def test_edit_the_backend_fails_is_502(client, ids, backend):
    backend.edit_message.side_effect = RuntimeError("Failed to edit message: (500)")
    response = client.patch(f"/api/v1/bot/messages/slack/{ids['svc-c1']}?token=svc-key", json={"content": "x"})
    assert response.status_code == 502
    assert response.json()["detail"] == "Message action failed. Check bot logs for the backend error."


def test_delete_audited(client, bot, ids, backend):
    response = client.delete(f"/api/v1/bot/messages/slack/{ids['tim-c2']}?token=tim-key")
    assert response.status_code == 200, response.text
    assert response.json()["deleted"]
    bot.audit.flush()
    assert ("delete", "tim", "slack:C2", ids["tim-c2"]) in [(e.action, e.principal, e.room, e.ref) for e in bot.audit.entries()]


def test_preview_route(client):
    response = client.post("/api/v1/bot/preview?token=svc-key", json={"backend": "matrix", "content": "<b>x</b><script>y</script>"})
    assert response.json() == {"html": "<strong>x</strong>"}


def test_dashboard_without_principal_middleware_mounts_nothing(bot):
    gateway = _start([bot, MountRestRoutes(force_mount_all=True), BotDashboard()])
    try:
        assert TestClient(gateway.web_app.get_fastapi()).get("/api/v1/bot/messages").status_code == 404
    finally:
        gateway.stop()


def _unrecorded(bot: Bot) -> str:
    """A record from before the catalog kept content: only its short preview is known."""
    channel = Channel(id="C1")
    bot._record_sent_message("slack", Message(channel=channel, metadata={"owner": "svc"}), Message(id="old", channel=channel, content="short"))
    return next(record.id for record in bot._sent_messages.records() if record.native_id == "old")


def test_get_says_content_came_from_catalog(client, ids):
    record = client.get(f"/api/v1/bot/messages/slack/{ids['svc-c1']}?token=svc-key").json()
    assert record["content_source"] == "catalog"


def test_get_loads_unrecorded_content_from_backend(client, bot, backend):
    message_id = _unrecorded(bot)
    backend.fetch_messages = AsyncMock(return_value=[Message(id="old", content="the whole original message")])
    record = client.get(f"/api/v1/bot/messages/slack/{message_id}?token=svc-key").json()
    assert (record["content"], record["content_source"]) == ("the whole original message", "backend")
    assert bot._sent_messages.get(message_id, "slack").content == ""


def test_get_without_content_anywhere(client, bot, backend):
    message_id = _unrecorded(bot)
    backend.fetch_messages = AsyncMock(return_value=[])
    record = client.get(f"/api/v1/bot/messages/slack/{message_id}?token=svc-key").json()
    assert (record["content"], record["content_source"]) == ("", "")


def test_search_filters_on_server_and_pages_by_limit(client, ids):
    def search(token: str, **body):
        response = client.post(f"/api/v1/bot/messages/search?token={token}", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    page = search("tim-key", limit=2)
    assert len(page["rows"]) == 2 and page["more"] and page["next_limit"] == 102
    assert not search("tim-key", limit=3)["more"]
    assert [row["id"] for row in search("tim-key", owner="svc")["rows"]] == [ids["svc-c1"]]
    assert [row["id"] for row in search("tim-key", room="C2", source="")["rows"]] == [ids["tim-c2"]]
    assert search("tim-key", text="TIM-C2")["rows"][0]["id"] == ids["tim-c2"]
    assert search("svc-key", room="C2") == {"rows": [], "empty": True, "more": False, "next_limit": 100}
    assert not page["empty"]


def test_search_rows_say_what_the_viewer_may_do(client, ids):
    rows = {row["id"]: row for row in client.post("/api/v1/bot/messages/search?token=svc-key", json={}).json()["rows"]}
    own, other = rows[ids["svc-c1"]], rows[ids["tim-c1"]]
    assert own["can_edit"] and own["can_delete"] and not own["edit_reason"]
    assert not other["can_edit"] and other["edit_reason"] == "You may not edit this message"
    assert own["url"] == f"/api/v1/bot/messages/slack/{ids['svc-c1']}"
    assert own["text"] == "full svc-c1 text" and own["room"] == "C1"
    assert "content" not in own


def test_search_rows_show_time_to_the_second(client, ids):
    row = client.post("/api/v1/bot/messages/search?token=svc-key", json={}).json()["rows"][0]
    assert row["time"] == row["posted_at"][:19].replace("T", " ")
