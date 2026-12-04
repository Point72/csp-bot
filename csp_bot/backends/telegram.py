"""Telegram backend integration using chatom.

This module provides Telegram-specific types and adapters through chatom.
"""

__all__ = (
    "TelegramAdapter",
    "TelegramConfig",
    "TelegramMessage",
    "TelegramUser",
)

from chatom.telegram import (
    TelegramConfig,
    TelegramMessage,
    TelegramUser,
)

# The adapter is optional; Bot reports which package to install when a configured backend lacks it.
try:
    from csp_adapter_telegram import TelegramAdapter
except ImportError:
    TelegramAdapter = None
