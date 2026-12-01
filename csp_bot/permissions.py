"""Who may use the bot and each of its commands.

Permissions come from two layers. The bot's configuration is fixed: chat
commands cannot remove what it grants or denies. Changes made with ``/perms``
are kept in the bot's state store and merged on top.

A permission entry names a person or an account:

- an identity name, such as ``"alice"``, from the bot's ``identities``;
- ``"backend:user_id"``, such as ``"slack:U0123"``, for one account;
- ``"backend:*"``, for everyone on that backend;
- a :class:`chatom.Account`, the typed form of ``"backend:user_id"``;
- a :class:`chatom.LinkedIdentity`, an inline person with several accounts.
"""

from typing import Literal

from ccflow import BaseModel
from chatom import Account, LinkedIdentity
from pydantic import Field

__all__ = ("CommandPermissions", "Entry", "Permissions", "entry_keys")

# str comes last: listed first, pydantic serializes a LinkedIdentity entry as its repr.
Entry = LinkedIdentity | Account | str

PermissionKind = Literal["admins", "allowed", "denied"]


def entry_keys(entry: Entry) -> set[str]:
    """Return the identity names and ``backend:user_id`` keys an entry matches."""
    if isinstance(entry, Account):
        return {str(entry)}
    if isinstance(entry, LinkedIdentity):
        return {str(ref) for ref in entry.refs} | ({entry.name} if entry.name else set())
    return {entry}


class CommandPermissions(BaseModel):
    """Admins, allowed users, and denied users for one scope."""

    admins: list[Entry] = Field(default_factory=list, description="People with admin rights in this scope.")
    allowed: list[Entry] = Field(default_factory=list, description="If not empty, only these people have access.")
    denied: list[Entry] = Field(default_factory=list, description="People without access, unless they are admins.")

    def keys(self, kind: PermissionKind) -> set[str]:
        return {key for entry in getattr(self, kind) for key in entry_keys(entry)}

    def union(self, other: "CommandPermissions") -> "CommandPermissions":
        return CommandPermissions(admins=self.admins + other.admins, allowed=self.allowed + other.allowed, denied=self.denied + other.denied)


class Permissions(CommandPermissions):
    """Bot-wide permissions, with per-command permissions under ``commands``.

    Checks take the caller's principals: their ``backend:user_id``, their
    ``backend:*``, and the name of their identity if they have one. Access is
    decided in this order:

    1. A bot admin may run every command. A command admin may run that command.
    2. Admin-only commands are refused to everyone else.
    3. A user denied for the bot or for the command is refused.
    4. If the bot or the command lists allowed users, the user must be among them.
    """

    commands: dict[str, CommandPermissions] = Field(default_factory=dict, description="Command name to that command's permissions.")

    def union(self, other: "CommandPermissions") -> "Permissions":
        merged = super().union(other)
        commands = dict(self.commands)
        for name, scope in getattr(other, "commands", {}).items():
            commands[name] = commands[name].union(scope) if name in commands else scope
        return Permissions(admins=merged.admins, allowed=merged.allowed, denied=merged.denied, commands=commands)

    def scope(self, command: str = "") -> CommandPermissions:
        """Return the bot's permissions, or one command's when ``command`` is given."""
        return self.commands.get(command, CommandPermissions()) if command else self

    def is_admin(self, principals: set[str], command: str = "") -> bool:
        """Whether the caller is a bot admin, or an admin of ``command``."""
        return bool(principals & self.keys("admins")) or (bool(command) and bool(principals & self.scope(command).keys("admins")))

    def administers_any(self, principals: set[str]) -> bool:
        """Whether the caller is a bot admin or an admin of any command."""
        return self.is_admin(principals) or any(self.is_admin(principals, name) for name in self.commands)

    def may_use_bot(self, principals: set[str], access_channel_member: bool | None = None) -> bool:
        """Whether the caller may talk to the bot at all.

        ``access_channel_member`` says whether the caller is in the backend's
        user access channels, or is None when none are configured. Members
        count as allowed.
        """
        if self.administers_any(principals):
            return True
        if principals & self.keys("denied"):
            return False
        allowed = self.keys("allowed")
        if not allowed and access_channel_member is None:
            return True
        return bool(principals & allowed) or bool(access_channel_member)

    def may_run(self, principals: set[str], command: str, admin_only: bool = False) -> bool:
        """Whether the caller may run ``command``. Bot-wide allowed users are checked by :meth:`may_use_bot`."""
        if self.is_admin(principals, command):
            return True
        if admin_only:
            return False
        scope = self.scope(command)
        if principals & (self.keys("denied") | scope.keys("denied")):
            return False
        allowed = scope.keys("allowed")
        return not allowed or bool(principals & allowed)
