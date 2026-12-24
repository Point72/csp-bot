"""Webhooks: JSON posted to the bot over REST, routed to rooms by rules and given to listeners."""

import hashlib
import hmac
import json
import re
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any

from chatom import Channel, Message
from chatom.format import FormattedMessage, LineBreak, Text
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr, field_validator

from csp_bot.audit import AuditEntry

if TYPE_CHECKING:
    from csp_bot.bot import Bot

__all__ = ("Webhook", "WebhookEvent", "WebhookRule", "add_signed_webhook_route", "add_webhook_route", "webhook_action")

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
    room: str = Field(description="Where the message goes, as `backend:<channel id or name>`.")
    template: str = Field(description="The message's text. `{dotted.path}` is replaced by that value of the payload, or nothing when it has none.")
    stage: bool = Field(
        default=False,
        description="Hold the message as a staged message until someone with approve on its room releases it. Needs `allow_send_messages`.",
    )

    @field_validator("room")
    @classmethod
    def _check_room(cls, room: str) -> str:
        backend, _, channel = room.partition(":")
        if not backend or not channel:
            raise ValueError(f"Room {room!r} must be 'backend:<channel id or name>'")
        return room

    def matches(self, payload: Any) -> bool:
        return all((value := _lookup(payload, path)) is not _MISSING and fnmatchcase(str(value), pattern) for path, pattern in self.when.items())

    def message(self, event: "WebhookEvent", channel: Channel | None = None) -> Message:
        """Return the rule's message for the event, with its text escaped for the room's backend.

        ``channel`` is the rule's room once its name has been looked up. Without it the room is taken as a channel id.
        """

        def value(match: re.Match) -> str:
            found = _lookup(event.payload, match.group(1))
            return "" if found is _MISSING else str(found)

        backend, _, room = self.room.partition(":")
        formatted = FormattedMessage()
        for index, line in enumerate(_FIELD.sub(value, self.template).split("\n")):
            if index:
                formatted.content.append(LineBreak())
            formatted.content.append(Text(content=line))
        return Message(
            content=formatted.render_for(backend),
            channel=channel or Channel(id=room),
            backend=backend,
            metadata={"backend": backend, "owner": event.principal, "source": "webhook", "webhook": event.name},
        )


class Webhook(BaseModel):
    """A named webhook. Without rules, its payloads only reach the listeners that name it."""

    rules: list[WebhookRule] = Field(default_factory=list, description="Each rule a payload matches posts its message.")
    secret: SecretStr | None = Field(
        default=None,
        description="Shared secret for a sender that cannot send an API key. Such a sender posts to /bot/webhooks/<name> and signs "
        "the body with it: the hex HMAC-SHA256 of the body, in `signature_header`.",
    )
    signature_header: str = Field(
        default="X-Hub-Signature-256", description="The header a signed request has its signature in. A `sha256=` in front of it is ignored."
    )

    def signed_by(self, body: bytes, signature: str) -> bool:
        """Whether ``signature`` is the webhook's secret's signature of ``body``."""
        if self.secret is None or not signature:
            return False
        expected = hmac.new(self.secret.get_secret_value().encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature.removeprefix("sha256=").lower(), expected)


class WebhookEvent(BaseModel):
    """One payload posted to a webhook."""

    name: str
    payload: Any
    principal: str
    """The id of the principal that posted it."""
    received_at: datetime


def _audit(bot: "Bot", principal: str, name: str, allowed: bool, detail: str = "") -> None:
    bot.audit.append(AuditEntry(at=datetime.now(UTC), principal=principal, action="webhook", room="*", allowed=allowed, ref=name, detail=detail))


def _receive(bot: "Bot", name: str, body: bytes, principal: str) -> dict[str, str]:
    """Give the bot a webhook's payload from a caller already allowed to post it."""
    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(400, "The body must be JSON") from None
    if not bot.receive_webhook(WebhookEvent(name=name, payload=payload, principal=principal, received_at=datetime.now(UTC))):
        _audit(bot, principal, name, False, "the bot is not running")
        raise HTTPException(503, "The bot is not running")
    _audit(bot, principal, name, True)
    return {"webhook": name}


def add_webhook_route(router: APIRouter, bot: "Bot") -> None:
    @router.post("/bot/webhooks/{name}", tags=["Bot"], status_code=202)
    async def receive_webhook(request: Request, name: str) -> dict[str, str]:
        principal = getattr(request.state, "principal", None)
        if principal is None:
            raise HTTPException(401, "Not signed in")
        if not bot.grants.allows(bot.grants.subjects_for(principal), webhook_action(name), "*", ""):
            _audit(bot, principal.id, name, False)
            raise HTTPException(403, f"{principal.id} may not post to webhook {name}")
        if name not in bot.config.webhooks:
            raise HTTPException(404, f"Unknown webhook {name}")
        return _receive(bot, name, await request.body(), principal.id)


def add_signed_webhook_route(router: APIRouter, bot: "Bot") -> None:
    """Mount the route for senders that sign the body with a webhook's secret, outside the routes that need an API key."""

    @router.post("/bot/webhooks/{name}", tags=["Bot"], status_code=202)
    async def receive_signed_webhook(request: Request, name: str) -> dict[str, str]:
        webhook = bot.config.webhooks.get(name)
        if webhook is None or webhook.secret is None:
            raise HTTPException(404, f"Unknown webhook {name}")
        body, principal = await request.body(), f"webhook:{name}"
        if not webhook.signed_by(body, request.headers.get(webhook.signature_header, "")):
            _audit(bot, principal, name, False, "the signature does not match")
            # Not 403: outside the API the gateway answers that with its sign-in page
            raise HTTPException(401, "The signature does not match")
        return _receive(bot, name, body, principal)
