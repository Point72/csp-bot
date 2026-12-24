"""Gateway module for csp-bot.

Provides the CSP Gateway integration with chatom-based bot.
"""

from functools import wraps
from logging import getLogger
from pathlib import Path
from typing import Any

from chatom import Message
from chatom.base import Interaction, ReactionEvent
from csp import ts
from csp_gateway import Controls
from csp_gateway.server import (
    Gateway as BaseGateway,
    GatewayChannels as GatewayChannelsBase,
    GatewayModule,
    GatewaySettings as BaseGatewaySettings,
)
from pydantic import Field, model_validator

from csp_bot import __version__
from csp_bot.commands import BaseCommandModel, CommandModel, ListenerModel
from csp_bot.structs import BotCommand
from csp_bot.webhooks import WebhookEvent

log = getLogger(__name__)

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"

__all__ = (
    "Channels",
    "CspBotGateway",
    "Gateway",
    "GatewayChannels",
    "GatewayModule",
    "GatewaySettings",
    "Module",
    "Settings",
)


class GatewayChannels(GatewayChannelsBase):
    """Gateway channels for csp-bot.

    Uses chatom's Message type for unified message handling.
    """

    messages_in: ts[Message] = None
    """Incoming messages from all backends."""

    reactions_in: ts[ReactionEvent] = None
    """Emoji reactions added or removed on messages, from backends that report them."""

    interactions_in: ts[Interaction] = None
    """Button presses and form submissions, from backends that report them. Set only when a listener handles them."""

    webhooks_in: ts[WebhookEvent] = None
    """Payloads posted to the bot's webhooks. Set only when webhooks are configured."""

    messages_out: ts[Message] = None
    """Outgoing messages to backends."""

    commands: ts[BotCommand] = None
    """Bot commands extracted from messages."""

    controls: ts[Controls] = None
    """Controls channel for graph admin."""


class GatewaySettings(BaseGatewaySettings):
    """Gateway settings for csp-bot."""

    TITLE: str = "CSP Bot"
    DESCRIPTION: str = "# Welcome to CSP Bot API\nREST/Websocket interfaces to CSP Gateway engine with chatom support."
    VERSION: str = __version__
    CUSTOM_STATIC_DIR: str = str(ASSETS_DIR)
    HEADER_LOGO: str = "/custom/csp-bot.png"
    FAVICON: str = "/custom/csp-bot.png"


class CspBotGateway(BaseGateway):
    """CSP Bot Gateway with chatom integration."""

    settings: GatewaySettings = Field(default_factory=GatewaySettings)
    commands: list[BaseCommandModel | CommandModel | ListenerModel] = Field(default_factory=list)
    deps: Any = None

    @model_validator(mode="before")
    @classmethod
    def _root_validate(cls, values):
        """Append user_commands to commands list."""
        if isinstance(values, dict):
            values["commands"] = values.get("commands") or []
            values["commands"].extend(values.pop("user_commands", []))
        return values

    def __hash__(self):
        return hash(id(self))

    def __init__(
        self,
        modules: list[GatewayModule] | None = None,
        channels: GatewayChannels | None = None,
        commands: list[BaseCommandModel | CommandModel | ListenerModel] | None = None,
        deps: Any = None,
        *args,
        **kwargs,
    ):
        channels = channels or GatewayChannels()
        super().__init__(
            *args,
            modules=modules,
            channels=channels,
            commands=commands,
            deps=deps,
            **kwargs,
        )

        # Register commands with bot modules
        from csp_bot.bot import Bot

        log.info(f"Looking for Bot modules in {len(self.modules)} modules, commands to load: {len(self.commands)}")
        for module in self.modules:
            log.info(f"Checking module: {type(module).__name__} - is Bot: {isinstance(module, Bot)}")
            if isinstance(module, Bot):
                module.set_deps(self.deps)
                module.load_commands(self.commands)

    @wraps(BaseGateway.start)
    def start(self, *args, **kwargs):
        super().start(*args, **kwargs)


# Convenience aliases
Channels = GatewayChannels
Gateway = CspBotGateway
Module = GatewayModule
Settings = GatewaySettings
