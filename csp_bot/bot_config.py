"""Bot configuration using chatom backend configurations.

This module provides configuration classes that wrap chatom's
backend-specific configurations with bot-specific settings.
"""

from typing import Any

from ccflow import BaseModel
from chatom import LinkedIdentity
from pydantic import Field, field_validator, model_validator

from .backends import (
    DiscordConfig as ChatomDiscordConfig,
    IRCConfig as ChatomIRCConfig,
    MatrixConfig as ChatomMatrixConfig,
    SlackConfig as ChatomSlackConfig,
    SymphonyConfig as ChatomSymphonyConfig,
    TelegramConfig as ChatomTelegramConfig,
    ZulipConfig as ChatomZulipConfig,
)
from .grants import Grant
from .permissions import Permissions
from .webhooks import Webhook

__all__ = (
    "BackendConfig",
    "BotConfig",
    "DiscordConfig",
    "IRCConfig",
    "ManagementConfig",
    "MatrixConfig",
    "SlackConfig",
    "SymphonyConfig",
    "TelegramConfig",
    "ZulipConfig",
)


class BackendConfig(BaseModel):
    """Base configuration for a bot backend.

    This wraps a chatom backend config with bot-specific settings.
    The bot name is auto-detected from the backend if not provided.
    """

    bot_name: str = Field(
        default="",
        description="Name of the bot. Auto-detected from backend if empty.",
    )

    channels: set[str] = Field(
        default_factory=set,
        description="Channels/rooms to subscribe to. Empty means all.",
    )

    user_access_channels: list[str] = Field(
        default_factory=list,
        description="If non-empty, only users from these channels can interact with the bot.",
    )

    query_user_access_seconds: int = Field(
        default=300,
        description="How frequently to query user access channels. 0 means only at startup.",
    )

    unauthorized_msg: str | None = Field(
        default="You are not authorized to interact with this bot.",
        description="Message to send when unauthorized user interacts. None means no message.",
    )


class DiscordConfig(BackendConfig):
    """Discord bot configuration."""

    config: ChatomDiscordConfig = Field(
        default_factory=ChatomDiscordConfig,
        description="Chatom Discord configuration.",
    )


class SlackConfig(BackendConfig):
    """Slack bot configuration."""

    config: ChatomSlackConfig = Field(
        default_factory=ChatomSlackConfig,
        description="Chatom Slack configuration.",
    )


class SymphonyConfig(BackendConfig):
    """Symphony bot configuration."""

    config: ChatomSymphonyConfig = Field(
        default_factory=ChatomSymphonyConfig,
        description="Chatom Symphony configuration.",
    )

    set_presence_seconds: int = Field(
        default=0,
        description="Seconds between presence updates. 0 means never.",
    )


class TelegramConfig(BackendConfig):
    """Telegram bot configuration."""

    config: ChatomTelegramConfig = Field(
        default_factory=ChatomTelegramConfig,
        description="Chatom Telegram configuration.",
    )


class ZulipConfig(BackendConfig):
    """Zulip bot configuration."""

    config: ChatomZulipConfig = Field(
        default_factory=ChatomZulipConfig,
        description="Chatom Zulip configuration.",
    )


class IRCConfig(BackendConfig):
    """IRC bot configuration."""

    config: ChatomIRCConfig = Field(
        default_factory=ChatomIRCConfig,
        description="Chatom IRC configuration.",
    )


class MatrixConfig(BackendConfig):
    """Matrix bot configuration."""

    config: ChatomMatrixConfig = Field(
        default_factory=ChatomMatrixConfig,
        description="Chatom Matrix configuration.",
    )


class ManagementConfig(BaseModel):
    """Log access and cross-room message management."""

    log_channels: dict[str, set[str]] = Field(default_factory=dict, description="Backend name to channel IDs permitted to receive logs.")
    message_channels: dict[str, set[str]] = Field(
        default_factory=dict, description="Backend name to channels permitted for cross-room message management."
    )
    log_file: str | None = Field(default=None, description="Operator-configured bot log file. None disables log retrieval.")


