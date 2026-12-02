from typing import Literal

import pytest
from chatom import Channel, Message, User
from pydantic import BaseModel, Field

from csp_bot import Bot, BotCommand, BotConfig
from csp_bot.commands import BaseCommand, BaseCommandModel, HelpCommandModel, ReplyCommand
from csp_bot.commands.arguments import ArgumentError, describe_arguments, parse_arguments, usage_from_model
from csp_bot.commands.framework import Command, CommandModel, clear_registry, command


class ConvertArgs(BaseModel):
    value: float = Field(description="Amount to convert")
    unit: str
    to: str = "mi"
    dry_run: bool = False
    tags: list[str] = []


@pytest.mark.parametrize(
    "tokens,expected",
    [
        (["5", "km"], {"value": 5.0, "unit": "km", "to": "mi"}),
        (["5", "km", "ft"], {"to": "ft"}),
        (["5", "km", "to=ft"], {"to": "ft"}),
        (["5", "km", "--to", "ft"], {"to": "ft"}),
        (["5", "km", "--to=ft"], {"to": "ft"}),
        (["--to", "ft", "5", "km"], {"value": 5.0, "unit": "km", "to": "ft"}),
        (["5", "km", "--dry-run"], {"dry_run": True}),
        (["5", "km", "dry_run=true"], {"dry_run": True}),
        (["5", "km", "ft", "a", "b"], {"tags": ["a", "b"]}),
        (["5", "km", "--tags", "a", "--tags", "b"], {"tags": ["a", "b"]}),
        (["5", "a=b"], {"unit": "a=b"}),
    ],
)
def test_arguments_fill_the_model(tokens, expected):
    parsed = parse_arguments(ConvertArgs, tokens)
    assert {name: getattr(parsed, name) for name in expected} == expected


@pytest.mark.parametrize(
    "tokens,error",
    [
        (["five", "km"], "value: Input should be a valid number"),
        (["5"], "unit: Field required"),
        (["5", "km", "--nope"], "Unknown option --nope"),
        (["5", "km", "--to"], "--to needs a value"),
    ],
)
def test_bad_arguments_are_explained(tokens, error):
    with pytest.raises(ArgumentError) as raised:
        parse_arguments(ConvertArgs, tokens)
    assert any(message.startswith(error) for message in raised.value.errors)


def test_a_validators_message_is_shown_as_written():
    from pydantic import field_validator

    class Unit(BaseModel):
        unit: str

        @field_validator("unit")
        @classmethod
        def _known(cls, unit: str) -> str:
            raise ValueError(f"Unknown unit {unit}")

    with pytest.raises(ArgumentError) as raised:
        parse_arguments(Unit, ["parsec"])
    assert raised.value.errors == ["unit: Unknown unit parsec"]


def test_extra_arguments_are_rejected():
    class Two(BaseModel):
        a: str
        b: str

    with pytest.raises(ArgumentError, match="Unexpected arguments: c d"):
        parse_arguments(Two, ["a", "b", "c", "d"])


def test_usage_and_descriptions_come_from_the_model():
    assert usage_from_model("convert", ConvertArgs) == "/convert <value> <unit> [<to>] [--dry-run] [<tags>...]"
    assert describe_arguments(ConvertArgs) == [
        ("value", "float", "Amount to convert"),
        ("unit", "str", ""),
        ("to", "str, default mi", ""),
        ("--dry-run", "flag", ""),
        ("tags", "list of str, optional", ""),
    ]

    class Section(BaseModel):
        section: Literal["stats", "roster"] = "stats"

    assert describe_arguments(Section) == [("section", "one of stats, roster, default stats", "")]


class ConvertCommand(ReplyCommand):
    args_model = ConvertArgs
    category = "Utility"

    def command(self) -> str:
        return "convert"

    def name(self) -> str:
        return "Convert"

    def help(self) -> str:
        return "Convert units."

    def execute(self, command: BotCommand) -> Message:
        args = command.params
        assert isinstance(args, ConvertArgs)
        return Message(content=f"{args.value} {args.unit} to {args.to}", channel=command.channel)


class ConvertCommandModel(BaseCommandModel):
    command: type[BaseCommand] = ConvertCommand


class Repeat(Command):
    name: str = "repeat"
    args_model: type[BaseModel] | None = ConvertArgs

    def execute(self, ctx):
        return f"{ctx.params.value:g} {ctx.params.unit}"


def _bot(*models):
    bot = Bot(config=BotConfig())
    bot.load_commands([HelpCommandModel(), *models])
    return bot


def _run(bot, name, *args):
    cmd = BotCommand.model_validate(
        {
            "command": name,
            "args": args,
            "backend": "slack",
            "channel_id": "c",
            "channel_name": "c",
            "source": User(id="u"),
            "targets": (),
            "message": Message(channel=Channel(id="c")),
        }
    )
    return bot._execute_command(cmd)[0].content


def test_a_base_command_reads_command_params():
    assert _run(_bot(ConvertCommandModel()), "convert", "5", "km", "to=ft") == "5.0 km to ft"


def test_a_framework_command_reads_ctx_params():
    assert _run(_bot(CommandModel(command=Repeat)), "repeat", "2.5", "kg") == "2.5 kg"


def test_a_decorated_command_reads_ctx_params():
    clear_registry()
    try:

        @command(name="double", args_model=ConvertArgs)
        def double(ctx):
            return f"{ctx.params.value * 2:g}"

        assert _run(_bot(), "double", "4", "m") == "8"
    finally:
        clear_registry()


def test_invalid_arguments_get_the_errors_and_usage_instead_of_running():
    assert _run(_bot(ConvertCommandModel()), "convert", "five", "km") == (
        "value: Input should be a valid number, unable to parse string as a number\nUsage: `/convert &lt;value&gt; &lt;unit&gt; [&lt;to&gt;] [--dry-run] [&lt;tags&gt;...]`"
    )


def test_help_detail_lists_the_arguments():
    detail = _run(_bot(ConvertCommandModel()), "help", "convert")
    # The tests run on Slack, which escapes <, >, and & in text and code.
    assert "Usage: `/convert &lt;value&gt; &lt;unit&gt; [&lt;to&gt;] [--dry-run] [&lt;tags&gt;...]`" in detail
    assert "- `value` (float): Amount to convert" in detail
    assert "- `--dry-run` (flag)" in detail


def test_config_can_set_a_category():
    listing = _run(_bot(ConvertCommandModel(category="Tools")), "help")
    assert "*Tools*" in listing and "*Utility*" not in listing


def test_commands_without_a_model_still_get_raw_tokens():
    class Raw(ReplyCommand):
        def command(self):
            return "raw"

        def name(self):
            return "Raw"

        def help(self):
            return "Raw."

        def execute(self, command):
            return Message(content=repr((command.args, command.params)), channel=command.channel)

    class RawModel(BaseCommandModel):
        command: type[BaseCommand] = Raw

    assert _run(_bot(RawModel()), "raw", "x", "--y") == "(('x', '--y'), None)"
