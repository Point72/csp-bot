"""Grants decide which agent tools a caller gets, through the actions `command.<name>.tool.<tool>`."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from chatom import Message, User
from chatom.backend import BackendBase
from pydantic import ValidationError

from csp_bot import Bot, BotCommand, BotConfig, Grant
from csp_bot.commands.agent import AgentCommand, AgentCommandModel
from csp_bot.grants import GrantStore, agent_tool_tier
from csp_bot.permissions import CommandPermissions, Permissions
from csp_bot.structs import CommandVariant

U1 = {"slack:U1", "slack:*", "*"}


def _allows(grants: list[Grant], action: str, subjects: set[str] = U1, room: str = "C1", tiers: dict | None = None) -> bool:
    store = GrantStore(grants, {})
    store.set_command_tiers(tiers or {"ask": "read"})
    return store.allows(subjects, action, "slack", room)


RUN = Grant(subjects=["*"], actions=["command.ask.run"])


class TestActions:
    @pytest.mark.parametrize("action", ["command.ask.tool.render_image", "command.*.tool.*", "command.ask.tool.read_*"])
    def test_tool_actions_and_globs_are_accepted(self, action):
        Grant(subjects=["*"], actions=[action])

    @pytest.mark.parametrize("action", ["command.ask.tool.", "command.ask.tools.render_image", "command.ask.tool.render-image"])
    def test_malformed_tool_actions_are_refused(self, action):
        with pytest.raises(ValidationError):
            Grant(subjects=["*"], actions=[action])

    @pytest.mark.parametrize(
        "tool, tier",
        [
            ("read_channel_history", "read"),
            ("search_messages", "read"),
            ("send_message", "write"),
            ("render_image", "write"),
            ("delete_message", "admin"),
            ("a_future_tool", "write"),
        ],
    )
    def test_tier(self, tool, tier):
        assert agent_tool_tier(tool) == tier


class TestDecisions:
    @pytest.mark.parametrize("tool", ["read_channel_history", "send_message", "render_image"])
    def test_running_the_command_allows_its_read_and_write_tools(self, tool):
        assert _allows([RUN], f"command.ask.tool.{tool}")
        assert not _allows([RUN], f"command.other.tool.{tool}")

    def test_admin_tools_need_an_admin_of_the_command(self):
        assert not _allows([RUN], "command.ask.tool.delete_message")
        assert _allows([RUN, Grant(subjects=["slack:U1"], actions=["command.ask.admin"])], "command.ask.tool.delete_message")
        assert _allows([Grant(subjects=["slack:U1"], actions=["bot.admin"])], "command.ask.tool.delete_message")

    def test_an_admin_tool_can_be_granted_on_its_own(self):
        assert _allows([RUN, Grant(subjects=["slack:U1"], actions=["command.ask.tool.delete_message"])], "command.ask.tool.delete_message")

    def test_a_deny_takes_one_tool_away(self):
        grants = [RUN, Grant(effect="deny", subjects=["slack:U1"], actions=["command.ask.tool.render_image"])]

        assert not _allows(grants, "command.ask.tool.render_image")
        assert _allows(grants, "command.ask.tool.send_message")
        assert _allows(grants, "command.ask.run")
        assert _allows(grants, "command.ask.tool.render_image", subjects={"slack:U2", "slack:*", "*"})

    def test_a_deny_does_not_bind_an_admin_of_the_command(self):
        grants = [
            RUN,
            Grant(subjects=["slack:U1"], actions=["command.ask.admin"]),
            Grant(effect="deny", subjects=["*"], actions=["command.*.tool.*"]),
        ]

        assert _allows(grants, "command.ask.tool.render_image")
        assert not _allows(grants, "command.ask.tool.render_image", subjects={"slack:U2", "slack:*", "*"})

    def test_tier_selectors_pick_tools_by_tier(self):
        grants = [Grant(subjects=["*"], actions=["tier:read"])]
        # A write-tier command, so tier:read selects its read tools but not the command
        tiers = {"ask": "write"}

        assert _allows(grants, "command.ask.tool.read_channel_history", tiers=tiers)
        assert not _allows(grants, "command.ask.tool.send_message", tiers=tiers)
        assert not _allows(grants, "command.ask.tool.delete_message", tiers=tiers)
        # Running a read-tier command is itself a read action, and gives the command's write tools
        assert _allows(grants, "command.ask.tool.send_message")

    def test_tools_follow_the_rooms_of_the_grant(self):
        grants = [RUN, Grant(subjects=["slack:U1"], actions=["command.ask.admin"], rooms=["slack:C1"])]

        assert _allows(grants, "command.ask.tool.delete_message", room="C1")
        assert not _allows(grants, "command.ask.tool.delete_message", room="C2")


class ToolAgentCommand(AgentCommand):
    def command(self):
        return "ask"

    def name(self):
        return "Ask"

    def help(self):
        return "Ask a question."

    def build_agent(self, command):
        raise NotImplementedError

    def build_prompt(self, command):
        return ""


def _invocation(user: str, room: str = "C1") -> BotCommand:
    return BotCommand(
        command="ask",
        args=(),
        source=User(id=user),
        targets=(),
        channel_id=room,
        channel_name="",
        backend="slack",
        variant=CommandVariant.REPLY,
        message=Message(id="m1", channel_id=room, content="/ask"),
        delay=datetime.now(UTC),
        schedule="",
        times_run=0,
    )


@pytest.fixture
def backend(monkeypatch):
    backend = MagicMock(spec=BackendBase)
    backend.name = "slack"
    backend.capabilities = None
    monkeypatch.setattr(AgentCommand, "_backends", {"slack": backend})
    return backend


def _bot_command(**config) -> ToolAgentCommand:
    bot = Bot(config=BotConfig(**config))
    bot.load_commands([AgentCommandModel(command=ToolAgentCommand)])
    command = bot._commands["ask"]
    assert isinstance(command, ToolAgentCommand)
    return command


class TestToolset:
    def test_a_caller_gets_the_tools_the_grants_allow(self, backend):
        command = _bot_command(
            permissions=Permissions(commands={"ask": CommandPermissions(admins=["slack:UADMIN"])}),
            grants=[Grant(effect="deny", subjects=["slack:U2"], actions=["command.ask.tool.send_message"])],
        )

        def tools(user):
            toolset = command.build_toolset(_invocation(user))
            assert toolset is not None
            return set(toolset.tool_definitions())

        assert {"send_message", "read_channel_history"} <= tools("U1") and "delete_message" not in tools("U1")
        assert "delete_message" in tools("UADMIN")
        assert "send_message" not in tools("U2") and "read_channel_history" in tools("U2")

    def test_the_room_the_command_was_typed_in_decides(self, backend):
        command = _bot_command(grants=[Grant(subjects=["slack:U1"], actions=["command.ask.admin"], rooms=["slack:C1"])])

        def tools(room):
            toolset = command.build_toolset(_invocation("U1", room))
            assert toolset is not None
            return set(toolset.tool_definitions())

        assert "delete_message" in tools("C1")
        assert "delete_message" not in tools("C2")

    def test_without_a_bot_only_delete_message_is_limited(self, backend):
        command = ToolAgentCommand()
        command._admin_authorizer = lambda backend, user_id, channel_id="": user_id == "UADMIN"

        def tools(user):
            toolset = command.build_toolset(_invocation(user))
            assert toolset is not None
            return set(toolset.tool_definitions())

        assert "delete_message" not in tools("U1") and "send_message" in tools("U1")
        assert "delete_message" in tools("UADMIN")
