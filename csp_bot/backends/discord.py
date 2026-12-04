"""Discord backend integration using chatom.

This module provides Discord-specific types and adapters through chatom.
"""

__all__ = (
    "DiscordAdapter",
    "DiscordConfig",
    "DiscordMessage",
    "DiscordUser",
)

from chatom.discord import (
    DiscordConfig,
    DiscordMessage,
    DiscordUser,
)

# The adapter is optional; Bot reports which package to install when a configured backend lacks it.
try:
    from csp_adapter_discord import DiscordAdapter
except ImportError:
    DiscordAdapter = None
