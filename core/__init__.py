# ============================================================================
# core/__init__.py — marks this directory as the `core` import package.
# ----------------------------------------------------------------------------
# Kept intentionally light: re-export only the most-used names so callers can
# write `from core import Determination, Outcome, route` without reaching into
# submodules, while the full models still live in core.domain etc.
#
# We do NOT import providers.py here — that would pull cloud SDKs into every
# `import core`, defeating the "cloud SDKs only load inside providers.py"
# boundary. Providers are imported explicitly where needed.
# ============================================================================
from core.domain import (
    AuditMeta,
    CustomerHistory,
    Determination,
    Order,
    OrderItem,
    Outcome,
    Policy,
    PolicyEvaluation,
    RefundResult,
    ReturnRequest,
    WindowResult,
)
from core.routing import route

__all__ = [
    "AuditMeta",
    "CustomerHistory",
    "Determination",
    "Order",
    "OrderItem",
    "Outcome",
    "Policy",
    "PolicyEvaluation",
    "RefundResult",
    "ReturnRequest",
    "WindowResult",
    "route",
]
