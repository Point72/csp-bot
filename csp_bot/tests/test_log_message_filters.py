import pytest
from chatom import Channel, Message, User

from csp_bot import Bot, BotCommand, BotConfig, Permissions
from csp_bot.bot_config import ManagementConfig
from csp_bot.commands.management import LogsCommandModel, MessagesCommandModel, _read_log, _take_filters

LOG = """[2026-12-01 10:00:00,000][MainThread][csp_bot.bot][INFO]: Processing incoming message from slack
[2026-12-01 10:00:01,000][MainThread][csp_bot.bot][WARNING]: Command access denied command=perms backend=slack user=U1
[2026-12-01 10:00:02,000][MainThread][csp_bot.bot][ERROR]: Error executing command: mets user=U2
Traceback (most recent call last):
  File "mets.py", line 1, in execute
ValueError: boom
[2026-12-01 10:00:03,000][MainThread][csp_bot.bot][DEBUG]: Polling user=U1
\x1b[36m2026-12-01 10:00:04,000\x1b[0m][MainThread][\x1b[34mcsp_bot.bot\x1b[0m][\x1b[33mWARNING\x1b[0m]: Duplicate event user=U1 to=U2
"""


def _command(name, args=(), *, targets=(), user="admin"):
    return BotCommand.model_validate(
        {
            "command": name,
            "args": args,
            "backend": "slack",
            "channel_id": "control",
            "channel_name": "control",
            "source": User(id=user),
            "targets": tuple(User(id=target) for target in targets),
            "message": Message(content=f"/{name}", channel=Channel(id="control"), author=User(id=user)),
        }
    )


@pytest.fixture
def bot(tmp_path):
    log_file = tmp_path / "bot.log"
    log_file.write_text(LOG)
    instance = Bot(
        config=BotConfig(
            permissions=Permissions(admins=["slack:admin"]),
            management=ManagementConfig(log_channels={"slack": {"control"}}, message_channels={"slack": {"control"}}, log_file=str(log_file)),
        )
    )
    instance.load_commands([LogsCommandModel(), MessagesCommandModel()])
    return instance


def _content(bot, command):
    return bot._execute_command(command)[0].content


class TestTakeFilters:
    def test_tagged_users_fill_user_filters_in_order(self):
        filters, rest = _take_filters(_command("logs", ("10", "--from", "--to"), targets=("U1", "U2")), ["10", "--from", "--to"])
        assert (filters, rest) == ({"from": "U1", "to": "U2"}, ["10"])

    def test_untagged_user_filters_take_an_id(self):
        assert _take_filters(_command("logs"), ["--from", "U9", "--level", "WARNING"]) == ({"from": "U9", "level": "warning"}, [])

    def test_a_matrix_id_is_a_user_id(self):
        assert _take_filters(_command("logs"), ["--to", "@alice:example.org"]) == ({"to": "@alice:example.org"}, [])

    @pytest.mark.parametrize(
        "args,error",
        [
            (["--level", "loud"], "--level takes one of"),
            (["--from"], "--from takes a tagged user"),
            (["--to", "--level"], "--to takes"),
            (["--from", "@ghost"], "Cannot find @ghost"),
        ],
    )
    def test_bad_filters(self, args, error):
        with pytest.raises(ValueError, match=error):
            _take_filters(_command("logs"), args)


class TestReadLog:
    def test_without_filters_returns_the_last_lines(self, tmp_path):
        path = tmp_path / "log"
        path.write_text(LOG)
        assert _read_log(str(path), 2, {}) == (LOG.splitlines()[-2:], False)

    def test_level_keeps_whole_entries_at_or_above_it(self, tmp_path):
        path = tmp_path / "log"
        path.write_text(LOG)
        lines, _ = _read_log(str(path), 50, {"level": "warning"})
        assert [line for line in lines if "][" in line or "\x1b" in line] == [LOG.splitlines()[1], LOG.splitlines()[2], LOG.splitlines()[7]]
        assert "ValueError: boom" in lines

    def test_user_filters_combine(self, tmp_path):
        path = tmp_path / "log"
        path.write_text(LOG)
        assert _read_log(str(path), 50, {"from": "U1", "to": "U2"})[0] == [LOG.splitlines()[7]]
        assert len(_read_log(str(path), 50, {"from": "U1"})[0]) == 3

    def test_line_limit_counts_after_filtering(self, tmp_path):
        path = tmp_path / "log"
        path.write_text(LOG)
        assert _read_log(str(path), 1, {"level": "error"})[0] == ["ValueError: boom"]

    def test_a_short_scan_is_reported(self, tmp_path, monkeypatch):
        from csp_bot.commands import management

        monkeypatch.setattr(management, "_FILTERED_LOG_WINDOW", 200)
        path = tmp_path / "log"
        path.write_text("x" * 1000 + "\n" + LOG)
        lines, stopped_short = _read_log(str(path), 50, {"level": "debug"})
        assert stopped_short and len(lines) < 50


