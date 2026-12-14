"""Tests for the echo command."""

import json
from unittest.mock import MagicMock, patch

import pytest
from chatom import Channel, Message, User
from chatom.symphony import SymphonyMessage, SymphonyUser

from csp_bot import Bot, BotConfig
from csp_bot.commands.echo import EchoCommand, EchoCommandModel
from csp_bot.structs import BotCommand, CommandVariant


class TestEchoCommand:
    """Tests for the EchoCommand class."""

    def test_command_name(self):
        """Test the command name."""
        cmd = EchoCommand()
        assert cmd.command() == "echo"

    def test_name(self):
        """Test the display name."""
        cmd = EchoCommand()
        assert cmd.name() == "Echo"

    def test_help_text(self):
        """Test the help text."""
        cmd = EchoCommand()
        assert "echo" in cmd.help().lower()
        assert "<message>" in cmd.usage()

    def test_execute_with_args(self):
        """Test executing echo with arguments."""
        cmd = EchoCommand()
        channel = Channel(id="ch1", name="test-channel")
        bot_cmd = BotCommand(
            backend="slack",
            command="echo",
            args=("hello", "world"),
            channel_id=channel.id,
            channel_name=channel.name,
            source=User(id="u1", name="sender"),
            targets=(),
            variant=CommandVariant.REPLY,
            message=Message(content="test"),
        )

        result = cmd.execute(bot_cmd)

        assert result is not None
        assert result.content == "hello world"
        assert result.channel == channel
        assert result.metadata.get("backend") == "slack"

    def test_execute_with_no_args_returns_none(self):
        """Test executing echo with no arguments returns None."""
        cmd = EchoCommand()
        channel = Channel(id="ch1", name="test-channel")
        bot_cmd = BotCommand(
            backend="slack",
            command="echo",
            args=(),
            channel_id=channel.id,
            channel_name=channel.name,
            source=User(id="u1", name="sender"),
            targets=(),
            variant=CommandVariant.REPLY,
            message=Message(content="test"),
        )

        result = cmd.execute(bot_cmd)

        assert result is None

    def test_execute_with_targets(self):
        """Test executing echo with targets."""
        cmd = EchoCommand()
        channel = Channel(id="ch1", name="test-channel")

        bot_cmd = BotCommand(
            backend="slack",
            command="echo",
            args=("hello",),
            channel_id=channel.id,
            channel_name=channel.name,
            source=User(id="u1", name="sender"),
            targets=(User(id="u123", name="testuser"),),
            variant=CommandVariant.REPLY_TO_OTHER,
            message=Message(content="test"),
        )

        result = cmd.execute(bot_cmd)

        assert result is not None
        assert "hello" in result.content
        # Slack mention format
        assert "<@u123>" in result.content or "testuser" in result.content

    def test_execute_with_only_targets(self):
        """Test executing echo with only targets (no args)."""
        cmd = EchoCommand()
        channel = Channel(id="ch1", name="test-channel")

        bot_cmd = BotCommand(
            backend="slack",
            command="echo",
            args=(),
            channel_id=channel.id,
            channel_name=channel.name,
            source=User(id="u1", name="sender"),
            targets=(User(id="u123", name="testuser"),),
            variant=CommandVariant.REPLY_TO_OTHER,
            message=Message(content="test"),
        )

        result = cmd.execute(bot_cmd)

        assert result is not None
        # Should contain the mention
        assert "<@u123>" in result.content or "testuser" in result.content

    def test_mentions_use_the_backend_syntax(self):
        """Zulip mentions need @**name|id**, which plain Markdown does not produce."""
        bot_cmd = BotCommand(
            backend="zulip",
            command="echo",
            args=(),
            channel_id="ch1",
            channel_name="test-channel",
            source=User(id="u1", name="sender"),
            targets=(User(id="1002", name="Other Person"),),
            variant=CommandVariant.REPLY_TO_OTHER,
            message=Message(content="test"),
        )

        assert EchoCommand().execute(bot_cmd).content == "@**Other Person|1002**"


