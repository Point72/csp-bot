"""Room grants applied to csp-bot's webhook send and stage routes."""

import socket
import time

import pytest
from chatom import Channel, LinkedIdentity, Message, User
from csp_gateway import MountPrincipalMiddleware, MountRestRoutes
from csp_gateway.server.middleware.principals import ApiKey, Principal, PrincipalStore
from fastapi.testclient import TestClient

from csp_bot import Bot, BotAuthorizer, BotCommand, BotConfig, CspBotGateway, GatewayChannels, GatewaySettings, Grant
from csp_bot.structs import CommandVariant

TIM = Principal(id="tim")


def _port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        return s.getsockname()[1]


def _message(room: str) -> dict:
    return {"content": "hi", "channel": {"id": room}, "backend": "symphony"}


def _gateway(bot: Bot, with_principals: bool = True) -> CspBotGateway:
    modules = [bot, MountRestRoutes(force_mount_all=True)]
    if with_principals:
        store = PrincipalStore(
            principals=[TIM, Principal(id="svc", kind="service")],
            api_keys=[ApiKey(principal_id="tim", token="tim-key"), ApiKey(principal_id="svc", token="svc-key")],
        )
        modules.append(MountPrincipalMiddleware(store=store, authorizer=BotAuthorizer()))
    return CspBotGateway(modules=modules, channels=GatewayChannels(), settings=GatewaySettings(PORT=_port()))


def _client(gateway: CspBotGateway):
    gateway.start(rest=True, _in_test=True)
    try:
        yield TestClient(gateway.web_app.get_fastapi())
    finally:
        gateway.stop()


@pytest.fixture
def bot() -> Bot:
    grants = [Grant(subjects=["tim"], verbs=["admin"], rooms=["*"]), Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:ops"])]
    return Bot(config=BotConfig(allow_send_messages=True, grants=grants))


@pytest.fixture
def client(bot):
    yield from _client(_gateway(bot))


def _wait_for(condition, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError("condition not met")


def _audited(bot: Bot) -> list[tuple[str, str, str, bool]]:
    bot.audit.flush()
    return [(entry.action, entry.principal, entry.ref, entry.allowed) for entry in bot.audit.entries()]


def _stage(client: TestClient, bot: Bot) -> str:
    bot.grants.add(Grant(subjects=["svc"], verbs=["stage", "approve"], rooms=["symphony:ops"]), by=TIM)
    response = client.post("/api/v1/stage/messages_out?token=svc-key", json=_message("ops"))
    assert response.status_code == 200, response.text
    (staging_id,) = response.json()
    return staging_id


def test_send_outside_grant_is_403(client):
    refused = client.post("/api/v1/send/messages_out?token=svc-key", json=_message("dev"))
    assert refused.status_code == 403
    assert refused.json()["detail"] == "svc may not post to symphony:dev"
    allowed = client.post("/api/v1/send/messages_out?token=svc-key", json=_message("ops"))
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()[0]["metadata"] == {"owner": "svc", "source": "api"}


def test_stage_and_release_are_audited(client, bot):
    staging_id = _stage(client, bot)
    assert client.patch(f"/api/v1/stage/messages_out?id={staging_id}&token=tim-key").status_code == 200

    _wait_for(lambda: ("release", "tim", staging_id, True) in _audited(bot))
    assert ("stage", "svc", staging_id, True) in _audited(bot)


def test_self_release_refused_without_admin(client, bot):
    staging_id = _stage(client, bot)
    assert client.patch(f"/api/v1/stage/messages_out?id={staging_id}&token=svc-key").status_code == 403
    assert client.put(f"/api/v1/stage/messages_out?id={staging_id}&token=tim-key").json()[staging_id]


def test_command_output_is_owned_by_linked_principal():
    bot = Bot(config=BotConfig(identities={"tim": LinkedIdentity.model_validate({"refs": ["slack:U1"]})}, principal_links={"tim": "tim"}))
    command = BotCommand.model_validate(
        {
            "command": "echo",
            "args": (),
            "source": User(id="U1"),
            "targets": (),
            "channel_id": "C1",
            "channel_name": "",
            "backend": "slack",
            "variant": CommandVariant.REPLY,
            "message": Message(content="/echo", channel=Channel(id="C1")),
            "delay": None,
            "schedule": "",
            "times_run": 0,
        }
    )
    reply = Message(content="hi", channel=Channel(id="C1"), metadata={})
    bot._annotate_reply(reply, command)
    assert reply.metadata["owner"] == "tim"
    assert reply.metadata["source"] == "command"
    assert reply.metadata["requested_by"] == "U1"

    stranger = command.model_copy(update={"source": User(id="U2")})
    unlinked = Message(content="hi", channel=Channel(id="C1"), metadata={})
    bot._annotate_reply(unlinked, stranger)
    assert "owner" not in unlinked.metadata
    assert unlinked.metadata["source"] == "command"


def test_linked_identity_must_exist():
    with pytest.raises(ValueError):
        BotConfig(principal_links={"tim": "nobody"})


def test_without_principal_middleware_nothing_changes(bot):
    for client in _client(_gateway(bot, with_principals=False)):
        response = client.post("/api/v1/send/messages_out", json=_message("dev"))
        assert response.status_code == 200, response.text


def test_grant_room_names_resolve_only_on_an_exact_match(monkeypatch):
    found = {"ops": Channel(id="S1", name="ops"), "Deploys": Channel(id="S9", name="Deploys-prod")}
    monkeypatch.setattr(Bot, "_resolve_channel", lambda self, room, backend: found.get(room))
    bot = Bot(config=BotConfig(grants=[Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:ops", "symphony:Deploys"])]))
    bot._adapters["symphony"] = object()
    bot._resolve_grant_rooms()
    assert bot.grants.allows({"svc"}, "post", "symphony", "S1")
    assert not bot.grants.allows({"svc"}, "post", "symphony", "S9")


def test_each_staged_message_gets_its_own_area(client, bot):
    first = _stage(client, bot)
    second = client.post("/api/v1/stage/messages_out?token=svc-key", json=_message("ops"))
    assert second.status_code == 200, second.text
    (second_id,) = second.json()
    assert second_id != first
    assert client.patch(f"/api/v1/stage/messages_out?id={first}&token=tim-key").status_code == 200
    staged = client.get("/api/v1/stage/messages_out?token=tim-key").json()
    assert second_id in staged
    assert first not in staged