class TestLogsCommand:
    def test_filters_apply(self, bot):
        content = _content(bot, _command("logs", ("--level", "error")))
        assert "Error executing command: mets" in content and "access denied" not in content

    def test_tagged_user_filter(self, bot):
        content = _content(bot, _command("logs", ("--from",), targets=("U2",)))
        assert "mets user=U2" in content and "access denied" not in content

    def test_no_match(self, bot):
        assert "No log lines match." in _content(bot, _command("logs", ("--from", "U404")))

    def test_bad_filter_shows_usage(self, bot):
        assert _content(bot, _command("logs", ("--level", "loud"))).startswith(
            "--level takes one of debug, info, warning, error, critical. Usage: /logs"
        )


class TestMessagesCommand:
    @pytest.fixture
    def recorded(self, bot):
        room = Channel(id="room", name="general")
        for native, requester, recipients in [("m1", "U1", ["U2"]), ("m2", "U2", []), ("m3", "U1", [])]:
            original = Message(channel=room, content=native, metadata={"requested_by": requester, "recipients": recipients})
            bot._record_sent_message("slack", original, Message(id=native, channel=room, content=native))
        bot._record_sent_message("slack", Message(channel=room, content="old"), Message(id="m0", channel=room, content="old"))
        return bot

    def test_the_catalog_records_requester_and_recipients(self, recorded):
        records = {record.native_id: record for record in recorded._sent_messages.page("slack")[0]}
        assert (records["m1"].requested_by, records["m1"].recipients) == ("U1", ("U2",))
        assert (records["m0"].requested_by, records["m0"].recipients) == ("", ())

    def test_from_and_to_filter_the_list(self, recorded):
        from_u1 = _content(recorded, _command("messages", ("list", "--from"), targets=("U1",)))
        assert "Native ID: m1" in from_u1 and "Native ID: m3" in from_u1 and "Native ID: m2" not in from_u1
        assert "From: U1 | To: U2" in from_u1
        to_u2 = _content(recorded, _command("messages", ("list", "--to", "U2")))
        assert "Native ID: m1" in to_u2 and "Native ID: m3" not in to_u2

    def test_level_is_rejected(self, recorded):
        assert _content(recorded, _command("messages", ("list", "--level", "info"))).startswith("--level applies to /logs. Usage: /messages")

    def test_next_page_keeps_filters(self, recorded):
        room = Channel(id="room")
        for index in range(6):
            original = Message(channel=room, content=f"x{index}", metadata={"requested_by": "U7", "recipients": []})
            recorded._record_sent_message("slack", original, Message(id=f"x{index}", channel=room, content=f"x{index}"))
        assert "--from U7" in _content(recorded, _command("messages", ("list", "--from", "U7")))


def test_command_replies_carry_the_requester_and_recipients():
    from datetime import UTC, datetime, timedelta

    import csp

    from csp_bot.commands import EchoCommandModel

    bot = Bot(config=BotConfig(ratelimit_seconds=0.01))
    bot.load_commands([EchoCommandModel()])
    start = datetime(2026, 12, 1, tzinfo=UTC)
    command = _command("echo", ("hi",), targets=("U2",), user="U1")

    @csp.graph
    def graph():
        output = bot._handle_commands(csp.const(command))
        csp.add_graph_output("messages", output.messages)

    sent = [
        message for _, messages in csp.run(graph, starttime=start, endtime=timedelta(seconds=1), realtime=False)["messages"] for message in messages
    ]
    assert [(message.metadata["requested_by"], message.metadata["recipients"]) for message in sent] == [("U1", ["U2"])]
