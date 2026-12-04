"""Slack backend integration using chatom.

This module provides Slack-specific types and adapters through chatom.
"""

__all__ = (
    "SlackAdapter",
    "SlackConfig",
    "SlackMessage",
    "SlackPresenceStatus",
    "SlackUser",
)

from chatom.slack import (
    SlackConfig,
    SlackMessage,
    SlackPresenceStatus,
    SlackUser,
)

# The adapter is optional; Bot reports which package to install when a configured backend lacks it.
try:
    from csp_adapter_slack.v1 import SlackAdapter
except ImportError:
    SlackAdapter = None
