"""CSP Bot using chatom for unified chat platform support.

This module provides the Bot class that leverages chatom's unified
interface for working with multiple chat platforms (Slack, Symphony, Discord).

Key features enabled by chatom:
- Unified Message, User, and Channel models
- Cross-platform mention generation
- Backend-specific message formatting
- Entity recognition and parsing
"""

import asyncio
import html
import importlib.metadata as importlib_metadata
import logging
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from csv import reader
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from functools import partial
from io import StringIO
from logging import getLogger
from types import MappingProxyType
from typing import Any, ClassVar, cast
from uuid import uuid4

import csp
from chatom import BackendSessionError, Channel, IdentityMapper, LinkedIdentity, Message, User, mention_user_for_backend
from chatom.base import Interaction, ReactionEvent, parse_mentions
from chatom.csp import BackendRunner, interaction_reader
from chatom.format import Code, FormattedMessage, LineBreak, Text, attach_components_for_backend
from croniter import croniter
from csp import Outputs, ts
from csp_gateway import MountPrincipalMiddleware
from csp_gateway.server.gateway.csp.stage import StagingAction, StagingEvent
from pydantic import PrivateAttr

from .audit import AuditEntry, AuditLog
from .authorizer import BotAuthorizer, message_room
from .backends import (
    DiscordAdapter,
    IRCAdapter,
    MatrixAdapter,
    SlackAdapter,
    SymphonyAdapter,
    SymphonyPresenceStatus,
    TelegramAdapter,
    ZulipAdapter,
)
from .bot_config import BotConfig
from .commands import (
    BaseCommand,
    BotInfo,
    Command,
    CommandContext,
    HelpCommand,
    ScheduleCommand,
    StatusCommand,
    execute_command_func,
    get_registered_commands,
    stream_command_func,
)
from .commands.arguments import ArgumentError, parse_arguments
from .commands.describe import command_info
from .commands.listener import Listener
from .commands.management import ManagementCommand, PermsCommand
from .gateway import GatewayChannels, GatewayModule
from .grants import GrantStore
from .message_actions import MessageChangeError, change_message
from .permissions import Permissions
from .persistence import InMemoryStateStore, ScheduledCommandRecord, ScheduleStore, StateStore
from .sent_messages import SentMessage, SentMessageStore
from .structs import (
    Backend,
    BotCommand,
    BotMessage,
    CommandVariant,
)
from .webhooks import WebhookEvent, add_signed_webhook_route, add_webhook_route

log = getLogger(__name__)

# The audit action for each change to a staged message
_STAGING_ACTIONS = {
    StagingAction.ADDED: "stage",
    StagingAction.REMOVED: "remove",
    StagingAction.RELEASED: "release",
    StagingAction.REJECTED: "reject",
}

__all__ = ("Bot",)

# EX_TEMPFAIL from sysexits.h: a temporary failure that a restart can clear.
_LOST_SESSION_EXIT = 75


