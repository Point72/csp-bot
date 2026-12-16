"""Identity, logs, and management of recent bot messages."""

import re
import secrets
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from logging import getLogger
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from chatom import Account, LinkedIdentity, Message
from chatom.format import Bold, CodeBlock, FormattedMessage, Table, Text
from pydantic import ValidationError

from csp_bot.identities import add_account, remove_account, remove_email, remove_identity, set_email
from csp_bot.message_actions import MessageChangeError, change_message
from csp_bot.permissions import CommandPermissions, Entry, PermissionKind
from csp_bot.structs import BotCommand

from .base import BaseCommand, BaseCommandModel, ReplyCommand, render_text

if TYPE_CHECKING:
    from csp_bot.bot import Bot
    from csp_bot.persistence import StateStore

log = getLogger(__name__)

_KINDS: dict[str, PermissionKind] = {"admin": "admins", "allow": "allowed", "deny": "denied"}
_LABELS = {"admins": "admins", "allowed": "allowed users", "denied": "denied users"}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s:]+\.[^@\s:]+$")
_LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40, "critical": 50}
# The level in a log line such as "[...][thread][logger][INFO]: text", possibly wrapped in color codes.
_LOG_LEVEL = re.compile(r"\]\[(?:\x1b\[[0-9;]*m)?(DEBUG|INFO|WARNING|ERROR|CRITICAL)(?:\x1b\[[0-9;]*m)?\]")
_LOG_WINDOW = 65_536
_AGO = re.compile(r"([0-9]+(?:\.[0-9]+)?)(s|m|h|d)")
_MAX_LISTED = 50
_FILTERED_LOG_WINDOW = 4 * 1024 * 1024


def _take_filters(command: BotCommand, args: list[str]) -> tuple[dict[str, str], list[str]]:
    """Split ``--level``, ``--from``, and ``--to`` off the arguments.

    A user filter takes the next tagged user, in the order they were tagged,
    or else the next argument as a user ID.

    Raises:
        ValueError: For a filter without a usable value.
    """
    filters: dict[str, str] = {}
    tagged = [user.id for user in command.targets if user.id]
    rest: list[str] = []
    remaining = list(args)
    while remaining:
        token = remaining.pop(0)
        if token not in ("--level", "--from", "--to"):
            rest.append(token)
            continue
        key = token[2:]
        if key == "level":
            if not remaining or remaining[0].lower() not in _LEVELS:
                raise ValueError(f"--level takes one of {', '.join(_LEVELS)}")
            filters[key] = remaining.pop(0).lower()
        elif tagged:
            filters[key] = tagged.pop(0)
        elif remaining and remaining[0].startswith("@") and ":" not in remaining[0]:
            # A tag the backend could not resolve to a user, such as a Telegram
            # @username the bot has not seen. Matrix IDs also start with @ but contain a colon.
            raise ValueError(f"Cannot find {remaining[0]}; tag them from the member list or give their user ID")
        elif remaining and not remaining[0].startswith("--"):
            filters[key] = remaining.pop(0)
        else:
            raise ValueError(f"--{key} takes a tagged user or a user ID")
    return filters, rest


def _parse_time(flag: str, value: str, now: datetime) -> datetime:
    """Read a time as a duration before ``now``, such as 2h, or an ISO 8601 date or time, in UTC unless it has an offset."""
    match = _AGO.fullmatch(value)
    if match:
        return now - timedelta(seconds=float(match[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]])
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{flag} takes a duration such as 2h or 1d, or a date or time such as 2026-12-09T13:00") from None
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when


def _take_window(args: list[str], now: datetime) -> tuple[datetime | None, datetime | None, int, list[str]]:
    """Split ``--since``, ``--until``, and ``--last`` off the arguments.

    Raises:
        ValueError: For an option without a usable value.
    """
    since = until = None
    last = 5
    rest: list[str] = []
    remaining = list(args)
    while remaining:
        token = remaining.pop(0)
        if token not in ("--since", "--until", "--last"):
            rest.append(token)
            continue
        if not remaining:
            raise ValueError(f"{token} takes a value")
        value = remaining.pop(0)
        if token == "--last":
            if not value.isdigit() or not 1 <= int(value) <= _MAX_LISTED:
                raise ValueError(f"--last takes a number from 1 to {_MAX_LISTED}")
            last = int(value)
        elif token == "--since":
            since = _parse_time(token, value, now)
        else:
            until = _parse_time(token, value, now)
    if since is not None and until is not None and since >= until:
        raise ValueError("--since must be earlier than --until")
    return since, until, last, rest


