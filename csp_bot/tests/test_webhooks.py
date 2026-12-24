"""Webhooks: JSON posted over REST, routed to rooms by rules and given to listeners."""

import hashlib
import hmac
import json
import socket
import time
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from chatom.base import Channel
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
    webhooks = {"alerts": Webhook(rules=rules), "builds": Webhook(), "hooks": Webhook(secret="s3cret")}
    return BotConfig(webhooks=webhooks | kwargs.pop("webhooks", {}), **kwargs)


def _signature(body: bytes, secret: str = "s3cret") -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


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


def test_rule_room_given_by_name_is_looked_up():
    bot = Bot(config=_config())
    bot._adapters = {"symphony": object(), "slack": object()}
    found = {"S1": Channel(id="stream-1", name="S1"), "C1": Channel(id="C7", name="c1-archive")}

    with patch.object(Bot, "_resolve_channel", lambda self, room, backend: found.get(room)):
        bot._resolve_webhook_rooms()
    [message] = bot._run_webhook(_event())
    [resolved] = bot._run_webhook(_event({"status": "resolved"}))

    assert (message.channel.id, message.channel.name) == ("stream-1", "S1")
    # A near match is not the room the rule gave, so the room is taken as a channel id
    assert resolved.channel.id == "C1"


def test_staged_rule_needs_allow_send_messages():
    staged = {"deploys": Webhook(rules=[WebhookRule(room="slack:C1", template="deploy", stage=True)])}
    with pytest.raises(ValueError, match="needs allow_send_messages"):
        _config(webhooks=staged)
    assert _config(webhooks=staged, allow_send_messages=True).webhooks["deploys"].rules[0].stage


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
    staged = {"deploys": Webhook(rules=[WebhookRule(room="slack:C1", template="deploy {status}", stage=True)])}
    bot = Bot(config=_config(grants=grants, webhooks=staged, allow_send_messages=True))
    bot.load_commands([ListenerModel(listener=Collector, webhooks=["alerts", "builds", "hooks"])])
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


def test_signed_route_takes_a_body_signed_with_the_secret(client, bot):
    body = json.dumps(PAYLOAD).encode()

    def post(name: str, signature: str):
        return client.post(f"/bot/webhooks/{name}", content=body, headers={"X-Hub-Signature-256": signature})

    assert post("hooks", f"sha256={_signature(body)}").status_code == 202
    assert post("hooks", _signature(body)).status_code == 202
    assert post("hooks", _signature(body, "another secret")).status_code == 401
    assert post("hooks", "").status_code == 401
    # A webhook without a secret takes no signed request, and its API route still needs a key
    assert post("alerts", _signature(body)).status_code == 404
    assert post("unknown", _signature(body)).status_code == 404
    assert client.post("/api/v1/bot/webhooks/hooks", content=body).status_code in (401, 403)

    deadline = time.monotonic() + 5
    while len(SEEN) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [(event.name, event.principal) for event in SEEN] == [("hooks", "webhook:hooks")] * 2
    bot.audit.flush()
    entries = [(e.principal, e.ref, e.allowed, e.detail) for e in bot.audit.entries() if e.action == "webhook"]
    assert ("webhook:hooks", "hooks", True, "") in entries
    assert ("webhook:hooks", "hooks", False, "the signature does not match") in entries


def test_staged_rule_holds_its_message_for_approval(client, bot):
    assert _post(client, "deploys", "boss-key").status_code == 202

    deadline = time.monotonic() + 5
    while not (areas := bot._channels.stage_lookup("messages_out")) and time.monotonic() < deadline:
        time.sleep(0.05)
    [[held]] = areas.values()
    assert (held.content, held.channel.id, held.metadata["owner"]) == ("deploy firing", "C1", "boss")


def test_route_reports_a_bot_that_is_not_running(client, bot):
    bot._webhooks_in = None
    assert _post(client, "alerts", "svc-key").status_code == 503
