"""The dashboard's routes for principals, keys, grants, and links."""

import logging
import socket

import pytest
from csp_gateway import MountPrincipalMiddleware, MountRestRoutes
from csp_gateway.server.middleware.principals import ApiKey, Principal, PrincipalStore
from fastapi.testclient import TestClient

from csp_bot import Bot, BotAuthorizer, BotConfig, BotDashboard, CspBotGateway, GatewayChannels, GatewaySettings, Grant

CONFIG_GRANT = Grant(id="config-ghost", subjects=["ghost", "svc-b"], verbs=["admin"], rooms=["*"])


def _port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


@pytest.fixture
def bot() -> Bot:
    grants = [
        Grant(id="config-tim", subjects=["tim"], verbs=["admin"], rooms=["*"]),
        Grant(id="config-lead", subjects=["lead"], verbs=["admin"], rooms=["slack:team-*"]),
        CONFIG_GRANT,
    ]
    return Bot(config=BotConfig(grants=grants))


@pytest.fixture
def store() -> PrincipalStore:
    return PrincipalStore(
        principals=[Principal(id="tim"), Principal(id="lead")],
        api_keys=[ApiKey(principal_id="tim", token="tim-key"), ApiKey(principal_id="lead", token="lead-key")],
    )


@pytest.fixture
def client(bot, store):
    middleware = MountPrincipalMiddleware(store=store, authorizer=BotAuthorizer())
    gateway = CspBotGateway(
        modules=[bot, MountRestRoutes(force_mount_all=True), middleware, BotDashboard()],
        channels=GatewayChannels(),
        settings=GatewaySettings(PORT=_port()),
    )
    gateway.start(rest=True, _in_test=True)
    try:
        yield TestClient(gateway.web_app.get_fastapi())
    finally:
        gateway.stop()


def _as(token: str) -> dict[str, str]:
    return {"token": token}


def _create(client, principal_id: str, token: str = "lead-key") -> str:
    response = client.post("/api/v1/bot/principals", json={"id": principal_id, "name": "Deploys"}, headers=_as(token))
    assert response.status_code == 200, response.text
    response = client.post(f"/api/v1/bot/principals/{principal_id}/keys", json={"name": "ci"}, headers=_as(token))
    assert response.status_code == 200, response.text
    return response.json()["secret"]


def test_lead_creates_service_principal_and_key(client, store):
    secret = _create(client, "svc-a")
    principal = store.get("svc-a")
    assert principal.kind == "service" and principal.attributes["created_by"] == "lead"
    assert client.get("/api/v1/bot/messages", headers=_as(secret)).status_code == 200
    listed = client.get("/api/v1/bot/principals", headers=_as("lead-key")).json()
    assert [p["id"] for p in listed] == ["svc-a"]
    assert listed[0]["created_by"] == "lead"
    assert [key["name"] for key in listed[0]["keys"]] == ["ci"]
    assert {p["id"] for p in client.get("/api/v1/bot/principals", headers=_as("tim-key")).json()} == {"tim", "lead", "svc-a"}


def test_secret_never_returned_again_or_audited(client, bot, caplog):
    caplog.set_level(logging.DEBUG)
    secret = _create(client, "svc-a")
    key_id = client.get("/api/v1/bot/principals", headers=_as("lead-key")).json()[0]["keys"][0]["key_id"]
    rotated = client.post(f"/api/v1/bot/keys/{key_id}/rotate", headers=_as("lead-key")).json()
    assert rotated["secret"] and rotated["key"]["key_id"] != key_id
    listing = client.get("/api/v1/bot/principals", headers=_as("tim-key")).text
    bot.audit.flush()
    audit = repr(bot.audit.entries())
    for value in (secret, rotated["secret"]):
        assert value not in listing
        assert value not in audit
        assert value not in caplog.text
    assert "hash" not in listing
    assert f"create svc-a {key_id}" in audit and f"rotate svc-a {key_id}" in audit


def test_lead_cannot_take_id_named_in_wider_grant(client, bot):
    response = client.post("/api/v1/bot/principals", json={"id": "ghost"}, headers=_as("lead-key"))
    assert response.status_code == 403
    assert "ghost" in response.json()["detail"]
    assert client.post("/api/v1/bot/principals", json={"id": "ghost"}, headers=_as("tim-key")).status_code == 200


def test_existing_principal_is_409(client):
    _create(client, "svc-a")
    assert client.post("/api/v1/bot/principals", json={"id": "svc-a"}, headers=_as("lead-key")).status_code == 409


def test_lead_loses_key_management_after_widening(client):
    _create(client, "svc-a")
    key_id = client.get("/api/v1/bot/principals", headers=_as("lead-key")).json()[0]["keys"][0]["key_id"]
    widened = client.post("/api/v1/bot/grants", json={"subjects": ["svc-a"], "verbs": ["post"], "rooms": ["*"]}, headers=_as("tim-key"))
    assert widened.status_code == 200, widened.text
    assert client.post("/api/v1/bot/principals/svc-a/keys", json={}, headers=_as("lead-key")).status_code == 403
    assert client.post(f"/api/v1/bot/keys/{key_id}/rotate", headers=_as("lead-key")).status_code == 403
    assert client.delete(f"/api/v1/bot/keys/{key_id}", headers=_as("lead-key")).status_code == 403
    assert client.delete(f"/api/v1/bot/keys/{key_id}", headers=_as("tim-key")).status_code == 200