class TestEchoCommandModel:
    """Tests for the EchoCommandModel."""

    def test_model_command_type(self):
        """Test that the model has the correct command type."""
        assert EchoCommandModel.model_fields["command"].default == EchoCommand

    def test_model_instantiation(self):
        """Test that the model can be instantiated."""
        model = EchoCommandModel()
        assert model.command == EchoCommand

    def test_model_creates_command(self):
        model = EchoCommandModel()

        command = model.create_command()

        assert isinstance(command, EchoCommand)


TIM = "75179107553587"
# As Symphony sends a mention: an entity span, and the entity's user ID in the message's data.
TIM_SPAN = '<span class="entity" data-entity-id="0">@tim paine</span>'
TIM_DATA = json.dumps({"0": {"id": [{"type": "com.symphony.user.userId", "value": TIM}], "type": "com.symphony.user.mention"}})


def _echo(message: Message, backend: str) -> BotCommand:
    bot = Bot(config=BotConfig())
    bot.load_commands([EchoCommandModel()])
    bot._configs[backend] = MagicMock(bot_name="CCRT Bot")
    with patch.object(Bot, "_get_bot_id", return_value="bot"), patch.object(Bot, "_get_bot_name", return_value="CCRT Bot"):
        _, channel_id, text, mentions = bot._is_message_to_bot(message, backend)
        command = bot._extract_commands(message, backend, channel_id, text, mentions, prepare=False)
    assert isinstance(command, BotCommand)
    return command


def _reply(command: BotCommand) -> str:
    bot = Bot(config=BotConfig())
    bot.load_commands([EchoCommandModel()])
    with patch.object(Bot, "_get_bot_id", return_value="bot"):
        return bot._execute_command(command)[0].content


LAYOUTS = ["/echo {} whats up", "/echo whats {} up", "/echo whats up {}"]


class TestEchoMentions:
    """The words around a mention are echoed in the order they were written."""

    @pytest.mark.parametrize("layout", LAYOUTS, ids=["start", "middle", "end"])
    def test_symphony_mention(self, layout):
        content = f'<div data-format="PresentationML" data-version="2.0" class="wysiwyg"><p>{layout.format(TIM_SPAN)}</p></div>'
        message = SymphonyMessage(
            id="m1",
            content=content,
            presentation_ml=content,
            data=TIM_DATA,
            mentions=[SymphonyUser(id=TIM, display_name="Tim Paine")],
            author=User(id="u1"),
            channel=Channel(id="room1"),
        )

        command = _echo(message, "symphony")

        assert command.args == ("whats", "up")
        assert [user.id for user in command.targets] == [TIM]
        assert _reply(command) == layout.format(f'<mention uid="{TIM}"/>').removeprefix("/echo ")

    @pytest.mark.parametrize("backend, mention", [("slack", "<@U1>"), ("discord", "<@123>")])
    @pytest.mark.parametrize("layout", LAYOUTS, ids=["start", "middle", "end"])
    def test_id_mention(self, backend, mention, layout):
        user_id = mention.strip("<@>")
        message = Message(content=layout.format(mention), mentions=[User(id=user_id)], author=User(id="u1"), channel=Channel(id="room1"))

        command = _echo(message, backend)

        assert command.args == ("whats", "up")
        assert [user.id for user in command.targets] == [user_id]
        assert _reply(command) == layout.format(mention).removeprefix("/echo ")

    def test_two_mentions_keep_their_places(self):
        message = Message(
            content="/echo <@U1> and <@U2> are here", mentions=[User(id="U1"), User(id="U2")], author=User(id="u1"), channel=Channel(id="room1")
        )

        command = _echo(message, "slack")

        assert command.target_positions == (0, 1)
        assert _reply(command) == "<@U1> and <@U2> are here"

    def test_mentions_without_positions_follow_the_text(self):
        command = BotCommand(
            command="echo",
            args=("whats", "up"),
            source=User(id="u1"),
            targets=(User(id="U1"),),
            channel_id="room1",
            channel_name="",
            backend="slack",
            variant=CommandVariant.REPLY,
            message=Message(content=""),
            delay=None,
            schedule="",
            times_run=0,
        )

        reply = EchoCommand().execute(command)

        assert reply is not None and reply.content == "whats up <@U1>"
