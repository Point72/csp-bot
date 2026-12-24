"""Listeners receive messages that are not addressed to the bot."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import csp
import pytest
from chatom.base import Channel, Interaction, User
from chatom.format import ComponentContainer
from csp import ts

from csp_bot import Bot, BotConfig, Message
from csp_bot.bot_config import SlackConfig
from csp_bot.commands import Command, CommandModel, Listener, ListenerModel, command, get_registered_commands
from csp_bot.commands.base import ReplyCommand
from csp_bot.structs import BotCommand, CommandVariant


class Recorder(Listener):
    name: str = "recorder"

    def on_message(self, ctx):
        return f"heard {ctx.args_text}"


class Failing(Listener):
    def on_message(self, ctx):
        raise RuntimeError("boom")


class Restricted(Command):
    name: str = "restricted"
    admin: bool = True

    def execute(self, ctx):
        return "ran"


def _command(ctx, name="restricted") -> BotCommand:
    return BotCommand(
        command=name,
        args=(),
        source=ctx.source,
        targets=(),
        channel_id=ctx.channel.id,
        channel_name=ctx.channel.name,
        backend=ctx.backend,
        variant=CommandVariant.REPLY,
        message=ctx.message,
        delay=None,
        schedule="",
        times_run=0,
    )


class Emitter(Listener):
    def on_message(self, ctx):
        return _command(ctx)


class Buttons(Listener):
    name: str = "buttons"

    def on_interaction(self, ctx):
        return f"{ctx.source.id} pressed {ctx.interaction.action_id} with {ctx.args_text}"


def _press(channel=None) -> Interaction:
    channel = channel or Channel(id="C1", name="general")
    return Interaction(id="i1", action_id="ack", values=["ISSUE-1"], user=User(id="U2"), channel=channel, message_id="m1", backend="slack")


def _bot(*models) -> Bot:
    bot = Bot(config=BotConfig(slack=SlackConfig()))
    bot._configs["slack"] = bot.config.slack
    bot.load_commands(list(models))
    return bot


def _message(content="just chatting", channel=None, **kwargs) -> Message:
    channel = channel or Channel(id="C1", name="general")
    return Message(id="m1", content=content, author=User(id="U1"), channel=channel, backend="slack", metadata={"backend": "slack"}, **kwargs)


@pytest.mark.parametrize(
    ("rooms", "expected"),
    [
        (["*"], True),
        (["slack:*"], True),
        (["slack:C1"], True),
        (["slack:general"], True),
        (["slack:gen*"], True),
        (["slack:C2"], False),
        (["symphony:*"], False),
        ([], False),
    ],
)
def test_listens_to_rooms(rooms, expected):
    assert Listener(rooms=rooms).listens_to("slack", "C1", "general") is expected


def test_room_pattern_needs_a_backend():
    with pytest.raises(ValueError, match="must be"):
        Listener(rooms=["general"])


def test_model_overrides_rooms():
    assert ListenerModel(listener=Recorder).create_command().rooms == ["*"]
    assert ListenerModel(listener=Recorder, rooms=["slack:C1"]).create_command().rooms == ["slack:C1"]


def test_listener_is_not_a_command():
    bot = _bot(ListenerModel(listener=Recorder))
    assert [type(listener) for listener in bot._listeners] == [Recorder]
    assert "recorder" not in bot._commands


def test_message_not_to_bot_reaches_listener_and_reply_goes_to_its_room():
    bot = _bot(ListenerModel(listener=Recorder))
    assert bot._is_message_to_bot(_message(), "slack")[0] is False

    messages = bot._run_listeners(_message(), "slack")

    assert [(m.content, m.channel.id, m.metadata["backend"], m.metadata["listener"]) for m in messages] == [
        ("heard just chatting", "C1", "slack", "recorder")
    ]


def test_message_outside_rooms_is_not_delivered():
    bot = _bot(ListenerModel(listener=Recorder, rooms=["slack:C2"]))
    assert bot._run_listeners(_message(), "slack") == []


def test_system_message_is_not_delivered():
    bot = _bot(ListenerModel(listener=Recorder))
    assert bot._run_listeners(_message(is_system=True), "slack") == []


def test_failing_listener_does_not_stop_the_others():
    bot = _bot(ListenerModel(listener=Failing), ListenerModel(listener=Recorder))
    messages = bot._run_listeners(_message(), "slack")
    assert [m.content for m in messages] == ["heard just chatting"]


def test_command_from_listener_runs_without_access_check():
    bot = _bot(CommandModel(command=Restricted), ListenerModel(listener=Emitter))
    message = _message()

    commands = bot._run_listeners(message, "slack")

    assert [command.authorized for command in commands] == [True]
    assert [m.content for m in bot._execute_command(commands[0])] == ["ran"]
    denied = _command(bot._build_command_context(commands[0]))
    assert [m.content for m in bot._execute_command(denied)] == ["Admin access required."]


def test_dispatch_node_outputs_messages_and_commands():
    bot = _bot(ListenerModel(listener=Recorder), ListenerModel(listener=Emitter), ListenerModel(listener=Buttons))
    start = datetime(2026, 1, 1)

    @csp.graph
    def graph():
        outputs = bot._dispatch_listeners(
            csp.curve(Message, [(timedelta(seconds=1), _message())]),
            csp.curve(Interaction, [(timedelta(seconds=1), _press())]),
        )
        csp.add_graph_output("messages", csp.unroll(outputs.messages))
        csp.add_graph_output("commands", csp.unroll(outputs.commands))

    result = csp.run(graph, starttime=start, endtime=timedelta(seconds=2))

    assert [m.content for _, m in result["messages"]] == ["heard just chatting", "U2 pressed ack with ISSUE-1"]
    assert [c.command for _, c in result["commands"]] == ["restricted"]


class Slow(Listener):
    name: str = "slow"
    background: bool = True

    def on_message(self, ctx):
        yield f"first {ctx.args_text} on {threading.current_thread().name}"
        yield _command(ctx)


class SlowCommand(Command):
    name: str = "slow"
    background: bool = True

    async def execute(self, ctx):
        return f"done on {threading.current_thread().name}"


@csp.node
def _produced(message: ts[Message], command: ts[BotCommand], total: int) -> ts[bool]:
    """Tick once ``total`` messages and commands have ticked."""
    with csp.state():
        s_seen = 0
    s_seen += csp.ticked(message) + csp.ticked(command)
    if s_seen >= total:
        return True


def _run_deferred(bot: Bot, trigger, items: int = 1) -> dict:
    """Run the bot's deferred output in real time until it has produced ``items``, calling ``trigger`` once the engine has started."""
    bot._deferred = csp.GenericPushAdapter(list)

    @csp.graph
    def graph():
        outputs = bot._emit_deferred(bot._deferred.out())
        messages, commands = csp.unroll(outputs.messages), csp.unroll(outputs.commands)
        csp.add_graph_output("messages", messages)
        csp.add_graph_output("commands", commands)
        csp.stop_engine(_produced(messages, commands, items))

    def start():
        bot._deferred.wait_for_start(5)
        trigger()

    threading.Thread(target=start, daemon=True).start()
    try:
        return csp.run(graph, starttime=datetime.now(UTC).replace(tzinfo=None), endtime=timedelta(seconds=10), realtime=True)
    finally:
        bot.shutdown()


