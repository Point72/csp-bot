from unittest.mock import patch

import pytest
from chatom import Channel, Message, User

from csp_bot import Bot, BotCommand, BotConfig, InMemoryStateStore, Permissions
from csp_bot.commands.echo import EchoCommandModel
from csp_bot.commands.framework import Command, CommandModel, clear_registry, command
from csp_bot.commands.help import HelpCommandModel
from csp_bot.commands.management import PermsCommandModel
from csp_bot.commands.schedule import DelayCommandModel, ScheduleCommandModel


class Greet(Command):
    name: str = "greet"
    aliases: tuple[str, ...] = ("hi",)

    def execute(self, ctx):
        return "hello"


@pytest.fixture
def bot():
    instance = Bot(config=BotConfig(permissions=Permissions(admins=["slack:boss"])))
    instance.set_state_store(InMemoryStateStore())
    instance.load_commands(
        [HelpCommandModel(), EchoCommandModel(aliases=("say",)), PermsCommandModel(), ScheduleCommandModel(), CommandModel(command=Greet)]
    )
    return instance


def _parse(bot, content, user="boss"):
    message = Message(content=content, channel=Channel(id="room"), author=User(id=user))
    with patch.object(Bot, "_get_bot_name", return_value="helper"), patch.object(Bot, "_get_bot_id", return_value="bot"):
        return bot._extract_commands(message, "slack", "room", content, [])


def _run(bot, content, user="boss"):
    return bot._execute_command(_parse(bot, content, user))[0].content


@pytest.mark.parametrize("content,name", [("/permissions", "perms"), ("/say hi", "echo"), ("/HI", "greet"), ("!say hi", "echo")])
def test_alias_resolves_to_the_command(bot, content, name):
    assert _parse(bot, content).command == name


def test_alias_runs_the_command(bot):
    assert _run(bot, "/say hello") == "hello"
    assert _run(bot, "/hi") == "hello"


def test_permissions_follow_the_command_not_the_alias(bot):
    assert _run(bot, "/perms deny add member say") == "Added slack:member to /echo denied users."
    assert _run(bot, "/say hello", user="member") == "You are not allowed to use /echo."


def test_help_lists_aliases_and_accepts_them(bot):
    assert "`/perms`, `/permissions`" in _run(bot, "/help")
    detail = _run(bot, "/help permissions")
    assert detail.startswith("*/perms* (Permissions)")
    assert "Also: `/permissions`" in detail


def test_schedule_resolves_an_alias():
    instance = Bot(config=BotConfig())
    instance.load_commands([EchoCommandModel(aliases=("say",)), DelayCommandModel()])
    parsed = _parse(instance, "/delay 1h -- /say hi", user="anyone")
    scheduled = [item for item in instance._execute_command(parsed) if isinstance(item, BotCommand)]
    assert [(command.command, command.args) for command in scheduled] == [("echo", ("hi",))]


@pytest.mark.parametrize("aliases", [("help",), ("hi",)])
def test_alias_conflicts_are_rejected(aliases):
    instance = Bot(config=BotConfig())
    with pytest.raises(ValueError, match="already a command or alias"):
        instance.load_commands([HelpCommandModel(), CommandModel(command=Greet), EchoCommandModel(aliases=aliases)])


def test_decorated_command_aliases():
    clear_registry()
    try:

        @command(name="ping", aliases=("p",))
        def ping(ctx):
            return "pong"

        instance = Bot(config=BotConfig())
        instance.load_commands([])
        assert instance.resolve_command("/p") == "ping"
    finally:
        clear_registry()
