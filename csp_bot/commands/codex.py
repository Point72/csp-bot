import json
import os
from datetime import UTC, datetime
from pathlib import Path

from pydantic_ai.providers.openai_codex import OpenAICodexCredentials

__all__ = ("CodexAuthFile",)


class CodexAuthFile:
    """Codex credentials stored in the Codex CLI's ``auth.json``.

    Codex refresh tokens are single use. PydanticAI reads ``auth.json`` by
    default but never writes it, so after a refresh the file holds a spent
    token and the bot cannot sign in after a restart. This source writes the
    refreshed tokens back to the file.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "auth.json"

    async def load(self) -> OpenAICodexCredentials:
        return OpenAICodexCredentials.from_codex_cli_auth(json.loads(self.path.read_text()))

    async def save(self, credentials: OpenAICodexCredentials) -> None:
        data = json.loads(self.path.read_text())
        data["tokens"].update(
            access_token=credentials.access_token,
            refresh_token=credentials.refresh_token,
            account_id=credentials.account_id,
        )
        data["last_refresh"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        temp = self.path.with_name(f"{self.path.name}.tmp")
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
            json.dump(data, file, indent=2)
        os.replace(temp, self.path)
