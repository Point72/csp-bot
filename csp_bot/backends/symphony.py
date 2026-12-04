"""Symphony backend integration using chatom.

This module provides Symphony-specific types and adapters through chatom.
"""

__all__ = (
    "SymphonyAdapter",
    "SymphonyConfig",
    "SymphonyMessage",
    "SymphonyPresenceStatus",
    "SymphonyUser",
)

from chatom.symphony import (
    SymphonyConfig,
    SymphonyMessage,
    SymphonyPresenceStatus,
    SymphonyUser,
)

# The adapter is optional; Bot reports which package to install when a configured backend lacks it.
try:
    from csp_adapter_symphony.v1 import SymphonyAdapter
except ImportError:
    SymphonyAdapter = None