class BotConfig(BaseModel):
    """Main bot configuration.

    Configure which backends the bot should connect to and
    their respective settings.
    """

    discord: DiscordConfig | None = None
    slack: SlackConfig | None = None
    symphony: SymphonyConfig | None = None
    telegram: TelegramConfig | None = None
    zulip: ZulipConfig | None = None
    irc: IRCConfig | None = None
    matrix: MatrixConfig | None = None
    management: ManagementConfig = Field(default_factory=ManagementConfig)
    permissions: Permissions = Field(default_factory=Permissions, description="Admins, allowed users, and denied users, for the bot and per command.")
    identities: dict[str, LinkedIdentity] = Field(
        default_factory=dict,
        description="People by name, each with their accounts on any backend. Permission entries can name them.",
    )
    trusted_email_backends: set[str] = Field(
        default_factory=set,
        description="Backends whose user email addresses are verified, so an account there matches the identity with the same email.",
    )
    grants: list[Grant] = Field(
        default_factory=list,
        description="Which principals may post, stage, approve, or administer in which rooms when the gateway mounts a BotAuthorizer.",
    )
    principal_links: dict[str, str] = Field(
        default_factory=dict,
        description="Gateway principal id to identity name, so a command's author owns its replies.",
    )
    state_store: Any = Field(
        default=None,
        description="StateStore for schedules, the sent-message catalog, and permission changes made with /perms. None keeps them in memory.",
    )

    @field_validator("identities")
    @classmethod
    def _name_identities(cls, identities: dict[str, LinkedIdentity]) -> dict[str, LinkedIdentity]:
        for name, identity in identities.items():
            if ":" in name:
                raise ValueError(f"Identity name {name!r} may not contain ':'")
            if identity.name and identity.name != name:
                raise ValueError(f"Identity {name!r} is named {identity.name!r}")
            identity.name = name
        return identities

    @model_validator(mode="after")
    def _check_principal_links(self) -> "BotConfig":
        for principal, identity in self.principal_links.items():
            if identity not in self.identities:
                raise ValueError(f"principal_links maps {principal!r} to unknown identity {identity!r}")
        return self

    reply_to_unknown_commands: bool = Field(
        default=True,
        description="Answer an unknown command with 'Unrecognized command - call /help to see commands'. Off sends nothing.",
    )

    ratelimit_seconds: float = Field(
        default=1.0,
        description="Minimum seconds between message outputs.",
    )

    exit_on_lost_session: bool = Field(
        default=True,
        description=(
            "Exit with status 75 when a backend's session stops working and signing in again does not "
            "restore it, so a process supervisor starts the bot with a new session. The supervisor must "
            "restart the bot on a non-zero exit; without one, the bot stays down."
        ),
    )

    webhooks: dict[str, Webhook] = Field(
        default_factory=dict,
        description=(
            "Webhooks by name. Each accepts JSON at POST /api/v1/bot/webhooks/<name> from a principal granted "
            "`webhook.<name>.send`, or at POST /bot/webhooks/<name> signed with its secret, posts the messages "
            "of its rules, and reaches the listeners that name it."
        ),
    )

    allow_send_messages: bool = Field(
        default=False,
        description=(
            "Expose messages_out as a send channel, so an authenticated caller can POST a message "
            "to /api/v1/send/messages_out and have it delivered to the backend named on the message. "
            "Off by default: it turns the bot into a relay for anything that can reach the API, so it "
            "should be enabled deliberately and only with authentication configured."
        ),
    )

    @model_validator(mode="after")
    def _staged_webhook_rules_need_staging(self) -> "BotConfig":
        staged = sorted({rule.room for webhook in self.webhooks.values() for rule in webhook.rules if rule.stage})
        if staged and not self.allow_send_messages:
            raise ValueError(f"Webhook rules for {staged} stage their messages, which needs allow_send_messages")
        return self