def _read_log(path: str, lines: int, filters: dict[str, str]) -> tuple[list[str], bool]:
    """Return the last ``lines`` log lines that match ``filters``, and whether the scan stopped short.

    A line without a level, such as a traceback line, belongs to the entry
    before it. Filters keep whole entries: at or above ``level``, and
    containing every user ID in ``from`` and ``to``. Without filters only
    the last 64 KiB is read; with them, up to 4 MiB.
    """
    window = _FILTERED_LOG_WINDOW if filters else _LOG_WINDOW
    with Path(path).open("rb") as stream:
        stream.seek(0, 2)
        start = max(0, stream.tell() - window)
        stream.seek(start)
        text = stream.read(window).decode("utf-8", errors="replace").splitlines()
    if start:
        text = text[1:]
    if not filters:
        return text[-lines:], False
    threshold = _LEVELS.get(filters.get("level", ""), 0)
    users = [filters[key] for key in ("from", "to") if key in filters]
    entries: list[tuple[int, list[str]]] = []
    for line in text:
        match = _LOG_LEVEL.search(line)
        if match or not entries:
            entries.append((_LEVELS[match.group(1).lower()] if match else 0, [line]))
        else:
            entries[-1][1].append(line)
    kept = [line for level, entry in entries if level >= threshold and all(any(user in line for line in entry) for user in users) for line in entry]
    return kept[-lines:], bool(start) and len(kept) < lines


def _channel_type(value: object) -> str:
    return str(getattr(value, "value", value)).lower()


class ManagementCommand(ReplyCommand):
    """Management commands receive their owning bot during registration."""

    _bot: "Bot"

    def _in_direct_message(self, command: BotCommand) -> bool:
        """Whether the command came from a one-to-one conversation with the bot.

        Group DMs do not count, because they can include users who are not admins.
        """
        msg = command.message
        if msg is None:
            return False
        if msg.channel is not None and _channel_type(msg.channel.channel_type) == "group":
            return False
        if _channel_type((msg.metadata or {}).get("channel_type")) == "group":
            return False
        return self._bot._is_direct_message(msg, command.backend)

    def _is_admin(self, command: BotCommand, scope: str = "") -> bool:
        """Whether the caller is a bot admin, or an admin of the command `scope`."""
        return self._bot.is_admin(command.backend, command.source.id, scope, command.channel_id, command.source)

    def _admin_scopes(self, command: BotCommand) -> list[str]:
        """The commands the caller administers, besides being a bot admin."""
        names = set(self._bot.permissions().commands) | set(self._bot._commands)
        return sorted(name for name in names if self._is_admin(command, name))


class AdminCommand(ManagementCommand):
    """Management command that only a configured management administrator may run."""

    admin = True
    category = "Admin"


class WhoamiCommand(ManagementCommand):
    category = "Account"

    def command(self) -> str:
        return "whoami"

    def name(self) -> str:
        return "Who am I"

    def help(self) -> str:
        return "Show your backend, user ID, channel ID, and management role."

    def usage(self) -> str:
        return "/whoami"

    def execute(self, command: BotCommand) -> Message:
        principals = self._bot.principals(command.backend, command.source.id, command.source)
        commands = self._admin_scopes(command)
        if self._is_admin(command):
            role = "admin"
        elif commands:
            role = "admin of " + ", ".join(f"/{name}" for name in commands)
        else:
            role = "user"
        origin = command.message.channel_id if command.message and command.message.channel_id else command.channel_id
        content = f"Backend: {command.backend}\nUser ID: {command.source.id}\nChannel ID: {origin}\nRole: {role}"
        identities = [self._bot.identities().identity_named(name) for name in sorted(principals) if ":" not in name]
        for identity in filter(None, identities):
            content += f"\nIdentity: {identity.name} ({', '.join(sorted(str(ref) for ref in identity.refs))})"
        return Message(content=render_text(command, content), channel=command.channel, backend=command.backend)


