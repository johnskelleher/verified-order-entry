"""Dead-man's-switch processing watchdog (Healthchecks.io & Sentry Cron Monitors).

Why a dead man's switch?
An alert the application must send itself cannot fire when the host is powered
off, logged out, or hung. While processing is healthy, the watchdog pings an
external check-in URL on a cadence; if processing stops it reports failure;
if the process dies completely, the external monitor alerts after its grace
period.

Privacy invariant:
Pings carry only value-free reason codes, counts, and ages — never customer
names, references, or order contents.
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

import httpx


@dataclass(frozen=True)
class WatchdogConfig:
    stalled_queue_minutes: int = 60
    max_consecutive_failures: int = 3


@dataclass(frozen=True)
class WatchdogSignals:
    paused_by_fault: bool = False
    state_unreadable: bool = False
    consecutive_failures: int = 0
    oldest_waiting_minutes: float = 0.0
    within_operating_window: bool = True
    in_flight: bool = False


@dataclass(frozen=True)
class WatchdogHealth:
    healthy: bool
    reason_code: str = "ok"
    detail: str = ""


def evaluate_health(
    signals: WatchdogSignals, *, config: WatchdogConfig = WatchdogConfig()
) -> WatchdogHealth:
    """Deterministically classify operational health from value-free signals."""
    if signals.state_unreadable:
        return WatchdogHealth(
            healthy=False,
            reason_code="state_unreadable",
            detail="Queue or ledger state file could not be safely read.",
        )
    if signals.paused_by_fault:
        return WatchdogHealth(
            healthy=False,
            reason_code="autoprocess_paused_by_fault",
            detail="Automatic processing paused after an execution fault.",
        )
    if signals.consecutive_failures >= config.max_consecutive_failures:
        return WatchdogHealth(
            healthy=False,
            reason_code="orders_failing",
            detail=f"{signals.consecutive_failures} consecutive execution failures.",
        )
    if (
        signals.within_operating_window
        and not signals.in_flight
        and signals.oldest_waiting_minutes >= config.stalled_queue_minutes
    ):
        return WatchdogHealth(
            healthy=False,
            reason_code="queue_stalled",
            detail=(
                f"Oldest eligible item waiting {int(signals.oldest_waiting_minutes)} min "
                f"(threshold {config.stalled_queue_minutes} min)."
            ),
        )
    return WatchdogHealth(healthy=True, reason_code="ok")


def is_sentry_cron_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "sentry.io" or host.endswith(".sentry.io")


class ProcessingWatchdog:
    """Reports value-free health check-ins to Healthchecks.io or Sentry Cron Monitors."""

    def __init__(
        self,
        *,
        check_url: str = "",
        config: WatchdogConfig = WatchdogConfig(),
        client: httpx.Client | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self.check_url = check_url.strip()
        self.config = config
        self._client = client
        self._timeout = timeout_seconds

    def report(self, signals: WatchdogSignals) -> WatchdogHealth:
        health = evaluate_health(signals, config=self.config)
        if not self.check_url:
            return health
        self._send_ping(health)
        return health

    def _send_ping(self, health: WatchdogHealth) -> None:
        if is_sentry_cron_url(self.check_url):
            sep = "&" if "?" in self.check_url else "?"
            status_param = "ok" if health.healthy else "error"
            target = f"{self.check_url}{sep}status={status_param}"
            self._request("GET", target)
            return

        if health.healthy:
            self._request("GET", self.check_url)
        else:
            target = f"{self.check_url.rstrip('/')}/fail"
            self._request("POST", target, content=health.reason_code.encode("utf-8"))

    def _request(self, method: str, url: str, *, content: bytes | None = None) -> None:
        if self._client is not None:
            self._client.request(method, url, content=content, timeout=self._timeout)
            return
        with httpx.Client(timeout=self._timeout) as client:
            client.request(method, url, content=content)
