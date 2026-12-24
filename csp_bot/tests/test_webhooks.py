"""Webhooks: JSON posted over REST, routed to rooms by rules and given to listeners."""

import socket
import time
from datetime import UTC, datetime

import pytest
from csp_gateway import MountPrincipalMiddleware, MountRestRoutes
from csp_gateway.server.middleware.principals import ApiKey, Principal, PrincipalStore
from fastapi.testclient import TestClient

from csp_bot import (
    Bot,
    BotAuthorizer,
    BotConfig,
    CspBotGateway,
    GatewayChannels,
    GatewaySettings,
    Grant,
    Listener,
    ListenerModel,
    Message,
    Webhook,
    WebhookEvent,
    WebhookRule,
)

PAYLOAD = {"status": "firing", "alerts": [{"labels": {"severity": "critical", "name": "Disk <full>"}}]}


SEEN: list[WebhookEvent] = []


class Collector(Listener):
    name: str = "collector"

    def on_webhook(self, ctx):
        SEEN.append(ctx.webhook)
        return Message(content=f"{ctx.webhook.name} from {ctx.source.id}: {ctx.webhook.payload['status']}", channel_id="C9", backend="slack")


def _event(payload=PAYLOAD, name="alerts") -> WebhookEvent:
    return WebhookEvent(name=name, payload=payload, principal="svc", received_at=datetime.now(UTC))


def _config(**kwargs) -> BotConfig:
    rules = [
        WebhookRule(when={"alerts.0.labels.severity": "crit*"}, room="symphony:S1", template="{status}: {alerts.0.labels.name}\n{missing}"),
        WebhookRule(when={"status": "resolved"}, room="slack:C1", template="resolved"),
    ]
    return BotConfig(webhooks={"alerts": Webhook(rules=rules), "builds": Webhook()}, **kwargs)


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        ({}, True),
        ({"status": "firing"}, True),
        ({"status": "fir*", "alerts.0.labels.severity": "critical"}, True),
        ({"status": "resolved"}, False),
        ({"alerts.1.labels.severity": "*"}, False),
        ({"nothing.here": "*"}, False),
    ],
)
def test_rule_matches_payload_fields(when, expected):
    assert WebhookRule(when=when, room="slack:C1", template="x").matches(PAYLOAD) is expected


def test_rule_room_needs_a_backend_and_channel():
    with pytest.raises(ValueError, match="must be"):
        WebhookRule(room="C1", template="x")


def test_matching_rules_post_escaped_messages_to_their_rooms():
    bot = Bot(config=_config())

    messages = bot._run_webhook(_event())

    assert [(m.channel.id, m.metadata["backend"], m.content) for m in messages] == [("S1", "symphony", "firing: Disk &lt;full&gt;<br/>")]
    assert messages[0].metadata["owner"] == "svc" and messages[0].metadata["webhook"] == "alerts"


def test_listener_receives_only_the_webhooks_it_names():
    bot = Bot(config=_config())
    bot.load_commands([ListenerModel(listener=Collector, webhooks=["build*"])])

    assert [m.content for m in bot._run_webhook(_event(name="builds"))] == ["builds from svc: firing"]
    assert [m.metadata.get("listener") for m in bot._run_webhook(_event())] == [None]


def test_grant_selectors_cover_webhooks():
    assert Grant(subjects=["svc"], actions=["webhook.alerts.send"]).actions == ["webhook.alerts.send"]
    assert Grant(subjects=["svc"], actions=["webhook.*"])
    with pytest.raises(ValueError, match="not a known action"):
        Grant(subjects=["svc"], actions=["webhook.alerts.read"])


def _port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


@pytest.fixture
def bot() -> Bot:
    grants = [
        Grant(subjects=["svc"], actions=["webhook.alerts.send"]),
        Grant(subjects=["writer"], actions=["tier:write"]),
        Grant(subjects=["boss"], actions=["admin"]),
    ]
    SEEN.clear()
    bot = Bot(config=_config(grants=grants))
    bot.load_commands([ListenerModel(listener=Collector, webhooks=["*"])])
    return bot


@pytest.fixture
def client(bot):
    ids = ["svc", "writer", "boss", "nobody"]
    store = PrincipalStore(principals=[Principal(id=i) for i in ids], api_keys=[ApiKey(principal_id=i, token=f"{i}-key") for i in ids])
    gateway = CspBotGateway(
        modules=[bot, MountRestRoutes(force_mount_all=True), MountPrincipalMiddleware(store=store, authorizer=BotAuthorizer())],
        channels=GatewayChannels(),
        settings=GatewaySettings(PORT=_port()),
    )
    gateway.start(rest=True, _in_test=True)
    try:
        yield TestClient(gateway.web_app.get_fastapi())
    finally:
        gateway.stop()


def _post(client, name: str, token: str, **kwargs):
    return client.post(f"/api/v1/bot/webhooks/{name}", headers={"token": token}, **({"json": PAYLOAD} | kwargs))


def test_route_gates_by_grant_and_delivers_to_listeners(client, bot):
    assert _post(client, "alerts", "nobody-key").status_code == 403
    assert _post(client, "builds", "svc-key").status_code == 403
    assert _post(client, "alerts", "svc-key").status_code == 202
    assert _post(client, "builds", "writer-key").status_code == 202
    assert _post(client, "builds", "boss-key").status_code == 202
    assert _post(client, "unknown", "boss-key").status_code == 404
    assert _post(client, "alerts", "svc-key", json=None, content="not json").status_code == 400

    deadline = time.monotonic() + 5
    while len(SEEN) < 3 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [(event.name, event.principal, event.payload) for event in SEEN] == [
        ("alerts", "svc", PAYLOAD),
        ("builds", "writer", PAYLOAD),
        ("builds", "boss", PAYLOAD),
    ]
    bot.audit.flush()
    entries = [(e.principal, e.action, e.ref, e.allowed) for e in bot.audit.entries() if e.action == "webhook"]
    assert ("nobody", "webhook", "alerts", False) in entries and ("svc", "webhook", "alerts", True) in entries


def test_route_reports_a_bot_that_is_not_running(client, bot):
    bot._webhooks_in = None
    assert _post(client, "alerts", "svc-key").status_code == 503