class LogsCommand(AdminCommand):
    def command(self) -> str:
        return "logs"

    def name(self) -> str:
        return "Logs"

    def help(self) -> str:
        return "Show recent bot logs in a DM with the bot or a configured log channel. Admin only."

    def usage(self) -> str:
        return "/logs [lines: 1-200] [--level <level>] [--from <user>] [--to <user>]"

    def execute(self, command: BotCommand) -> Message:
        config = self._bot.config.management
        if command.channel_id not in config.log_channels.get(command.backend, set()) and not self._in_direct_message(command):
            content = render_text(command, "Use a direct message with the bot or a configured log channel to retrieve logs.")
        elif not config.log_file:
            content = render_text(command, "Bot log retrieval is not configured.")
        else:
            try:
                lines, filters = self._arguments(command)
            except ValueError as exc:
                content = render_text(command, f"{exc}Usage: {self.usage()}")
            else:
                try:
                    found, stopped_short = _read_log(config.log_file, lines, filters)
                    tail = "\n".join(found)
                    if len(tail) > 3000:
                        tail = "[truncated]\n" + tail[-3000:]
                    if not tail:
                        tail = "No log lines match." if filters else "Log file is empty."
                    if stopped_short:
                        tail += f"\n[searched the last {_FILTERED_LOG_WINDOW // (1024 * 1024)} MiB; {len(found)} matching lines]"
                    content = FormattedMessage(content=[CodeBlock(content=tail)]).render_for(command.backend)
                except OSError:
                    log.exception("Cannot read configured bot log file")
                    content = render_text(command, "Bot log file is unavailable.")
        return Message(content=content, channel=command.channel, backend=command.backend)

    @staticmethod
    def _arguments(command: BotCommand) -> tuple[int, dict[str, str]]:
        """Return the line count and filters.

        Raises:
            ValueError: With the problem as a sentence, or empty when only the usage applies.
        """
        try:
            filters, rest = _take_filters(command, list(command.args))
        except ValueError as exc:
            raise ValueError(f"{exc}. ") from None
        if len(rest) > 1 or (rest and not rest[0].isdigit()):
            raise ValueError("")
        lines = int(rest[0]) if rest else 50
        if not 1 <= lines <= 200:
            raise ValueError("")
        return lines, filters


