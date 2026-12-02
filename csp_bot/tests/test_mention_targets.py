"""Tests for turning mentions into command targets on every backend."""

from unittest.mock import MagicMock

import pytest
from chatom import Channel, ChannelType, Message, User

from csp_bot import BaseCommand, BaseCommandModel, Bot, BotConfig, ReplyCommand
from csp_bot.commands import EchoCommandModel

BOT_IDS = {"slack": "UBOT", "discord": "111", "telegram": "9", "zulip": "7", "matrix": "@bot:hs", "irc": "chatom-bot"}


class RawCommand(ReplyCommand):
    raw_args = True

    def command(self):
        return "raw"

    def name(self):
        return "Raw"

    def help(self):
        return "Raw."

    def execute(self, command):
        return None


class RawCommandModel(BaseCommandModel):
    command: type[BaseCommand] = RawCommand


def _extract(backend, content, mentioned, mention_texts=True):
    bot = Bot(config=BotConfig())
    bot.load_commands([EchoCommandModel(), RawCommandModel()])
    bot._configs[backend] = MagicMock(bot_name="")
    bot._bot_user_ids[backend] = BOT_IDS[backend]
    bot._bot_names[backend] = "chatom-bot"
    bot._bot_handles[backend] = "chatom-bot"
    fields = {"mention_texts": dict(mentioned)} if mention_texts else {}
    message = Message(
        content=content,
        author=User(id="admin"),
        channel=Channel(id="dm", channel_type=ChannelType.DIRECT),
        mentions=[User(id=user_id) for user_id, _ in mentioned],
        metadata={"backend": backend},
        **fields,
    )
    _, channel_id, text, mentions = bot._is_message_to_bot(message, backend)
    return bot._extract_commands(message, backend, channel_id, text, mentions, prepare=False)


@pytest.mark.parametrize(
    "backend,content,mentioned,targets",
    [
        ("slack", "<@UBOT> /echo hi <@U2> <@U3>", [("UBOT", "<@UBOT>"), ("U2", "<@U2>"), ("U3", "<@U3>")], ["U2", "U3"]),
        ("discord", "<@111> /echo hi <@!222>", [("111", "<@111>"), ("222", "<@!222>")], ["222"]),
        ("telegram", "/echo hi @alice", [("42", "@alice")], ["42"]),
        ("telegram", "/echo hi Alice Smith", [("42", "Alice Smith")], ["42"]),
        (
            "zulip",
            "@**chatom-bot** /echo hi @**Alice Smith|42** @**Bo**",
            [("7", "@**chatom-bot**"), ("42", "@**Alice Smith|42**"), ("43", "@**Bo**")],
            ["42", "43"],
        ),
        ("matrix", "chatom-bot: /echo hi Alice Smith", [("@bot:hs", "chatom-bot"), ("@alice:hs", "Alice Smith")], ["@alice:hs"]),
        ("irc", "chatom-bot: /echo hi @alice", [("chatom-bot", "chatom-bot"), ("alice", "@alice")], ["alice"]),
    ],
)
def test_mentions_become_targets_and_leave_the_arguments(backend, content, mentioned, targets):
    command = _extract(backend, content, mentioned)
    assert [user.id for user in command.targets] == targets
    assert command.args == ("hi",)


def test_targets_follow_the_order_of_the_text():
    command = _extract("zulip", "/echo @**Bo** then @**Alice|42**", [("42", "@**Alice|42**"), ("43", "@**Bo**")])
    assert [user.id for user in command.targets] == ["43", "42"]
    assert command.args == ("then",)


def test_messages_without_mention_texts_still_match_by_id():
    command = _extract("slack", "<@UBOT> /echo hi <@U2>", [("UBOT", ""), ("U2", "")], mention_texts=False)
    assert [user.id for user in command.targets] == ["U2"]


def test_raw_argument_commands_keep_their_text_and_get_targets():
    command = _extract("zulip", "/raw ask @**Bo** about @**Alice|42**", [("42", "@**Alice|42**"), ("43", "@**Bo**")])
    assert command.args == ("ask @**Bo** about @**Alice|42**",)
    assert [user.id for user in command.targets] == ["43", "42"]
