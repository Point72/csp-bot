Commands are the unit of behaviour in `csp-bot`.
This guide walks through writing a custom command and wiring it into a running bot.

## Write the command

A command subclasses one of the reply base classes and implements four methods: `command()`, `name()`, `help()`, and `execute()`.
The `execute()` method receives a `BotCommand` and returns a `chatom` `Message` (or `None` for no reply).

This example greets the users tagged in the message:

```python
from typing import Optional, Type

from chatom import Message

from csp_bot.commands import BaseCommand, BaseCommandModel, ReplyToOtherCommand
from csp_bot.structs import BotCommand
from csp_bot.utils import mention_users


class HelloCommand(ReplyToOtherCommand):
    def command(self) -> str:
        return "hello"

    def name(self) -> str:
        return "Hello"

    def help(self) -> str:
        return "Say hello to the tagged users. Syntax: /hello [user tags]"

    def execute(self, command: BotCommand) -> Optional[Message]:
        if not command.targets:
            return None
        mentions = mention_users(
            list(command.targets),
            command.backend,
        )
        return Message(
            content=f"Hello {mentions}!",
            channel=command.channel,
            metadata={"backend": command.backend},
        )


class HelloCommandModel(BaseCommandModel):
    command: Type[BaseCommand] = HelloCommand
```

`mention_users()` renders each tagged user in the right format for the backend the message came from, so the same command works across every platform.

## Register the command

Commands are selected by configuration.
`csp-bot` imports each command by its `_target_`, so `hello.py` must be importable on the `PYTHONPATH` (for example, run from the directory that contains it, or ship it as part of an installed package).

List your command alongside the built-ins:

**my_bot/bot/slack.yaml**

```yaml
# @package _global_
defaults:
  - /gateway: slack
  - _self_

bot_name: CSP Bot

gateway:
  commands:
    - /commands/help
    - /commands/echo
    - /commands/schedule
    - /commands/status
    - _target_: hello.HelloCommandModel
```

`gateway.commands` replaces the default command list, so include the built-ins you want to keep.
To limit a command to admins, set `admin = True` on the command class, or `admin: true` on its entry in the config.
To give a command other names, set `aliases = ("hi",)` on the command class, or `aliases: [hi]` on its entry in the config; `/hi` then runs `/hello`.
Aliases share the command's permissions and appear next to it in `/help`.
Then start the bot, adding the config directory to both Hydra's search path and Python's import path:

```bash
PYTHONPATH=my_bot/bot csp-bot-start --config-dir=my_bot +bot=slack
```

Tagging the bot with `/hello @someone` now replies with a greeting.

## Choosing a base class

The reply base class fixes how many users a command may tag and who gets mentioned:

| Base class             | Tags       | Mentions           |
| :--------------------- | :--------- | :----------------- |
| `ReplyCommand`         | none       | replies in-channel |
| `ReplyToAuthorCommand` | one        | the message author |
| `ReplyToOtherCommand`  | one        | the tagged user    |
| `ReplyToAllCommand`    | any number | all tagged users   |
| `NoResponseCommand`    | none       | no reply           |

## Limit part of a command to admins

`command.is_admin` is true when the caller is a bot admin or an admin of this command.
A command can use it to keep some subcommands open to everyone and others to admins.
Here anyone can list jobs, but only admins can submit one:

```python
from chatom import Message

from csp_bot.commands import ReplyCommand
from csp_bot.structs import BotCommand


class JobsCommand(ReplyCommand):
    def command(self) -> str:
        return "jobs"

    def name(self) -> str:
        return "Jobs"

    def help(self) -> str:
        return "List jobs, or submit one. Syntax: /jobs list | /jobs submit <name>"

    def execute(self, command: BotCommand) -> Message:
        if command.args[:1] == ("submit",):
            if command.is_admin:
                content = f"Submitted {' '.join(command.args[1:])}."
            else:
                content = "Only admins of /jobs can submit jobs."
        else:
            content = "No jobs are running."
        return Message(content=content, channel=command.channel, metadata={"backend": command.backend})
```

Commands written as `Command` subclasses read the same flag from `ctx.is_admin`.
Admins of `/jobs` are set in the bot's `permissions` config under `commands.jobs.admins`, or from chat by a bot admin with `/perms admin add @user jobs`.

## Describe a command and type its arguments

Everything in this section is optional; a command without it keeps working as before.

- `summary`: the line `/help` lists for the command. Without it, `/help` uses the first sentence of `help()`.
- `category`: the heading `/help` lists the command under. Without it, the command is listed under General. A config entry can override it with `category:`.
- `examples`: invocations that `/help <command>` shows.
- `args_model`: a pydantic model. The bot parses the arguments into it before `execute()`, which reads the result as `command.params` (or `ctx.params` for `Command` subclasses and `@command` functions). If the arguments do not validate, the bot replies with the errors and the usage line and does not run the command. Without a `usage()`, the usage line is generated from the model.

Arguments fill the model's fields in declaration order, as `name=value`, or as `--name value`; a `bool` field is set with a bare `--name`, and a `list` field takes the remaining positional arguments. These can be mixed, and an underscore in a field name can be written as a dash.

```python
from pydantic import BaseModel, Field

from chatom import Message

from csp_bot.commands import ReplyCommand
from csp_bot.structs import BotCommand


class ConvertArgs(BaseModel):
    value: float = Field(description="The amount to convert")
    unit: str = Field(description="The unit to convert from")
    to: str = Field(description="The unit to convert to")


class ConvertCommand(ReplyCommand):
    category = "Utility"
    args_model = ConvertArgs
    examples = ("/convert 5 km mi", "/convert 72 F to=C")

    def command(self) -> str:
        return "convert"

    def name(self) -> str:
        return "Convert"

    def help(self) -> str:
        return "Convert between units of length, mass, and temperature."

    def execute(self, command: BotCommand) -> Message:
        args = command.params
        assert isinstance(args, ConvertArgs)
        ...
```

`/help convert` then shows the description, `Usage: /convert <value> <unit> <to>`, each argument with its type and description, and the examples.
To write that page yourself, override `help_message()` and return a `chatom.format.FormattedMessage`; `/help` renders it for each platform.
