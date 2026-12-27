"""Operational monitoring and dead-man's-switch watchdog."""
from __future__ import annotations

from verifiable_order_agent.ops.watchdog import (
    ProcessingWatchdog,
    WatchdogConfig,
    WatchdogHealth,
    WatchdogSignals,
    evaluate_health,
)

__all__ = [
    "ProcessingWatchdog",
    "WatchdogConfig",
    "WatchdogHealth",
    "WatchdogSignals",
    "evaluate_health",
]
