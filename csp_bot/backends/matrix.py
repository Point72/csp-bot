"""Matrix backend integration using chatom.

This module provides Matrix-specific types and adapters through chatom.
"""

__all__ = (
    "MatrixAdapter",
    "MatrixConfig",
    "MatrixMessage",
    "MatrixUser",
)

from chatom.matrix import (
    MatrixConfig,
    MatrixMessage,
    MatrixUser,
)

# The adapter is optional; Bot reports which package to install when a configured backend lacks it.
try:
    from csp_adapter_matrix import MatrixAdapter
except ImportError:
    MatrixAdapter = None