class MessagesCommand(AdminCommand):
    def command(self) -> str:
        return "messages"

    def name(self) -> str:
        return "Messages"

    def help(self) -> str:
        return (
            "Browse recent bot messages across rooms, then edit or delete by catalog ID. "
            "--from keeps replies to commands that user ran, and --to keeps replies that mentioned them. "
            "--since and --until keep messages in a time window, given as a duration ago such as 2h or an ISO date or time in UTC. "
            f"--last shows that many messages, up to {_MAX_LISTED}, instead of 5. Admin only."
        )

    def usage(self) -> str:
        return (
            "/messages [list [before-id] [--from <user>] [--to <user>] [--since <time>] [--until <time>] [--last <n>] "
            "| edit <id> <text> | delete <id>]"
        )

    def execute(self, command: BotCommand) -> Message:
        content = render_text(command, f"Usage: {self.usage()}")
        args = command.args or ("list",)
        filters: dict[str, str] = {}
        since = until = None
        last = 5
        if args[0] == "list":
            try:
                filters, rest = _take_filters(command, list(args))
                if "level" in filters:
                    raise ValueError("--level applies to /logs")
                since, until, last, rest = _take_window(rest, datetime.now(UTC))
            except ValueError as exc:
                return Message(content=render_text(command, f"{exc}. Usage: {self.usage()}"), channel=command.channel, backend=command.backend)
            args = tuple(rest)
        if command.channel_id not in self._bot.config.management.message_channels.get(command.backend, set()) and not self._in_direct_message(
            command
        ):
            content = render_text(command, "Use a direct message with the bot or a configured message management channel.")
        elif args[0] == "list" and len(args) <= 2:
            try:
                records, cursor = self._bot._sent_messages.page(
                    command.backend,
                    args[1] if len(args) == 2 else "",
                    sender=filters.get("from", ""),
                    recipient=filters.get("to", ""),
                    since=since,
                    until=until,
                    limit=last,
                )
                # Repeat a relative window as absolute times, so later pages cover the same span.
                window = [f"--{key} {value}" for key, value in filters.items()]
                window += [f"--{name} {value.isoformat(timespec='seconds')}" for name, value in (("since", since), ("until", until)) if value]
                window += [f"--last {last}"] if last != 5 else []
                span = " ".join(f"{name} {value.isoformat(timespec='seconds')}" for name, value in (("since", since), ("until", until)) if value)
                lines = [f"Recent bot messages ({command.backend}){', ' + span if span else ''}, newest first:"]
                for record in records:
                    room = f"{record.channel_name} ({record.channel_id})" if record.channel_name else record.channel_id
                    status = "deleted" if record.deleted else "sent"
                    lines.extend(
                        [
                            f"ID: {record.id} | {record.posted_at.isoformat(timespec='seconds')} | {status}",
                            f"Room: {room} | Native ID: {record.native_id}",
                            *(
                                [f"From: {record.requested_by} | To: {', '.join(record.recipients) or '-'}"]
                                if getattr(record, "requested_by", "")
                                else []
                            ),
                            record.preview,
                            "",
                        ]
                    )
                if not records:
                    lines.append("No recorded messages on this page.")
                if cursor:
                    lines.append(" ".join(["Next: /messages list", cursor, *window]))
                lines.append("Actions: /messages edit <ID> <text> | /messages delete <ID>")
                content = FormattedMessage(content=[CodeBlock(content="\n".join(lines))]).render_for(command.backend)
            except ValueError as exc:
                content = render_text(command, str(exc))
        elif (args[0] == "delete" and len(args) == 2) or (args[0] == "edit" and len(args) >= 3 and " ".join(args[2:]).strip()):
            record = self._bot._sent_messages.get(args[1], command.backend)
            if record is None:
                return Message(
                    content=render_text(command, "Unknown message ID for this backend. Use /messages list."),
                    channel=command.channel,
                    backend=command.backend,
                )
            if record.deleted:
                return Message(
                    content=render_text(command, "That message is already marked deleted."), channel=command.channel, backend=command.backend
                )
            action, text = args[0], " ".join(args[2:])
            rendered = FormattedMessage(content=[Text(content=text)]).render_for(record.backend) if action == "edit" else ""
            try:
                change_message(self._bot, record, action, f"{command.backend}:{command.source.id}", rendered)
                content = render_text(command, f"{'Deleted' if action == 'delete' else 'Edited'} message {record.id} in {record.channel_id}.")
            except MessageChangeError as exc:
                content = render_text(command, exc.reason)
        return Message(content=content, channel=command.channel, backend=command.backend)


