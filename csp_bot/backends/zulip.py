"""Zulip backend integration using chatom.

This module provides Zulip-specific types and adapters through chatom.
"""

__all__ = (
    "ZulipAdapter",
    "ZulipConfig",
    "ZulipMessage",
    "ZulipUser",
)

from chatom.zulip import (
    ZulipConfig,
    ZulipMessage,
    ZulipUser,
)

# The adapter is optional; Bot reports which package to install when a configured backend lacks it.
try:
    from csp_adapter_zulip import ZulipAdapter
except ImportError:
    ZulipAdapter = None
