"""In-position re-evaluation loop (P1.4-AC7, #135 / FR60).

Periodically fires a ``SCHEDULED_REVIEW`` trigger per active position so
the CIO arbitration loop reasons about an *open* position with fresh
market / portfolio / evaluator state, not just at admission time.

Two trigger sources land in this loop:

- **Cadence** (AC7.a) — every ``CIO_REEVAL_INTERVAL_SECONDS`` seconds
  (default 300, matching FR60's decision_window), every active position
  gets one ``SCHEDULED_REVIEW`` fired against it.
- **Event** (AC7.b) — callers fire :meth:`trigger_event` when something
  material happened (unhealthy evaluator verdict, regime shift, drawdown
  breach, characterization drift) so the loop re-evaluates *now*, not on
  the next cadence tick.

Backpressure (AC7.c): each ``(strategy_id, position_id)`` has at most
one re-evaluation in flight. A second trigger while the first is still
running is **dropped** and the ``cio_reeval_dropped_total`` Prometheus
counter is incremented. This prevents a slow arbitration path from
queueing an unbounded backlog when triggers arrive faster than they
complete (a real failure mode: regime shifts can cluster).

State is per-process and in-memory — same convention as
:class:`cio.core.evaluator_subscriber.EvaluatorSubscriber`. With an
``open_positions`` reader the loop restores the positions of the previous
process at start. A restored position has the trade engine's id, which no close
event carries as ``client_order_id``, so it is retired by reading the open
positions again once per interval.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import weakref
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from opentelemetry.metrics import CallbackOptions, Observation
from prometheus_client import Counter, Gauge

from cio.core.metrics import meter
from cio.core.open_positions import OpenPositions, OpenPositionsReader

logger = logging.getLogger(__name__)


# Default cadence per FR60 decision_window. Overridden in cio/main.py via
# the ``CIO_REEVAL_INTERVAL_SECONDS`` env var.
DEFAULT_REEVAL_INTERVAL_SECONDS = 300.0


# The registry is bounded (petrosa-cio review-loop leak fix): positions are registered only for a real EXECUTE
# (see ``OutputRouter``) and retired by the close event; this cap is the last line of defence.
DEFAULT_MAX_POSITIONS = 200
# A registration that has seen no fill event for this long is retired: the EXECUTE was dispatched but the order was
# rejected, cancelled or lost before any fill, so no close event will ever retire it (labelled fallback, seconds).
DEFAULT_UNFILLED_TTL_SECONDS = 900.0
# The first wait after a failed read of the open positions. It doubles up to the review interval.
RESTORE_RETRY_SECONDS = 5.0


def unfilled_ttl_from_env() -> float:
    """``CIO_REVIEW_LOOP_UNFILLED_TTL_SECONDS`` (default 900 s); an unreadable or non-positive value is the default."""
    try:
        value = float(os.environ["CIO_REVIEW_LOOP_UNFILLED_TTL_SECONDS"])
    except (KeyError, ValueError):
        return DEFAULT_UNFILLED_TTL_SECONDS
    return value if value > 0 else DEFAULT_UNFILLED_TTL_SECONDS


DEFAULT_MAX_HOLD_CLOSES_PER_CYCLE = 5
# A max-hold close request that got no close event within this many seconds is asked again.
MAX_HOLD_CLAIM_TIMEOUT_SECONDS = 600.0


#: The wait before a repeat doubles with every request of the same position, up to this many seconds.
MAX_HOLD_CLAIM_BACKOFF_CAP_SECONDS = 3600.0


def max_hold_retry_enabled() -> bool:
    """``CIO_MAX_HOLD_RETRY`` (default on). off/false/0/no: a close request is never repeated until a restart.
    A repeat also needs a fresh read of the open positions that still shows the position open."""
    return os.getenv("CIO_MAX_HOLD_RETRY", "true").strip().lower() not in {
        "0",
        "false",
        "off",
        "no",
    }


def max_hold_closes_per_cycle() -> int:
    """``CIO_MAX_HOLD_MAX_CLOSES_PER_CYCLE`` (default 5): most max-hold close requests per review cycle."""
    try:
        value = int(os.environ["CIO_MAX_HOLD_MAX_CLOSES_PER_CYCLE"])
    except (KeyError, ValueError):
        return DEFAULT_MAX_HOLD_CLOSES_PER_CYCLE
    return value if value > 0 else DEFAULT_MAX_HOLD_CLOSES_PER_CYCLE


def max_positions_from_env() -> int:
    """``CIO_REVIEW_LOOP_MAX_POSITIONS`` (default 200); an unreadable or non-positive value is the default."""
    try:
        value = int(os.environ["CIO_REVIEW_LOOP_MAX_POSITIONS"])
    except (KeyError, ValueError):
        return DEFAULT_MAX_POSITIONS
    return value if value > 0 else DEFAULT_MAX_POSITIONS


cio_review_loop_positions = Gauge(
    "cio_review_loop_positions",
    "Positions currently registered with the in-position review loop",
)

cio_review_loop_retired_unfilled = Counter(
    "cio_review_loop_retired_unfilled_total",
    "Registrations retired without ever seeing a fill (reason: ttl, or rejected by the trade engine)",
    ["reason"],
)

cio_review_loop_evicted = Counter(
    "cio_review_loop_evicted_total",
    "Positions evicted from the review loop because the registry was full (oldest first)",
)

_LOOPS: weakref.WeakSet[PositionReviewLoop] = weakref.WeakSet()


def _observe_positions(_options: CallbackOptions) -> Iterable[Observation]:
    yield Observation(sum(len(loop._positions) for loop in list(_LOOPS)))


# The CIO exports metrics over OTLP only, so the gauge is also an OTel observable gauge of the same name.
meter.create_observable_gauge(
    "cio_review_loop_positions",
    callbacks=[_observe_positions],
    description="Positions currently registered with the in-position review loop",
)

cio_reeval_fired = Counter(
    "cio_reeval_fired_total",
    "Re-evaluation trigger fires (cadence or event) per position",
    ["source"],  # cadence | event
)

cio_reeval_dropped = Counter(
    "cio_reeval_dropped_total",
    "Re-evaluation triggers dropped because a prior re-eval is still in flight",
    ["source"],
)


@dataclass
class _Registration:
    """When a position was registered and whether a fill event was seen for it."""

    registered_at: float
    filled: bool = False
    # Wall-clock time the position was opened (the registration time, or the stored entry time when restored).
    opened_at: datetime | None = None


@dataclass(frozen=True)
class PositionKey:
    """Identity of an open position for backpressure bookkeeping."""

    strategy_id: str
    position_id: str
    # What the position trades, when known. Not part of the identity: close and fill events name only the ids.
    symbol: str | None = field(default=None, compare=False)

    def __str__(self) -> str:  # pragma: no cover — debug only
        return f"{self.strategy_id}:{self.position_id}"


#: The review payload's key for the market of the position. Kept apart from ``symbol``, which marks a payload the
#: router may trade on.
REVIEW_SYMBOL_KEY = "review_symbol"

# Source labels for the Prometheus counter and audit logs.
SOURCE_CADENCE = "cadence"
SOURCE_EVENT = "event"


# Callback signature for the arbitration runner. The loop calls this with the
# position key + a `reason` string; the runner is responsible for invoking
# the SCHEDULED_REVIEW trigger end-to-end (Code Engine + personas + router).
# The signature is intentionally minimal so callers can wire any test or
# production runner.
RunnerFn = Callable[[PositionKey, str], Awaitable[Any]]


class PositionReviewLoop:
    """In-position re-evaluation orchestrator.

    Usage from ``cio/main.py``::

        loop = PositionReviewLoop(
            runner=signal_arbiter.run_scheduled_review,
            interval_seconds=settings.CIO_REEVAL_INTERVAL_SECONDS,
        )
        loop.add_position("momentum-v3", "POS-1234")
        await loop.start()
        # … on EXIT_NOW / liquidation / close:
        loop.remove_position("momentum-v3", "POS-1234")
        await loop.stop()

    From an event hook (e.g. ``EvaluatorSubscriber`` on verdict transition,
    or :class:`cio.core.alerting.drawdown_breach_emitter.DrawdownBreachEmitter`
    when a breach fires)::

        await loop.trigger_event(
            PositionKey("momentum-v3", "POS-1234"),
            reason="evaluator_unhealthy:ingest",
        )
    """

    def __init__(
        self,
        runner: RunnerFn,
        *,
        interval_seconds: float = DEFAULT_REEVAL_INTERVAL_SECONDS,
        max_positions: int | None = None,
        unfilled_ttl_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
        open_positions: OpenPositionsReader | None = None,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError(f"interval_seconds must be > 0, got {interval_seconds!r}")
        self._runner = runner
        self._interval = interval_seconds
        self._max_positions = (
            max_positions
            if max_positions and max_positions > 0
            else max_positions_from_env()
        )
        self._unfilled_ttl = (
            unfilled_ttl_seconds
            if unfilled_ttl_seconds and unfilled_ttl_seconds > 0
            else unfilled_ttl_from_env()
        )
        self._clock = clock or time.monotonic
        # key -> registration (insertion order = oldest first)
        self._positions: dict[PositionKey, _Registration] = {}
        self._inflight: set[PositionKey] = set()
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._open_positions = open_positions
        self._restore_task: asyncio.Task[None] | None = None
        # The router registers every position this process opens, so only older ones are restored.
        self._created_at = datetime.now(UTC)
        self._restored: set[PositionKey] = set()
        # Positions a max-hold close was requested for (never asked twice) or whose breach was only logged.
        self._max_hold_requested: dict[
            PositionKey, float
        ] = {}  # key -> clock() of the request
        self._max_hold_noted: set[PositionKey] = set()
        self._max_hold_sent = 0  # close requests since the last cadence tick
        self._max_hold_retries: set[PositionKey] = set()  # repeats among them
        # Claims looked at this cycle and the last: only these compete for the repeat slots.
        self._max_hold_seen: set[PositionKey] = set()
        self._max_hold_seen_before: set[PositionKey] = set()
        self._max_hold_tries: dict[
            PositionKey, int
        ] = {}  # requests per position, for the backoff
        _LOOPS.add(self)
        self._sync_gauge()

    def _sync_gauge(self) -> None:
        cio_review_loop_positions.set(
            sum(len(loop._positions) for loop in list(_LOOPS))
        )

    # ----- registry -------------------------------------------------------

    def add_position(
        self,
        strategy_id: str,
        position_id: str,
        symbol: Any = None,
        opened_at: datetime | None = None,
    ) -> bool:
        """Register a position so the cadence tick fires re-evals on it. Idempotent: returns True only when it
        was not registered yet. When the registry is full the OLDEST registration is evicted (logged, counted).
        ``symbol`` lets the review read the market of the position; without it the review has no market inputs."""
        key = PositionKey(
            strategy_id=strategy_id,
            position_id=position_id,
            symbol=symbol if isinstance(symbol, str) and symbol else None,
        )
        if key in self._positions:
            return False
        while len(self._positions) >= self._max_positions:
            # the oldest registration that never saw a fill goes first; a position with a fill is real
            oldest = next(
                (k for k, reg in self._positions.items() if not reg.filled),
                next(iter(self._positions)),
            )
            del self._positions[oldest]
            self._max_hold_clear(oldest)
            self._max_hold_noted.discard(oldest)
            cio_review_loop_evicted.inc()
            logger.warning(
                "position_review_loop.evicted position=%s max_positions=%d",
                oldest,
                self._max_positions,
            )
        self._positions[key] = _Registration(
            registered_at=self._clock(), opened_at=opened_at or datetime.now(UTC)
        )
        self._sync_gauge()
        logger.debug("position_review_loop.added position=%s", key)
        return True

    def remove_position(self, strategy_id: str, position_id: str) -> bool:
        """Drop a position from the cadence cycle (close / liquidation / EXIT_NOW). Idempotent: removing an
        unknown or already removed position is a no-op that returns False."""
        key = PositionKey(strategy_id=strategy_id, position_id=position_id)
        removed = self._positions.pop(key, None) is not None
        # Don't touch _inflight: the in-flight re-eval should complete naturally; its result is still useful for
        # audit even if the position has since closed.
        self._max_hold_clear(key)
        self._max_hold_noted.discard(key)
        if removed:
            self._sync_gauge()
            logger.debug("position_review_loop.removed position=%s", key)
        return removed

    def mark_filled(self, strategy_id: str, position_id: str) -> bool:
        """An opening fill was seen for this position: it is real and is no longer subject to the unfilled TTL."""
        reg = self._positions.get(
            PositionKey(strategy_id=strategy_id, position_id=position_id)
        )
        if reg is None or reg.filled:
            return False
        reg.filled = True
        return True

    def retire_unfilled(
        self, strategy_id: str, position_id: str, *, reason: str = "rejected"
    ) -> bool:
        """Retire a registration that has seen no fill (the trade engine rejected or failed the order). A position
        that has a fill is NOT retired here: a rejection can concern a later order of a live position."""
        key = PositionKey(strategy_id=strategy_id, position_id=position_id)
        reg = self._positions.get(key)
        if reg is None or reg.filled:
            return False
        del self._positions[key]
        self._max_hold_clear(key)
        self._max_hold_noted.discard(key)
        cio_review_loop_retired_unfilled.labels(reason=reason).inc()
        logger.info(
            "position_review_loop.retired_unfilled position=%s reason=%s", key, reason
        )
        self._sync_gauge()
        return True

    def expire_unfilled(self) -> list[PositionKey]:
        """Retire every registration older than the unfilled TTL that never saw a fill."""
        now = self._clock()
        expired = [
            key
            for key, reg in self._positions.items()
            if not reg.filled and now - reg.registered_at >= self._unfilled_ttl
        ]
        for key in expired:
            self.retire_unfilled(key.strategy_id, key.position_id, reason="ttl")
        return expired

    def active_positions(self) -> list[PositionKey]:
        """Snapshot of currently-registered positions (sorted for stability)."""
        return sorted(self._positions, key=lambda k: (k.strategy_id, k.position_id))

    # ----- max hold -------------------------------------------------------

    def max_hold_age_hours(self, key: PositionKey) -> float | None:
        """Hours since the position was opened, or None when it is not registered."""
        reg = self._positions.get(key)
        if reg is None or reg.opened_at is None:
            return None
        return (datetime.now(UTC) - reg.opened_at).total_seconds() / 3600

    def max_hold_log_only(
        self, key: PositionKey, age_h: float, max_hold_hours: float
    ) -> None:
        """Log a breach once per position when enforcement is off."""
        if key in self._max_hold_noted:
            return
        self._max_hold_noted.add(key)
        logger.info(
            "max_hold_exceeded.log_only position=%s age_h=%.1f max_hold_h=%.1f (not enforced)",
            key,
            age_h,
            max_hold_hours,
        )

    def _max_hold_new_cycle(self) -> None:
        self._max_hold_sent = 0
        self._max_hold_retries.clear()
        self._max_hold_seen_before, self._max_hold_seen = self._max_hold_seen, set()

    def _max_hold_repeat_slot(self, key: PositionKey) -> bool:
        """A repeat needs a free slot and must be among the oldest-asked timed-out claims that are being reviewed
        (a claim nobody reviews, for example a trade engine without the capability, takes no place)."""
        limit = max_hold_closes_per_cycle()
        quota = max(1, limit // 2)
        if self._max_hold_sent >= limit or len(self._max_hold_retries) >= quota:
            return False
        asked = (self._max_hold_requested[key], key.position_id)
        older = sum(
            1
            for k, t in self._max_hold_requested.items()
            if k != key
            and (k in self._max_hold_seen or k in self._max_hold_seen_before)
            and self._max_hold_timed_out(k)
            and (t, k.position_id) < asked
            and k not in self._max_hold_retries
        )
        return older < quota

    def _max_hold_clear(self, key: PositionKey) -> None:
        self._max_hold_requested.pop(key, None)
        self._max_hold_tries.pop(key, None)
        self._max_hold_retries.discard(key)
        self._max_hold_seen.discard(key)
        self._max_hold_seen_before.discard(key)

    def _max_hold_wait(self, key: PositionKey) -> float:
        """Seconds a request stays unrepeated: the timeout, doubled for every earlier repeat, up to the cap."""
        tries = self._max_hold_tries.get(key, 1)
        return min(
            MAX_HOLD_CLAIM_TIMEOUT_SECONDS * 2 ** max(0, tries - 1),
            MAX_HOLD_CLAIM_BACKOFF_CAP_SECONDS,
        )

    def _max_hold_timed_out(self, key: PositionKey) -> bool:
        asked = self._max_hold_requested.get(key)
        return asked is not None and self._clock() - asked >= self._max_hold_wait(key)

    def max_hold_claim(self, key: PositionKey) -> bool:
        """Take the right to ask for the close of ``key``, at most ``CIO_MAX_HOLD_MAX_CLOSES_PER_CYCLE`` (default
        5) per cycle. A position never asked may use every slot. A repeat (no close event since the last
        request, after a wait that doubles per request, from ``MAX_HOLD_CLAIM_TIMEOUT_SECONDS`` up to
        ``MAX_HOLD_CLAIM_BACKOFF_CAP_SECONDS``) may use at most half the slots, so repeats never starve positions
        never asked. A close event or a failed publish clears the claim. Claims are independent: none blocks
        another. A position that gets False is asked again in a later cycle.
        Repeat slots go to the oldest-asked claims that are being reviewed."""
        if key not in self._positions:
            return False
        limit = max_hold_closes_per_cycle()
        repeat = key in self._max_hold_requested
        if repeat:
            self._max_hold_seen.add(key)
            if not self._max_hold_timed_out(key) or not max_hold_retry_enabled():
                return False
            if not self._max_hold_repeat_slot(key):
                return False
        if self._max_hold_sent >= limit:
            return False
        self._max_hold_requested[key] = self._clock()
        self._max_hold_tries[key] = self._max_hold_tries.get(key, 0) + 1
        if repeat:
            self._max_hold_retries.add(key)
        self._max_hold_sent += 1
        return True

    async def _max_hold_retry_allowed(self, key: PositionKey) -> bool:
        """True when the open positions still list ``key``. A closed restored position is retired."""
        if not max_hold_retry_enabled() or self._open_positions is None:
            return False
        try:
            found = await self._open_positions()
        except Exception:
            logger.warning(
                "position_review_loop.max_hold_retry_unchecked", exc_info=True
            )
            return False
        if key.position_id in found.ids:
            return True
        if found.complete and key in self._restored:
            self._restored.discard(key)
            self.remove_position(key.strategy_id, key.position_id)
        return False

    async def max_hold_try_claim(self, key: PositionKey) -> bool:
        """``max_hold_claim`` for the caller that is about to send. A repeat of a request that timed out first
        reads the open positions: it is sent only when the position is still open. A closed one is retired
        instead, and an unreadable or unclear answer sends nothing and restamps the claim (asked again after the timeout).
        shortcut: only a restored position is retired on its absence, since only its id is the store's id;
        upgrade when the store keeps the id CIO gave the intent."""
        if self._max_hold_timed_out(key):
            self._max_hold_seen.add(key)
            if not self._max_hold_repeat_slot(key):
                return False  # no slot for a repeat: read nothing
            if await self._max_hold_retry_allowed(key):
                return self.max_hold_claim(key)
            # Refused: restamp, so the store is read for this claim again only after its wait.
            if key in self._max_hold_requested:
                self._max_hold_requested[key] = self._clock()
            return False
        return self.max_hold_claim(key)

    def max_hold_forget(self, key: PositionKey) -> None:
        """The position is no longer over its max hold: its request is void."""
        self._max_hold_clear(key)

    def max_hold_release(self, key: PositionKey) -> None:
        """A close request that was not sent may be asked for again."""
        if key in self._max_hold_requested:
            self._max_hold_clear(key)
            self._max_hold_sent = max(0, self._max_hold_sent - 1)

    # ----- restore after a restart ----------------------------------------

    def restore(self, found: OpenPositions) -> int:
        """Register the positions that were open before this process started. Never evicts a registration."""
        older = [p for p in found.positions if p.opened_at < self._created_at]
        room = max(0, self._max_positions - len(self._positions))
        # The newest that fit, added oldest first: the registry evicts in insertion order.
        for position in reversed(older[:room]):
            if self.add_position(
                position.strategy_id,
                position.position_id,
                symbol=position.symbol,
                opened_at=position.opened_at,
            ):
                self.mark_filled(position.strategy_id, position.position_id)
                self._restored.add(
                    PositionKey(position.strategy_id, position.position_id)
                )
        over_capacity = len(older[room:])
        log = logger.info if found.complete and not over_capacity else logger.warning
        log(
            "position_review_loop.restored count=%d unusable=%d opened_since_start=%d "
            "over_capacity=%d complete=%s",
            len(self._restored),
            found.unusable,
            len(found.positions) - len(older),
            over_capacity,
            found.complete,
        )
        return len(self._restored)

    def retire_restored(self, found: OpenPositions) -> int:
        """Retire the restored positions that are no longer open. A full page proves nothing about a missing one."""
        if not found.complete:
            logger.warning("position_review_loop.restored_not_checked reason=full_page")
            return 0
        closed = {k for k in self._restored if k.position_id not in found.ids}
        for key in closed:
            self.remove_position(key.strategy_id, key.position_id)
        self._restored -= closed
        if closed:
            logger.info("position_review_loop.restored_closed count=%d", len(closed))
        return len(closed)

    async def _restore_loop(self, read: OpenPositionsReader) -> None:
        """Restore once, with retries, then retire what closes. Ends when no restored position is left."""
        restored = False
        retry = RESTORE_RETRY_SECONDS
        while not self._stop_event.is_set():
            try:
                found = await read()
                if restored:
                    self.retire_restored(found)
                else:
                    self.restore(found)
                    restored = True
                if not self._restored:
                    return
                delay, retry = self._interval, RESTORE_RETRY_SECONDS
            except Exception as exc:  # noqa: BLE001 — never crash the loop
                delay = min(retry, self._interval)
                retry *= 2
                logger.warning(
                    "position_review_loop.open_positions_unavailable restored=%s retry_s=%.0f "
                    "error=%s: %s",
                    restored,
                    delay,
                    type(exc).__name__,
                    exc,
                )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            except TimeoutError:
                pass

    # ----- task lifecycle -------------------------------------------------

    async def start(self) -> None:
        """Start the cadence task. Idempotent — safe to call twice."""
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._cadence_loop())
        if self._open_positions is not None:
            self._restore_task = asyncio.create_task(
                self._restore_loop(self._open_positions)
            )
        logger.info("position_review_loop.started interval=%.1fs", self._interval)

    async def stop(self) -> None:
        """Signal stop and wait for the cadence task to exit cleanly."""
        self._stop_event.set()
        if self._restore_task is not None:
            self._restore_task.cancel()
            await asyncio.gather(self._restore_task, return_exceptions=True)
            self._restore_task = None
        if self._task is not None:
            try:
                await self._task
            except asyncio.CancelledError:  # pragma: no cover — defensive
                pass
            self._task = None
        logger.info("position_review_loop.stopped")

    # ----- trigger surfaces -----------------------------------------------

    async def trigger_event(self, key: PositionKey, *, reason: str) -> bool:
        """Fire a re-evaluation for ``key`` outside the cadence (AC7.b).

        Returns ``True`` if the runner was invoked; ``False`` if the
        trigger was dropped by backpressure (AC7.c).
        """
        # An event names only the ids; the registered key also knows the symbol.
        registered = next((k for k in self._positions if k == key), key)
        return await self._fire_once(registered, source=SOURCE_EVENT, reason=reason)

    # ----- internals ------------------------------------------------------

    async def _cadence_loop(self) -> None:
        """Wake every ``_interval`` seconds and fire one re-eval per active position."""
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._interval,
                )
                # If the wait returns without timing out, stop was signaled.
                return
            except TimeoutError:
                pass

            # Snapshot the active set so a concurrent add/remove during the
            # iteration doesn't surprise us.
            self.expire_unfilled()
            self._max_hold_new_cycle()
            for key in list(self._positions):
                await self._fire_once(
                    key, source=SOURCE_CADENCE, reason="scheduled_review_cadence"
                )

    async def _fire_once(
        self,
        key: PositionKey,
        *,
        source: str,
        reason: str,
    ) -> bool:
        """Attempt to dispatch one re-evaluation. Honors backpressure."""
        if key in self._inflight:
            cio_reeval_dropped.labels(source=source).inc()
            logger.info(
                "position_review_loop.dropped source=%s position=%s reason=%s "
                "(re-eval still in flight)",
                source,
                key,
                reason,
            )
            return False

        self._inflight.add(key)
        cio_reeval_fired.labels(source=source).inc()
        logger.info(
            "position_review_loop.fired source=%s position=%s reason=%s",
            source,
            key,
            reason,
        )
        try:
            await self._runner(key, reason)
        except Exception as exc:  # noqa: BLE001 — never crash the loop
            logger.warning(
                "position_review_loop.runner_failed position=%s reason=%s error=%s",
                key,
                reason,
                exc,
            )
        finally:
            self._inflight.discard(key)
        return True

    def snapshot(self) -> dict:
        """Debug/diagnostics export for the /state endpoint."""
        return {
            "interval_seconds": self._interval,
            "active": [
                {"strategy_id": k.strategy_id, "position_id": k.position_id}
                for k in self.active_positions()
            ],
            "inflight": [
                {"strategy_id": k.strategy_id, "position_id": k.position_id}
                for k in sorted(
                    self._inflight, key=lambda k: (k.strategy_id, k.position_id)
                )
            ],
        }