class PermsCommand(ManagementCommand):
    """List and change permissions and identities.

    Bot admins manage the bot's permissions, every command's, and identities.
    A command admin manages that command's permissions. Changes are kept in
    the bot's state store; entries from the bot's configuration cannot be
    removed here.
    """

    admin = True
    aliases = ("permissions",)
    category = "Admin"
    summary = "List or change permissions and identities."
    examples = ("/perms", "/perms admin add @alice", "/perms deny add @bob schedule", "/perms link alice slack:U0123")

    def command(self) -> str:
        return "perms"

    def name(self) -> str:
        return "Permissions"

    def help(self) -> str:
        return "List or change who may use the bot and its commands, and link accounts into identities. Admin only."

    def usage(self) -> str:
        return (
            "/perms [command] | /perms <admin|allow|deny> <add|remove> <users> [command] | "
            "/perms identities | /perms link <name> <users or emails> | /perms unlink <name> [users or emails]"
        )

    def execute(self, command: BotCommand) -> Message:
        args = list(command.args)
        if args and args[0] in _KINDS:
            content = self._change(command, args)
        elif args and args[0] in ("link", "unlink"):
            content = self._link(command, args)
        elif args == ["identities"]:
            content = self._list_identities(command)
        elif len(args) <= 1:
            content = self._list(command, self._bot.resolve_command(args[0]) if args else "")
        else:
            content = render_text(command, f"Usage: {self.usage()}")
        return Message(content=content, channel=command.channel, backend=command.backend)

    def _principals(self, command: BotCommand) -> set[str]:
        return self._bot.principals(command.backend, command.source.id, command.source)

    def _account_entry(self, account: Account) -> str:
        identity = self._bot.identities().identity_for(account.backend, account.id)
        return identity.name if identity is not None else str(account)

    def _entry(self, backend: str, token: str) -> str:
        """Return the permission entry for a typed token: an identity name, ``backend:*``, or an account."""
        if self._bot.identities().identity_named(token) is not None or token.endswith(":*"):
            return token
        account = _account(backend, token)
        return self._account_entry(account) if account is not None else token

    def _list(self, command: BotCommand, name: str) -> str:
        permissions = self._bot.permissions()
        if name:
            if name not in self._bot._commands:
                return render_text(command, f"Unknown command: /{name}")
            if not self._is_admin(command, name):
                return render_text(command, f"Only a bot admin or an admin of /{name} can view its permissions.")
            scopes = [name]
        else:
            scopes = [""] if self._is_admin(command) else []
            scopes += [name for name in self._admin_scopes(command) if name in permissions.commands]
        lines = []
        for scope in scopes:
            merged, configured = permissions.scope(scope), self._bot.config.permissions.scope(scope)
            lines.append(f"/{scope}" if scope else "Bot")
            for kind, label in _LABELS.items():
                fixed = {_show(entry) for entry in getattr(configured, kind)}
                shown = sorted({_show(entry) for entry in getattr(merged, kind)})
                text = ", ".join(f"{entry} (config)" if entry in fixed else entry for entry in shown)
                lines.append(f"  {label}: {text or ('no restriction' if kind == 'allowed' else 'none')}")
        return FormattedMessage(content=[CodeBlock(content="\n".join(lines))]).render_for(command.backend)

    def _change(self, command: BotCommand, args: list[str]) -> str:
        if len(args) < 2 or args[1] not in ("add", "remove"):
            return render_text(command, f"Usage: {self.usage()}")
        kind, adding, rest = _KINDS[args[0]], args[1] == "add", args[2:]
        scope = self._bot.resolve_command(rest.pop()) if rest and self._bot.resolve_command(rest[-1]) in self._bot._commands else ""
        backend = command.backend
        entries = [self._account_entry(Account(backend=backend, id=user.id)) for user in command.targets if user.id]
        entries += [self._entry(backend, token) for token in rest]
        if not entries:
            return render_text(command, f"Usage: {self.usage()}")
        permissions = self._bot.permissions()
        if not self._is_admin(command, scope):
            who = f"a bot admin or an admin of /{scope}" if scope else "a bot admin"
            return render_text(command, f"Only {who} can change these permissions.")
        if self._bot._state_store is None:
            return render_text(command, "Permission changes need a configured state store.")

        stored = self._bot._stored_permissions.model_copy(deep=True)
        target = stored.commands.setdefault(scope, CommandPermissions()) if scope else stored
        current: list = getattr(target, kind)
        fixed = self._bot.config.permissions.scope(scope).keys(kind)
        was_open = kind == "allowed" and not permissions.scope(scope).keys("allowed")
        where = f"/{scope} {_LABELS[kind]}" if scope else f"bot {_LABELS[kind]}"
        lines = []
        for entry in entries:
            if adding and (entry in current or entry in fixed):
                lines.append(f"{entry} is already in {where}.")
            elif adding:
                current.append(entry)
                lines.append(f"Added {entry} to {where}.")
            elif entry in current:
                current.remove(entry)
                lines.append(f"Removed {entry} from {where}.")
            elif entry in fixed:
                lines.append(f"{entry} is in {where} through the bot's configuration; remove it there.")
            else:
                lines.append(f"{entry} is not in {where}.")
        if was_open and adding and current:
            lines.append(f"Only allowed users can now use {'/' + scope if scope else 'the bot'}.")
        self._bot.save_permissions(stored)
        log.info("Permissions %s %s %s=%s backend=%s by user=%s", args[0], args[1], scope or "bot", entries, backend, command.source.id)
        return render_text(command, "\n".join(lines))

    def _list_identities(self, command: BotCommand) -> str:
        if not self._is_admin(command):
            return render_text(command, "Only a bot admin can view identities.")
        lines = []
        for identity in sorted(self._bot.identities().identities, key=lambda identity: identity.name):
            configured = self._bot.config.identities.get(identity.name)
            fixed = configured.refs if configured is not None else set()
            accounts = ", ".join(f"{ref} (config)" if ref in fixed else str(ref) for ref in sorted(identity.refs, key=str))
            email = f" <{identity.email}>" if identity.email else ""
            lines.append(f"{identity.name}{email}: {accounts or 'no accounts'}")
        return FormattedMessage(content=[CodeBlock(content="\n".join(lines) or "No identities.")]).render_for(command.backend)

    def _link(self, command: BotCommand, args: list[str]) -> str:
        unlinking = args[0] == "unlink"
        if len(args) < 2 or ":" in args[1] or args[1].endswith("*"):
            return render_text(command, f"Usage: {self.usage()}")
        name, backend = args[1], command.backend
        if not self._is_admin(command):
            return render_text(command, "Only a bot admin can link accounts.")
        if self._bot._state_store is None:
            return render_text(command, "Linking accounts needs a configured state store.")
        accounts = [Account(backend=backend, id=user.id) for user in command.targets if user.id]
        emails = []
        for token in args[2:]:
            account = None if _EMAIL.match(token) else _account(backend, token)
            if account is not None:
                accounts.append(account)
            elif _EMAIL.match(token):
                emails.append(token)
            else:
                return render_text(command, f"Not an account or an email address: {token}")
        if not unlinking and not (accounts or emails):
            return render_text(command, f"Usage: {self.usage()}")

        by = self._account_entry(Account(backend=command.backend, id=command.source.id))
        lines = []
        for account in accounts:
            try:
                if unlinking:
                    remove_account(self._bot, name, account, by)
                    lines.append(f"Unlinked {account} from {name}.")
                else:
                    add_account(self._bot, name, account, by)
                    lines.append(f"Linked {account} to {name}.")
            except ValueError as exc:
                lines.append(str(exc))
        if unlinking and not accounts and not emails:
            edits = [(lambda: remove_identity(self._bot, name, by), f"Removed everything linked to {name} through chat.")]
        elif unlinking:
            edits = [(lambda email=email: remove_email(self._bot, name, email, by), f"Removed {email} from {name}.") for email in emails]
        else:
            edits = [(lambda email=email: set_email(self._bot, name, email, by), f"Set {name}'s email address to {email}.") for email in emails]
        for edit, done in edits:
            try:
                edit()
                lines.append(done)
            except ValueError as exc:
                lines.append(str(exc))
        log.info("Identity %s %s accounts=%s emails=%s by user=%s", args[0], name, accounts, emails, command.source.id)
        return render_text(command, "\n".join(lines))