class Bot(GatewayModule):
    """CSP Bot module using chatom for multi-platform support.

    This bot leverages chatom's unified interface to work seamlessly
    across Slack, Symphony, and Discord.

    Features:
        - Unified message handling via chatom Message type
        - Cross-platform user mentions via chatom
        - Entity recognition using chatom's mention parsing
        - Backend-specific message formatting
    """

    config: BotConfig

    _command_models: list[Any] = PrivateAttr(default_factory=list)
    _commands: dict[str, Any] = PrivateAttr(default_factory=dict)
    _aliases: dict[str, str] = PrivateAttr(default_factory=dict)
    _listeners: list[Listener] = PrivateAttr(default_factory=list)
    _deferred: csp.GenericPushAdapter | None = PrivateAttr(default=None)
    _webhooks_in: csp.GenericPushAdapter | None = PrivateAttr(default=None)
    _webhook_rooms: dict[str, Channel] = PrivateAttr(default_factory=dict)
    _channels: Any = PrivateAttr(default=None)
    _workers: dict[int, ThreadPoolExecutor] = PrivateAttr(default_factory=dict)
    _keyed_sending: dict[tuple[str, str, str], dict[str, Any]] = PrivateAttr(default_factory=dict)
    _keyed_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _keyed_worker: ThreadPoolExecutor = PrivateAttr(default_factory=lambda: ThreadPoolExecutor(max_workers=1, thread_name_prefix="csp-bot-keyed"))
    _configs: dict[Backend, Any] = PrivateAttr(default_factory=dict)
    _adapters: dict[Backend, Any] = PrivateAttr(default_factory=dict)
    _connected_backends: dict[Backend, tuple[Any, asyncio.AbstractEventLoop]] = PrivateAttr(default_factory=dict)
    _schedule_store: ScheduleStore = PrivateAttr(default_factory=lambda: ScheduleStore(InMemoryStateStore()))
    _sent_messages: SentMessageStore = PrivateAttr(default_factory=SentMessageStore)
    _authorized_users: dict[Backend, set[str]] = PrivateAttr(default_factory=dict)
    _state_store: StateStore | None = PrivateAttr(default=None)
    _audit: AuditLog = PrivateAttr()
    _grants: GrantStore = PrivateAttr()
    _stored_permissions: Permissions = PrivateAttr(default_factory=Permissions)
    # What the grants translated from the permissions were built from
    _derived_from: tuple | None = PrivateAttr(default=None)
    _derived_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)
    _stored_identities: dict[str, LinkedIdentity] = PrivateAttr(default_factory=dict)
    _identities: IdentityMapper = PrivateAttr(default_factory=IdentityMapper)
    _emails: dict[tuple[str, str], tuple[str, float]] = PrivateAttr(default_factory=dict)
    _bot_user_ids: dict[Backend, str] = PrivateAttr(default_factory=dict)
    _bot_names: dict[Backend, str] = PrivateAttr(default_factory=dict)
    _bot_handles: dict[Backend, str] = PrivateAttr(default_factory=dict)
    _connected_since: dict[Backend, datetime] = PrivateAttr(default_factory=dict)
    _last_received: dict[Backend, datetime] = PrivateAttr(default_factory=dict)
    _last_sent: dict[Backend, datetime] = PrivateAttr(default_factory=dict)
    _directory_cache: dict[Backend, tuple[float, Any]] = PrivateAttr(default_factory=dict)
    _directory_warming: dict[Backend, float] = PrivateAttr(default_factory=dict)
    _recent_commands: dict[tuple, deque[datetime]] = PrivateAttr(default_factory=dict)
    _recent_replies: dict[tuple[str, str], deque[datetime]] = PrivateAttr(default_factory=dict)
    _burst_notified: set[tuple] = PrivateAttr(default_factory=set)
    _deps: Any = PrivateAttr(default=None)
    _thread: threading.Thread | None = PrivateAttr(None)
    _lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    _KNOWN_BACKENDS: ClassVar[set[str]] = {"discord", "irc", "matrix", "slack", "symphony", "telegram", "zulip"}
    _PERMISSIONS_NAMESPACE: ClassVar[str] = "permissions"
    _PERMISSIONS_KEY: ClassVar[str] = "changes"
    _IDENTITIES_KEY: ClassVar[str] = "identities"
    _EMAIL_CACHE_SECONDS: ClassVar[float] = 3600.0

    @staticmethod
    def _datetime_for_now(value: datetime | None, now: datetime) -> datetime | None:
        # Persistence records use aware UTC datetimes. csp.now() is naive in
        # current runtime tests, so normalize only at the csp scheduling edge.
        if value is None:
            return None
        if value.tzinfo is not None and now.tzinfo is None:
            return value.replace(tzinfo=None)
        if value.tzinfo is None and now.tzinfo is not None:
            return value.replace(tzinfo=now.tzinfo)
        return value

    def model_post_init(self, context: Any) -> None:
        super().model_post_init(context)
        self._audit = AuditLog()
        self._grants = GrantStore(self.config.grants, self.config.principal_links, audit=self._audit)
        self._rebuild_identities()
        if self.config.state_store is not None:
            self.set_state_store(self.config.state_store)

    def set_state_store(self, state_store: StateStore) -> None:
        """Inject the state store used for bot runtime persistence."""
        self._state_store = state_store
        self.set_schedule_store(ScheduleStore(state_store))
        self._sent_messages = SentMessageStore(state_store)
        try:
            from csp_bot.commands.agent import AgentCommand
        except ImportError:
            pass  # pydantic-ai / chatom[agent] not installed
        else:
            AgentCommand.set_session_store(state_store, ttl_seconds=AgentCommand._sessions._ttl)
        self._audit = AuditLog(state_store)
        self._grants = GrantStore(self.config.grants, self.config.principal_links, store=state_store, audit=self._audit)
        stored = state_store.get(self._PERMISSIONS_NAMESPACE, self._PERMISSIONS_KEY)
        self._stored_permissions = Permissions.model_validate(stored) if stored else Permissions()
        self._derived_from = None
        stored = state_store.get(self._PERMISSIONS_NAMESPACE, self._IDENTITIES_KEY) or {}
        self._stored_identities = {name: LinkedIdentity.model_validate({**value, "name": name}) for name, value in stored.items()}
        self._rebuild_identities()

    def set_schedule_store(self, schedule_store: ScheduleStore) -> None:
        """Inject a schedule store for delayed and recurring commands."""
        self._schedule_store = schedule_store

    def _restore_scheduled_commands(self, now: datetime) -> list[ScheduledCommandRecord]:
        """Return future scheduled commands that should be re-armed."""
        restored = []
        for record in self._schedule_store.records():
            next_run_at = self._datetime_for_now(record.next_run_at, now)
            if next_run_at and next_run_at >= now:
                restored.append(record)
            elif record.command.schedule:
                next_run_at = croniter(record.command.schedule, now).get_next(datetime)
                restored.append(self._store_scheduled_command(record.command, next_run_at))
            else:
                self._remove_scheduled_command(record.schedule_id)
        return restored

    def _store_scheduled_command(self, cmd: BotCommand, next_run_at: datetime) -> ScheduledCommandRecord:
        return self._schedule_store.put(cmd, schedule_id=cmd.schedule_id or None, next_run_at=next_run_at)

    def _remove_scheduled_command(self, schedule_id: str) -> bool:
        return self._schedule_store.remove(schedule_id)

    def set_deps(self, deps: Any) -> None:
        """Set shared dependency object for new command framework contexts."""
        self._deps = deps

    def permissions(self) -> Permissions:
        """Return configured permissions merged with changes made through /perms."""
        return self.config.permissions.union(self._stored_permissions)

    def save_permissions(self, stored: Permissions) -> None:
        """Replace the permission changes kept in the state store."""
        if self._state_store is None:
            raise RuntimeError("No state store is configured.")
        self._state_store.put(self._PERMISSIONS_NAMESPACE, self._PERMISSIONS_KEY, stored.model_dump(mode="json"))
        self._stored_permissions = stored

    def _refresh_permission_grants(self) -> None:
        """Rebuild the grants translated from the permissions when they, the commands, or the backends have changed."""
        # Read and install under one lock, so a slower rebuild cannot replace a newer one
        with self._derived_lock:
            permissions = self.permissions()
            runners = dict(self._commands)
            commands = {name: bool(getattr(runner, "admin", False)) for name, runner in runners.items()}
            backends = {backend: bool(config.user_access_channels) for backend, config in self._configs.items()}
            if self._derived_from is not None and self._derived_from == (permissions, commands, backends):
                return
            tiers = {name: "admin" if admin else getattr(runners[name], "tier", "read") for name, admin in commands.items()}
            self._grants.set_derived(permissions.to_grants(commands, backends), tiers)
            self._derived_from = (permissions.model_copy(deep=True), commands, backends)

    def may(self, backend: str, user_id: str, action: str, channel_id: str = "", user: User | None = None, access_member: bool = False) -> bool:
        """Whether a chat user may take the action in the channel."""
        self._refresh_permission_grants()
        identity = self._identity_for(backend, user_id, user) if user_id else None
        name = identity.name if identity is not None and identity.name else None
        return self._grants.allows(self._grants.subjects_for_account(backend, user_id, name, access_member), action, backend, channel_id)

    def is_admin(self, backend: str, user_id: str, scope: str = "", channel_id: str = "", user: User | None = None) -> bool:
        """Whether a chat user is a bot admin, or an admin of the command `scope`."""
        return self.may(backend, user_id, f"command.{scope}.admin" if scope else "bot.admin", channel_id, user)

    @property
    def grants(self) -> GrantStore:
        """Room grants from config and those added at runtime."""
        return self._grants

    @property
    def audit(self) -> AuditLog:
        """The log of sends, staging changes, and grant changes."""
        return self._audit

    def identities(self) -> IdentityMapper:
        """Return configured identities merged with those linked through chat."""
        return self._identities

    def save_identities(self, stored: dict[str, LinkedIdentity]) -> None:
        """Replace the identities kept in the state store."""
        if self._state_store is None:
            raise RuntimeError("No state store is configured.")
        value = {name: identity.model_dump(mode="json", exclude={"name"}) for name, identity in stored.items()}
        self._state_store.put(self._PERMISSIONS_NAMESPACE, self._IDENTITIES_KEY, value)
        self._stored_identities = stored
        self._rebuild_identities()

    def _rebuild_identities(self) -> None:
        merged = {name: identity.model_copy(deep=True) for name, identity in self.config.identities.items()}
        owners = {ref: name for name, identity in merged.items() for ref in identity.refs}
        for name, stored in self._stored_identities.items():
            target = merged.setdefault(name, LinkedIdentity(name=name))
            target.email = target.email or stored.email
            for ref in stored.refs:
                if owners.setdefault(ref, name) == name:
                    target.refs.add(ref)
                else:
                    log.warning("Ignoring stored link of %s to %s; it belongs to %s", ref, name, owners[ref])
        mapper = IdentityMapper()
        for identity in merged.values():
            mapper.add_identity(identity)
        self._identities = mapper
        self._emails.clear()

    def principals(self, backend: str, user_id: str, user: User | None = None) -> set[str]:
        """Return the permission keys that match a user: their account, their backend, and their identity's name."""
        if not user_id:
            return set()
        principals = {f"{backend}:{user_id}", f"{backend}:*"}
        identity = self._identity_for(backend, user_id, user)
        if identity is not None and identity.name:
            principals.add(identity.name)
        return principals

    def _identity_for(self, backend: str, user_id: str, user: User | None = None) -> LinkedIdentity | None:
        identity = self._identities.identity_for(backend, user_id)
        if identity is None and backend in self.config.trusted_email_backends:
            identity = self._identities.identity_for_email(self._email_for(backend, user_id, user))
        return identity

    def _email_for(self, backend: str, user_id: str, user: User | None) -> str:
        """Return the user's email address from the message, a cached lookup, or the backend."""
        if user is not None and user.email:
            return user.email
        cached = self._emails.get((backend, user_id))
        if cached is not None and cached[1] > time.monotonic():
            return cached[0]
        email = ""
        connection = self._ensure_backend_connected(backend)
        if connection is not None:
            connected, loop = connection
            try:
                fetched = asyncio.run_coroutine_threadsafe(connected.fetch_user(id=user_id), loop).result(timeout=10)
                email = (fetched.email if fetched else "") or ""
            except Exception:
                log.warning("Could not look up the email of %s on %s", user_id, backend, exc_info=True)
        self._emails[(backend, user_id)] = (email, time.monotonic() + self._EMAIL_CACHE_SECONDS)
        return email

    def _may_run(self, backend: str, user_id: str, command_name: str, command_runner: Any, channel_id: str = "") -> bool:
        # Command admins manage their own command through /perms.
        if isinstance(command_runner, PermsCommand):
            return self.is_admin(backend, user_id, channel_id=channel_id) or any(
                self.is_admin(backend, user_id, name, channel_id) for name in self._commands
            )
        return self.may(backend, user_id, f"command.{command_name}.run", channel_id)

    def connect(self, channels: GatewayChannels) -> None:
        """Connect to configured backends and set up message processing.

        Uses chatom's unified adapters for each backend.
        """
        # Initialize Discord
        if self.config.discord:
            if DiscordAdapter is None:
                raise ImportError("Discord adapter not installed. Please install csp-adapter-discord.")
            self._configs["discord"] = self.config.discord
            self._adapters["discord"] = DiscordAdapter(self.config.discord.config)

        # Initialize Slack
        if self.config.slack:
            if SlackAdapter is None:
                raise ImportError("Slack adapter not installed. Please install csp-adapter-slack.")
            self._configs["slack"] = self.config.slack
            self._adapters["slack"] = SlackAdapter(self.config.slack.config)

        # Initialize Symphony
        if self.config.symphony:
            if SymphonyAdapter is None:
                raise ImportError("Symphony adapter not installed. Please install csp-adapter-symphony.")
            self._configs["symphony"] = self.config.symphony
            self._adapters["symphony"] = SymphonyAdapter(self.config.symphony.config)

        # Initialize Telegram
        if self.config.telegram:
            if TelegramAdapter is None:
                raise ImportError("Telegram adapter not installed. Please install csp-adapter-telegram.")
            self._configs["telegram"] = self.config.telegram
            self._adapters["telegram"] = TelegramAdapter(self.config.telegram.config)

        # Initialize Zulip
        if self.config.zulip:
            if ZulipAdapter is None:
                raise ImportError("Zulip adapter not installed. Please install csp-adapter-zulip.")
            self._configs["zulip"] = self.config.zulip
            self._adapters["zulip"] = ZulipAdapter(self.config.zulip.config)

        # Initialize IRC
        if self.config.irc:
            if IRCAdapter is None:
                raise ImportError("IRC adapter not installed. Please install csp-adapter-irc.")
            self._configs["irc"] = self.config.irc
            self._adapters["irc"] = IRCAdapter(self.config.irc.config)

        # Initialize Matrix
        if self.config.matrix:
            if MatrixAdapter is None:
                raise ImportError("Matrix adapter not installed. Please install csp-adapter-matrix.")
            self._configs["matrix"] = self.config.matrix
            self._adapters["matrix"] = MatrixAdapter(self.config.matrix.config)

        # Fetch bot info for all backends at startup
        for backend in self._adapters:
            log.info(f"Fetching bot info for {backend}...")
            self._fetch_bot_info(backend)

        # Inject backends into AgentCommand subclasses
        self._inject_backends_into_agent_commands()

        # Subscribe to messages and reactions from all adapters
        events_in = self._subscribe_events()
        messages_in = events_in.messages

        # Set input channels
        channels.set_channel(GatewayChannels.messages_in, messages_in)
        channels.set_channel(GatewayChannels.reactions_in, events_in.reactions)

        # Process messages to extract commands
        command_outputs = self._process_incoming_messages(messages_in)
        bot_commands = csp.unroll(command_outputs.bot_commands)
        channels.set_channel(GatewayChannels.commands, bot_commands)

        # Handle commands and generate responses
        response_outputs = self._handle_commands(channels.get_channel(GatewayChannels.commands))
        messages_out = csp.flatten(
            [
                csp.unroll(response_outputs.messages),
                command_outputs.direct_reply,
            ]
        )

        channels.set_channel(GatewayChannels.messages_out, messages_out)

        # Loop back secondary commands
        secondary_commands = csp.unroll(response_outputs.commands)
        channels.set_channel(GatewayChannels.commands, secondary_commands)

        if self._listeners:
            interactions_in = csp.null_ts(Interaction)
            if any(listener.handles("on_interaction") for listener in self._listeners):
                interactions_in = self._subscribe_interactions()
                channels.set_channel(GatewayChannels.interactions_in, interactions_in)
            listener_outputs = self._dispatch_listeners(messages_in, interactions_in)
            channels.set_channel(GatewayChannels.messages_out, csp.unroll(listener_outputs.messages))
            channels.set_channel(GatewayChannels.commands, csp.unroll(listener_outputs.commands))

        if self.config.webhooks:
            self._channels = channels
            self._webhooks_in = csp.GenericPushAdapter(WebhookEvent, name="csp-bot-webhooks")
            channels.set_channel(GatewayChannels.webhooks_in, self._webhooks_in.out())
            webhook_outputs = self._dispatch_webhooks(self._webhooks_in.out())
            channels.set_channel(GatewayChannels.messages_out, csp.unroll(webhook_outputs.messages))
            channels.set_channel(GatewayChannels.commands, csp.unroll(webhook_outputs.commands))

        # What a background handler produces, and a keyed message that waited for the one before it to be sent
        self._deferred = csp.GenericPushAdapter(list, name="csp-bot-deferred")
        deferred_outputs = self._emit_deferred(self._deferred.out())
        channels.set_channel(GatewayChannels.messages_out, csp.unroll(deferred_outputs.messages))
        channels.set_channel(GatewayChannels.commands, csp.unroll(deferred_outputs.commands))

        if self.config.allow_send_messages:
            # Lets a caller POST to /api/v1/send/messages_out. The gateway wires
            # the send adapter into the channel after every module has
            # connected, so the merged edge below picks those messages up too.
            channels.add_send_channel(GatewayChannels.messages_out)
            # Staged messages wait for someone with approve on their room to release them.
            channels.set_stage(GatewayChannels.messages_out, area_per_item=True)
            self._audit_staging(channels.get_stage_events(GatewayChannels.messages_out))

        # Publish responses to adapters
        # chatom handles conversion to backend-specific formats
        #
        # Read the channel rather than the edge built above, so anything else
        # feeding messages_out, including the send adapter, reaches a backend.
        # This is not a cycle: subscribe() is a source and publish() a sink, so
        # nothing here flows back into what composes the channel.
        outbound = channels.get_channel(GatewayChannels.messages_out)
        for backend, adapter in self._adapters.items():
            backend_messages = self._filter_messages_for_backend(backend, outbound)
            self._observe_sends(backend, adapter)
            adapter.publish(backend_messages)

        # Set up presence updates for Symphony
        if self.config.symphony and self.config.symphony.set_presence_seconds:
            presence = csp.timer(
                timedelta(seconds=self.config.symphony.set_presence_seconds),
                SymphonyPresenceStatus.AVAILABLE,
            )
            self._adapters["symphony"].publish_presence(presence)

        # Set up user access queries
        for backend in ["symphony", "slack", "discord", "telegram", "zulip", "irc", "matrix"]:
            config = self._configs.get(backend)
            if config and config.user_access_channels:
                self._update_user_access(backend)
                if config.query_user_access_seconds:
                    self._thread = threading.Thread(
                        target=self._update_user_access_loop,
                        args=(backend,),
                        daemon=True,
                    )
                    self._thread.start()

    @csp.graph
    def _subscribe_events(self) -> csp.Outputs(messages=ts[Message], reactions=ts[ReactionEvent]):
        """Merge every adapter's messages and reactions, each tagged with its backend.

        chatom provides unified Message and ReactionEvent types across all backends,
        and one subscription per backend carries both.
        """
        messages_in = csp.null_ts(Message)
        reactions_in = csp.null_ts(ReactionEvent)
        for backend, adapter in self._adapters.items():
            config = self._configs[backend]
            events = adapter.subscribe_events(
                channels=config.channels if config.channels else None,
                skip_own=True,
                skip_history=True,
            )
            messages_in = csp.flatten([messages_in, self._tag_message_backend(backend, csp.unroll(events.messages))])
            reactions_in = csp.flatten([reactions_in, self._tag_reaction_backend(backend, csp.unroll(events.reactions))])
        return csp.output(messages=messages_in, reactions=reactions_in)

    @csp.graph
    def _subscribe_interactions(self) -> ts[Interaction]:
        """Merge every adapter's interactions, each tagged with its backend. A backend that reports none never ticks."""
        interactions_in = csp.null_ts(Interaction)
        for backend, adapter in self._adapters.items():
            interactions = csp.unroll(interaction_reader(backend=adapter.backend))
            interactions_in = csp.flatten([interactions_in, self._tag_interaction_backend(backend, interactions)])
        return interactions_in

    @csp.node
    def _tag_interaction_backend(self, backend: str, interaction: ts[Interaction]) -> ts[Interaction]:
        if csp.ticked(interaction):
            if not interaction.backend:
                interaction.backend = backend
            return interaction

    @csp.node
    def _tag_reaction_backend(self, backend: str, event: ts[ReactionEvent]) -> ts[ReactionEvent]:
        """Tag a reaction event with its backend."""
        if csp.ticked(event):
            if not event.backend:
                event.backend = backend
            return event

    def _observe_sends(self, backend: str, adapter: Any) -> None:
        """Record successful sends, and exit on a lost session, for adapters that report them."""
        if hasattr(adapter, "set_message_callback"):
            adapter.set_message_callback(partial(self._record_sent_message, backend))
        if hasattr(adapter, "set_error_callback"):
            adapter.set_error_callback(partial(self._on_send_error, backend))

    def _on_send_error(self, backend: str, message: Message, error: Exception) -> None:
        """Exit when a backend's session is lost, so the supervisor starts the bot with a new one.

        A lost session fails every later send the same way, and only a new process
        recovers it. The exit skips graceful shutdown, which exits with status 0;
        a supervisor treats that as a deliberate stop and does not restart the bot.
        """
        self._keyed_sent(backend, message, sent=False)
        if not isinstance(error, BackendSessionError) or not self.config.exit_on_lost_session:
            return
        log.critical("Exiting with status %d: the %s session is lost: %s", _LOST_SESSION_EXIT, backend, error)
        logging.shutdown()
        os._exit(_LOST_SESSION_EXIT)

    def rest(self, app: Any) -> None:
        middleware = next((m for m in app.gateway.modules if isinstance(m, MountPrincipalMiddleware) and not m.disable), None)
        authorizer = getattr(middleware, "authorizer", None)
        if isinstance(authorizer, BotAuthorizer):
            authorizer.bind(self._grants, self._audit)
            if self._adapters and self._grants.grants():
                threading.Thread(target=self._resolve_grant_rooms, name="csp-bot-grant-rooms", daemon=True).start()
        elif self._grants.grants():
            log.warning("Room grants are configured, but no BotAuthorizer is mounted, so the gateway does not apply them")
        if self.config.webhooks:
            signed = any(webhook.secret is not None for webhook in self.config.webhooks.values())
            if middleware is not None:
                add_webhook_route(app.get_router("api"), self)
            elif not signed:
                log.warning("Webhooks are configured, but no MountPrincipalMiddleware is mounted to sign callers in; not mounting them")
            if signed:
                add_signed_webhook_route(app.get_router("public"), self)
            if self._adapters and any(webhook.rules for webhook in self.config.webhooks.values()):
                threading.Thread(target=self._resolve_webhook_rooms, name="csp-bot-webhook-rooms", daemon=True).start()

    def _resolve_webhook_rooms(self) -> None:
        """Look up the room of each webhook rule, so a rule can give its room by name. A room not found is taken as a channel id."""
        for room in {rule.room for webhook in self.config.webhooks.values() for rule in webhook.rules}:
            backend, _, name = room.partition(":")
            try:
                channel = self._resolve_channel(name, backend) if backend in self._adapters else None
            except Exception:
                log.exception("Cannot look up webhook room %s", room)
                continue
            # A lookup by name can fall back to a near match, which must not send a rule's messages elsewhere
            if channel is not None and name in (channel.name, channel.id):
                self._webhook_rooms[room] = Channel(id=channel.id, name=channel.name or "")
            else:
                log.warning("Webhook room %s did not resolve to a channel with that exact name; its messages go to that channel id", room)

    def _resolve_grant_rooms(self) -> None:
        """Map room names in grants to channel ids, so a message addressed by id matches a grant written by name."""

        def resolver(backend: str, room: str) -> str | None:
            channel = self._resolve_channel(room, backend) if backend in self._adapters else None
            # A lookup by name can fall back to a near match, which must not widen the grant
            if channel is not None and room in (channel.name, channel.id):
                return channel.id
            log.warning("Grant room %s:%s did not resolve to a channel with that exact name; grants for it match only that channel id", backend, room)
            return None

        self._grants.resolve(resolver)

    @csp.node
    def _audit_staging(self, event: ts[StagingEvent]):
        if csp.ticked(event):
            action = _STAGING_ACTIONS.get(event.action)
            if action is None:
                return
            for item in event.items:
                if isinstance(item, Message):
                    backend, channel_id, channel_name = message_room(item)
                    room = f"{backend}:{channel_id or channel_name}"
                else:
                    room = ""
                self._audit.append(AuditEntry(at=datetime.now(UTC), principal=event.principal, action=action, room=room, ref=event.staging_id))

    @csp.node
    def _tag_message_backend(self, backend: str, msg: ts[Message]) -> ts[Message]:
        """Tag a message with its backend."""
        if csp.ticked(msg):
            # Ensure metadata exists
            if msg.metadata is None:
                msg.metadata = {}
            # Set backend in metadata if not already set
            if not msg.metadata.get("backend"):
                msg.metadata["backend"] = backend
            return msg

    @csp.node
    def _filter_messages_for_backend(self, backend: str, msg: ts[Message]) -> ts[Message]:
        """Filter messages for a specific backend.

        Messages the bot routes internally are tagged in metadata, but
        chatom's Message carries a `backend` field of its own, and that is what
        a caller sending one over REST naturally sets. Either names the
        destination, with metadata taking precedence since that is what the
        inbound tagging writes.
        """
        if csp.ticked(msg):
            metadata = msg.metadata or {}
            msg_backend = metadata.get("backend") or msg.backend or ""
            if msg_backend == backend and (not metadata.get("key") or self._route_keyed(backend, msg)):
                return msg

    def _route_keyed(self, backend: str, msg: Message) -> bool:
        """Decide what a message with a key does, and return whether it is to be sent.

        The key stands for one message in its room. A message with a key edits the message last sent
        with that key, or is sent if there is none. With ``key_action`` set to ``replace`` it is sent
        and the earlier one deleted, and with ``delete`` the earlier one is deleted and nothing is sent.
        While a message with the key is being sent, the next one waits for it, and only the latest waits.
        """
        metadata = msg.metadata
        key, action = str(metadata["key"]), metadata.get("key_action", "edit")
        if action not in ("edit", "replace", "delete"):
            log.error("Not sending a message with key %r: its key_action %r is not edit, replace or delete", key, action)
            return False
        _, channel_id, channel_name = message_room(msg)
        slot = (backend, channel_id or channel_name, key)
        with self._keyed_lock:
            if slot in self._keyed_sending:
                self._keyed_sending[slot]["next"] = msg
                return False
            record = self._sent_messages.keyed(backend, channel_id, key) if channel_id else None
            if action == "delete" or (record is not None and action == "edit"):
                if record is not None:
                    self._keyed_worker.submit(self._change_keyed, record, msg, action)
                return False
            self._keyed_sending[slot] = {"replaces": record, "next": None}
            return True

    def _keyed_sent(self, backend: str, msg: Message, sent: bool) -> None:
        """Let the message that waited for this one go, and delete the one this one replaced."""
        key = msg.metadata.get("key")
        if not key:
            return
        _, channel_id, channel_name = message_room(msg)
        with self._keyed_lock:
            sending = self._keyed_sending.pop((backend, channel_id or channel_name, str(key)), None)
        if sending is None:
            return
        if sent and sending["replaces"] is not None:
            self._keyed_worker.submit(self._change_keyed, sending["replaces"], msg, "delete")
        if sending["next"] is not None and not self._deferred.push_tick([sending["next"]]):
            log.warning("Dropped a message with key %r that waited to be sent: the bot is not running", key)

    def _change_keyed(self, record: SentMessage, msg: Message, action: str) -> None:
        """Edit or delete the message a keyed message stands for. Runs on the keyed worker, one change at a time."""
        metadata = msg.metadata
        principal = str(metadata.get("owner") or metadata.get("listener") or metadata.get("requested_by") or "bot")
        options: dict[str, Any] = {"content": msg.content}
        if action == "edit" and msg.components:
            # Where the components go depends on the backend: into the content on Symphony, beside it elsewhere
            attach_components_for_backend(options, msg.components, self._adapters[record.backend].backend.get_format())
        try:
            change_message(self, record, action, principal, options.pop("content"), options)
        except MessageChangeError as error:
            log.error("Could not %s the message with key %r in %s:%s: %s", action, record.key, record.backend, record.channel_id, error.reason)
        except Exception:
            log.exception("Could not %s the message with key %r in %s:%s", action, record.key, record.backend, record.channel_id)

    def _update_user_access(self, backend: str) -> None:
        """Update authorized users from access channels."""
        config = self._configs.get(backend)
        if not config or not config.user_access_channels:
            return

        adapter = self._adapters.get(backend)
        if not adapter:
            return

        users: set[str] = set()
        for channel_name in config.user_access_channels:
            try:
                # Use chatom's backend to fetch channel members
                members = adapter.backend.sync.fetch_channel_members(channel_name)
                users.update(m.id for m in members if m.id)
            except Exception:
                log.exception(f"Error fetching members from {channel_name}")

        with self._lock:
            self._authorized_users[backend] = users

    def _update_user_access_loop(self, backend: str) -> None:
        """Background loop to update user access."""
        config = self._configs.get(backend)
        if not config:
            return

        while True:
            time.sleep(config.query_user_access_seconds)
            try:
                self._update_user_access(backend)
            except Exception:
                log.exception(f"Error updating user access for {backend}")

    def _inject_backends_into_agent_commands(self) -> None:
        """Inject connected BackendBase instances into AgentCommand subclasses."""
        try:
            from csp_bot.commands.agent import AgentCommand
        except ImportError:
            # pydantic-ai / chatom[agent] not installed — skip silently
            return

        backends = {}
        loops = {}
        for name in self._adapters:
            result = self._ensure_backend_connected(name)
            if result:
                connected_backend, loop = result
                backends[name] = connected_backend
                loops[name] = loop
        if backends:
            AgentCommand.set_backends(backends, loops=loops)
            log.info(f"Injected {len(backends)} connected backends into AgentCommand: {list(backends.keys())}")

    def _track_agent_session_response(self, response: Message, command: BotCommand) -> None:
        """Associate a sent response with an agent session for reply tracking.

        Uses the original command's message ID as the key that future replies
        will reference (e.g., thread_ts in Slack, or message reference in Discord).
        """
        metadata = response.metadata or {}
        session_key = metadata.get("agent_session_key")
        if not session_key:
            return

        try:
            from csp_bot.commands.agent import AgentCommand
        except ImportError:
            return

        # Use the original command's message ID — in Slack threads, replies
        # reference this as thread_ts; in Discord, as message_reference.
        orig_msg_id = command.message.id if command.message else None
        if orig_msg_id:
            AgentCommand._sessions.update_response_id(session_key, orig_msg_id)
            log.debug(f"Tracked agent session response: session={session_key}, msg_id={orig_msg_id}")

        # Also track by the response message ID if it has one
        if response.id and response.id != orig_msg_id:
            AgentCommand._sessions.update_response_id(session_key, response.id)

    def _track_posted_agent_response(self, original: Message, sent: Message) -> None:
        session_key = (original.metadata or {}).get("agent_session_key")
        if session_key and sent.id:
            from csp_bot.commands.agent import AgentCommand

            AgentCommand._sessions.update_response_id(session_key, sent.id)

    def _record_sent_message(self, backend: str, original: Message, sent: Message) -> None:
        self._last_sent[backend] = datetime.now(UTC)
        try:
            self._sent_messages.record(backend, original, sent)
        except Exception:
            log.exception("Cannot record successfully sent message backend=%s message=%s", backend, sent.id)
        self._keyed_sent(backend, original, sent=True)
        self._track_posted_agent_response(original, sent)

    def _ensure_backend_connected(self, backend: str) -> tuple[Any, asyncio.AbstractEventLoop] | None:
        """Ensure a connected backend exists for the given platform.

        Borrows the adapter's shared runner, the same connection its reader
        and writer use, for API calls like fetching bot info or resolving
        channels. The loop runs on the runner's thread, so submit work to it
        with ``asyncio.run_coroutine_threadsafe``.

        Args:
            backend: The backend platform name (e.g., "symphony", "slack").

        Returns:
            Tuple of (connected backend instance, event loop), or None if unavailable.
        """
        # Return cached connected backend if available
        if backend in self._connected_backends:
            return self._connected_backends[backend]

        adapter = self._adapters.get(backend)
        if not adapter:
            log.warning(f"No adapter for backend: {backend}")
            return None

        # The bot keeps this reference for its lifetime, so the connection
        # outlives graph restarts of the reader and writer.
        runner = BackendRunner.acquire(adapter.backend)
        try:
            connected_backend = runner.ready()
        except Exception:
            log.exception(f"Failed to create connected backend for {backend}")
            runner.release()
            return None
        self._connected_backends[backend] = (connected_backend, runner.loop)
        self._connected_since[backend] = datetime.now(UTC)
        log.info(f"Created connected backend for {backend}")
        return (connected_backend, runner.loop)

    def _resolve_channel(self, channel_identifier: str, backend: str) -> Channel | None:
        """Resolve a channel name or ID to a Channel object.

        Uses the shared connected backend for the platform.

        Args:
            channel_identifier: Channel name or ID to resolve.
            backend: The backend platform.

        Returns:
            The resolved Channel object, or None if not found.
        """
        result = self._ensure_backend_connected(backend)
        if not result:
            return None

        connected_backend, loop = result

        async def _fetch() -> Channel | None:
            log.info(f"Resolving channel '{channel_identifier}' for {backend}")

            # First try to fetch by name
            channel = await connected_backend.fetch_channel(name=channel_identifier)
            if channel:
                log.info(f"Resolved channel by name: {channel.id} ({channel.name})")
                return channel

            # If not found by name, try by ID
            log.info(f"Channel not found by name, trying by ID: {channel_identifier}")
            channel = await connected_backend.fetch_channel(id=channel_identifier)
            if channel:
                log.info(f"Resolved channel by ID: {channel.id} ({channel.name})")
            return channel

        try:
            return asyncio.run_coroutine_threadsafe(_fetch(), loop).result()
        except Exception:
            log.exception(f"Error resolving channel: {channel_identifier}")
            return None

    def load_commands(self, command_models: list[Any]) -> None:
        """Load command handlers from command models and decorator registry.

        Supports both legacy BaseCommandModel and the new CommandModel.
        """
        log.info(f"Loading {len(command_models)} commands...")
        try:
            from .commands.agent import AgentCommand
        except ImportError:
            AgentCommand = None
        self._load_entrypoint_commands()
        active_backends = self._active_backends()
        for model in command_models:
            try:
                command = model.create_command()
            except TypeError:
                log.critical(f"Incomplete command type - implement all abstract methods: {model.command}")
                raise

            if isinstance(command, Listener):
                log.info(f"Registered listener: {command.name or type(command).__name__}")
                self._listeners.append(command)
                continue

            if isinstance(command, BaseCommand):
                command_str = command.command()
                runner: Any = command
            elif isinstance(command, Command):
                command_str = command.name
                runner = command
            else:
                raise TypeError(f"Unsupported command type from model {type(model).__name__}: {type(command).__name__}")

            admin = getattr(model, "admin", None)
            if admin is not None:
                command.admin = admin
            aliases = getattr(model, "aliases", None)
            if aliases is not None:
                command.aliases = tuple(aliases)
            category = getattr(model, "category", None)
            if category is not None:
                command.category = category
            if isinstance(command, (ManagementCommand, ScheduleCommand)):
                command._bot = self
            if AgentCommand is not None and isinstance(command, AgentCommand):
                command._admin_authorizer = partial(self._is_command_admin, command_str)
                command._tool_authorizer = partial(self._may_use_agent_tool, command_str)
                command._message_callback = self._record_sent_message

            if not self._is_command_backend_compatible(command_str, runner, active_backends):
                continue

            log.info(f"Registered command: /{command_str}")
            if command_str in self._commands:
                raise ValueError(f"Command already registered: {command_str}\n\t{command}\n\t{self._commands[command_str]}")

            self._commands[command_str] = runner
            self._command_models.append(model)

        # Decorator-registered commands are available globally and can be mixed
        # with model-based commands. Explicit model definitions win on conflicts.
        for command_name, entry in get_registered_commands().items():
            if command_name in self._commands:
                continue
            if not self._is_command_backend_compatible(command_name, entry, active_backends):
                continue
            log.info(f"Registered decorated command: /{command_name}")
            self._commands[command_name] = entry

        for command_name, runner in self._commands.items():
            for alias in getattr(runner, "aliases", ()):
                alias = alias.lstrip("/!").lower()
                if alias in self._commands or alias in self._aliases:
                    raise ValueError(f"Alias /{alias} for /{command_name} is already a command or alias")
                self._aliases[alias] = command_name
        self._check_permission_names()

    def _check_permission_names(self) -> None:
        """Warn about permission entries that refer to nothing, since they are otherwise ignored."""
        permissions = self.permissions()
        for name in permissions.commands:
            if name in self._aliases:
                log.warning(
                    "Permissions for /%s are ignored: it is an alias of /%s, so key them by /%s", name, self._aliases[name], self._aliases[name]
                )
            elif name not in self._commands:
                log.warning("Permissions for /%s are ignored: no command by that name is loaded", name)
        for scope in [permissions, *permissions.commands.values()]:
            for entry in scope.admins + scope.allowed + scope.denied:
                if isinstance(entry, str) and ":" not in entry and self._identities.identity_named(entry) is None:
                    log.warning("Permission entry %r names no identity; use an identity name or backend:user_id", entry)

    def resolve_command(self, name: str) -> str:
        """Return the command name that ``name`` refers to, following aliases."""
        name = name.lstrip("/!").lower()
        return self._aliases.get(name, name)

    def _load_entrypoint_commands(self) -> None:
        """Load command plugins from Python entry points.

        Entry points in the ``csp_bot.commands`` group are imported so they can
        register commands through decorators or module import side effects.
        If the loaded object is callable, it is invoked with no arguments.
        """
        try:
            try:
                entry_points = importlib_metadata.entry_points(group="csp_bot.commands")
            except TypeError:
                all_entry_points = importlib_metadata.entry_points()
                entry_points = all_entry_points.get("csp_bot.commands", [])
        except Exception:
            log.exception("Failed to discover csp_bot.commands entry points")
            return

        for entry_point in entry_points:
            try:
                loaded = entry_point.load()
            except Exception:
                log.exception("Failed to load command entry point: %s", getattr(entry_point, "name", "<unknown>"))
                continue

            if callable(loaded):
                try:
                    loaded()
                except Exception:
                    log.exception("Failed to initialize command entry point: %s", getattr(entry_point, "name", "<unknown>"))
                    continue

            log.info("Loaded command entry point: %s", getattr(entry_point, "name", "<unknown>"))

    def _active_backends(self) -> set[str]:
        """Return configured backends for this bot instance."""
        active: set[str] = set()
        if self.config.discord:
            active.add("discord")
        if self.config.slack:
            active.add("slack")
        if self.config.symphony:
            active.add("symphony")
        return active

    def _normalize_command_backends(self, command_name: str, backends: list[str]) -> list[str]:
        """Normalize and validate declared command backends."""
        normalized = [b.lower() for b in backends]
        unknown = sorted({b for b in normalized if b not in self._KNOWN_BACKENDS})
        if unknown:
            raise ValueError(f"Command '{command_name}' declared unknown backends: {', '.join(unknown)}")
        return normalized

    def _is_command_backend_compatible(self, command_name: str, command_runner: Any, active_backends: set[str]) -> bool:
        """Check registration-time backend compatibility for a command."""
        declared_backends = self._command_backends(command_runner)
        if not declared_backends:
            return True

        normalized = self._normalize_command_backends(command_name, declared_backends)

        # If no backends are configured yet, keep command registration permissive.
        if not active_backends:
            return True

        if active_backends.intersection(normalized):
            return True

        log.info(
            "Skipping command /%s: declared backends %s do not match active backends %s",
            command_name,
            normalized,
            sorted(active_backends),
        )
        return False

    def _command_backends(self, command_runner: Any) -> list[str]:
        """Return supported backends for either legacy or new command types."""
        if isinstance(command_runner, BaseCommand):
            return command_runner.backends()
        if isinstance(command_runner, Command):
            return command_runner.backends
        return list(getattr(command_runner, "backends", []) or [])

    def _build_command_context(self, cmd: BotCommand) -> CommandContext:
        """Build CommandContext from legacy BotCommand for new framework execution."""
        bot_info = BotInfo(
            id=self._get_bot_id(cmd.backend) or "",
            name=self._get_bot_name(cmd.backend) or "",
            version="",
        )
        channel = Channel(id=cmd.channel_id, name=cmd.channel_name)
        return CommandContext(
            command_name=cmd.command,
            source=cmd.source,
            targets=list(cmd.targets),
            channel=channel,
            message=cmd.message,
            args=list(cmd.args),
            args_text=" ".join(cmd.args),
            backend=cmd.backend,
            bot=bot_info,
            deps=self._deps,
            is_admin=cmd.is_admin,
            params=cmd.params,
            target_positions=tuple(cmd.target_positions or ()),
            call=partial(self._call_backend, cmd.backend),
        )

    @csp.node
    def _process_incoming_messages(self, msg: ts[Message]) -> Outputs(bot_commands=ts[[BotCommand]], direct_reply=ts[Message]):
        """Process incoming messages to extract bot commands.

        Uses chatom's unified Message type and mention parsing.
        """
        if csp.ticked(msg):
            try:
                backend = msg.metadata.get("backend", "")
                self._last_received[backend] = datetime.now(UTC)
                log.info(f"Processing incoming message from {backend}: content={msg.content[:100] if msg.content else ''!r}")
                is_to_bot, channel_id, text, mentions = self._is_message_to_bot(msg, backend)
                log.info(f"is_to_bot={is_to_bot}, channel_id={channel_id}")

                if not is_to_bot:
                    log.info("Ignoring message (not to bot)")
                    return

                author_id = (msg.author.id if msg.author else msg.author_id) or ""
                if not self._is_authorized(msg, backend):
                    config = self._configs.get(backend)
                    if config and config.unauthorized_msg and self._may_reply(backend, author_id):
                        response = self._create_response_message(
                            content=config.unauthorized_msg,
                            channel_id=channel_id,
                            backend=backend,
                        )
                        csp.output(direct_reply=response)
                    return

                commands = self._extract_commands(msg, backend, channel_id, text, mentions)
                if isinstance(commands, Message):
                    if self._may_reply(backend, author_id):
                        csp.output(direct_reply=commands)
                elif commands:
                    csp.output(bot_commands=commands if isinstance(commands, list) else [commands])

            except Exception:
                log.exception("Error processing message")

    @csp.node
    def _dispatch_listeners(self, msg: ts[Message], interaction: ts[Interaction]) -> Outputs(messages=ts[[Message]], commands=ts[[BotCommand]]):
        """Give each incoming message and interaction to the listeners of its room."""
        items = []
        if csp.ticked(msg):
            items += self._run_listeners(msg, msg.metadata.get("backend", ""))
        if csp.ticked(interaction):
            items += self._run_interaction_listeners(interaction)
        messages, commands = self._split(items)
        if messages:
            csp.output(messages=messages)
        if commands:
            csp.output(commands=commands)

    @csp.node
    def _dispatch_webhooks(self, event: ts[WebhookEvent]) -> Outputs(messages=ts[[Message]], commands=ts[[BotCommand]]):
        """Post the messages of the webhook's rules and give the payload to its listeners."""
        if csp.ticked(event):
            messages, commands = self._split(self._run_webhook(event))
            if messages:
                csp.output(messages=messages)
            if commands:
                csp.output(commands=commands)

    def receive_webhook(self, event: WebhookEvent) -> bool:
        """Hand a payload to the running bot. Returns False when the bot is not running."""
        return bool(self._webhooks_in and self._webhooks_in.push_tick(event))

    def _run_webhook(self, event: WebhookEvent) -> list[Message | BotCommand]:
        """Return the messages of the rules the payload matches and what the webhook's listeners answer it with."""
        items: list[Message | BotCommand] = []
        for rule in self.config.webhooks[event.name].rules:
            if not rule.matches(event.payload):
                continue
            message = rule.message(event, self._webhook_rooms.get(rule.room))
            if rule.stage:
                # A staged item needs an id of its own
                message.id = uuid4().hex
                self._channels.stage_add(GatewayChannels.messages_out, message, principal=event.principal)
            else:
                items.append(message)
        listeners = [
            listener
            for listener in self._listeners
            if listener.handles("on_webhook") and any(fnmatchcase(event.name, pattern) for pattern in listener.webhooks)
        ]
        return items + self._call_listeners(
            listeners,
            "on_webhook",
            "",
            Channel(id=""),
            source=User(id=event.principal),
            targets=[],
            message=None,
            args=[],
            args_text="",
            webhook=event,
        )

    @csp.node
    def _emit_deferred(self, items: ts[list]) -> Outputs(messages=ts[[Message]], commands=ts[[BotCommand]]):
        """Output what a background handler returned. Starts the listeners that catch up, now that the engine is up."""
        with csp.start():
            for listener in self._listeners:
                if listener.handles("on_start"):
                    self._start_listener(listener)

        if csp.ticked(items):
            messages, commands = self._split(items)
            if messages:
                csp.output(messages=messages)
            if commands:
                csp.output(commands=commands)

    @staticmethod
    def _split(items: list[Message | BotCommand]) -> tuple[list[Message], list[BotCommand]]:
        return [item for item in items if isinstance(item, Message)], [item for item in items if isinstance(item, BotCommand)]

    def _defer(self, handler: Any, task: Callable[[], Iterable[Message | BotCommand]]) -> None:
        """Run ``task`` on the handler's worker and tick each item it produces into the graph as it comes.

        Each handler has one worker, so its tasks run one at a time in the order they were deferred.
        A task that raises is logged, and the items it produced before that are still sent.
        """
        name = getattr(handler, "name", "")
        # A legacy command's name is a method
        name = (name() if callable(name) else name) or type(handler).__name__

        def run() -> None:
            try:
                for item in task():
                    if not (self._deferred and self._deferred.push_tick([item])):
                        log.warning(f"Dropped a result of background handler {name}: the bot is not running")
            except Exception:
                log.exception(f"Error in background handler: {name}")

        with self._lock:
            worker = self._workers.get(id(handler))
            if worker is None:
                worker = self._workers[id(handler)] = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"csp-bot-{name}")
        worker.submit(run)

    def shutdown(self) -> None:
        for worker in (*self._workers.values(), self._keyed_worker):
            worker.shutdown(wait=False, cancel_futures=True)

    def _run_listeners(self, msg: Message, backend: str) -> list[Message | BotCommand]:
        """Return what the listeners of the message's room answer it with. A background listener answers later."""
        if msg.is_system:
            return []
        channel_id = msg.channel_id or (msg.channel.id if msg.channel else "") or str((msg.metadata or {}).get("channel_id") or "")
        channel = Channel(id=channel_id, name=msg.channel.name if msg.channel else "")
        listeners = self._listeners_for("on_message", backend, channel)
        if not listeners:
            return []
        _, _, text, mentions = self._is_message_to_bot(msg, backend)
        bot_id = self._get_bot_id(backend) or ""
        return self._call_listeners(
            listeners,
            "on_message",
            backend,
            channel,
            source=msg.author or User(id=msg.author_id or ""),
            targets=[user for user in mentions if user.id != bot_id],
            message=msg,
            args=text.split(),
            args_text=text,
        )

    def _run_interaction_listeners(self, interaction: Interaction) -> list[Message | BotCommand]:
        """Return what the listeners of the interaction's room answer it with. A background listener answers later."""
        channel = interaction.channel or Channel(id="")
        return self._call_listeners(
            self._listeners_for("on_interaction", interaction.backend, channel),
            "on_interaction",
            interaction.backend,
            channel,
            source=interaction.user or User(id=""),
            targets=[],
            message=None,
            args=list(interaction.values),
            args_text=" ".join(interaction.values),
            interaction=interaction,
        )

    def _start_listener(self, listener: Listener) -> None:
        """Queue the listener's ``on_start`` on its worker for each backend it has rooms on."""
        name = listener.name or type(listener).__name__
        for backend in self._adapters:
            if not listener.on_backend(backend):
                continue
            ctx = self._listener_context(
                name, backend, Channel(id=""), source=User(id=self._get_bot_id(backend) or ""), targets=[], message=None, args=[], args_text=""
            )

            def start(ctx: CommandContext = ctx) -> Iterator[Message | BotCommand]:
                self._deferred.wait_for_start()
                return self._listen_stream(listener, "on_start", ctx)

            self._defer(listener, start)

    def _listener_context(self, name: str, backend: str, channel: Channel, **context: Any) -> CommandContext:
        return CommandContext(
            command_name=name,
            channel=channel,
            backend=backend,
            bot=BotInfo(id=self._get_bot_id(backend) or "", name=self._get_bot_name(backend) or "", version=""),
            deps=self._deps,
            call=partial(self._call_backend, backend),
            **context,
        )

    def _call_backend(self, backend: str, fn: Callable[[Any], Any]) -> Future:
        """Run ``fn(connected backend)`` on the backend's connection."""
        connection = self._ensure_backend_connected(backend)
        if connection is None:
            raise RuntimeError(f"Backend {backend} is not connected")
        connected, loop = connection
        return asyncio.run_coroutine_threadsafe(fn(connected), loop)

    def _listeners_for(self, hook: str, backend: str, channel: Channel) -> list[Listener]:
        return [listener for listener in self._listeners if listener.handles(hook) and listener.listens_to(backend, channel.id, channel.name)]

    def _call_listeners(self, listeners: list[Listener], hook: str, backend: str, channel: Channel, **context: Any) -> list[Message | BotCommand]:
        items: list[Message | BotCommand] = []
        for listener in listeners:
            name = listener.name or type(listener).__name__
            ctx = self._listener_context(name, backend, channel, **context)
            if listener.background:
                self._defer(listener, partial(self._listen_stream, listener, hook, ctx))
                continue
            try:
                items.extend(self._listen(listener, hook, ctx))
            except Exception:
                log.exception(f"Error in listener: {name}")
        return items

    @staticmethod
    def _listen(listener: Listener, hook: str, ctx: CommandContext) -> list[Message | BotCommand]:
        """Call the listener and return its answers, addressed and marked as a listener's."""
        items = [item for item in execute_command_func(getattr(listener, hook), ctx) if item is not None]
        return [Bot._mark_listener_item(item, ctx) for item in items]

    @staticmethod
    def _listen_stream(listener: Listener, hook: str, ctx: CommandContext) -> Iterator[Message | BotCommand]:
        """Call a background listener and yield each of its answers as it is produced, addressed and marked."""
        for item in stream_command_func(getattr(listener, hook), ctx):
            yield Bot._mark_listener_item(item, ctx)

    @staticmethod
    def _mark_listener_item(item: Message | BotCommand, ctx: CommandContext) -> Message | BotCommand:
        if isinstance(item, BotCommand):
            item.authorized = True
        else:
            if item.channel is None and ctx.channel.id:
                item.channel = ctx.channel
            item.metadata.setdefault("listener", ctx.command_name)
        return item

    def _annotate_reply(self, item: Message, command: BotCommand) -> None:
        """Record who ran the command, whom it mentioned, and the principal linked to its author."""
        item.metadata.setdefault("requested_by", command.source.id if command.source else "")
        item.metadata.setdefault("recipients", [user.id for user in command.targets or () if user.id])
        item.metadata.setdefault("source", "command")
        identity = self._identity_for(command.backend, command.source.id, command.source) if command.source and command.source.id else None
        owner = self._grants.principal_for_identity(identity.name) if identity is not None and identity.name else None
        if owner:
            item.metadata.setdefault("owner", owner)

    @csp.node
    def _handle_commands(self, cmd: ts[BotCommand]) -> Outputs(messages=ts[[Message]], commands=ts[[BotCommand]]):
        """Handle bot commands and generate responses.

        Supports delayed and scheduled commands via alarms.
        """
        with csp.alarms():
            a_scheduled: ts[BotCommand] = csp.alarm(BotCommand)
            a_ratelimit: ts[bool] = csp.alarm(bool)

        with csp.state():
            s_buffer: list[Message] = []
            s_buffer_last: list[Message] = []
            s_to_process: list[BotCommand] = []

        with csp.start():
            csp.schedule_alarm(a_ratelimit, timedelta(seconds=self.config.ratelimit_seconds), True)
            now = csp.now()
            for record in self._restore_scheduled_commands(now):
                next_run_at = self._datetime_for_now(record.next_run_at, now)
                if next_run_at:
                    csp.schedule_alarm(a_scheduled, next_run_at, record.command)

        # Handle scheduled command triggers
        if csp.ticked(a_scheduled):
            record = self._schedule_store.get(a_scheduled.schedule_id)
            now = csp.now()
            # A cancelled, superseded, or duplicate alarm must not execute.
            if record is not None and self._datetime_for_now(record.next_run_at, now) == now:
                execution = cast(BotCommand, record.command.copy())
                execution.delay = None
                execution.schedule = ""
                if record.is_recurring:
                    execution.id = uuid4().hex
                    execution.schedule_id = ""
                    next_time = croniter(record.command.schedule, now).get_next(datetime)
                    self._store_scheduled_command(record.command, next_time)
                    csp.schedule_alarm(a_scheduled, next_time, record.command)
                else:
                    self._remove_scheduled_command(record.schedule_id)
                s_to_process.append(execution)

        # Handle new commands
        if csp.ticked(cmd):
            now = csp.now()
            delay = self._datetime_for_now(cmd.delay, now)

            # Check for delayed execution
            if delay and delay >= now:
                self._store_scheduled_command(cmd, delay)
                csp.schedule_alarm(a_scheduled, delay, cmd)
            # Check for scheduled execution
            elif cmd.schedule:
                next_time = croniter(cmd.schedule, now).get_next(datetime)
                if next_time >= now:
                    self._store_scheduled_command(cmd, next_time)
                    csp.schedule_alarm(a_scheduled, next_time, cmd)
            else:
                s_to_process.append(cmd)

        # Process commands
        if csp.ticked(cmd) or csp.ticked(a_scheduled):
            next_cycle_commands = []

            for command in s_to_process:
                if command.prepare_on_run:
                    command.prepare_on_run = False
                    command = self._prepare_command(command, now=csp.now())
                    if command is None:
                        continue
                    if command.delay or command.schedule:
                        next_cycle_commands.append(command)
                        continue
                log.debug(f"Executing command: {command.command}")
                result = self._execute_command(command, now=csp.now())

                log.debug(f"Command {command.command} execution returned: {result}")
                if result:
                    results = result if isinstance(result, list) else [result]
                    for item in results:
                        log.debug(f"Processing result item type: {type(item).__name__}, isinstance(Message): {isinstance(item, Message)}")
                        if isinstance(item, Message):
                            log.debug(f"Adding message to buffer: {item.content[:100] if item.content else 'empty'}...")
                            self._annotate_reply(item, command)
                            s_buffer.append(item)
                            # Track agent session responses for reply continuity
                            self._track_agent_session_response(item, command)
                        elif isinstance(item, BotCommand):
                            next_cycle_commands.append(item)
                else:
                    log.debug(f"Command {command.command} returned no result")

            if next_cycle_commands:
                csp.output(commands=next_cycle_commands)

            s_to_process = []

        # Rate-limited output
        if csp.ticked(a_ratelimit):
            if s_buffer:
                # Deduplicate by message ID (Message is not hashable)
                seen_ids = {m.id for m in s_buffer_last if m.id}
                output = [m for m in s_buffer if m.id not in seen_ids]
                if output:
                    csp.output(messages=output)
                s_buffer_last = s_buffer.copy()
                s_buffer = []

            csp.schedule_alarm(a_ratelimit, timedelta(seconds=self.config.ratelimit_seconds), True)

    def _is_message_to_bot(self, msg: Message, backend: str) -> tuple[bool, str, str, list[User]]:
        """Check if a message is directed at the bot.

        Uses chatom's mention parsing to detect bot mentions.

        Returns:
            Tuple of (is_to_bot, channel_id, text_content, mentioned_users)
        """
        config = self._configs.get(backend)
        if not config:
            return False, "", "", []

        # Never answer a system message such as an IRC NOTICE. IRC forbids
        # automatic replies to notices, which is what keeps two bots (or a bot
        # and NickServ) from answering each other forever.
        if msg.is_system:
            return False, "", "", []

        # Get content and channel - extract plain text for Symphony
        raw_content = msg.content or ""
        if backend == "symphony":
            # Symphony sends HTML/MessageML - extract plain text
            from chatom.symphony import SymphonyMessage

            if isinstance(msg, SymphonyMessage):
                content = msg._parse_symphony_content(raw_content)
            else:
                # Manual HTML stripping for non-SymphonyMessage
                content = raw_content
                content = re.sub(r"<br\s*/?>\s*", "\n", content, flags=re.IGNORECASE)
                content = re.sub(r"</p>\s*", "\n", content, flags=re.IGNORECASE)
                content = re.sub(r"</div>\s*", "\n", content, flags=re.IGNORECASE)
                content = re.sub(r"<[^>]+>", "", content)
                content = html.unescape(content).strip()
        else:
            content = raw_content
        # Some platforms put the replied-to message before a reply's text. Leave it
        # out, as other platforms do; agents get it from the reply context instead.
        content, _ = msg.split_reply_quote(content)
        metadata = msg.metadata or {}
        channel_id = msg.channel_id or (msg.channel.id if msg.channel else "") or str(metadata.get("channel_id") or "")

        # Get mentioned users from the message directly (already parsed by chatom)
        # This is more reliable than re-parsing from stripped content
        mentioned_users = list(msg.mentions) if msg.mentions else []

        # If no mentions on message, try extracting from Symphony data field
        if not mentioned_users and backend == "symphony":
            from chatom.symphony import SymphonyMessage

            if isinstance(msg, SymphonyMessage) and msg.data:
                mention_ids = SymphonyMessage.extract_mentions_from_data(msg.data)
                for uid in mention_ids:
                    mentioned_users.append(User(id=str(uid), name=""))

        # If still no mentions, try parsing from raw content (before stripping)
        if not mentioned_users:
            mention_matches = parse_mentions(raw_content, backend)
            for match in mention_matches:
                user = User(id=match.user_id, name="")
                mentioned_users.append(user)

        # Get bot ID and name from backend (auto-detected)
        bot_id = self._get_bot_id(backend)
        bot_name = self._get_bot_name(backend)

        # Debug logging
        log.info(
            f"[{backend}] _is_message_to_bot: bot_id={bot_id}, mentions={[u.id for u in mentioned_users]}, msg.data={getattr(msg, 'data', None)}"
        )

        author_id = msg.author.id if msg.author else msg.author_id
        if author_id and author_id != bot_id and self._agent_reply_session(msg, backend, channel_id) is not None:
            return True, channel_id, content, mentioned_users

        # Check if this is a DM (always to bot)
        is_dm = self._is_direct_message(msg, backend)
        log.debug(f"[{backend}] is_dm={is_dm}")

        if is_dm:
            # In DMs, accept if author is not the bot
            author_id = msg.author.id if msg.author else msg.author_id
            if author_id and author_id != bot_id:
                log.debug(f"[{backend}] Accepting DM from {author_id}")
                return True, channel_id, content, mentioned_users

        # Check if bot is mentioned by ID
        if bot_id and any(u.id == bot_id for u in mentioned_users):
            log.debug(f"[{backend}] Bot mentioned by ID")
            return True, channel_id, content, mentioned_users

        # Check for bot name mention in text
        if bot_name and f"@{bot_name}" in content:
            log.debug(f"[{backend}] Bot mentioned by name")
            return True, channel_id, content, mentioned_users

        # Check for a mention by handle, which Telegram users type as @username
        bot_handle = self._get_bot_handle(backend)
        if bot_handle and re.search(rf"@{re.escape(bot_handle)}(?!\w)", content, re.IGNORECASE):
            log.debug(f"[{backend}] Bot mentioned by handle")
            return True, channel_id, content, mentioned_users

        log.debug(f"[{backend}] Message not to bot")
        return False, "", content, mentioned_users

    def _is_direct_message(self, msg: Message, backend: str) -> bool:
        """Check if message is a direct message.

        Uses the message's is_dm property which checks channel.is_dm and metadata.
        """
        # Use the base class is_dm property which handles all the logic
        if msg.is_dm:
            return True

        # Additional backend-specific fallbacks for edge cases
        if backend == "slack":
            # Slack DM channel IDs start with 'D'
            channel_id = msg.channel_id or (msg.channel.id if msg.channel else "")
            if channel_id and channel_id.startswith("D"):
                return True

        elif backend == "symphony":
            # Check channel object for stream_type
            if msg.channel:
                stream_type = getattr(msg.channel, "stream_type", None)
                if stream_type is not None:
                    # SymphonyStreamType.IM or string "IM"
                    return str(stream_type) == "IM" or stream_type == "IM"

        elif backend == "discord":
            if msg.channel:
                channel_type = getattr(msg.channel, "channel_type", None)
                type_str = str(getattr(channel_type, "value", channel_type)).lower()
                if type_str in {"direct", "group"}:
                    return True

            metadata = msg.metadata or {}
            channel_type = metadata.get("channel_type")
            if channel_type is not None:
                type_str = str(getattr(channel_type, "value", channel_type)).lower()
                if type_str in {"direct", "group"}:
                    return True

        return False

    def _fetch_bot_info(self, backend: str) -> None:
        """Fetch bot info from the backend API and cache it.

        Uses the shared connected backend for the platform.
        """
        if backend in self._bot_user_ids and backend in self._bot_names:
            return  # Already cached

        result = self._ensure_backend_connected(backend)
        if not result:
            return

        connected_backend, loop = result

        async def _fetch():
            bot_info = await connected_backend.get_bot_info()
            if bot_info:
                self._bot_user_ids[backend] = bot_info.id
                self._bot_names[backend] = bot_info.name or bot_info.display_name or ""
                self._bot_handles[backend] = bot_info.handle or ""
                log.info(f"Bot info for {backend}: id={bot_info.id}, name={self._bot_names[backend]}, handle={self._bot_handles[backend]}")

        try:
            asyncio.run_coroutine_threadsafe(_fetch(), loop).result()
        except Exception:
            log.exception("Error fetching bot info for %s", backend)

    def _get_bot_id(self, backend: str) -> str | None:
        """Get the bot's user ID for a backend."""
        if backend in self._bot_user_ids:
            return self._bot_user_ids[backend]

        # Try to fetch from API
        self._fetch_bot_info(backend)
        return self._bot_user_ids.get(backend)

    def _get_bot_handle(self, backend: str) -> str | None:
        """Get the bot's handle, such as its Telegram username, which can differ from its name."""
        if backend not in self._bot_handles:
            self._fetch_bot_info(backend)
        return self._bot_handles.get(backend) or None

    def _get_bot_name(self, backend: str) -> str | None:
        """Get the bot's username for a backend.

        First checks config for explicit bot_name, then checks cache,
        then tries to fetch from backend API.
        """
        # Check config first (explicit override)
        config = self._configs.get(backend)
        if config and config.bot_name:
            return config.bot_name

        # Check cache
        if backend in self._bot_names:
            return self._bot_names[backend]

        # Try to fetch from API
        self._fetch_bot_info(backend)
        return self._bot_names.get(backend)

    def _is_authorized(self, msg: Message, backend: str) -> bool:
        """Check if the message author may use the bot."""
        config = self._configs.get(backend)
        author_id = (msg.author.id if msg.author else msg.author_id) or ""
        access_channel_member = None
        if config and config.user_access_channels:
            with self._lock:
                access_channel_member = author_id in self._authorized_users.get(backend, set())
        return self.may(backend, author_id, "bot.use", msg.channel_id or "", msg.author, bool(access_channel_member))

    def _is_command_admin(self, command_name: str, backend: str, user_id: str, channel_id: str = "") -> bool:
        return self.is_admin(backend, user_id, command_name, channel_id)

    def _may_use_agent_tool(self, command_name: str, backend: str, user_id: str, channel_id: str, tool: str) -> bool:
        return self.may(backend, user_id, f"command.{command_name}.tool.{tool}", channel_id)

    def _extract_commands(
        self,
        msg: Message,
        backend: str,
        channel_id: str,
        text: str,
        mentions: list[User],
        *,
        prepare: bool = True,
    ) -> BotCommand | list[BotCommand] | Message | None:
        """Extract bot commands from a message.

        Uses chatom's entity recognition to identify mentioned users.
        """
        try:
            content = text.strip()

            # Strip bot mention from beginning if present
            bot_name = self._get_bot_name(backend)
            bot_id = self._get_bot_id(backend)

            # Strip <@BOT_ID> format (Slack/Discord)
            if bot_id:
                content = re.sub(rf"<@!?{re.escape(bot_id)}>", "", content).strip()

            # Strip @bot_name format (Symphony/generic)
            if bot_name and content.startswith(f"@{bot_name}"):
                content = content[len(f"@{bot_name}") :].strip()

            # Strip a leading mention by the configured name or the platform's own
            # name: @**name**, @**name|id** or the silent @_**name** on Zulip, and
            # name:, name, or @name on IRC.
            for name in {bot_name, self._bot_names.get(backend)} - {None, ""}:
                escaped = re.escape(str(name))
                content = re.sub(rf"^(?:@_?\*\*{escaped}(?:\|\d+)?\*\*|@?{escaped}[:,]?(?=\s|$))", "", content).strip()

            # Strip a leading @handle, and the @handle Telegram appends to commands
            # picked from its menu in groups (/help@name).
            bot_handle = self._get_bot_handle(backend)
            if bot_handle:
                handle = re.escape(bot_handle)
                content = re.sub(rf"^@{handle}(?=\s|$)", "", content, flags=re.IGNORECASE).strip()
                content = re.sub(rf"^([/!]\S+?)@{handle}(?=\s|$)", r"\1", content, flags=re.IGNORECASE)

            log.info(f"Extracting command from: {content!r}")

            # Check for command syntax (supports both / and ! prefixes)
            if not content.startswith(("/", "!")):
                # Check if this is a reply to an active agent session
                session_cmd = self._check_agent_session_reply(msg, backend, channel_id)
                if session_cmd:
                    return session_cmd

                # If tagged but no command, show help
                log.info("No command prefix, showing help")
                return self._create_help_command(msg, backend, channel_id)

            # Tokenize the command
            raw_tokens = content.split(maxsplit=1)
            raw_args = getattr(self._commands.get(self.resolve_command(raw_tokens[0])), "raw_args", False)
            placeholders: dict[str, User] = {}
            if not raw_args:
                content, placeholders = self._replace_mentions(content, msg, mentions, self._get_bot_id(backend))
            tokens = raw_tokens if raw_args else next(reader(StringIO(content), delimiter=" ", quotechar='"', skipinitialspace=True))
            if not tokens:
                return None

            # Parse command and arguments (strip both / and ! prefixes)
            command_name = self.resolve_command(tokens[0])
            log.info(f"Parsed command_name: {command_name!r}, registered commands: {list(self._commands.keys())}")
            if command_name not in self._commands:
                log.warning(f"Unknown command: {command_name}")
                return self._unknown_command_reply(backend, channel_id)

            # Filter out the bot from mentions before parsing args
            bot_id = self._get_bot_id(backend)
            filtered_mentions = [u for u in mentions if u.id != bot_id]

            # Parse arguments and tagged users
            if raw_args:
                # The text stays as written; the tagged users are still the targets.
                args, target_users, target_channel = tokens[1:], self._mentions_in_text_order(content, msg, filtered_mentions), ""
                target_positions: list[int] = []
            else:
                mapped = {user.id for user in placeholders.values()}
                unmapped = [user for user in filtered_mentions if user.id not in mapped]
                args, target_users, target_channel, target_positions = self._parse_command_args(tokens[1:], unmapped, backend, placeholders)

            # Resolve channel name to ID if a target channel was specified
            target_channel_name = ""
            if target_channel:
                resolved_channel = self._resolve_channel(target_channel, backend)
                if resolved_channel:
                    target_channel = resolved_channel.id
                    target_channel_name = resolved_channel.name or target_channel
                else:
                    # _resolve_channel also tries the value as an ID, so it names no room the bot can use.
                    log.warning(f"Could not resolve channel: {target_channel}")
                    return self._unknown_room_reply(backend, channel_id, target_channel)

            # Use original channel if not specified
            if not target_channel:
                target_channel = channel_id

            # Create command
            command_runner = self._commands[command_name]

            # Check backend support
            command_backends = self._command_backends(command_runner)
            if command_backends and backend not in command_backends:
                log.warning(f"Command {command_name} not supported on {backend}")
                return None

            # Build source user from chatom Message
            source = User(
                id=msg.author.id if msg.author else msg.author_id or "",
                name=msg.author.name if msg.author else "",
                email=getattr(msg.author, "email", "") if msg.author else "",
                handle=getattr(msg.author, "handle", "") if msg.author else "",
            )

            # Build target users - they are already chatom Users
            targets = tuple(target_users)

            # Get channel name - use resolved name if we resolved a target channel
            channel_name = target_channel_name
            if not channel_name and msg.channel:
                if hasattr(msg.channel, "name"):
                    channel_name = msg.channel.name or ""
                elif isinstance(msg.channel, str):
                    channel_name = ""  # Channel is just an ID string

            bot_cmd = BotCommand(
                command=command_name,
                args=tuple(args),
                source=source,
                targets=targets,
                target_positions=tuple(target_positions),
                channel_id=target_channel,
                channel_name=channel_name,
                backend=backend,
                variant=command_runner.kind() if isinstance(command_runner, BaseCommand) else CommandVariant.REPLY,
                message=msg,
                delay=None,
                schedule="",
                times_run=0,
            )

            return self._prepare_command(bot_cmd) if prepare else bot_cmd

        except Exception:
            log.exception("Error extracting command")
            return None

    def _agent_reply_session(self, msg: Message, backend: str, channel_id: str) -> Any:
        try:
            from csp_bot.commands.agent import AgentCommand
        except ImportError:
            return None
        source_id = msg.author.id if msg.author else msg.author_id or ""
        references = [msg.reference.message_id if msg.reference else None, msg.reply_to_id, msg.thread_id]
        for ref_id in dict.fromkeys(reference for reference in references if reference):
            session = AgentCommand._sessions.get_by_response_id(ref_id, user_id=source_id, channel_id=channel_id, backend=backend)
            if session is not None:
                return session
        return None

    def _check_agent_session_reply(self, msg: Message, backend: str, channel_id: str) -> BotCommand | None:
        """Route a scoped reply or thread message to its active agent session."""
        session = self._agent_reply_session(msg, backend, channel_id)
        if session is None:
            return None

        # Found an active session — route the reply to the same command
        command_name = session.command_name
        if command_name not in self._commands:
            log.warning(f"Agent session references unknown command: {command_name}")
            return None

        command_runner = self._commands[command_name]
        content = msg.content or ""
        # Strip bot mention if present
        bot_name = self._get_bot_name(backend)
        bot_id = self._get_bot_id(backend)
        if bot_id:
            content = re.sub(rf"<@!?{re.escape(bot_id)}>", "", content).strip()
        if bot_name and content.startswith(f"@{bot_name}"):
            content = content[len(f"@{bot_name}") :].strip()

        source = User(
            id=msg.author.id if msg.author else msg.author_id or "",
            name=msg.author.name if msg.author else "",
            email=getattr(msg.author, "email", "") if msg.author else "",
            handle=getattr(msg.author, "handle", "") if msg.author else "",
        )

        channel_name = ""
        if msg.channel and hasattr(msg.channel, "name"):
            channel_name = msg.channel.name or ""

        bot_cmd = BotCommand(
            command=command_name,
            args=(content,),
            source=source,
            targets=(),
            channel_id=channel_id,
            channel_name=channel_name,
            backend=backend,
            variant=command_runner.kind() if isinstance(command_runner, BaseCommand) else CommandVariant.REPLY,
            message=msg,
            delay=None,
            schedule="",
            times_run=0,
        )

        log.info(f"Routing reply to active agent session: command={command_name}, user={source.id}")
        return self._prepare_command(bot_cmd)

    @staticmethod
    def _mentions_in_text_order(content: str, msg: Message, mentions: list[User]) -> list[User]:
        """Return ``mentions`` ordered by where their text appears in ``content``; unknown ones go last."""
        texts = getattr(msg, "mention_texts", None) or {}

        def position(user: User) -> int:
            index = content.find(texts[user.id]) if texts.get(user.id) else -1
            return index if index >= 0 else len(content)

        return sorted(mentions, key=position)

    @staticmethod
    def _replace_mentions(content: str, msg: Message, mentions: list[User], bot_id: str | None) -> tuple[str, dict[str, User]]:
        """Replace the text of each mention with a placeholder word.

        A mention can be written as a name, such as "Alice Smith" on Matrix or
        "@**Alice Smith**" on Zulip, so it cannot be found by splitting the
        text into words and looking for user IDs. chatom reports the text of
        each mention in ``mention_texts``; replacing it keeps a mention one
        argument and maps it back to its user, in the order it appears.
        """
        placeholders: dict[str, User] = {}
        mention_texts = getattr(msg, "mention_texts", None) or {}
        for user in mentions:
            text = mention_texts.get(user.id)
            if user.id == bot_id or not text or text not in content:
                continue
            placeholder = f"\ue000{len(placeholders)}\ue000"
            content = content.replace(text, f" {placeholder} ", 1)
            placeholders[placeholder] = user
        return content.strip(), placeholders

    def _parse_command_args(
        self,
        tokens: list[str],
        mentions: list[User],
        backend: str,
        placeholders: dict[str, User] | None = None,
    ) -> tuple[list[str], list[User], str, list[int]]:
        """Parse command arguments, extracting tagged users and channels.

        Returns the args, the tagged users, the target channel, and for each
        tagged user the number of args written before it.
        """
        args = []
        target_users = []
        target_positions = []
        target_channel = ""
        skip_indices = set()
        placeholders = placeholders or {}

        # A Symphony mention without a placeholder reads as a name, such as
        # "@Paine, Timothy", so match @ tokens with mentions in order and skip
        # the tokens that spell the rest of that user's name.
        symphony_mention_iter = iter(mentions) if backend == "symphony" else None

        for i, token in enumerate(tokens):
            if i in skip_indices:
                continue

            if token.strip() in placeholders:
                target_users.append(placeholders[token.strip()])
                target_positions.append(len(args))
                continue

            # Handle /channel, /room, !channel, or !room directive
            if token in ("/channel", "/room", "!channel", "!room"):
                if i + 1 < len(tokens):
                    target_channel = tokens[i + 1]
                    skip_indices.add(i + 1)
                continue

            # Check if token is a mention placeholder
            is_mention = False

            if backend == "symphony" and token.startswith("@") and symphony_mention_iter:
                user = next(symphony_mention_iter, None)
                if user is not None:
                    target_users.append(user)
                    target_positions.append(len(args))
                    is_mention = True
                    skip_indices.update(range(i + 1, i + self._mention_token_count(tokens, i, user)))

            # For other backends: match by user ID
            if not is_mention:
                for user in mentions:
                    if user.id in token or f"@{user.id}" == token:
                        target_users.append(user)
                        target_positions.append(len(args))
                        is_mention = True
                        break

            if not is_mention:
                args.append(token)

        return args, target_users, target_channel, target_positions

    @staticmethod
    def _mention_token_count(tokens: list[str], index: int, user: User) -> int:
        """Return how many tokens, starting at the @ token ``tokens[index]``, spell the name of ``user``.

        The tokens must match the start of the name word for word, ignoring case.
        Any other word is an argument, so the count is 1 when the name is unknown.
        """
        typed = [token.casefold() for token in tokens[index:]]
        typed[0] = typed[0].removeprefix("@")
        count = 1
        for name in (user.display_name, user.name):
            words = name.casefold().split()
            matched = 0
            while matched < min(len(words), len(typed)) and words[matched] == typed[matched]:
                matched += 1
            count = max(count, matched)
        return count

    def _argument_error_reply(self, cmd: BotCommand, runner: Any, error: ArgumentError) -> Message:
        """Explain why the arguments were rejected, with the command's usage line."""
        reply = FormattedMessage()
        for index, problem in enumerate(error.errors):
            if index:
                reply.content.append(LineBreak())
            reply.content.append(Text(content=problem))
        usage = command_info(cmd.command, runner).usage
        if usage:
            reply.content += [LineBreak(), Text(content="Usage: "), Code(content=usage)]
        return Message(content=reply.render_for(cmd.backend), channel=cmd.channel, backend=cmd.backend, metadata={"backend": cmd.backend})

    def _unknown_command_reply(self, backend: str, channel_id: str) -> Message | None:
        """Tell the sender a command is unknown, unless that reply is turned off."""
        if not self.config.reply_to_unknown_commands:
            return None
        reply = FormattedMessage(content=[Text(content="Unrecognized command - call "), Code(content="/help"), Text(content=" to see commands")])
        return self._create_response_message(content=reply.render_for(backend), channel_id=channel_id, backend=backend)

    def _unknown_room_reply(self, backend: str, channel_id: str, room: str) -> Message:
        """Tell the sender that a /room or /channel target names no room the bot can find."""
        reply = FormattedMessage(
            content=[
                Text(content="Cannot find a room named "),
                Code(content=room),
                Text(content=". Use its exact name, and add the bot to it first."),
            ]
        )
        return self._create_response_message(content=reply.render_for(backend), channel_id=channel_id, backend=backend)

    def _create_help_command(self, msg: Message, backend: str, channel_id: str) -> BotCommand | None:
        """Create a help command when no specific command is given."""
        command_runner = self._commands.get("help")
        if not command_runner:
            return None

        source = User(
            id=msg.author.id if msg.author else msg.author_id or "",
            name=msg.author.name if msg.author else "",
            email=getattr(msg.author, "email", "") if msg.author else "",
            handle=getattr(msg.author, "handle", "") if msg.author else "",
        )

        # Handle channel name - SlackMessage.channel is a string, not a Channel object
        channel_name = ""
        if msg.channel:
            if hasattr(msg.channel, "name"):
                channel_name = msg.channel.name or ""
            elif isinstance(msg.channel, str):
                channel_name = ""  # Can't get name from channel ID string

        return BotCommand(
            command="help",
            args=(),
            source=source,
            targets=(),
            channel_id=channel_id,
            channel_name=channel_name,
            backend=backend,
            variant=command_runner.kind() if isinstance(command_runner, BaseCommand) else CommandVariant.REPLY,
            message=msg,
            delay=None,
            schedule="",
            times_run=0,
        )

    @staticmethod
    def _command_fingerprint(cmd: BotCommand) -> tuple:
        user_id = cmd.source.id if cmd.source is not None else ""
        return cmd.backend, user_id, cmd.channel_id, cmd.command, tuple(cmd.args or ()), tuple(sorted(user.id for user in cmd.targets or ()))

    def _may_reply(self, backend: str, user_id: str, now: datetime | None = None) -> bool:
        """Whether to answer a message that runs no command, such as an unknown command.

        These replies skip the command burst check, so each user gets at most
        three of them in five seconds, the same budget as a repeated command.
        """
        now = now or datetime.now(UTC)
        recent = self._recent_replies.setdefault((backend, user_id), deque())
        while recent and now - recent[0] >= timedelta(seconds=5):
            recent.popleft()
        if len(recent) >= 3:
            return False
        recent.append(now)
        return True

    def _burst_error(self, cmd: BotCommand, now: datetime | None) -> str | None:
        now = now or datetime.now(UTC)
        now = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
        window = timedelta(seconds=5)
        for key, recent in list(self._recent_commands.items()):
            if now - recent[-1] >= window:
                del self._recent_commands[key]
                self._burst_notified.discard(key)
        key = self._command_fingerprint(cmd)
        recent = self._recent_commands.setdefault(key, deque())
        while recent and now - recent[0] >= window:
            recent.popleft()
        if len(recent) < 3:
            recent.append(now)
            self._burst_notified.discard(key)
            return None
        removed = {cmd.schedule_id} if cmd.schedule_id else set()
        cancel = getattr(self._commands.get(cmd.command), "cancel_command", None)
        for record in self._schedule_store.records():
            if self._command_fingerprint(record.command) == key:
                self._remove_scheduled_command(record.schedule_id)
                removed.add(record.schedule_id)
                if cancel is not None:
                    cancel(record.command)
        if cancel is not None:
            cancel(cmd)
        if key in self._burst_notified:
            return ""
        self._burst_notified.add(key)
        error = f"Stopped /{cmd.command}: more than 3 matching executions in 5 seconds."
        if removed:
            error += f" Removed schedules: {', '.join(sorted(removed))}."
        log.warning("%s backend=%s user=%s channel=%s", error, cmd.backend, key[1], cmd.channel_id)
        return error

    def _prepare_command(self, cmd: BotCommand, *, now: datetime | None = None) -> BotCommand | None:
        runner = self._commands[cmd.command]
        origin = cmd.message.channel_id if cmd.message and cmd.message.channel_id else cmd.channel_id
        if not self._may_run(cmd.backend, cmd.source.id, cmd.command, runner, origin) or (
            getattr(runner, "admin", False) and cmd.channel_id != origin
        ):
            return cmd
        cmd.execution_error = self._burst_error(cmd, now)
        if cmd.execution_error is not None:
            return cmd
        if isinstance(runner, StatusCommand):
            prepared = runner.preexecute(cmd, self)
        else:
            prepared = runner.preexecute(cmd) if isinstance(runner, BaseCommand) else cmd
        if prepared is not None:
            prepared.burst_checked = True
        return prepared

    def _execute_command(self, cmd: BotCommand, *, now: datetime | None = None) -> Message | list[Message | BotCommand] | BotCommand | None:
        """Execute a bot command and return responses."""
        command_runner = self._commands.get(cmd.command)
        if not command_runner:
            return None

        origin = cmd.message.channel_id if cmd.message and cmd.message.channel_id else cmd.channel_id
        if not cmd.authorized and not self._may_run(cmd.backend, cmd.source.id, cmd.command, command_runner, origin):
            log.warning("Command access denied command=%s backend=%s user=%s", cmd.command, cmd.backend, cmd.source.id)
            content = "Admin access required." if getattr(command_runner, "admin", False) else f"You are not allowed to use /{cmd.command}."
            return [Message(content=content, channel=Channel(id=origin), backend=cmd.backend, metadata={"backend": cmd.backend})]
        cmd.is_admin = self._is_command_admin(cmd.command, cmd.backend, cmd.source.id, origin)
        if getattr(command_runner, "admin", False):
            if cmd.channel_id != origin:
                log.warning("Management redirect denied command=%s backend=%s user=%s", cmd.command, cmd.backend, cmd.source.id)
                return [
                    Message(
                        content="Management commands cannot redirect to another channel.",
                        channel=Channel(id=origin),
                        backend=cmd.backend,
                        metadata={"backend": cmd.backend},
                    )
                ]
            log.info("Management action command=%s backend=%s user=%s channel=%s", cmd.command, cmd.backend, cmd.source.id, origin)

        if cmd.execution_error is None and not cmd.burst_checked:
            cmd.execution_error = self._burst_error(cmd, now)
        cmd.burst_checked = False
        if cmd.execution_error is not None:
            if not cmd.execution_error:
                return None
            return [Message(content=cmd.execution_error, channel=cmd.channel, backend=cmd.backend, metadata={"backend": cmd.backend})]

        args_model = getattr(command_runner, "args_model", None)
        if args_model is not None:
            try:
                cmd.params = parse_arguments(args_model, cmd.args)
            except ArgumentError as error:
                return [self._argument_error_reply(cmd, command_runner, error)]

        try:
            if isinstance(command_runner, BaseCommand):
                if isinstance(command_runner, HelpCommand):
                    responses = command_runner.execute(
                        cmd,
                        MappingProxyType(self._commands),
                        lambda backend, user_id, name, runner: self._may_run(backend, user_id, name, runner, origin),
                    )
                elif isinstance(command_runner, ScheduleCommand):
                    responses = command_runner.execute(cmd, now=now)
                elif command_runner.background:
                    self._defer(command_runner, partial(self._run_legacy_in_background, command_runner, cmd))
                    return None
                else:
                    responses = command_runner.execute(cmd)
            elif isinstance(command_runner, Command) or hasattr(command_runner, "handler"):
                ctx = self._build_command_context(cmd)
                handler = command_runner.execute if isinstance(command_runner, Command) else command_runner.handler
                if command_runner.background:
                    self._defer(command_runner, partial(self._run_in_background, handler, ctx, cmd))
                    return None
                responses = [r for r in execute_command_func(handler, ctx) if r is not None]
            else:
                log.error(f"Unsupported command runner type for {cmd.command}: {type(command_runner).__name__}")
                return None
        except Exception:
            log.exception(f"Error executing command: {cmd.command}")
            return None

        log.debug(f"Command {cmd.command} returned: {type(responses)}: {responses}")

        if not responses:
            log.debug(f"Command {cmd.command} returned empty response, returning None")
            return None

        return self._command_replies(responses, cmd)

    def _command_replies(self, responses: Any, cmd: BotCommand) -> list[Message | BotCommand]:
        """Return a command's responses as messages addressed to its backend."""
        results = responses if isinstance(responses, list) else [responses]

        # Convert BotMessage to chatom Message if needed, and ensure metadata is set
        processed = []
        for r in results:
            log.debug(f"Processing response item: {type(r)}")
            if isinstance(r, BotMessage):
                processed.append(self._bot_message_to_chatom(r))
            elif isinstance(r, Message):
                # Ensure metadata has backend set for filtering
                if r.metadata is None:
                    r.metadata = {}
                if not r.metadata.get("backend"):
                    # Use the message's backend field if set, otherwise use command's backend
                    r.metadata["backend"] = r.backend or cmd.backend
                processed.append(r)
            else:
                processed.append(r)

        log.debug(f"Returning {len(processed)} processed messages for {cmd.command}")
        return processed

    def _run_in_background(self, handler: Any, ctx: CommandContext, cmd: BotCommand) -> Iterator[Message | BotCommand]:
        """Run a background command and yield each reply as it is produced, annotated as `_handle_commands` annotates them."""
        for item in stream_command_func(handler, ctx):
            if isinstance(item, Message):
                self._annotate_reply(item, cmd)
            yield item

    def _run_legacy_in_background(self, runner: BaseCommand, cmd: BotCommand) -> list[Message | BotCommand]:
        """Run a background legacy command and return its replies, annotated as `_handle_commands` annotates them."""
        responses = runner.execute(cmd)
        items = self._command_replies(responses, cmd) if responses else []
        for item in items:
            if isinstance(item, Message):
                self._annotate_reply(item, cmd)
        return items

    def _bot_message_to_chatom(self, bot_msg: BotMessage) -> Message:
        """Convert a BotMessage to a chatom Message."""
        return Message(
            content=bot_msg.content,
            channel=Channel(id=bot_msg.channel_id, name=bot_msg.channel_name),
            thread_id=bot_msg.thread_id,
            mention_ids=list(bot_msg.mentions) if bot_msg.mentions else [],
            metadata={"backend": bot_msg.backend},
        )

    def _create_response_message(
        self,
        content: str,
        channel_id: str,
        backend: str,
        thread_id: str = "",
        mentions: list[User] | None = None,
    ) -> Message:
        """Create a response message with chatom.

        Uses chatom's mention_user_for_backend for cross-platform mentions.
        """
        # Build mention string if users provided
        mention_str = ""
        if mentions:
            mention_parts = [mention_user_for_backend(u, backend) for u in mentions]
            mention_str = " ".join(mention_parts) + " "

        return Message(
            content=mention_str + content,
            channel=Channel(id=channel_id),
            thread_id=thread_id,
            mention_ids=[u.id for u in (mentions or [])],
            metadata={"backend": backend},
        )