def test_groups_and_links_need_global_admin(client, store, bot):
    _create(client, "svc-a")
    assert client.put("/api/v1/bot/principals/svc-a/groups", json={"groups": ["ops"]}, headers=_as("lead-key")).status_code == 403
    assert client.put("/api/v1/bot/principals/svc-a/groups", json={"groups": ["ops"]}, headers=_as("tim-key")).status_code == 200
    assert store.get("svc-a").groups == ["ops"]
    assert client.put("/api/v1/bot/links/svc-a", json={"identity": "deploys"}, headers=_as("lead-key")).status_code == 403
    assert client.put("/api/v1/bot/links/svc-a", json={"identity": "deploys"}, headers=_as("tim-key")).status_code == 200
    assert bot.grants.links()["svc-a"] == "deploys"
    assert client.delete("/api/v1/bot/links/svc-a", headers=_as("tim-key")).status_code == 200
    assert "svc-a" not in bot.grants.links()


def test_remove_principal_cleans_grants(client, store, bot):
    _create(client, "svc-b", token="tim-key")
    runtime = client.post("/api/v1/bot/grants", json={"subjects": ["svc-b"], "verbs": ["post"], "rooms": ["slack:x"]}, headers=_as("tim-key"))
    assert runtime.status_code == 200
    assert client.delete("/api/v1/bot/principals/svc-b", headers=_as("lead-key")).status_code == 403
    response = client.delete("/api/v1/bot/principals/svc-b", headers=_as("tim-key"))
    assert response.status_code == 200, response.text
    assert response.json()["config_grants"] == [CONFIG_GRANT.id]
    assert store.get("svc-b") is None
    assert runtime.json()["id"] not in {grant.id for grant in bot.grants.grants()}
    assert client.delete("/api/v1/bot/principals/svc-b", headers=_as("tim-key")).status_code == 404


def test_grant_routes_enforce_scope(client):
    added = client.post("/api/v1/bot/grants", json={"subjects": ["svc-a"], "verbs": ["post"], "rooms": ["slack:team-a"]}, headers=_as("lead-key"))
    assert added.status_code == 200, added.text
    assert (
        client.post("/api/v1/bot/grants", json={"subjects": ["svc-a"], "verbs": ["post"], "rooms": ["*"]}, headers=_as("lead-key")).status_code == 403
    )
    visible = {grant["id"]: grant for grant in client.get("/api/v1/bot/grants", headers=_as("lead-key")).json()}
    assert set(visible) == {"config-lead", added.json()["id"]}
    assert visible["config-lead"]["configured"] and not visible[added.json()["id"]]["configured"]
    assert client.delete("/api/v1/bot/grants/config-tim", headers=_as("lead-key")).status_code == 403
    assert client.delete(f"/api/v1/bot/grants/{added.json()['id']}", headers=_as("lead-key")).status_code == 200
    assert client.delete("/api/v1/bot/grants/unknown", headers=_as("tim-key")).status_code == 404


def test_forms_may_send_comma_separated_lists(client, store):
    _create(client, "svc-a", token="tim-key")
    assert client.put("/api/v1/bot/principals/svc-a/groups", json={"groups": "ops, deploy"}, headers=_as("tim-key")).status_code == 200
    assert store.get("svc-a").groups == ["ops", "deploy"]
    added = client.post("/api/v1/bot/grants", json={"subjects": "svc-a", "verbs": "post, read", "rooms": "slack:team-a"}, headers=_as("lead-key"))
    assert added.status_code == 200, added.text
    assert added.json()["verbs"] == ["post", "read"]


def test_invalid_grant_is_rejected_as_unprocessable(client):
    bad_room = client.post("/api/v1/bot/grants", json={"subjects": "svc-a", "verbs": "post", "rooms": "team-a"}, headers=_as("lead-key"))
    bad_verb = client.post("/api/v1/bot/grants", json={"subjects": "svc-a", "verbs": "fly", "rooms": "slack:team-a"}, headers=_as("lead-key"))
    empty = client.post("/api/v1/bot/grants", json={"subjects": "", "verbs": "post", "rooms": "slack:team-a"}, headers=_as("lead-key"))
    assert (bad_room.status_code, bad_verb.status_code, empty.status_code) == (422, 422, 422)


@pytest.mark.parametrize("principal_id", ["group:admins", "identity:slack:U1", "*", "svc*", "", " "])
def test_principal_ids_that_read_as_grant_subjects_are_refused(client, principal_id):
    for token in ("lead-key", "tim-key"):
        response = client.post("/api/v1/bot/principals", json={"id": principal_id}, headers=_as(token))
        assert response.status_code == 422, (token, response.text)
