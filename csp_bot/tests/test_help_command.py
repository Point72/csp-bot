"""Tests for help command rendering."""

from types import SimpleNamespace

import pytest
from chatom import Message, User

from csp_bot.commands.echo import EchoCommand
from csp_bot.commands.framework import Command, clear_registry, command, get_registered_commands
from csp_bot.commands.help import HelpCommand
from csp_bot.commands.legacy import LegacyCommandAdapter
from csp_bot.structs import BotCommand, CommandVariant


def _command(backend: str) -> BotCommand:
    return BotCommand(
        command="help",
        args=(),
        source=User(id="user1"),
        targets=(),
        channel_id="channel1",
        channel_name="general",
        backend=backend,
        variant=CommandVariant.REPLY,
        message=Message(id="msg1", content="!help"),
        delay=None,
        schedule="",
        times_run=0,
    )


def _commands():
    return {
        "ask": SimpleNamespace(name="Ask", help="Ask <anything> & get an answer", backends=[]),
        "help": SimpleNamespace(name="Help", help="Get help with bot commands", backends=[]),
    }


def _help(backend: str, commands, *args: str, may_run=None) -> str:
    return HelpCommand().execute(_command(backend).model_copy(update={"args": args}), commands, may_run).content


@pytest.mark.parametrize(
    ("backend", "heading", "line"),
    [
        ("discord", "**Bot Commands**", "- `/ask`: Ask <anything> & get an answer"),
        ("slack", "*Bot Commands*", "- `/ask`: Ask &lt;anything&gt; &amp; get an answer"),
        ("telegram", "<b>Bot Commands</b>", "- <code>/ask</code>: Ask &lt;anything&gt; &amp; get an answer"),
        ("symphony", "<b>Bot Commands</b>", "<li><b>/ask</b>: Ask &lt;anything&gt; &amp; get an answer</li>"),
    ],
)
def test_listing_is_one_line_per_command(backend, heading, line):
    content = _help(backend, _commands())
    assert content.startswith(heading)
    assert line in content
    assert "<table>" not in content and "| Command" not in content


def test_listing_groups_by_category_with_general_first():
    commands = {
        "zap": SimpleNamespace(name="Zap", help="Zap. More.", category="Fun", backends=[]),
        "add": SimpleNamespace(name="Add", help="Add numbers.", category="Utility", backends=[]),
        "ask": SimpleNamespace(name="Ask", help="Ask anything.", backends=[]),
    }
    content = _help("discord", commands)
    assert content.index("**General**") < content.index("**Fun**") < content.index("**Utility**")
    assert "- `/zap`: Zap." in content and "More." not in content
    assert content.endswith("Send `/help <command>` for details.")


def test_summary_overrides_the_first_sentence():
    commands = {"ask": SimpleNamespace(name="Ask", help="Ask anything. Long details.", summary="Ask the bot", backends=[])}
    assert "- `/ask`: Ask the bot" in _help("discord", commands)


@pytest.mark.parametrize("backend", ["discord", "slack", "telegram", "symphony"])
@pytest.mark.parametrize("runner_kind", ["base", "adapter", "metadata", "decorated", "stateful"])
def test_every_kind_of_command_is_listed_and_detailed(backend, runner_kind):
    class UsageCommand(EchoCommand):
        def help(self) -> str:
            return "Echo a message. Repeats it back."

        def usage(self) -> str:
            return "/echo message"

    if runner_kind == "base":
        runner = UsageCommand()
    elif runner_kind == "adapter":
        runner = LegacyCommandAdapter(UsageCommand())
    elif runner_kind == "metadata":
        runner = SimpleNamespace(name="Echo", help="Echo a message. Repeats it back.", usage="/echo message", backends=[])
    elif runner_kind == "stateful":
        runner = Command(name="Echo", help="Echo a message. Repeats it back.", usage="/echo message")
    else:
        clear_registry()
        try:

            @command(name="echo", help="Echo a message. Repeats it back.", usage="/echo message")
            def echo(context):
                return context.args_text

            runner = get_registered_commands()["echo"]
        finally:
            clear_registry()

    listing = _help(backend, {"echo": runner})
    assert "Echo a message." in listing and "Repeats it back." not in listing
    detail = _help(backend, {"echo": runner}, "echo")
    assert "Echo a message. Repeats it back." in detail
    assert "/echo message" in detail and "Usage:" in detail


def test_detail_shows_aliases_examples_and_admin():
    runner = SimpleNamespace(name="Purge", help="Delete messages.", aliases=("wipe",), examples=("/purge 10",), admin=True, backends=[])
    detail = _help("discord", {"purge": runner}, "/wipe", may_run=lambda *_: True)
    assert detail.startswith("**/purge** (Purge)")
    assert "Also: `/wipe`" in detail
    assert "- `/purge 10`" in detail
    assert detail.endswith("Admins only.")


def test_symphony_detail_has_no_code_blocks():
    runner = SimpleNamespace(name="Purge", help="Delete messages.", usage="/purge <count>", aliases=("wipe",), examples=("/purge 10",), backends=[])
    detail = _help("symphony", {"purge": runner}, "purge")
    assert "<code>" not in detail
    assert "Usage: <b>/purge &lt;count&gt;</b>" in detail
    assert "<b>/wipe</b>" in detail and "<li><b>/purge 10</b></li>" in detail


def test_detail_uses_the_commands_own_help_message():
    from chatom.format import FormattedMessage, Text

    class Custom(EchoCommand):
        def help_message(self):
            return FormattedMessage(content=[Text(content="Custom page")])

    assert _help("discord", {"echo": Custom()}, "echo") == "Custom page"


def test_detail_for_an_unknown_name():
    assert _help("discord", _commands(), "nope") == "Unknown command /nope. Send `/help` to see commands."


def test_command_without_a_description_is_listed_by_name():
    runner = Command(name="Echo", usage="/echo message")
    assert _help("discord", {"echo": runner}).count("- `/echo`\n") == 1
    assert "Usage: `/echo message`" in _help("discord", {"echo": runner}, "echo")


@pytest.mark.parametrize(("user_id", "listed"), [("user1", False), ("admin1", True)])
def test_help_lists_admin_commands_only_for_admins(user_id, listed):
    from csp_bot.commands.management import LogsCommand

    command = _command("slack").model_copy(update={"source": User(id=user_id)})

    response = HelpCommand().execute(
        command,
        {**_commands(), "logs": LogsCommand()},
        may_run=lambda backend, user, name, runner: not getattr(runner, "admin", False) or (backend == "slack" and user == "admin1"),
    )

    assert response is not None
    assert ("/logs" in response.content) is listed
    assert "/ask" in response.content
