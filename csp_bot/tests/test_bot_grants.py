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


def _chat_bot(**config) -> Bot:
    from csp_bot.commands.echo import EchoCommandModel

    bot = Bot(config=BotConfig(**config))
    bot.load_commands([EchoCommandModel()])
    return bot


def test_room_scoped_command_grant():
    from csp_bot import Permissions
    from csp_bot.permissions import CommandPermissions

    bot = _chat_bot(
        permissions=Permissions(commands={"echo": CommandPermissions(allowed=["slack:U9"])}),
        grants=[Grant(subjects=["slack:U1"], actions=["command.echo.run"], rooms=["slack:C1"])],
    )
    assert bot._may_run("slack", "U1", "echo", bot._commands["echo"], channel_id="C1")
    assert not bot._may_run("slack", "U1", "echo", bot._commands["echo"], channel_id="C2")
    assert bot._may_run("slack", "U9", "echo", bot._commands["echo"], channel_id="C2")


def test_empty_user_id_refused():
    bot = _chat_bot()
    assert not bot.may("slack", "", "bot.use")
    assert bot.may("slack", "U1", "bot.use")


def test_room_admin_identity_not_bot_admin():
    alice = LinkedIdentity.model_validate({"refs": ["slack:U1"]})
    bot = _chat_bot(identities={"alice": alice}, grants=[Grant(subjects=["identity:alice"], actions=["admin"], rooms=["*"])])
    assert not bot.is_admin("slack", "U1")


def test_perms_change_rebuilds_grants():
    from csp_bot import InMemoryStateStore, Permissions

    bot = _chat_bot()
    bot.set_state_store(InMemoryStateStore())
    assert bot.may("slack", "U1", "command.echo.run")
    bot.save_permissions(Permissions(denied=["slack:U1"]))
    assert not bot.may("slack", "U1", "command.echo.run")


def test_runtime_grants_cannot_give_bot_or_command_actions():
    from csp_bot.grants import GrantStore

    store = GrantStore([Grant(subjects=["ra"], actions=["admin"], rooms=["slack:C1"])], {})
    for actions in (["bot.admin"], ["command.*.admin"], ["command.echo.run"], ["tier:admin"], ["bot.*"]):
        with pytest.raises(PermissionError, match="room actions"):
            store.add(Grant(subjects=["slack:UX"], actions=actions, rooms=["slack:C1"]), by=Principal(id="ra"))
    store.add(Grant(subjects=["svc"], actions=["room.post", "room.*", "admin"], rooms=["slack:C1"]), by=Principal(id="ra"))


def test_help_and_schedule_check_the_room_they_are_sent_in():
    from csp_bot import Permissions
    from csp_bot.commands.help import HelpCommandModel
    from csp_bot.permissions import CommandPermissions

    bot = Bot(
        config=BotConfig(
            permissions=Permissions(commands={"echo": CommandPermissions(allowed=["slack:U9"])}),
            grants=[Grant(subjects=["slack:U1"], actions=["command.echo.run"], rooms=["slack:C1"])],
        )
    )
    from csp_bot.commands.echo import EchoCommandModel

    bot.load_commands([HelpCommandModel(), EchoCommandModel()])

    def listing(channel_id):
        command = BotCommand.model_validate(
            {
                "command": "help",
                "backend": "slack",
                "channel_id": channel_id,
                "channel_name": channel_id,
                "source": User(id="U1"),
                "message": Message(content="/help", channel=Channel(id=channel_id), author=User(id="U1")),
            }
        )
        return bot._execute_command(command)[0].content

    assert "echo" in listing("C1")
    assert "echo" not in listing("C2")


def test_refresh_does_not_install_stale_permissions():
    import threading

    from csp_bot import InMemoryStateStore, Permissions

    bot = _chat_bot()
    bot.set_state_store(InMemoryStateStore())
    real = Bot.permissions
    first = threading.Event()
    other_done = threading.Event()

    def slow_permissions(self):
        stale = real(self)
        if not first.is_set():
            first.set()
            other = threading.Thread(
                target=lambda: (self.save_permissions(Permissions(denied=["slack:U1"])), self._refresh_permission_grants(), other_done.set())
            )
            other.start()
            other_done.wait(0.5)
        return stale

    from unittest.mock import patch

    with patch.object(Bot, "permissions", slow_permissions):
        bot._refresh_permission_grants()
        other_done.wait(2)
    with patch.object(Bot, "_refresh_permission_grants", lambda self: None):
        assert not bot.may("slack", "U1", "command.echo.run")
