import asyncio
import json
import stat

from pydantic_ai.models.openai_codex import OpenAICodexModel
from pydantic_ai.providers.openai_codex import OpenAICodexCredentials

from csp_bot.commands.codex import CodexAuthFile
from csp_bot.tests.test_agent_command import ConcreteAgentCommand

AUTH = {
    "auth_mode": "chatgpt",
    "OPENAI_API_KEY": None,
    "tokens": {"access_token": "old-access", "refresh_token": "old-refresh", "account_id": "acct", "id_token": "id"},
    "last_refresh": "2026-01-01T00:00:00Z",
}


def test_saves_refreshed_tokens_and_keeps_the_rest_of_the_file(tmp_path):
    path = tmp_path / "auth.json"
    path.write_text(json.dumps(AUTH))
    source = CodexAuthFile(path)

    asyncio.run(source.save(OpenAICodexCredentials(access_token="new-access", refresh_token="new-refresh", account_id="acct")))

    data = json.loads(path.read_text())
    assert data["tokens"] == {"access_token": "new-access", "refresh_token": "new-refresh", "account_id": "acct", "id_token": "id"}
    assert data["auth_mode"] == "chatgpt" and data["last_refresh"] != AUTH["last_refresh"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert asyncio.run(source.load()).refresh_token == "new-refresh"


def test_openai_codex_models_use_the_codex_login_file(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    model = ConcreteAgentCommand().get_model("openai-codex:gpt-x")

    assert isinstance(model, OpenAICodexModel) and model.model_name == "gpt-x"
    source = model._provider._credential_source
    assert isinstance(source, CodexAuthFile) and source.path == tmp_path / "auth.json"
