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

## Listen to every message in a room

A command runs when someone addresses the bot.
A listener is called for each message in its rooms, addressed to the bot or not, so it can watch a conversation and answer without being asked.

**listen.py**

```python
from csp_bot.commands import CommandContext, Listener, ListenerModel


class Greeter(Listener):
    name: str = "greeter"

    def on_message(self, ctx: CommandContext) -> str | None:
        if "hello" in ctx.args_text.lower():
            return f"Hello, {ctx.mention(ctx.source)}"


class GreeterModel(ListenerModel):
    listener: type[Listener] = Greeter
```

`ctx.args_text` is the message's plain text and `ctx.message` the message itself.
`on_message` can be a function, a coroutine, a generator, or an async generator, and returns what a command returns: text, a `Message`, a `BotCommand`, or nothing.
A reply without a channel goes to the room the message came from.

Register it in `gateway.commands` with the commands, and name its rooms there:

```yaml
gateway:
  commands:
    - /commands/help
    - _target_: listen.GreeterModel
      rooms: ["slack:general", "symphony:Support*"]
```

Rooms are written as they are in [grants](Permissions): `*` for every room, `backend:*` for every room on a backend, or `backend:<room>`, where `<room>` is a glob matched against the channel's id and its name.
Without `rooms`, a listener hears every room the bot is in.

A listener is not subject to the bot's access rules.
It hears people who may not use the bot, and a `BotCommand` it returns runs without an access check, because the author of the message did not ask for it.
The bot's own messages and system messages are not delivered to listeners.

### Buttons, startup, and the chat backend

A listener can implement three more hooks, each given a `CommandContext` like `on_message`:

- `on_interaction` is called when someone presses a button or chooses from a menu in one of its rooms, on Slack, Discord, Telegram and Symphony.
  `ctx.interaction` is the chatom `Interaction`, `ctx.source` who made it, and `ctx.args` its values.
  `ctx.interaction.action_id` is the action ID of the button or menu.
  On Symphony the id of the form and the values submitted with it are in `ctx.interaction.metadata`.
- `on_webhook` is called for each payload posted to a webhook listed in the listener's `webhooks`; see [Receiving webhooks](Advanced#receiving-webhooks).
- `on_start` is called once for each backend the listener has rooms on, when the bot starts.
  It runs on a worker thread, so it can take as long as it needs to catch up on what was said while the bot was down.

In a command or a listener, `ctx.call` runs a coroutine on the bot's connection to the chat backend and returns a future:

```python
class Monitor(Listener):
    name: str = "monitor"
    background: bool = True

    def on_start(self, ctx: CommandContext) -> None:
        channels = ctx.call(lambda backend: backend.list_channels()).result(60)
        for channel in channels:
            history = ctx.call(lambda backend, id=channel.id: backend.fetch_messages(id, limit=200)).result(60)
            ...

    def on_interaction(self, ctx: CommandContext) -> None:
        if ctx.interaction.action_id == "ack":
            ctx.call(lambda backend: backend.edit_message(ctx.interaction.message_id, "Acknowledged", ctx.channel.id)).result(60)
```

A listener puts buttons on a message by returning a `Message` with `components`, and hears their presses in `on_interaction`:

```python
from chatom.format import ButtonStyle, ComponentContainer
from csp_bot import Message


class Approvals(Listener):
    name: str = "approvals"

    def on_message(self, ctx: CommandContext) -> Message | None:
        if ctx.args_text.startswith("deploy"):
            buttons = ComponentContainer().add_button("Approve", "approve").add_button("Reject", "reject", style=ButtonStyle.DANGER)
            return Message(content=f"Deploy {ctx.args_text[7:]}?", components=buttons)

    def on_interaction(self, ctx: CommandContext) -> str | None:
        if ctx.interaction.action_id in ("approve", "reject"):
            return f"{ctx.mention(ctx.source)} chose {ctx.interaction.action_id}"
```

The buttons are sent as Slack blocks, a Discord view, a Telegram inline keyboard, or a Symphony form. Matrix, Zulip and IRC have no buttons and send the text alone.
A message's `embeds` are shown as embeds on Slack and Discord and as text after the content elsewhere.
To set a message apart as a note or a warning, build it with chatom's `Callout` and `Message.from_formatted`: Symphony shows a card with a colored edge, Slack and Discord an embed with the same color, and the other backends a quote.

The backend is a chatom backend, so it reads history, users, reactions and channels, and sends, edits and deletes messages.
A message sent this way returns its id at once, which a returned message does not, but it skips the bot's rate limit, staging and sent-message catalog.
To change a message later without holding its id, give it a key, as described next.
Waiting on the future blocks the bot's event loop unless the handler is a background one, described next.

## Change a message the handler sent before

A returned message with a `key` in its metadata stands for one message in its room.
The first one with a key is sent.
A later one with the same key in the same room edits that message instead of being sent:

```python
class Issues(Listener):
    name: str = "issues"

    def on_message(self, ctx: CommandContext) -> Message | None:
        if ctx.args_text.startswith("issue "):
            issue = ctx.args_text.split()[1]
            button = ComponentContainer().add_button("Acknowledge", f"ack-{issue}")
            return Message(content=f"{issue} is waiting", components=button, metadata={"key": issue})

    def on_interaction(self, ctx: CommandContext) -> Message | None:
        if ctx.interaction.action_id.startswith("ack-"):
            issue = ctx.interaction.action_id.removeprefix("ack-")
            return Message(content=f"{issue} acknowledged by {ctx.source.name}", metadata={"key": issue})
```

`key_action` in the metadata says what a message with a key does when one was sent before:

- `edit`, the default, edits the earlier message in place. An edit notifies nobody.
- `replace` sends the message and deletes the earlier one, so the room sees it as new.
- `delete` deletes the earlier message and sends nothing.

The key is remembered in the sent-message catalog, so it still finds its message after a restart when the bot has a state store.
Each edit and delete is written to the audit log under the listener's name, or under the principal linked to whoever ran the command.
A message with a key waits while the one before it is being sent, and if several wait, only the latest is kept.

## Run slow work off the bot's event loop

A command or listener normally runs on the bot's event loop, and the bot handles nothing else until it returns.
For work that takes long, such as asking a model or calling a remote service, set `background` on the `Command` or `Listener`, pass `background=True` to `@command`, or set `background = True` on a legacy `BaseCommand`:

```python
class Summarize(Listener):
    name: str = "summarize"
    background: bool = True

    async def on_message(self, ctx: CommandContext) -> str:
        return await ask_model(ctx.args_text)
```

The bot then runs the handler on a worker thread and sends what it returns.
A generator's messages are sent one at a time as it yields them, so it can report progress before it finishes.
Each background handler has one worker, so its messages are handled one at a time, in the order they arrived, and a slow one delays only that handler.
A handler that raises is logged, and what it yielded before that is still sent.