def test_background_listener_answers_from_a_worker():
    bot = _bot(ListenerModel(listener=Slow))
    returned = []

    result = _run_deferred(bot, lambda: returned.append(bot._run_listeners(_message(), "slack")), items=2)

    assert returned == [[]]
    assert [(m.content, m.channel.id) for _, m in result["messages"]] == [("first just chatting on csp-bot-slow_0", "C1")]
    assert [(c.command, c.authorized) for _, c in result["commands"]] == [("restricted", True)]


def test_background_command_replies_from_a_worker():
    bot = _bot(CommandModel(command=SlowCommand))
    origin = SimpleNamespace(source=User(id="U1"), channel=Channel(id="C1", name="general"), backend="slack", message=_message())
    command = _command(origin, "slow")
    returned = []

    result = _run_deferred(bot, lambda: returned.append(bot._execute_command(command)))

    assert returned == [None]
    assert [(m.content, m.metadata["requested_by"]) for _, m in result["messages"]] == [("done on csp-bot-async-loop", "U1")]


def test_background_generator_sends_each_item_as_it_is_yielded():
    waiting = threading.Event()

    class Stepwise(Listener):
        name: str = "stepwise"
        background: bool = True

        async def on_message(self, ctx):
            yield "started"
            # The first answer is sent while the listener is still working
            await asyncio.to_thread(waiting.wait, 5)
            yield "finished"

    bot = _bot(ListenerModel(listener=Stepwise))
    result = _run_deferred(bot, lambda: bot._run_listeners(_message(), "slack"))
    still_working = not waiting.is_set()
    waiting.set()

    assert [m.content for _, m in result["messages"]] == ["started"]
    assert still_working


def test_failing_background_generator_keeps_what_it_yielded(caplog):
    class Breaks(Listener):
        name: str = "breaks"
        background: bool = True

        def on_message(self, ctx):
            yield "before the error"
            raise RuntimeError("boom")

    bot = _bot(ListenerModel(listener=Breaks))
    result = _run_deferred(bot, lambda: bot._run_listeners(_message(), "slack"))
    bot._workers[id(bot._listeners[0])].shutdown(wait=True)

    assert [m.content for _, m in result["messages"]] == ["before the error"]
    assert "Error in background handler: breaks" in caplog.text


def test_background_function_command_replies_from_a_worker():
    @command(name="slowfn", background=True)
    def slowfn(ctx):
        return f"done on {threading.current_thread().name}"

    bot = _bot()
    bot._commands["slowfn"] = get_registered_commands()["slowfn"]
    origin = SimpleNamespace(source=User(id="U1"), channel=Channel(id="C1", name="general"), backend="slack", message=_message())
    returned = []

    result = _run_deferred(bot, lambda: returned.append(bot._execute_command(_command(origin, "slowfn"))))

    assert returned == [None]
    assert [(m.content, m.metadata["requested_by"]) for _, m in result["messages"]] == [("done on csp-bot-slowfn_0", "U1")]


