"""Webhooks: JSON posted to the bot over REST, routed to rooms by rules and given to listeners."""

import re
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any

from chatom import Channel, Message
from chatom.format import FormattedMessage, LineBreak, Text
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from csp_bot.audit import AuditEntry

if TYPE_CHECKING:
    from csp_bot.bot import Bot

__all__ = ("Webhook", "WebhookEvent", "WebhookRule", "add_webhook_route", "webhook_action")

_MISSING = object()
_FIELD = re.compile(r"\{([^{}\s]+)\}")


def webhook_action(name: str) -> str:
    """The action a principal needs to post to the webhook."""
    return f"webhook.{name}.send"


def _lookup(payload: Any, path: str) -> Any:
    """Return the value at a dotted path, such as ``alerts.0.labels.severity``, or ``_MISSING``."""
    value = payload
    for part in path.split("."):
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return _MISSING
    return value


class WebhookRule(BaseModel):
    """Posts a message to a room for each payload that matches."""

    when: dict[str, str] = Field(
        default_factory=dict,
        description="Dotted paths into the payload and a glob each value must match. Every one must match; with none, every payload matches.",
    )
    room: str = Field(description="Where the message goes, as `backend:<channel id>`.")
    template: str = Field(description="The message's text. `{dotted.path}` is replaced by that value of the payload, or nothing when it has none.")

    @field_validator("room")
    @classmethod
    def _check_room(cls, room: str) -> str:
        backend, _, channel = room.partition(":")
        if not backend or not channel:
            raise ValueError(f"Room {room!r} must be 'backend:<channel id>'")
        return room

    def matches(self, payload: Any) -> bool:
        return all((value := _lookup(payload, path)) is not _MISSING and fnmatchcase(str(value), pattern) for path, pattern in self.when.items())

    def message(self, event: "WebhookEvent") -> Message:
        """Return the rule's message for the event, with its text escaped for the room's backend."""

        def value(match: re.Match) -> str:
            found = _lookup(event.payload, match.group(1))
            return "" if found is _MISSING else str(found)

        backend, _, channel = self.room.partition(":")
        formatted = FormattedMessage()
        for index, line in enumerate(_FIELD.sub(value, self.template).split("\n")):
            if index:
                formatted.content.append(LineBreak())
            formatted.content.append(Text(content=line))
        return Message(
            content=formatted.render_for(backend),
            channel=Channel(id=channel),
            backend=backend,
            metadata={"backend": backend, "owner": event.principal, "source": "webhook", "webhook": event.name},
        )


class Webhook(BaseModel):
    """A named webhook. Without rules, its payloads only reach the listeners that name it."""

    rules: list[WebhookRule] = Field(default_factory=list, description="Each rule a payload matches posts its message.")


class WebhookEvent(BaseModel):
    """One payload posted to a webhook."""

    name: str
    payload: Any
    principal: str
    """The id of the principal that posted it."""
    received_at: datetime


def add_webhook_route(router: APIRouter, bot: "Bot") -> None:
    @router.post("/bot/webhooks/{name}", tags=["Bot"], status_code=202)
    async def receive_webhook(request: Request, name: str) -> dict[str, str]:
        principal = getattr(request.state, "principal", None)
        if principal is None:
            raise HTTPException(401, "Not signed in")

        def audit(allowed: bool, detail: str = "") -> None:
            bot.audit.append(
                AuditEntry(at=datetime.now(UTC), principal=principal.id, action="webhook", room="*", allowed=allowed, ref=name, detail=detail)
            )

        if not bot.grants.allows(bot.grants.subjects_for(principal), webhook_action(name), "*", ""):
            audit(False)
            raise HTTPException(403, f"{principal.id} may not post to webhook {name}")
        if name not in bot.config.webhooks:
            raise HTTPException(404, f"Unknown webhook {name}")
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(400, "The body must be JSON") from None
        if not bot.receive_webhook(WebhookEvent(name=name, payload=payload, principal=principal.id, received_at=datetime.now(UTC))):
            audit(False, "the bot is not running")
            raise HTTPException(503, "The bot is not running")
        audit(True)
        return {"webhook": name}
