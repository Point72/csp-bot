"""CSP Bot - Multi-platform chat bot using chatom.

This package provides a CSP-based bot framework that leverages
chatom for unified cross-platform chat support.

Key features:
- Unified Message, User, Channel models via chatom
- Cross-platform mention generation
- Backend-specific message formatting
- Entity recognition and parsing
- Support for Slack, Symphony, and Discord
"""

__version__ = "2.2.1"

# Re-export chatom types for convenience
from chatom import Channel, Message, User

from .authorizer import BotAuthorizer
from .bot import Bot
from .bot_config import BotConfig, DiscordConfig, IRCConfig, MatrixConfig, SlackConfig, SymphonyConfig, TelegramConfig, ZulipConfig
from .commands import (
    BaseCommand,
    BaseCommandModel,
    BotInfo,
    Command,
    CommandContext,
    CommandModel,
    DelayCommand,
    EchoCommand,
    HelpCommand,
    LegacyCommandAdapter,
    Listener,
    ListenerModel,
    NoResponseCommand,
    ReplyCommand,
    ReplyToAllCommand,
    ReplyToAuthorCommand,
    ReplyToOtherCommand,
    ScheduleCommand,
    StatusCommand,
    command,
    mention_user,
)
from .dashboard import BotDashboard
from .gateway import CspBotGateway, Gateway, GatewayChannels, GatewayModule, GatewaySettings
from .grants import Grant
from .permissions import CommandPermissions, Permissions
from .persistence import FsspecStateStore, InMemoryStateStore, ScheduledCommandRecord, ScheduleStore, StateStore, StoredRecord
from .structs import Backend, BotCommand, BotMessage, CommandVariant
from .utils import format_message, get_backend_format, is_valid_url, mention_users
from .webhooks import Webhook, WebhookEvent, WebhookRule

# Alias for backwards compatibility with tests
Channels = GatewayChannels

__all__ = (
    "Backend",
    "BaseCommand",
    "BaseCommandModel",
    "Bot",
    "BotAuthorizer",
    "BotCommand",
    "BotConfig",
    "BotDashboard",
    "BotInfo",
    "BotMessage",
    "Channel",
    "Channels",
    "Command",
    "CommandContext",
    "CommandModel",
    "CommandPermissions",
    "CommandVariant",
    "CspBotGateway",
    "DelayCommand",
    "DiscordConfig",
    "EchoCommand",
    "FsspecStateStore",
    "Gateway",
    "GatewayChannels",
    "GatewayModule",
    "GatewaySettings",
    "Grant",
    "HelpCommand",
    "IRCConfig",
    "InMemoryStateStore",
    "LegacyCommandAdapter",
    "Listener",
    "ListenerModel",
    "MatrixConfig",
    "Message",
    "NoResponseCommand",
    "Permissions",
    "ReplyCommand",
    "ReplyToAllCommand",
    "ReplyToAuthorCommand",
    "ReplyToOtherCommand",
    "ScheduleCommand",
    "ScheduleStore",
    "ScheduledCommandRecord",
    "SlackConfig",
    "StateStore",
    "StatusCommand",
    "StoredRecord",
    "SymphonyConfig",
    "TelegramConfig",
    "User",
    "Webhook",
    "WebhookEvent",
    "WebhookRule",
    "ZulipConfig",
    "__version__",
    "command",
    "format_message",
    "get_backend_format",
    "is_valid_url",
    "mention_user",
    "mention_users",
)
