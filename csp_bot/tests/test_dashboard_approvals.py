"""The dashboard's approvals route."""

import socket
import time

import pytest
from csp_gateway import MountPrincipalMiddleware, MountRestRoutes
from csp_gateway.server.middleware.principals import ApiKey, Principal, PrincipalStore
from fastapi.testclient import TestClient

from csp_bot import Bot, BotAuthorizer, BotConfig, BotDashboard, CspBotGateway, GatewayChannels, GatewaySettings, Grant


def _port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


@pytest.fixture
def client():
    grants = [
        Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]),
        Grant(subjects=["lead"], verbs=["admin"], rooms=["slack:team-*"]),
        Grant(subjects=["svc"], verbs=["stage", "approve"], rooms=["slack:team-a"]),
    ]
    bot = Bot(config=BotConfig(allow_send_messages=True, grants=grants))
    store = PrincipalStore(
        principals=[Principal(id="tim"), Principal(id="lead"), Principal(id="svc", kind="service")],
        api_keys=[ApiKey(principal_id=name, token=f"{name}-key") for name in ("tim", "lead", "svc")],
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


def _stage(client, who: str, room: str, content: str = "hi") -> str:
    response = client.post(f"/api/v1/stage/messages_out?token={who}-key", json={"content": content, "channel": {"id": room}, "backend": "slack"})
    assert response.status_code == 200, response.text
    (staging_id,) = response.json()
    return staging_id


def _approvals(client, who: str) -> dict[str, dict]:
    return {item["staging_id"]: item for item in client.get(f"/api/v1/bot/approvals?token={who}-key").json()["approvals"]}


def test_approvals_scoped_to_approve_grant(client):
    team = _stage(client, "tim", "team-a", "<b>deploy</b>")
    general = _stage(client, "tim", "general")
    assert set(_approvals(client, "tim")) == {team, general}
    assert set(_approvals(client, "lead")) == {team}
    item = _approvals(client, "svc")[team]
    assert set(_approvals(client, "svc")) == {team}
    assert item["submitter"] == "tim" and item["backend"] == "slack" and item["room"] == "team-a"
    assert item["content"] == "<b>deploy</b>" and item["can_approve"]
    assert item["preview"]


def test_approval_preview_shows_attachments(client):
    response = client.post(
        "/api/v1/stage/messages_out?token=tim-key",
        json={
            "content": "*ship*",
            "channel": {"id": "team-a"},
            "backend": "slack",
            "attachments": [{"filename": "notes.txt", "url": "https://e.com/n.txt"}],
        },
    )
    assert response.status_code == 200, response.text
    (staging_id,) = response.json()
    preview = _approvals(client, "tim")[staging_id]["preview"]
    assert "<strong>ship</strong>" in preview
    assert '<div class="chatom-attachment">' in preview and "notes.txt" in preview


def test_approval_preview_uses_the_routed_backend(client):
    # The bot routes by metadata["backend"] first, so the preview must render that backend's markup
    response = client.post(
        "/api/v1/stage/messages_out?token=tim-key",
        json={"content": "<b>x</b> *y*", "channel": {"id": "team-a"}, "backend": "slack", "metadata": {"backend": "symphony"}},
    )
    assert response.status_code == 200, response.text
    (staging_id,) = response.json()
    item = _approvals(client, "tim")[staging_id]
    assert item["backend"] == "symphony"
    assert "<strong>x</strong> *y*" in item["preview"]


def test_own_staged_message_listed_but_not_approvable(client):
    own = _stage(client, "svc", "team-a")
    item = _approvals(client, "svc")[own]
    assert item["submitter"] == "svc"
    assert not item["can_approve"]
    assert client.patch(f"/api/v1/stage/messages_out?id={own}&token=svc-key").status_code == 403
    assert _approvals(client, "lead")[own]["can_approve"]


def test_staged_time_is_reported(client):
    staged = _stage(client, "tim", "team-a")
    deadline = time.monotonic() + 5
    while not _approvals(client, "tim")[staged]["staged_at"] and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _approvals(client, "tim")[staged]["staged_at"]