class LookupCommand(ManagementCommand):
    """Look up a user or a room on a backend: what the backend knows, and what csp-bot links to it."""

    category = "Admin"

    def command(self) -> str:
        return "lookup"

    def name(self) -> str:
        return "Lookup"

    def help(self) -> str:
        return "Look up a user or room by id, name, email, or handle, in a DM with the bot or a configured log channel. Bot admins only."

    def usage(self) -> str:
        return "/lookup user <query> | /lookup room <query>; prefix the query with backend: to search another backend"

    # Lookups wait on backend APIs, so they run here instead of on the thread that runs every command
    _executor: ClassVar[ThreadPoolExecutor] = ThreadPoolExecutor(max_workers=2, thread_name_prefix="csp-bot-lookup")
    _pending: ClassVar[dict[str, Future]] = {}
    poll_seconds: ClassVar[float] = 0.25

    @staticmethod
    def _key(command: BotCommand) -> str:
        return f"lookup:{command.backend}:{command.source.id}:{command.channel_id}:{command.id}"

    def preexecute(self, command: BotCommand) -> BotCommand:
        key = self._key(command)
        if key not in self._pending:
            self._pending[key] = self._executor.submit(self._reply, command)
        command.delay = datetime.now(UTC) + timedelta(seconds=self.poll_seconds)
        return command

    def execute(self, command: BotCommand) -> Message | list[BotCommand]:
        key = self._key(command)
        future = self._pending.get(key)
        if future is None:
            # Run without preparing, as a schedule may: start the lookup now
            command = self.preexecute(command)
            return [command]
        if not future.done():
            command.delay = datetime.now(UTC) + timedelta(seconds=self.poll_seconds)
            return [command]
        del self._pending[key]
        try:
            content = future.result()
        except Exception:
            log.exception("Lookup failed")
            content = render_text(command, "The lookup failed; see the bot's log.")
        return Message(content=content, channel=command.channel, backend=command.backend)

    def _reply(self, command: BotCommand) -> str:
        from csp_bot.directory import NotConnected, lookup_room, lookup_user, seen_only_note

        try:
            return self._lookup(command, lookup_user, lookup_room, seen_only_note)
        except NotConnected as exc:
            return render_text(command, f"{exc}.")

    def _lookup(self, command: BotCommand, lookup_user, lookup_room, seen_only_note) -> str:

        args = list(command.args)
        if len(args) < 2 or args[0] not in ("user", "room"):
            return render_text(command, f"Usage: {self.usage()}")
        if not self._is_admin(command):
            return render_text(command, "Only a bot admin can look up users and rooms.")
        log_channels = self._bot.config.management.log_channels.get(command.backend, set())
        if command.channel_id not in log_channels and not self._in_direct_message(command):
            return render_text(command, "Use a direct message with the bot or a configured log channel to look up users and rooms.")
        kind, query = args[0], " ".join(args[1:])
        backend = command.backend
        prefix, _, rest = query.partition(":")
        if rest and prefix in self._bot._adapters:
            backend, query = prefix, rest
        if kind == "user":
            match = lookup_user(self._bot, backend, query)
            if match is None:
                return render_text(command, " ".join(filter(None, [f"No user matches {query} on {backend}.", seen_only_note(backend)])))
            user = match.user
            rows = [("Backend", backend), ("Id", user.id), ("Name", user.name), ("Handle", user.handle), ("Email", user.email)]
            rows += [("Identity", match.identity or "none"), ("Principal", match.principal or "none")]
            if match.seen_only:
                rows.append(("Note", seen_only_note(backend)))
            return _table(command, f"User {query}", rows)
        room = lookup_room(self._bot, backend, query)
        if room is None:
            return render_text(command, f"No room named {query} on {backend}.")
        kind_name = getattr(room.channel_type, "value", room.channel_type)
        rows = [("Backend", backend), ("Id", room.id), ("Name", room.name), ("Kind", str(kind_name)), ("Topic", room.topic or "")]
        rows.append(("Grants", self._room_grants(command, backend, room.id)))
        return _table(command, f"Room {query}", rows)

    def _room_grants(self, command: BotCommand, backend: str, channel_id: str) -> str:
        """The grants on a room within the caller's admin scope, through the principal their chat identity links to."""
        from csp_gateway.server.middleware.principals import Principal

        identity = self._bot.identities().identity_for(command.backend, command.source.id)
        principal_id = self._bot.grants.principal_for_identity(identity.name) if identity is not None else None
        if not principal_id:
            return "No principal is linked to you, so grants are not shown."
        grants = self._bot.grants
        viewer = Principal(id=principal_id)
        shown = [grant for grant in grants.grants_covering(backend, channel_id) if grants.within_scope(grant.rooms, viewer)]
        return (
            "; ".join(
                f"{', '.join(grant.subjects)}: {'deny ' if grant.effect == 'deny' else ''}{', '.join(grant.verbs)} on {', '.join(grant.rooms)}"
                for grant in shown
            )
            or "none"
        )


