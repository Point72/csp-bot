"""Tests for structured agent replies: mentions rendered by the bot, not written by the model."""

import asyncio
import json

import pytest
from chatom import Message, User

pytest.importorskip("pydantic_ai")

from csp_bot.commands.agent import AgentCommand, AgentReply, ReplyMention, ReplyText, _run_agent
from csp_bot.structs import BotCommand


class Ask(AgentCommand):
    def command(self):
        return "ask"

    def name(self):
        return "Ask"

    def help(self):
        return "Ask."

    def build_agent(self, command):
        return None

    def build_prompt(self, command):
        return "what did they say"


def _command(backend: str, *targets: User) -> BotCommand:
    return BotCommand.model_validate(
        {
            "command": "ask",
            "args": ("x",),
            "backend": backend,
            "channel_id": "c",
            "channel_name": "c",
            "source": User(id="u"),
            "targets": targets,
            "message": Message(content="x"),
        }
    )


def _thanks(user_id: str) -> AgentReply:
    return AgentReply(parts=[ReplyText(markdown="**Thanks** "), ReplyMention(user_id=user_id), ReplyText(markdown=", see you!")])


@pytest.mark.parametrize(
    "backend,user_id,expected",
    [
        ("slack", "U2", "*Thanks* <@U2>, see you!"),
        ("discord", "222", "**Thanks** <@222>, see you!"),
        ("telegram", "42", '<b>Thanks</b> <a href="tg://user?id=42">Alice</a>, see you!'),
        ("zulip", "42", "**Thanks** @**Alice|42**, see you!"),
        ("matrix", "@alice:hs", '<div><p><b>Thanks</b> <a href="https://matrix.to/#/@alice:hs">Alice</a>, see you!</p></div>'),
        ("irc", "alice", "Thanks Alice, see you!"),
        ("symphony", "349", '<messageML><p><b>Thanks</b> <mention uid="349"/>, see you!</p></messageML>'),
    ],
)
def test_mention_parts_render_as_each_backends_mention(backend, user_id, expected):
    assert Ask()._render_reply(_thanks(user_id), _command(backend, User(id=user_id, name="Alice"))) == expected


def test_the_asker_is_mentioned_by_name():
    command = _command("telegram")
    command.source = User(id="7", name="Tim")
    assert Ask()._render_reply(_thanks("7"), command) == '<b>Thanks</b> <a href="tg://user?id=7">Tim</a>, see you!'


def test_a_user_found_by_the_agent_is_mentioned_by_id():
    assert Ask()._render_reply(_thanks("U9"), _command("slack")) == "*Thanks* <@U9>, see you!"


def test_a_plain_string_reply_is_converted_like_one_text_part():
    assert Ask()._render_reply("**done**", _command("slack")) == "*done*"


def test_the_prompt_names_the_asker_and_tagged_users_by_id():
    prefix = Ask()._prompt_prefix(_command("slack", User(id="U2", name="Alice")))
    assert "You are answering u (user ID u)." in prefix
    assert "Users tagged in this message: Alice (user ID U2)." in prefix
    assert "mention part" in prefix and "<@USER_ID>" in prefix
    assert "tagged in" not in Ask()._prompt_prefix(_command("slack"))


def test_runs_request_the_reply_schema():
    seen = {}

    class FakeAgent:
        async def run(self, prompt, message_history=None, output_type=None):
            seen["output_type"] = output_type
            return "ok"

    assert _run_agent(FakeAgent(), "hello") == "ok"
    assert seen["output_type"] is AgentReply


def test_the_claude_runner_returns_the_structured_reply():
    claude_agent_sdk = pytest.importorskip("claude_agent_sdk")
    from csp_bot.commands.claude_agent import ClaudeAgentRunner
    from csp_bot.tests.test_claude_agent import _toolset

    seen = {}

    async def fake_query(*, prompt, options):
        seen["output_format"] = options.output_format
        yield claude_agent_sdk.ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s",
            result="",
            structured_output={"parts": [{"type": "text", "markdown": "hi "}, {"type": "mention", "user_id": "U2"}]},
        )

    result = asyncio.run(ClaudeAgentRunner(_toolset(), query_fn=fake_query).run("hello", output_type=AgentReply))
    assert seen["output_format"] == {"type": "json_schema", "schema": AgentReply.model_json_schema()}
    assert result.output == AgentReply(parts=[ReplyText(markdown="hi "), ReplyMention(user_id="U2")])


def test_the_reply_schema_passes_the_claude_cli_strict_check():
    # The Claude CLI rejects unknown keywords such as pydantic's "discriminator".
    assert '"discriminator"' not in json.dumps(AgentReply.model_json_schema())


def test_a_claude_code_model_runs_through_the_claude_agent_sdk(monkeypatch):
    pytest.importorskip("claude_agent_sdk")
    from csp_bot.commands.claude_agent import ClaudeAgentRunner

    command = Ask(model_name="claude-code:claude-sonnet-4-6", mcp_servers=[{"url": "https://mcp.example.com/mcp", "prefix": "docs"}])
    monkeypatch.setattr(command, "build_toolset", lambda _command: object())
    runner = command.build_model_agent(_command("slack"), "Be brief.")
    assert isinstance(runner, ClaudeAgentRunner)
    assert (runner._model, runner._instructions) == ("claude-sonnet-4-6", "Be brief.")
    assert [server.prefix for server in runner._mcp_servers] == ["docs"]


def test_the_default_policy_allows_other_channels_the_asker_is_in():
    policy = Ask().build_access_policy(_command("slack"))
    assert (policy.restrict_to_invoking_channel, policy.require_membership, policy.block_dm_reads) == (False, True, True)