def test_background_legacy_command_replies_from_a_worker():
    class SlowLegacy(ReplyCommand):
        background = True

        def command(self) -> str:
            return "slowlegacy"

        def name(self) -> str:
            return "slowlegacy"

        def help(self) -> str:
            return "Replies from a worker"

        def execute(self, command):
            return Message(content=f"done on {threading.current_thread().name}", channel=command.channel, backend=command.backend)

    bot = _bot()
    bot._commands["slowlegacy"] = SlowLegacy()
    origin = SimpleNamespace(source=User(id="U1"), channel=Channel(id="C1", name="general"), backend="slack", message=_message())
    returned = []

    result = _run_deferred(bot, lambda: returned.append(bot._execute_command(_command(origin, "slowlegacy"))))

    assert returned == [None]
    assert [(m.content, m.metadata["backend"], m.metadata["requested_by"]) for _, m in result["messages"]] == [
        ("done on csp-bot-slowlegacy_0", "slack", "U1")
    ]


def test_failing_background_listener_is_logged(caplog):
    class FailingSlow(Failing):
        background: bool = True

    bot = _bot(ListenerModel(listener=FailingSlow))
    assert bot._run_listeners(_message(), "slack") == []
    bot._workers[id(bot._listeners[0])].shutdown(wait=True)
    assert "Error in background handler: FailingSlow" in caplog.text


def test_interaction_reaches_only_listeners_that_handle_it():
    bot = _bot(ListenerModel(listener=Recorder), ListenerModel(listener=Buttons))

    messages = bot._run_interaction_listeners(_press())

    assert [(m.content, m.channel.id, m.metadata["listener"]) for m in messages] == [("U2 pressed ack with ISSUE-1", "C1", "buttons")]
    assert [m.metadata["listener"] for m in bot._run_listeners(_message(), "slack")] == ["recorder"]


def test_interaction_reaches_a_listener_whose_room_is_given_by_name():
    bot = _bot(ListenerModel(listener=Buttons, rooms=["slack:gen*"]))
    assert [m.content for m in bot._run_interaction_listeners(_press())] == ["U2 pressed ack with ISSUE-1"]
    assert bot._run_interaction_listeners(_press(Channel(id="C1"))) == []


def test_message_with_buttons_is_sent_as_the_listener_returned_it():
    buttons = ComponentContainer().add_button("Approve", "approve")

    class Asks(Listener):
        name: str = "asks"

        def on_message(self, ctx):
            return Message(content="Deploy?", components=buttons)

    bot = _bot(ListenerModel(listener=Asks))
    [message] = bot._run_listeners(_message(), "slack")
    assert (message.content, message.channel.id, message.components) == ("Deploy?", "C1", buttons)


def test_interaction_outside_rooms_is_not_delivered():
    bot = _bot(ListenerModel(listener=Buttons, rooms=["slack:C2"]))
    assert bot._run_interaction_listeners(_press()) == []
    assert [m.content for m in bot._run_interaction_listeners(_press(Channel(id="C2")))] == ["U2 pressed ack with ISSUE-1"]


class FakeBackend:
    async def fetch_messages(self, channel, limit):
        return [f"{channel}:{limit}"]


class CatchUp(Listener):
    name: str = "catchup"

    def on_start(self, ctx):
        history = ctx.call(lambda backend: backend.fetch_messages("C1", limit=2)).result(5)
        return Message(content=f"caught up on {history} via {ctx.backend}", channel=Channel(id="C1"))


def _connect(bot: Bot, backend: str) -> None:
    """Give the bot a connected fake backend, on a loop of its own."""
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    bot._adapters[backend] = object()
    bot._connected_backends[backend] = (FakeBackend(), loop)


def test_context_calls_the_connected_backend():
    bot = _bot(ListenerModel(listener=CatchUp, rooms=["slack:*"]))
    _connect(bot, "slack")
    ctx = bot._listener_context("x", "slack", Channel(id="C1"), source=User(id="U1"), targets=[], message=None, args=[], args_text="")
    assert ctx.call(lambda backend: backend.fetch_messages("C9", limit=1)).result(5) == ["C9:1"]


def test_context_without_a_connection_refuses():
    bot = _bot()
    ctx = bot._listener_context("x", "slack", Channel(id="C1"), source=User(id="U1"), targets=[], message=None, args=[], args_text="")
    with pytest.raises(RuntimeError, match="not connected"):
        ctx.call(lambda backend: backend.fetch_messages("C9", limit=1))


def test_on_start_runs_once_per_backend_the_listener_has_rooms_on():
    bot = _bot(ListenerModel(listener=CatchUp, rooms=["slack:*"]))
    _connect(bot, "slack")
    _connect(bot, "symphony")

    result = _run_deferred(bot, lambda: None)

    assert [m.content for _, m in result["messages"]] == ["caught up on ['C1:2'] via slack"]
