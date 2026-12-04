"""IRC backend integration using chatom.

This module provides IRC-specific types and adapters through chatom.
"""

__all__ = (
    "IRCAdapter",
    "IRCConfig",
    "IRCMessage",
    "IRCUser",
)

from chatom.irc import (
    IRCConfig,
    IRCMessage,
    IRCUser,
)

# The adapter is optional; Bot reports which package to install when a configured backend lacks it.
try:
    from csp_adapter_irc import IRCAdapter
except ImportError:
    IRCAdapter = None
