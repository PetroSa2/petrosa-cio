"""Safe automatic recovery for strategies paused by CIO."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
import os
import time
from asyncio.locks import Event as AsyncEvent
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cio.core.alerting.fr66_alerts import (
    SEVERITY_CRITICAL,
    build_cio_action_alert,
    cio_action_subject,
    publish_fr66_alert,
)
from cio.core.pause_payload import build_ta_bot_resume_payload
from cio.core.router import FAIL_SAFE_REASON_PREFIX, OutputRouter

logger = logging.getLogger(__name__)

LOCK_KEY_PREFIX = "cio:auto_resume:lock:"
LOCK_TTL_SECONDS = 120
FREEZE_KEY_PREFIX = "cio:freeze:"
MIN_PAUSE_SECONDS = 1800
MAX_PAUSE_SECONDS = 14400
# petrosa-cio#422: realtime-strategies ends a pause by itself at the expires_at CIO sends. CIO
# sends its own expiry plus this backstop, so CIO's renew / resume decision (LLM-health gate,
# guarded evidence) runs first; the backstop only ends the pause if CIO stops deciding.
UPSTREAM_BACKSTOP_SECONDS = MIN_PAUSE_SECONDS
QUIET_PERIOD_SECONDS = 600
REPAUSE_WINDOW_SECONDS = 3600
# petrosa-cio#433: the router's removal reason for an LLM policy pause. Only this one keeps a
# flapped pause (record_pause restarts it); a fail-safe pause has no expiry and must never be
# auto-resumed, so it still clears the entry.
POLICY_PAUSE_REASON = "non_llm_pause action=pause_strategy"
# petrosa-cio#538: the stored marker of an emergency pause, a PauseEntry with one of these statuses. Only a
# switch-on seen at the service ends it. SENDING is never stored.
EMERGENCY_SENDING = "emergency_sending"
EMERGENCY = "emergency"
EMERGENCY_UNCONFIRMED = "emergency_unconfirmed"
EMERGENCY_STATUSES = frozenset({EMERGENCY_SENDING, EMERGENCY, EMERGENCY_UNCONFIRMED})
# How long a ta-bot pod can still answer with the list from before a change (its cache holds 60 s).
TA_BOT_OLD_LIST_SECONDS = 120
# Waits before the pause list is read again while it was never read since the start of this process.
FIRST_READ_WAITS = (1.0, 4.0)
MAX_FLAPS = 3
MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 300
REGISTRY_WRITE_MAX_ATTEMPTS = 3
REGISTRY_WRITE_RETRY_SECONDS = 0.1
RATE_LIMIT_MIN_SECONDS, RATE_LIMIT_MAX_SECONDS, RATE_LIMIT_DEFAULT_SECONDS = (
    60,
    3600,
    300,
)
GAVE_UP_RETENTION_SECONDS = 86400
MAX_RESUMES_PER_TICK = 3
AUDIT_LIMIT = 20
# petrosa-cio#437: ta-bot stamps its audit before CIO records the pause (after the PUT returns).
TA_BOT_AUDIT_SKEW_SECONDS = 120
# The application trail holds every strategy's changes, so read deeper than one strategy's.
TA_BOT_AUDIT_LIMIT = 100
HEALTH_WINDOW_SECONDS = 600
HEALTH_MIN_SAMPLES = 10
HEALTH_TAIL_OK = 3
DEFAULT_MIN_SUCCESS_RATIO = 0.9
DEFAULT_INTERVAL_SECONDS = 60.0
PROBE_TIMEOUT_SECONDS = 30.0
HEALTH_PROBE_PROMPT_ID = "PETROSA_PROMPT_HEALTH_PROBE"
HEALTH_PROBE_SYSTEM_PROMPT = (
    "You are a health check. Reply with exactly this JSON object and nothing else: "
    '{"ok": true}'
)


def auto_resume_enabled() -> bool:
    return os.getenv("CIO_AUTO_RESUME_ENABLED", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class LLMHealthTracker:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        min_success_ratio: float | None = None,
    ) -> None:
        self._clock = clock
        self._min_success_ratio = (
            float(os.getenv("CIO_AUTO_RESUME_MIN_SUCCESS_RATIO", "0.9"))
            if min_success_ratio is None
            else min_success_ratio
        )
        self._samples: deque[tuple[float, bool]] = deque(maxlen=200)

    def record(self, ok: bool) -> None:
        self._samples.append((self._clock(), bool(ok)))

    def _window_samples(self) -> list[tuple[float, bool]]:
        cutoff = self._clock() - HEALTH_WINDOW_SECONDS
        return [sample for sample in self._samples if sample[0] >= cutoff]

    def sample_count(self) -> int:
        return len(self._window_samples())

    def success_ratio(self) -> float:
        samples = self._window_samples()
        if not samples:
            return 0.0
        return sum(ok for _, ok in samples) / len(samples)

    def is_healthy(self) -> bool:
        samples = self._window_samples()
        return (
            len(samples) >= HEALTH_MIN_SAMPLES
            and self.success_ratio() >= self._min_success_ratio
            and len(samples) >= HEALTH_TAIL_OK
            and all(ok for _, ok in samples[-HEALTH_TAIL_OK:])
        )


def instrument_llm_health(llm_client: Any, tracker: LLMHealthTracker) -> None:
    original = llm_client.complete
    if getattr(original, "_cio_llm_health_instrumented", False):
        return

    async def _tracked(
        prompt_id: str, system_prompt: str, user_context: dict[str, Any]
    ):
        try:
            raw = await original(prompt_id, system_prompt, user_context)
            tracker.record(ok=(not raw.error) and bool((raw.content or "").strip()))
            return raw
        except Exception:
            tracker.record(False)
            raise

    _tracked._cio_llm_health_instrumented = True
    llm_client.complete = _tracked  # type: ignore[method-assign]


@dataclass
class PauseEntry:
    strategy_id: str
    service: str
    status: str
    paused_at: float
    last_unavailable_at: float
    min_pause_seconds: int
    flap_count: int = 0
    attempts: int = 0
    next_attempt_at: float = 0.0
    expires_at: float | None = None
    next_recheck_at: float | None = None
    pause_reason: str = ""
    guarded_evidence: dict[str, Any] = dataclasses.field(default_factory=dict)
    renewal_count: int = 0
    resumed_at: float | None = None
    gave_up_at: float | None = None
    gave_up_reason: str | None = None

    def to_json(self) -> str:
        return json.dumps(dataclasses.asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> PauseEntry | None:
        if not isinstance(raw, str):
            return None
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                return None
            data.setdefault("expires_at", None)
            data.setdefault("next_recheck_at", None)
            data.setdefault("pause_reason", "")
            data.setdefault("guarded_evidence", {})
            data.setdefault("renewal_count", 0)
            return cls(**data)
        except Exception:
            return None


def pause_lock_key(service: str, strategy_id: str) -> str:
    """ta-bot strategies share one stored list, so they share one lock."""
    return service if service == "ta-bot" else strategy_id


def is_emergency_reason(reason: object) -> bool:
    return isinstance(reason, str) and reason.startswith(FAIL_SAFE_REASON_PREFIX)


class LLMPauseRegistry:
    def __init__(self, store: Any, *, clock: Callable[[], float] = time.time):
        self.store = store
        self.clock = clock
        # Held from the check to the record by every timed pause and every automatic resume (petrosa-cio#545).
        # shortcut: inside one process, a second CIO replica needs a shared lock.
        self.locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._emergencies: dict[str, PauseEntry] = {}
        self._unsaved: set[str] = set()
        # The pause list as last read, for a read that fails; None until the first good read.
        self._last_rows: dict[str, str] | None = None

    def begin_emergency(self, strategy_id: str, service: str) -> PauseEntry:
        """From now on no other write replaces the marker of this strategy, and nothing switches it on."""
        now = self.clock()
        marker = PauseEntry(
            strategy_id, service, EMERGENCY_SENDING, now, now, MIN_PAUSE_SECONDS
        )
        self._emergencies[strategy_id] = marker
        return marker

    async def settle_emergency(self, marker: PauseEntry, accepted: bool) -> None:
        """Set the result of the emergency pause that ``begin_emergency`` announced, and store it."""
        strategy_id = marker.strategy_id
        if accepted or self._emergencies.get(strategy_id) is marker:
            self._emergencies[strategy_id] = dataclasses.replace(
                marker,
                status=EMERGENCY if accepted else EMERGENCY_UNCONFIRMED,
                last_unavailable_at=self.clock(),
            )
            self._unsaved.add(strategy_id)
        await self.save_emergencies()

    async def save_emergencies(self) -> None:
        """Store the markers that are not stored yet; what fails is tried again by the resume loop."""
        for strategy_id in list(self._unsaved):
            marker = self._emergencies.get(strategy_id)
            if marker is None or marker.status == EMERGENCY_SENDING:
                self._unsaved.discard(strategy_id)
                continue
            if await self.put(marker) and self._emergencies.get(strategy_id) is marker:
                self._unsaved.discard(strategy_id)

    async def _stored_emergency(self, strategy_id: str) -> PauseEntry | None:
        raw = await self._read_row(strategy_id)
        if not isinstance(raw, str):
            return None
        entry = PauseEntry.from_json(raw)
        if entry is None:
            raise ValueError("stored pause entry is not readable")
        return entry if entry.status in EMERGENCY_STATUSES else None

    async def _read_row(self, strategy_id: str) -> Any:
        """The stored entry; when the read fails, the one from the last good read of the whole list.

        Only this process writes markers, so that one is right, and a failed read is no doubt.
        shortcut: while two CIO pods run during a rollout, it can miss a marker of the other pod.
        """
        for wait in (*FIRST_READ_WAITS, None):
            try:
                return await self.store.get(strategy_id)
            except Exception as exc:
                self._log_error("emergency", strategy_id, exc)
                if self._last_rows is not None:
                    return self._last_rows.get(strategy_id)
                if wait is None:
                    raise
                await asyncio.sleep(wait)
        return None

    async def emergency(self, strategy_id: str) -> PauseEntry | None:
        """The marker of an emergency pause; raises when the store cannot tell."""
        return self._emergencies.get(strategy_id) or await self._stored_emergency(
            strategy_id
        )

    def end_emergency(self, marker: PauseEntry) -> None:
        """The service shows that the strategy was switched on; the next pause replaces the stored marker.

        A newer emergency pause that started meanwhile keeps its own marker.
        """
        if self._emergencies.get(marker.strategy_id) is marker:
            del self._emergencies[marker.strategy_id]
            self._unsaved.discard(marker.strategy_id)
        if self._last_rows is not None:
            self._last_rows.pop(marker.strategy_id, None)

    def ta_bot_list_may_be_old(self) -> bool:
        """True until shortly after the answer to an emergency pause: a list read from ta-bot can still name
        that strategy."""
        return any(
            marker.service == "ta-bot"
            and (
                marker.status == EMERGENCY_SENDING
                or self.clock() - marker.last_unavailable_at < TA_BOT_OLD_LIST_SECONDS
            )
            for marker in self._emergencies.values()
        )

    def _log_error(self, op: str, strategy_id: str, exc: Exception) -> None:
        logger.error(
            f"AUTO_RESUME_REGISTRY_ERROR op={op} strategy_id={strategy_id} "
            f"exc_type={type(exc).__name__}"
        )

    @staticmethod
    def _write_metric(result: str) -> None:
        from cio.core.metrics import AUTO_RESUME_REGISTRY_WRITES

        AUTO_RESUME_REGISTRY_WRITES.add(1, {"result": result})

    async def get(self, strategy_id: str) -> PauseEntry | None:
        if strategy_id in self._emergencies:
            return dataclasses.replace(self._emergencies[strategy_id])
        try:
            raw = await self.store.get(strategy_id)
            return PauseEntry.from_json(raw) if isinstance(raw, str) else None
        except Exception as exc:
            self._log_error("get", strategy_id, exc)
            return None

    async def all(self) -> list[PauseEntry]:
        try:
            values = await self.store.all()
            if not isinstance(values, dict):
                return []
            self._last_rows = dict(values)
            entries = []
            for raw in values.values():
                entry = PauseEntry.from_json(raw) if isinstance(raw, str) else None
                if entry is not None:
                    entries.append(entry)
            return entries
        except Exception as exc:
            self._log_error("all", "*", exc)
            return []

    async def put(self, entry: PauseEntry) -> bool:
        if (
            entry.strategy_id in self._emergencies
            and entry.status not in EMERGENCY_STATUSES
        ):
            logger.info(
                f"AUTO_RESUME_WRITE_DROPPED strategy_id={entry.strategy_id} "
                f"status={entry.status} reason=emergency_pause"
            )
            return False
        for attempt in range(1, REGISTRY_WRITE_MAX_ATTEMPTS + 1):
            try:
                await self.store.put(entry.strategy_id, entry.to_json())
                self._write_metric("success")
                return True
            except Exception as exc:
                if attempt == REGISTRY_WRITE_MAX_ATTEMPTS:
                    self._log_error("put", entry.strategy_id, exc)
                    self._write_metric("failed")
                    return False
                logger.warning(
                    "AUTO_RESUME_REGISTRY_RETRY op=put strategy_id=%s attempt=%s "
                    "next_attempt_in_s=%s exc_type=%s",
                    entry.strategy_id,
                    attempt,
                    REGISTRY_WRITE_RETRY_SECONDS,
                    type(exc).__name__,
                )
                self._write_metric("retry")
                await asyncio.sleep(REGISTRY_WRITE_RETRY_SECONDS)
        return False

    async def remove(self, strategy_id: str, reason: str) -> None:
        try:
            existing = await self.store.get(strategy_id)
            entry = (
                PauseEntry.from_json(existing) if isinstance(existing, str) else None
            )
            if entry is not None and entry.status not in EMERGENCY_STATUSES:
                if reason.startswith("non_llm_pause") and (
                    entry.status == "resumed"
                    or (
                        entry.status == "paused"
                        and entry.flap_count > 0
                        and reason == POLICY_PAUSE_REASON
                    )
                ):
                    # petrosa-cio#433: a policy pause must not erase flap history. A resumed
                    # entry holds no pause, only the resumed_at/flap_count the next record_pause
                    # escalates from (tick() removes it as "stable" after REPAUSE_WINDOW_SECONDS).
                    # A flapped pause is left as is here: record_pause (restart=True) restarts it.
                    logger.info(
                        f"AUTO_RESUME_FLAP_HISTORY_KEPT strategy_id={strategy_id} "
                        f"reason={reason} status={entry.status} flap_count={entry.flap_count}"
                    )
                    return
                await self.store.delete(strategy_id)
                logger.info(
                    f"AUTO_RESUME_CLEARED strategy_id={strategy_id} reason={reason}"
                )
        except Exception as exc:
            self._log_error("remove", strategy_id, exc)

    async def touch_unavailable(self, strategy_id: str) -> None:
        try:
            entry = await self.get(strategy_id)
            if entry is not None:
                entry.last_unavailable_at = self.clock()
                await self.put(entry)
        except Exception as exc:
            self._log_error("touch_unavailable", strategy_id, exc)

    def _next_pause_entry(
        self,
        entry: PauseEntry | None,
        strategy_id: str,
        service: str,
        now: float,
        *,
        reason: str,
        guarded_evidence: dict[str, Any] | None,
        restart: bool,
    ) -> PauseEntry:
        """The entry ``record_pause`` stores for an applied pause (``entry`` is modified in place).

        ``plan_pause`` runs the same code on a copy, so the expiry sent upstream before the pause
        is applied is the one registered after it (petrosa-cio#435).
        """
        fresh = (
            entry is None
            or entry.status in EMERGENCY_STATUSES
            or (
                entry.status == "resumed"
                and entry.resumed_at is not None
                and now - entry.resumed_at >= REPAUSE_WINDOW_SECONDS
            )
        )
        if fresh:
            entry = PauseEntry(
                strategy_id=strategy_id,
                service=service,
                status="paused",
                paused_at=now,
                last_unavailable_at=now,
                min_pause_seconds=MIN_PAUSE_SECONDS,
                expires_at=now + MIN_PAUSE_SECONDS,
                next_recheck_at=now + MIN_PAUSE_SECONDS,
                pause_reason=reason,
                guarded_evidence=dict(guarded_evidence or {}),
            )
        elif entry.status == "resumed":
            entry.flap_count += 1
            entry.status = "paused"
            entry.paused_at = now
            entry.last_unavailable_at = now
            entry.service = service
            entry.min_pause_seconds = min(
                MIN_PAUSE_SECONDS * 2**entry.flap_count, MAX_PAUSE_SECONDS
            )
            entry.attempts = 0
            entry.next_attempt_at = 0.0
            entry.resumed_at = None
            entry.expires_at = now + entry.min_pause_seconds
            entry.next_recheck_at = entry.expires_at
            entry.pause_reason = reason
            entry.guarded_evidence = dict(guarded_evidence or {})
        elif entry.status == "paused":
            if restart:
                entry.paused_at = now
                entry.expires_at = max(
                    entry.expires_at or 0.0, now + entry.min_pause_seconds
                )
                entry.next_recheck_at = entry.expires_at
                entry.attempts = 0
                entry.next_attempt_at = 0.0
            entry.last_unavailable_at = now
            entry.service = service
            entry.pause_reason = reason or entry.pause_reason
            if guarded_evidence:
                entry.guarded_evidence = dict(guarded_evidence)
            if entry.expires_at is None:
                entry.expires_at = now + entry.min_pause_seconds
            if entry.next_recheck_at is None:
                entry.next_recheck_at = entry.expires_at
        elif entry.status == "gave_up":
            entry.last_unavailable_at = now
        entry.expires_at = entry.expires_at or now + entry.min_pause_seconds
        entry.next_recheck_at = entry.next_recheck_at or entry.expires_at
        return entry

    async def plan_pause(
        self, strategy_id: str, service: str, *, restart: bool = False
    ) -> PauseEntry | None:
        """The entry ``record_pause`` would store now, without writing it (petrosa-cio#435).

        realtime-strategies throttles a second lifecycle PUT, so the router sends this expiry in the
        first one instead of correcting it afterwards. An unreadable store reads as no entry (as in
        ``record_pause``), so the plan is a first pause; None only on an unexpected error.
        """
        try:
            current = await self.get(strategy_id)
            return self._next_pause_entry(
                copy.deepcopy(current),
                strategy_id,
                service,
                self.clock(),
                reason="",
                guarded_evidence=None,
                restart=restart,
            )
        except Exception as exc:
            self._log_error("plan_pause", strategy_id, exc)
            return None

    async def record_pause(
        self,
        strategy_id: str,
        service: str,
        *,
        reason: str = "",
        guarded_evidence: dict[str, Any] | None = None,
        restart: bool = False,
    ) -> PauseEntry | None:
        """Register an applied pause.

        ``restart`` (an LLM policy pause, petrosa-cio#433): a pause already in force starts again
        now, never shorter than its escalated length, with fresh resume attempts.
        """
        try:
            now = self.clock()
            entry = self._next_pause_entry(
                await self.get(strategy_id),
                strategy_id,
                service,
                now,
                reason=reason,
                guarded_evidence=guarded_evidence,
                restart=restart,
            )
            if not await self.put(entry):
                return None
            logger.info(
                f"AUTO_RESUME_REGISTERED strategy_id={strategy_id} service={service} "
                f"status={entry.status} min_pause_s={entry.min_pause_seconds} "
                f"flap_count={entry.flap_count}"
            )
            return entry
        except Exception as exc:
            self._log_error("record_pause", strategy_id, exc)
            return None

    async def renew_pause(
        self,
        entry: PauseEntry,
        *,
        reason: str,
        guarded_evidence: dict[str, Any],
    ) -> bool:
        now = self.clock()
        entry.status = "paused"
        entry.paused_at = now
        entry.last_unavailable_at = now
        entry.expires_at = now + entry.min_pause_seconds
        entry.next_recheck_at = entry.expires_at
        entry.pause_reason = reason
        entry.guarded_evidence = dict(guarded_evidence)
        entry.renewal_count += 1
        entry.attempts = 0
        entry.next_attempt_at = 0.0
        return await self.put(entry)


def build_resume_request(
    base_url: str, strategy_id: str, paused_at: float, service: str = "ta-bot"
) -> tuple[str, str, dict[str, Any]]:
    paused_at_iso = datetime.fromtimestamp(paused_at, UTC).isoformat()
    if service == "realtime-strategies":
        return (
            "PUT",
            f"{base_url}/api/v1/strategies/{strategy_id}/state",
            {
                "state": "running",
                "changed_by": f"petrosa-cio:lifecycle:{strategy_id}",
                "reason": (
                    "CIO_AUTO_RESUME: LLM healthy again after LLM_UNAVAILABLE pause at "
                    f"{paused_at_iso}"
                ),
            },
        )
    return (
        "POST",
        f"{base_url}/api/v1/strategies/{strategy_id}/config",
        {
            "parameters": {"enabled": True},
            "changed_by": f"petrosa-cio:resume:{strategy_id}",
            "reason": (
                "CIO_AUTO_RESUME: LLM healthy again after LLM_UNAVAILABLE pause at "
                f"{paused_at_iso}"
            ),
            "validate_only": False,
        },
    )


class AutoResumeLoop:
    def __init__(
        self,
        registry: LLMPauseRegistry,
        health_tracker: LLMHealthTracker,
        llm_client: Any,
        http_client: Any,
        service_urls: dict[str, str],
        cache: Any,
        nats_client: Any,
        *,
        evaluator_subscriber: Any = None,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.registry = registry
        self.health_tracker = health_tracker
        self.llm_client = llm_client
        self.http_client = http_client
        self.service_urls = service_urls
        self.cache = cache
        self.nats_client = nats_client
        self.evaluator_subscriber = evaluator_subscriber
        self.interval = interval_seconds
        self.clock = clock
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._event_is_real = isinstance(self._stop_event, AsyncEvent)
        self._last_healthy: bool | None = None

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run())
        logger.info(f"AUTO_RESUME_STARTED interval_s={self.interval}")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            task = self._task
            if not task.done():
                if self._event_is_real:
                    await task
                else:
                    task.cancel()
            if task.done():
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self._task = None

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval)
                return
            except TimeoutError:
                pass
            try:
                await self.tick()
            except Exception as exc:
                logger.warning(f"AUTO_RESUME_TICK_FAILED exc_type={type(exc).__name__}")

    @staticmethod
    def _parse_changed_at(changed_at: object) -> float:
        """``changed_at`` (ISO 8601, naive = UTC) as epoch seconds; ``-inf`` when absent or invalid."""
        if not isinstance(changed_at, str):
            return float("-inf")
        try:
            changed = datetime.fromisoformat(changed_at)
        except ValueError:
            return float("-inf")
        if changed.tzinfo is None:
            changed = changed.replace(tzinfo=UTC)
        return changed.timestamp()

    @classmethod
    def _changed_after_pause(cls, changed_at: object, paused_at: float) -> bool:
        """True when ``changed_at`` is a valid time later than ``paused_at`` (epoch seconds)."""
        return cls._parse_changed_at(changed_at) > paused_at

    @staticmethod
    def _metric(result: str) -> None:
        try:
            from cio.core.metrics import AUTO_RESUME_EVENTS

            AUTO_RESUME_EVENTS.add(1, {"result": result})
        except ImportError:
            pass

    async def _persist(self, entry: PauseEntry, site: str) -> bool:
        """Write the entry; on failure log an error and count it (petrosa-cio#481).

        Callers must not publish success when this returns False: the stored entry stays
        as it was (paused), so the next tick retries.
        """
        if await self.registry.put(entry):
            return True
        logger.error(
            f"AUTO_RESUME_REGISTRY_WRITE_FAILED site={site} "
            f"strategy_id={entry.strategy_id} status={entry.status}; staying paused, "
            "no success published, retry next tick"
        )
        self._metric(f"registry_write_failed_{site}")
        return False

    @staticmethod
    def _probe_metric(result: str) -> None:
        try:
            from cio.core.metrics import LLM_HEALTH_PROBES

            LLM_HEALTH_PROBES.add(1, {"result": result})
        except ImportError:
            pass

    def _eligible(self, entry: PauseEntry, now: float) -> bool:
        expires_at = (
            entry.expires_at
            if entry.expires_at is not None
            else entry.paused_at + entry.min_pause_seconds
        )
        return (
            entry.status == "paused"
            and now >= expires_at
            and now - entry.last_unavailable_at >= QUIET_PERIOD_SECONDS
            and now >= entry.next_attempt_at
        )

    async def _publish_lifecycle_event(
        self,
        event: str,
        entry: PauseEntry,
        *,
        evidence: dict[str, Any] | None = None,
        changed_by: str | None = None,
        changed_at: str | None = None,
    ) -> None:
        payload = {
            "event": event,
            "strategy_id": entry.strategy_id,
            "service": entry.service,
            "status": entry.status,
            "expires_at": entry.expires_at,
            "next_recheck_at": entry.next_recheck_at,
            "reason": entry.pause_reason,
            "guarded_evidence": evidence
            if evidence is not None
            else entry.guarded_evidence,
            "renewal_count": entry.renewal_count,
        }
        if event == "resumed":
            # Who ended the pause: CIO's resume, or realtime-strategies' own expiry (#422).
            payload["changed_by"] = changed_by
            payload["changed_at"] = changed_at
        try:
            await self.nats_client.publish(
                f"cio.lifecycle.pause.{event}.{entry.strategy_id}",
                json.dumps(payload).encode(),
            )
        except Exception as exc:
            logger.warning(
                "PAUSE_LIFECYCLE_EVENT_FAILED strategy_id=%s event=%s exc_type=%s",
                entry.strategy_id,
                event,
                type(exc).__name__,
            )

    async def _recheck_guarded_reasons(self, entry: PauseEntry) -> bool:
        if self.evaluator_subscriber is None or not entry.guarded_evidence:
            return False
        current = self.evaluator_subscriber.pause_evidence(
            tuple(entry.guarded_evidence)
        )
        if not current:
            return False
        previous_paused_at = entry.paused_at
        renewed = await self.registry.renew_pause(
            entry,
            reason="guarded evaluator verdict remains unhealthy",
            guarded_evidence=current,
        )
        if not renewed:
            return False
        if entry.service == "realtime-strategies" and not (
            await self._extend_upstream_pause(entry)
        ):
            # The upstream pause still ends at its old expiry; keep paused_at at the old pause so
            # the precheck recognises that end (changed_at after paused_at) instead of failing.
            entry.paused_at = previous_paused_at
            if not await self._persist(entry, "renew"):
                # petrosa-cio#481: stay halted; the stored entry is retried on the next tick.
                return True
        await self._publish_lifecycle_event("renewed", entry, evidence=current)
        self._metric("renewed")
        return True

    async def _extend_upstream_pause(self, entry: PauseEntry) -> bool:
        """Move realtime-strategies' own pause expiry to the entry's plus the backstop (#422).

        realtime-strategies ends a pause by itself at ``expires_at``; without this a renewal only
        changes CIO's registry and the strategy runs again at the old expiry.
        """
        upstream_expires_at = (
            entry.expires_at + UPSTREAM_BACKSTOP_SECONDS
            if entry.expires_at is not None
            else None
        )
        base_url = self.service_urls.get(entry.service)
        detail = "unroutable"
        if base_url:
            try:
                response = await self.http_client.get(
                    f"{base_url}/api/v1/strategies/{entry.strategy_id}/state"
                )
                if is_emergency_reason(
                    (response.json().get("data") or {}).get("reason")
                ):
                    await self._found_emergency(entry, "renewal")
                    return True
            except Exception:
                # Renewed all the same: an emergency pause without a marker gets an end here (petrosa-cio#538).
                pass
            try:
                response = await self.http_client.put(
                    f"{base_url}/api/v1/strategies/{entry.strategy_id}/state",
                    json={
                        "state": "paused",
                        "reason": f"CIO_PAUSE_RENEWED: {entry.pause_reason}",
                        "changed_by": f"petrosa-cio:lifecycle:{entry.strategy_id}",
                        "expires_at": upstream_expires_at,
                    },
                )
                body_failed, _ = OutputRouter._response_reports_failure(response)
                if 200 <= response.status_code < 300 and not body_failed:
                    logger.info(
                        f"AUTO_RESUME_UPSTREAM_EXTENDED strategy_id={entry.strategy_id} "
                        f"expires_at={entry.expires_at} upstream_expires_at={upstream_expires_at}"
                    )
                    return True
                detail = f"status={response.status_code}"
            except Exception as exc:
                detail = f"exc_type={type(exc).__name__}"
        logger.warning(
            f"AUTO_RESUME_UPSTREAM_EXTEND_FAILED strategy_id={entry.strategy_id} "
            f"detail={detail}"
        )
        self._metric("upstream_extend_failed")
        return False

    async def _found_emergency(self, entry: PauseEntry, source: str) -> None:
        """The service holds an emergency pause that the pause list does not know: keep it (petrosa-cio#538)."""
        logger.warning(
            f"AUTO_RESUME_STOPPED_BY_EMERGENCY strategy_id={entry.strategy_id} source={source}"
        )
        self._metric("stopped_by_emergency")
        await self.registry.settle_emergency(
            self.registry.begin_emergency(entry.strategy_id, entry.service), True
        )

    async def tick(self) -> None:
        await self.registry.save_emergencies()
        now = self.clock()
        entries = sorted(await self.registry.all(), key=lambda entry: entry.paused_at)
        eligible: list[PauseEntry] = []
        for entry in entries:
            if entry.status == "resumed" and entry.resumed_at is not None:
                if now - entry.resumed_at >= REPAUSE_WINDOW_SECONDS:
                    await self.registry.remove(entry.strategy_id, "stable")
            elif entry.status == "gave_up" and entry.gave_up_at is not None:
                if now - entry.gave_up_at >= GAVE_UP_RETENTION_SECONDS:
                    await self.registry.remove(entry.strategy_id, "gave_up_expired")
            elif entry.status == "paused":
                if entry.flap_count >= MAX_FLAPS:
                    await self._give_up(entry, "flapping")
                elif entry.attempts >= MAX_ATTEMPTS:
                    await self._give_up(entry, "failed_attempts")
                elif self._eligible(entry, now):
                    eligible.append(entry)

        if not eligible:
            return

        if self.health_tracker.sample_count() < HEALTH_MIN_SAMPLES:
            ok = False
            try:
                raw = await asyncio.wait_for(
                    self.llm_client.complete(
                        HEALTH_PROBE_PROMPT_ID,
                        HEALTH_PROBE_SYSTEM_PROMPT,
                        {"probe": "cio_auto_resume"},
                    ),
                    PROBE_TIMEOUT_SECONDS,
                )
                ok = not raw.error and bool((raw.content or "").strip())
            except Exception:
                pass
            result = "ok" if ok else "fail"
            logger.info(
                f"LLM_HEALTH_PROBE result={result} samples={self.health_tracker.sample_count()} "
                f"success_ratio={self.health_tracker.success_ratio():.2f}"
            )
            self._probe_metric(result)

        healthy = self.health_tracker.is_healthy()
        if not healthy:
            if self._last_healthy is not False:
                logger.info(
                    f"AUTO_RESUME_WAITING_FOR_LLM_HEALTH eligible={len(eligible)} "
                    f"samples={self.health_tracker.sample_count()} "
                    f"success_ratio={self.health_tracker.success_ratio():.2f}"
                )
            self._last_healthy = False
            return
        self._last_healthy = True

        resumed = 0
        for entry in eligible:
            if resumed >= MAX_RESUMES_PER_TICK:
                break
            lock = self.registry.locks[pause_lock_key(entry.service, entry.strategy_id)]
            if lock.locked():
                # A pause is on its way. Waiting here would hold back the other strategies.
                continue
            async with lock:
                resumed += await self._end_or_renew(entry.strategy_id)

    async def _end_or_renew(self, strategy_id: str) -> bool:
        """End one pause whose time is over, or renew it; true when a resume was tried. Needs the lock."""
        entry = await self.registry.get(strategy_id)
        if entry is None or not self._eligible(entry, self.clock()):
            return False
        if await self._recheck_guarded_reasons(entry):
            return False
        if entry.service == "ta-bot" and (
            self.registry.ta_bot_list_may_be_old()
            or await self.cache.get(FREEZE_KEY_PREFIX + strategy_id)
        ):
            return False
        if not await self.cache.set_if_absent(
            LOCK_KEY_PREFIX + strategy_id, "1", LOCK_TTL_SECONDS
        ):
            return False
        await self._resume_one(entry)
        return True

    @staticmethod
    def _ta_bot_membership_changes(
        entry: PauseEntry, items: list[Any]
    ) -> tuple[list[dict[str, Any]], bool]:
        """The application-audit records that changed this strategy's enablement (#437).

        Other strategies' and settings' changes are not evidence either way. The flag says whether
        CIO's own removal around the pause is among them; without it the pause is not proven CIO's.
        """

        def enabled(config: Any) -> bool | None:
            if not isinstance(config, dict):
                return None
            listed = config.get("enabled_strategies")
            return entry.strategy_id in listed if isinstance(listed, list) else None

        changes: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("ta-bot audit data item is not an object")
            before, after = (
                enabled(item.get("old_config")),
                enabled(item.get("new_config")),
            )
            changed_by = item.get("changed_by")
            foreign_keeps_off = (
                after is False
                and isinstance(changed_by, str)
                and not changed_by.startswith("petrosa-cio:")
            )
            if after is not None and (before != after or foreign_keeps_off):
                # Someone else posting a config that keeps it off owns that decision too.
                changes.append(item)
        owner = f"petrosa-cio:{entry.strategy_id}"
        proven = False
        for item in changes:
            changed_at = item.get("changed_at")
            if not isinstance(changed_at, str):
                continue
            changed = datetime.fromisoformat(changed_at)
            if changed.tzinfo is None:
                changed = changed.replace(tzinfo=UTC)
            if (
                item.get("changed_by") == owner
                and enabled(item.get("new_config")) is False
                and changed.timestamp() >= entry.paused_at - TA_BOT_AUDIT_SKEW_SECONDS
            ):
                proven = True
        return changes, proven

    async def _resume_one(self, entry: PauseEntry) -> None:
        base_url = self.service_urls.get(entry.service)
        if not base_url:
            await self._give_up(entry, "unroutable")
            return

        ta_bot_proven = False
        try:
            if entry.service == "realtime-strategies":
                response = await self.http_client.get(
                    f"{base_url}/api/v1/strategies/{entry.strategy_id}/state"
                )
            elif entry.service == "ta-bot":
                # petrosa-cio#437: CIO pauses a TA-bot strategy through the application config
                # (enabled_strategies), so its evidence is in the application audit trail.
                response = await self.http_client.get(
                    f"{base_url}/api/v1/config/application/audit",
                    params={"limit": TA_BOT_AUDIT_LIMIT},
                )
            else:
                response = await self.http_client.get(
                    f"{base_url}/api/v1/strategies/{entry.strategy_id}/audit",
                    params={"limit": AUDIT_LIMIT},
                )
            if not 200 <= response.status_code < 300:
                raise ValueError(f"status={response.status_code}")
            body = response.json()
            endpoint = "state" if entry.service == "realtime-strategies" else "audit"
            if not isinstance(body, dict):
                raise ValueError(
                    f"{entry.service} {endpoint} response is not an object"
                )
            missing = [field for field in ("success", "data") if field not in body]
            if missing:
                raise ValueError(
                    f"{entry.service} {endpoint} response missing fields: {','.join(missing)}"
                )
            if body["success"] is not True:
                raise ValueError(
                    f"{entry.service} {endpoint} response field success={body['success']!r}"
                )
            if entry.service == "realtime-strategies":
                state = body["data"]
                expected_changed_by = f"petrosa-cio:lifecycle:{entry.strategy_id}"
                if not isinstance(state, dict):
                    raise ValueError(
                        "realtime-strategies state data missing fields: state,changed_by"
                    )
                if state.get("state") == "running" and self._changed_after_pause(
                    state.get("changed_at"), entry.paused_at
                ):
                    # petrosa-cio#420: the pause already ended upstream (realtime-strategies' own
                    # expiry, or our resume PUT that landed but timed out here). The strategy is
                    # running: record it as resumed so cleanup and flap escalation keep working.
                    # changed_by is deliberately not checked: whoever ended it (expiry, CIO's own
                    # late-landing PUT, an operator), the strategy runs and that counts as resumed.
                    # resumed_at is when it ended upstream, not when CIO noticed (flap window).
                    now = min(
                        self.clock(), self._parse_changed_at(state.get("changed_at"))
                    )
                    entry.status = "resumed"
                    entry.resumed_at = now
                    entry.attempts = 0
                    entry.next_attempt_at = 0.0
                    if not await self._persist(entry, "ended_upstream"):
                        return
                    logger.info(
                        f"AUTO_RESUME_ENDED_UPSTREAM strategy_id={entry.strategy_id} "
                        f"changed_by={state.get('changed_by')} changed_at={state.get('changed_at')} "
                        f"paused_for_s={int(now - entry.paused_at)} flap_count={entry.flap_count}"
                    )
                    self._metric("ended_upstream")
                    await self._publish_lifecycle_event(
                        "resumed",
                        entry,
                        changed_by=state.get("changed_by"),
                        changed_at=state.get("changed_at"),
                    )
                    return
                if state.get("state") != "paused":
                    raise ValueError(
                        f"realtime-strategies state field state={state.get('state')!r} "
                        "does not prove paused status"
                    )
                if is_emergency_reason(state.get("reason")):
                    await self._found_emergency(entry, "state")
                    return
                if state.get("changed_by") != expected_changed_by:
                    raise ValueError(
                        f"realtime-strategies state field changed_by={state.get('changed_by')!r} "
                        f"does not match {expected_changed_by}"
                    )
                items = []
            else:
                if not isinstance(body["data"], list) or not body["data"]:
                    raise ValueError(
                        f"{entry.service} audit response field data is empty"
                    )
                items = body["data"]
                if entry.service == "ta-bot":
                    items, ta_bot_proven = self._ta_bot_membership_changes(entry, items)
                    newest = max(
                        items,
                        key=lambda item: self._parse_changed_at(item.get("changed_at")),
                        default={},
                    )
                    if is_emergency_reason(newest.get("reason")):
                        await self._found_emergency(entry, "audit")
                        return
            parsed: list[tuple[dict[str, Any], float]] = []
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError(
                        f"{entry.service} audit data item is not an object"
                    )
                changed_at = item.get("changed_at")
                if not isinstance(changed_at, str):
                    raise ValueError(
                        f"{entry.service} audit data item missing field: changed_at"
                    )
                changed = datetime.fromisoformat(changed_at)
                if changed.tzinfo is None:
                    changed = changed.replace(tzinfo=UTC)
                changed_by = item.get("changed_by")
                if not isinstance(changed_by, str):
                    raise ValueError(
                        f"{entry.service} audit data item missing field: changed_by"
                    )
                parsed.append((item, changed.timestamp()))
                skew = TA_BOT_AUDIT_SKEW_SECONDS if entry.service == "ta-bot" else 0
                if (
                    changed.timestamp() > entry.paused_at - skew
                    and not changed_by.startswith("petrosa-cio:")
                ):
                    logger.warning(
                        f"AUTO_RESUME_ABORTED_FOREIGN_CHANGE strategy_id={entry.strategy_id} "
                        f"changed_by={changed_by} changed_at={changed.timestamp()}"
                    )
                    self._metric("aborted_foreign_change")
                    new_config = item.get("new_config")
                    left_off = (
                        entry.service == "ta-bot"
                        and isinstance(new_config, dict)
                        and isinstance(new_config.get("enabled_strategies"), list)
                        and entry.strategy_id not in new_config["enabled_strategies"]
                    )
                    if left_off:
                        # Review of #438: someone else left it disabled; CIO stops, loudly, so a
                        # strategy never stays off without a "re-enable manually" alert.
                        await self._give_up(
                            entry,
                            "foreign_change",
                            detail=f"{changed_by} left it disabled",
                        )
                        return
                    await self.registry.remove(entry.strategy_id, "foreign_change")
                    return
            if entry.service == "ta-bot" and not ta_bot_proven:
                raise ValueError(
                    "ta-bot application audit has no CIO removal of "
                    f"{entry.strategy_id} at the pause"
                )
            if (
                entry.service != "realtime-strategies"
                and len(items) == AUDIT_LIMIT
                and all(changed_at > entry.paused_at for _, changed_at in parsed)
            ):
                raise ValueError(
                    f"{entry.service} audit window missing pre-pause ownership evidence"
                )
        except Exception as exc:
            detail = str(exc) or "<empty>"
            logger.warning(
                f"AUTO_RESUME_PRECHECK_UNVERIFIABLE strategy_id={entry.strategy_id} "
                f"service={entry.service} detail={detail}"
            )
            self._metric("precheck_unverifiable")
            await self._record_failure(entry, detail)
            return

        if entry.service == "ta-bot":
            try:
                response = await self.http_client.get(
                    f"{base_url}/api/v1/config/application"
                )
                if not 200 <= response.status_code < 300:
                    raise ValueError(f"status={response.status_code}")
                body = response.json()
                current_config = body.get("data") if isinstance(body, dict) else None
                if isinstance(current_config, dict):
                    method = "POST"
                    url = f"{base_url}/api/v1/config/application"
                    payload = build_ta_bot_resume_payload(
                        current_config,
                        entry.strategy_id,
                        "CIO_AUTO_RESUME: guarded pause expired",
                    )
                elif isinstance(current_config, list):
                    method, url, payload = build_resume_request(
                        base_url, entry.strategy_id, entry.paused_at, entry.service
                    )
                else:
                    raise ValueError("application config is not verifiable")
            except Exception as exc:
                await self._record_failure(
                    entry,
                    f"config_read_type={type(exc).__name__} detail={str(exc) or '<empty>'}",
                )
                return
        else:
            method, url, payload = build_resume_request(
                base_url, entry.strategy_id, entry.paused_at, entry.service
            )
        try:
            response = await self.http_client.request(method, url, json=payload)
            if response.status_code == 429:
                retry_after = RATE_LIMIT_DEFAULT_SECONDS
                try:
                    body = response.json()
                    retry_after = int(float(body.get("retry_after")))
                    retry_after = max(
                        RATE_LIMIT_MIN_SECONDS,
                        min(retry_after, RATE_LIMIT_MAX_SECONDS),
                    )
                except Exception:
                    pass
                entry.next_attempt_at = self.clock() + retry_after
                await self._persist(entry, "rate_limited")
                logger.warning(
                    f"AUTO_RESUME_RATE_LIMITED strategy_id={entry.strategy_id} "
                    f"retry_after_s={retry_after}"
                )
                self._metric("rate_limited")
                return
            body_failed, _ = OutputRouter._response_reports_failure(response)
            if response.status_code >= 400 or body_failed:
                body_text = getattr(response, "text", "")
                await self._record_failure(
                    entry, f"status={response.status_code} body={body_text[:200]}"
                )
                return
        except Exception as exc:
            await self._record_failure(
                entry,
                f"exc_type={type(exc).__name__} detail={str(exc) or '<empty>'}",
            )
            return

        now = self.clock()
        entry.status = "resumed"
        entry.resumed_at = now
        entry.attempts = 0
        entry.next_attempt_at = 0.0
        if not await self._persist(entry, "resume_success"):
            return
        logger.info(
            f"AUTO_RESUME_SUCCEEDED strategy_id={entry.strategy_id} service={entry.service} "
            f"paused_for_s={int(now - entry.paused_at)} flap_count={entry.flap_count}"
        )
        self._metric("succeeded")
        await self._publish_lifecycle_event(
            "resumed",
            entry,
            changed_by=payload.get("changed_by")
            or f"petrosa-cio:resume:{entry.strategy_id}",
            changed_at=datetime.fromtimestamp(now, UTC).isoformat(),
        )

    async def _record_failure(self, entry: PauseEntry, detail: str) -> None:
        entry.attempts += 1
        backoff = min(
            MAX_PAUSE_SECONDS,
            RETRY_BASE_SECONDS * 2 ** (entry.attempts - 1),
        )
        entry.next_attempt_at = self.clock() + backoff
        logger.warning(
            f"AUTO_RESUME_FAILED strategy_id={entry.strategy_id} attempts={entry.attempts} "
            f"next_attempt_in_s={backoff} detail={detail}"
        )
        self._metric("failed")
        if entry.attempts >= MAX_ATTEMPTS:
            await self._give_up(entry, "failed_attempts", detail)
            return
        await self._persist(entry, "failure_backoff")

    async def _give_up(
        self, entry: PauseEntry, reason: str, detail: str | None = None
    ) -> None:
        entry.status = "gave_up"
        entry.gave_up_at = self.clock()
        entry.gave_up_reason = reason
        entry.next_attempt_at = entry.gave_up_at + MAX_PAUSE_SECONDS
        if entry.service == "realtime-strategies":
            # realtime-strategies ends a CIO pause by itself at the expiry CIO sent (#422), so
            # "left paused" would be false; the upstream state is not re-read here.
            until = (
                datetime.fromtimestamp(
                    entry.expires_at + UPSTREAM_BACKSTOP_SECONDS, UTC
                ).isoformat()
                if entry.expires_at is not None
                else "<unknown>"
            )
            outcome = (
                "CIO stops auto-resume tracking; realtime-strategies ends a CIO pause at its "
                f"own expiry (CIO last asked for {until}), upstream state not re-verified, "
                f"check /api/v1/strategies/{entry.strategy_id}/state"
            )
        else:
            outcome = "strategy left paused, re-enable manually"
        justification = (
            f"AUTO_RESUME_GAVE_UP strategy_id={entry.strategy_id} reason={reason} "
            f"attempts={entry.attempts} flap_count={entry.flap_count} — {outcome}, "
            f"detail={detail or '<none>'}"
        )
        if not await self._persist(entry, "gave_up"):
            return
        logger.error(justification)
        self._metric("gave_up")
        await publish_fr66_alert(
            self.nats_client,
            subject=cio_action_subject("auto_resume_gave_up", entry.strategy_id),
            payload=build_cio_action_alert(
                action="auto_resume_gave_up",
                strategy_id=entry.strategy_id,
                decision_id=None,
                justification=justification,
                severity=SEVERITY_CRITICAL,
            ),
        )
