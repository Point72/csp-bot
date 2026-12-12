"""The dashboard's audit route."""

import socket
from datetime import UTC, datetime, timedelta

import pytest
from csp_gateway import MountPrincipalMiddleware, MountRestRoutes
from csp_gateway.server.middleware.principals import ApiKey, Principal, PrincipalStore
from fastapi.testclient import TestClient

from csp_bot import Bot, BotAuthorizer, BotConfig, BotDashboard, CspBotGateway, GatewayChannels, GatewaySettings, Grant
from csp_bot.audit import AuditEntry


def _port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


@pytest.fixture
def bot() -> Bot:
    grants = [Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]), Grant(subjects=["lead"], verbs=["admin"], rooms=["slack:team-*"])]
    return Bot(config=BotConfig(grants=grants))


@pytest.fixture
def client(bot):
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
    try:
        yield TestClient(gateway.web_app.get_fastapi())
    finally:
        gateway.stop()


def _entry(principal: str, action: str, room: str, seconds: int) -> AuditEntry:
    return AuditEntry(at=datetime(2026, 12, 8, tzinfo=UTC) + timedelta(seconds=seconds), principal=principal, action=action, room=room)


def _audit(client, who: str, query: str = "") -> dict:
    return client.get(f"/api/v1/bot/audit?token={who}-key{query}").json()


def test_audit_filtered_for_scoped_admin(client, bot):
    bot.audit.append(_entry("svc", "post", "slack:team-a", 1))
    bot.audit.append(_entry("svc", "post", "slack:general", 2))
    bot.audit.append(_entry("tim", "link", "*", 3))
    assert client.post("/api/v1/bot/principals?token=lead-key", json={"id": "svc-a"}).status_code == 200
    bot.audit.flush()
    seen = [(entry["principal"], entry["action"], entry["room"]) for entry in _audit(client, "lead")["entries"]]
    assert ("svc", "post", "slack:team-a") in seen
    assert ("lead", "principal", "*") in seen
    assert ("svc", "post", "slack:general") not in seen
    assert ("tim", "link", "*") not in seen
    assert len(_audit(client, "tim")["entries"]) == 4


def test_audit_newest_first_with_filters(client, bot):
    bot.audit.append(_entry("svc", "post", "slack:team-a", 1))
    bot.audit.append(_entry("svc", "stage", "slack:team-b", 2))
    bot.audit.append(_entry("ops", "post", "slack:team-a", 3))
    bot.audit.flush()
    entries = _audit(client, "tim")["entries"]
    assert [entry["at"] for entry in entries] == sorted((entry["at"] for entry in entries), reverse=True)
    assert [e["principal"] for e in _audit(client, "tim", "&room=slack:team-a")["entries"]] == ["ops", "svc"]
    assert [e["action"] for e in _audit(client, "tim", "&principal=svc")["entries"]] == ["stage", "post"]
    assert [e["room"] for e in _audit(client, "tim", "&action=stage")["entries"]] == ["slack:team-b"]


def test_audit_paging(client, bot):
    for seconds in range(5):
        bot.audit.append(_entry("svc", "post", "slack:team-a", seconds))
    bot.audit.flush()
    first = client.get("/api/v1/bot/audit", params={"token": "tim-key", "limit": 2}).json()
    second = client.get("/api/v1/bot/audit", params={"token": "tim-key", "limit": 2, "before": first["next"]}).json()
    third = client.get("/api/v1/bot/audit", params={"token": "tim-key", "limit": 2, "before": second["next"]}).json()
    keys = [entry["key"] for page in (first, second, third) for entry in page["entries"]]
    assert len(keys) == 5 == len(set(keys))
    assert not third["next"]
    assert client.get("/api/v1/bot/audit?token=tim-key&before=unknown").status_code == 400


def test_audit_search_filters_on_server_and_pages_by_limit(client, bot):
    for seconds in range(3):
        bot.audit.append(_entry("svc", "post", "slack:team-a", seconds))
    bot.audit.append(_entry("ops", "stage", "slack:general", 3))
    bot.audit.flush()

    def search(who: str, **body) -> dict:
        response = client.post(f"/api/v1/bot/audit/search?token={who}-key", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    page = search("tim", limit=2)
    assert [row["at"] for row in page["rows"]] == sorted((row["at"] for row in page["rows"]), reverse=True)
    assert len(page["rows"]) == 2 and page["more"] and page["next_limit"] == 102
    assert all(row["id"] == row["key"] for row in page["rows"])
    assert [row["principal"] for row in search("tim", action="stage")["rows"]] == ["ops"]
    assert len(search("tim", room="slack:team-a", principal="svc")["rows"]) == 3
    assert {row["room"] for row in search("lead")["rows"]} == {"slack:team-a"}
    assert search("tim", action="unknown") == {"rows": [], "empty": True, "more": False, "next_limit": 100}
