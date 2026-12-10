"""Adding and removing the accounts of csp-bot identities.

`/perms link`, `/perms unlink`, and the dashboard all edit identities through these functions, so they share one
store and one set of rules: accounts from configuration stay, an account belongs to one identity, an identity linked
through chat exists while it has an account or an email, and every change is audited.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from threading import RLock
from typing import TYPE_CHECKING

from chatom import Account, LinkedIdentity

from csp_bot.audit import AuditEntry

if TYPE_CHECKING:
    from csp_bot import Bot

__all__ = ("IdentityRow", "add_account", "audit_identity", "identity_rows", "remove_account", "remove_email", "remove_identity", "set_email")

# Chat commands and dashboard requests edit identities from different threads; each edit reads, changes,
# and saves the whole stored set, so they take turns.
_LOCK = RLock()


@dataclass
class IdentityRow:
    name: str
    email: str
    accounts: list[tuple[str, bool]]
    """Each account as `backend:id`, and whether it comes from configuration."""
    principal: str


def audit_identity(bot: "Bot", by: str, name: str, detail: str) -> None:
    bot.audit.append(AuditEntry(at=datetime.now(UTC), principal=by, action="identity", room="*", ref=name, detail=detail))


def _stored(bot: "Bot") -> dict[str, LinkedIdentity]:
    return {key: identity.model_copy(deep=True) for key, identity in bot._stored_identities.items()}


def _save(bot: "Bot", stored: dict[str, LinkedIdentity]) -> None:
    """Save the stored identities, dropping any left with no account and no email."""
    bot.save_identities({key: identity for key, identity in stored.items() if identity.refs or identity.email})


def add_account(bot: "Bot", name: str, account: Account, by: str) -> None:
    """Link `account` to identity `name`, creating it. Raises ValueError if another identity has the account."""
    with _LOCK:
        owner = bot.identities().identity_for(account.backend, account.id)
        if owner is not None:
            if owner.name == name:
                return
            raise ValueError(f"{account} is already linked to {owner.name}.")
        stored = _stored(bot)
        stored.setdefault(name, LinkedIdentity(name=name)).refs.add(account)
        _save(bot, stored)
    audit_identity(bot, by, name, f"add {account}")


def remove_account(bot: "Bot", name: str, account: Account, by: str) -> None:
    """Unlink `account` from identity `name`, deleting the identity once it has no account or email.

    Raises ValueError for an account from configuration, or one the identity does not have.
    """
    with _LOCK:
        stored = _stored(bot)
        identity = _stored_identity(bot, stored, name)
        if account not in identity.refs:
            configured = bot.config.identities.get(name)
            if configured is not None and account in configured.refs:
                raise ValueError(f"{account} is linked to {name} through the bot's configuration; remove it there.")
            raise ValueError(f"{account} is not linked to {name}.")
        identity.refs.discard(account)
        _save(bot, stored)
    audit_identity(bot, by, name, f"remove {account}")


def _stored_identity(bot: "Bot", stored: dict[str, LinkedIdentity], name: str) -> LinkedIdentity:
    identity = stored.get(name)
    if identity is None:
        configured = bot.config.identities.get(name)
        raise ValueError(f"{name} has no accounts linked through chat." if configured is not None else f"No identity is named {name}.")
    return identity


def set_email(bot: "Bot", name: str, email: str, by: str) -> None:
    """Set identity `name`'s email address, creating it. Raises ValueError if another identity has the address."""
    with _LOCK:
        owner = bot.identities().identity_for_email(email)
        if owner is not None and owner.name != name:
            raise ValueError(f"{email} already belongs to {owner.name}.")
        stored = _stored(bot)
        stored.setdefault(name, LinkedIdentity(name=name)).email = email
        _save(bot, stored)
    audit_identity(bot, by, name, f"add {email}")


def remove_email(bot: "Bot", name: str, email: str, by: str) -> None:
    """Remove identity `name`'s email address. Raises ValueError unless it is the address set through chat."""
    with _LOCK:
        stored = _stored(bot)
        identity = stored.get(name)
        if identity is None or identity.email != email:
            raise ValueError(f"{email} is not {name}'s email address through chat.")
        identity.email = ""
        _save(bot, stored)
    audit_identity(bot, by, name, f"remove {email}")


def remove_identity(bot: "Bot", name: str, by: str) -> None:
    """Remove everything linked to identity `name` through chat or the dashboard. Accounts from configuration stay."""
    with _LOCK:
        stored = _stored(bot)
        _stored_identity(bot, stored, name)
        del stored[name]
        _save(bot, stored)
    audit_identity(bot, by, name, "remove all")


def identity_rows(bot: "Bot") -> list[IdentityRow]:
    """Every identity with its accounts, by name."""
    rows = []
    for identity in sorted(bot.identities().identities, key=lambda identity: identity.name):
        configured = bot.config.identities.get(identity.name)
        fixed = set(configured.refs) if configured is not None else set()
        accounts = sorted(((str(ref), ref in fixed) for ref in identity.refs), key=lambda account: account[0])
        principal = bot.grants.principal_for_identity(identity.name) or ""
        rows.append(IdentityRow(name=identity.name, email=identity.email, accounts=accounts, principal=principal))
    return rows