def _table(command: BotCommand, title: str, rows: list[tuple[str, str]]) -> str:
    message = FormattedMessage()
    message.content.append(Bold(child=Text(content=title)))
    message.content.append(Table.from_dict_list([{"Field": key, "Value": value} for key, value in rows], columns=["Field", "Value"]))
    return message.render_for(command.backend)


class LinkCommand(ManagementCommand):
    """Link your own accounts on different backends with a one-time code.

    ``/link`` in a direct message with the bot returns a code. Sending
    ``/link <code>`` from another account links the two, so permissions given
    to either apply to both. Whoever sends the code is linked, so it must be
    kept private.
    """

    category = "Account"
    examples = ("/link", "/link 3f9c1a2b", "/link remove")

    _NAMESPACE = "link-codes"
    _CODE_SECONDS = 600

    def command(self) -> str:
        return "link"

    def name(self) -> str:
        return "Link accounts"

    def help(self) -> str:
        return "Link your accounts on different chat platforms, so permissions given to one apply to all."

    def usage(self) -> str:
        return "/link | /link <code> | /link remove"

    def execute(self, command: BotCommand) -> Message:
        store = self._bot._state_store
        account = Account(backend=command.backend, id=command.source.id)
        if store is None:
            content = "Linking accounts needs a configured state store."
        elif not command.source.id:
            content = "Your user ID is unknown, so this account cannot be linked."
        elif not command.args:
            content = self._issue(command, store, account)
        elif command.args == ("remove",):
            content = self._remove(account)
        elif len(command.args) == 1:
            content = self._redeem(command, store, account)
        else:
            content = f"Usage: {self.usage()}"
        return Message(content=render_text(command, content), channel=command.channel, backend=command.backend)

    def _issue(self, command: BotCommand, store: "StateStore", account: Account) -> str:
        if not self._in_direct_message(command):
            return "Send /link in a direct message with the bot, so the code stays private."
        code = secrets.token_hex(4)
        store.put(self._NAMESPACE, code, str(account), ttl_seconds=self._CODE_SECONDS)
        return (
            f"Send /link {code} to the bot from your other account within {self._CODE_SECONDS // 60} minutes. "
            "Keep the code private: whoever sends it is linked to this account."
        )

    def _redeem(self, command: BotCommand, store: "StateStore", account: Account) -> str:
        code = command.args[0].lower()
        value = store.get(self._NAMESPACE, code)
        if not value:
            return "That code is unknown or has expired. Send /link again for a new one."
        store.delete(self._NAMESPACE, code)
        issuer = Account.model_validate(value)
        if issuer == account:
            return "Send the code from your other account."
        identities = self._bot.identities()
        first, second = identities.identity_for(issuer.backend, issuer.id), identities.identity_for(account.backend, account.id)
        if first is not None and second is not None:
            if first.name == second.name:
                return f"These accounts are already linked as {first.name}."
            return f"These accounts belong to different identities, {first.name} and {second.name}. Ask a bot admin to combine them."
        stored = {key: identity.model_copy(deep=True) for key, identity in self._bot._stored_identities.items()}
        existing = first or second
        name = existing.name if existing is not None else self._new_name(command, stored)
        stored.setdefault(name, LinkedIdentity(name=name)).refs.update({issuer, account})
        stored[name].refs -= self._configured_refs(name)
        self._bot.save_identities(stored)
        log.info("Self-service link of %s and %s as %s", issuer, account, name)
        return f"Linked {issuer} and {account} as {name}."

    def _remove(self, account: Account) -> str:
        identity = self._bot.identities().identity_for(account.backend, account.id)
        if identity is None:
            return "This account is not linked to any other."
        stored = {key: value.model_copy(deep=True) for key, value in self._bot._stored_identities.items()}
        if account not in stored.get(identity.name, LinkedIdentity()).refs:
            return f"This account is linked to {identity.name} through the bot's configuration. Ask the bot's operator to change it."
        stored[identity.name].refs.discard(account)
        if not stored[identity.name].refs and not stored[identity.name].email:
            del stored[identity.name]
        self._bot.save_identities(stored)
        return f"Unlinked {account} from {identity.name}."

    def _configured_refs(self, name: str) -> set[Account]:
        configured = self._bot.config.identities.get(name)
        return set(configured.refs) if configured is not None else set()

    def _new_name(self, command: BotCommand, stored: dict[str, LinkedIdentity]) -> str:
        base = re.sub(r"[^a-z0-9_.-]", "", (command.source.handle or command.source.name or "").lower()) or "user"
        name, number = base, 2
        while self._bot.identities().identity_named(name) is not None or name in stored:
            name, number = f"{base}{number}", number + 1
        return name


def _account(backend: str, token: str) -> Account | None:
    """Read ``backend:user_id``, or a bare user ID on ``backend``."""
    try:
        return Account.model_validate(token if ":" in token else f"{backend}:{token}")
    except ValidationError:
        return None


def _show(entry: Entry) -> str:
    if isinstance(entry, LinkedIdentity):
        return entry.name or " + ".join(sorted(str(ref) for ref in entry.refs))
    return str(entry)


class WhoamiCommandModel(BaseCommandModel):
    command: type[BaseCommand] = WhoamiCommand


class LookupCommandModel(BaseCommandModel):
    command: type[BaseCommand] = LookupCommand


class LogsCommandModel(BaseCommandModel):
    command: type[BaseCommand] = LogsCommand


class MessagesCommandModel(BaseCommandModel):
    command: type[BaseCommand] = MessagesCommand


class PermsCommandModel(BaseCommandModel):
    command: type[BaseCommand] = PermsCommand


class LinkCommandModel(BaseCommandModel):
    command: type[BaseCommand] = LinkCommand
