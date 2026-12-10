"""csp-gateway's authorization hook, decided by csp-bot's room grants.

Configure it on csp-gateway's `MountPrincipalMiddleware`:

    authorizer:
      _target_: csp_bot.BotAuthorizer

The bot binds its grants and audit log to it when the web app starts. Until
then it refuses everything.
"""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from chatom import Message
from csp_gateway.server.web.authorization import ALLOW, Authorizer, Decision, Verb
from pydantic import PrivateAttr

from csp_bot.audit import AuditEntry, AuditLog
from csp_bot.grants import BotVerb, GrantStore

if TYPE_CHECKING:
    from csp_gateway.server.middleware.principals import Principal

__all__ = ("BotAuthorizer", "message_room")

# The bot verb each csp-gateway verb asks for, away from a message's room
_BOT_VERBS: dict[str, BotVerb] = {"read": "read", "send": "post", "stage": "stage", "approve": "approve", "approve_own": "admin"}


def message_room(message: Message) -> tuple[str, str, str]:
    """The backend, channel id, and channel name a message is for.

    The backend in metadata wins over the message's own field, as it does when the bot routes the message.
    """
    backend = (message.metadata or {}).get("backend") or message.backend or ""
    return str(backend), message.channel_id or "", message.channel_name or ""


class BotAuthorizer(Authorizer):
    """Decides requests with csp-bot's room grants.

    Records sent or staged to `messages_out` are decided by the room each message is for:

    - `send` needs `post`, and `stage` needs `stage`;
    - `approve` needs `approve`, and `approve_own` (approving one's own staged message) needs `admin`;
    - `read` needs `read`.

    Every other request, including reads of raw channels, needs the verb on `*`.

    An allowed send or stage is stamped with the principal (`metadata["owner"]`) and how it arrived
    (`metadata["source"]`, `api` or `staged`), replacing anything the client set.
    """

    _grants: GrantStore | None = PrivateAttr(default=None)
    _audit: AuditLog | None = PrivateAttr(default=None)
    _channel: str = PrivateAttr(default="messages_out")

    def bind(self, grants: GrantStore, audit: AuditLog, channel: str = "messages_out") -> None:
        self._grants = grants
        self._audit = audit
        self._channel = channel

    def authorize(self, principal: "Principal | None", verb: Verb, channel: str, item: Any = None) -> Decision:
        grants = self._grants
        if grants is None:
            return Decision(allowed=False, reason="csp-bot is not ready")
        if principal is None:
            return Decision(allowed=False, reason="Not signed in")
        subjects = grants.subjects_for(principal)
        if channel == self._channel and isinstance(item, Message):
            return self._decide_message(principal, subjects, verb, item)
        bot_verb = _BOT_VERBS[verb]
        # Only a grant on `*` matches a backend named `*`, since a room pattern's backend cannot be a glob
        if grants.allows(subjects, bot_verb, "*", ""):
            return ALLOW
        return Decision(allowed=False, reason=f"{principal.id} may not {bot_verb} {channel}")

    def _decide_message(self, principal: "Principal", subjects: set[str], verb: Verb, message: Message) -> Decision:
        backend, channel_id, channel_name = message_room(message)
        room = f"{backend}:{channel_id or channel_name}"
        bot_verb = _BOT_VERBS[verb]
        if self._grants.allows(subjects, bot_verb, backend, channel_id):
            if verb in ("send", "stage"):
                message.metadata = {**(message.metadata or {}), "owner": principal.id, "source": "api" if verb == "send" else "staged"}
            if verb == "send":
                self._record(principal, "post", room, True)
            return ALLOW

        reason = f"{principal.id} may not {bot_verb} to {room}"
        if verb == "send" and self._grants.allows(subjects, "stage", backend, channel_id):
            reason = f"{principal.id} may only stage messages for {room}; POST to /stage/{self._channel} instead"
        # Allowed stages, releases, and rejections are recorded from the staging events, which name the principal
        if verb != "read":
            self._record(principal, {"send": "post", "stage": "stage"}.get(verb, "approve"), room, False)
        return Decision(allowed=False, reason=reason)

    def _record(self, principal: "Principal", action: str, room: str, allowed: bool) -> None:
        if self._audit is not None:
            self._audit.append(AuditEntry(at=datetime.now(UTC), principal=principal.id, action=action, room=room, allowed=allowed))
