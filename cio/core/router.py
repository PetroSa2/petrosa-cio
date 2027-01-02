import asyncio
import json
import logging
import os
import time
from collections import defaultdict
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol

import httpx
from pydantic import BaseModel

from cio.core.alerting.fr66_alerts import (
    CIO_ALERT_ACTIONS,
    build_cio_action_alert,
    cio_action_subject,
    publish_fr66_alert,
)
from cio.core.cache import AsyncRedisCache
from cio.core.concentration_cap import evaluate as evaluate_concentration
from cio.core.decision_log import build_entry
from cio.core.decision_store import DecisionRecord, DecisionStore
from cio.core.drawdown import (
    is_closing_intent,
    latch_entries,
    release_entries,
    reset_drawdown_lifecycle,
)
from cio.core.http_transport import ReadRetryTransport
from cio.core.internal_headers import internal_headers
from cio.core.leverage_arbiter import arbitrate_leverage
from cio.core.log_redaction import redact_url
from cio.core.metrics import EXECUTE_SIGNAL_PUBLISHED, EXECUTE_SIGNAL_REJECTED
from cio.core.pause_payload import build_ta_bot_pause_payload
from cio.core.service_resolver import ServiceType, TargetServiceResolver
from cio.core.vector import VectorClientProtocol
from cio.models import ActionType, DecisionResult, TriggerContext, TriggerType
from cio.models.enums import RejectionSource
from cio.output.translator import TradeEngineTranslator

VALIDATION_ERROR_FREEZE_TTL_SECONDS = 300
# The same emergency pause with the same result is told once in this time; every other strategy gets its own.
FAIL_SAFE_ALERT_REPEAT_SECONDS = 1800
FAIL_SAFE_REASON_PREFIX = "CRITICAL_FAIL_SAFE: "
# Third result of an emergency pause, next to accepted (True) and not confirmed (False).
ALREADY_OFF = "already off the list"
# ta-bot's answer when data-manager did not confirm a save, e.g. because another write came first.
NOT_SAVED = "CONFIG_UNAVAILABLE"
NOT_SAVED_REPEAT_SECONDS = 1.0
DRAWDOWN_LIFECYCLE_SAVE_ATTEMPTS = 3
DRAWDOWN_LIFECYCLE_SAVE_BACKOFF_SECONDS = 0.1

try:
    from petrosa_otel import inject_trace_context as _inject_trace_context

    _CIO_NATS_INJECT = True
except ImportError:
    _CIO_NATS_INJECT = False
    _inject_trace_context = None

logger = logging.getLogger(__name__)


def _upstream_backstop_seconds() -> int:
    """How long after CIO's own expiry realtime-strategies ends a pause by itself (#422).

    Imported late: auto_resume imports this module.
    """
    from cio.core.auto_resume import UPSTREAM_BACKSTOP_SECONDS

    return UPSTREAM_BACKSTOP_SECONDS


def _first_upstream_pause_seconds() -> int:
    """The registry's first-pause length plus the upstream backstop (#422)."""
    from cio.core.auto_resume import MIN_PAUSE_SECONDS

    return MIN_PAUSE_SECONDS + _upstream_backstop_seconds()


def _emit_final_decision_metrics(action: ActionType, strategy_id: str) -> None:
    """Record the action after routing has resolved the final decision."""
    if not strategy_id:
        return
    try:
        from cio.core.metrics import (
            DECISION_ACTIONS,
            PETROSA_CIO_DECISIONS_TOTAL,
            SUMMARY,
        )

        action_value = getattr(action, "value", str(action))
        DECISION_ACTIONS.add(1, {"action": action_value, "strategy_id": strategy_id})
        PETROSA_CIO_DECISIONS_TOTAL.add(
            1,
            {"action": action_value, "reason": "decision", "outcome": "completed"},
        )
        SUMMARY.decision(action_value, "decision", "completed")
        SUMMARY.emit()
    except ImportError:
        pass


def _log_value(value: Any) -> str:
    """Render a log value without relying on logging ``extra`` serialization."""
    return json.dumps(value, default=str, separators=(",", ":"))


def _decision_symbol(context: TriggerContext) -> str | None:
    payload = getattr(context, "trigger_payload", None)
    if not isinstance(payload, dict):
        return None
    symbol = payload.get("symbol")
    if isinstance(symbol, str):
        return symbol
    metadata = payload.get("metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("symbol"), str):
        return metadata["symbol"]
    return None


def _record_dump(record: Any) -> dict[str, Any] | None:
    return record.model_dump(mode="json") if isinstance(record, BaseModel) else None


def _log_final_decision_observability(
    context: TriggerContext, decision: DecisionResult, action: ActionType
) -> None:
    """Emit final decision records in message text for JSON log compatibility."""
    common = (
        f"strategy={_log_value(getattr(context, 'strategy_id', None))} "
        f"decision={_log_value(getattr(context, 'decision_id', None))} "
        f"symbol={_log_value(_decision_symbol(context))}"
    )
    logger.info(
        "KEEP_KILL %s action=%s strategy_health=%s activation_recommendation=%s reason=%s",
        common,
        _log_value(getattr(action, "value", action)),
        _log_value(getattr(getattr(decision, "strategy_health", None), "value", None)),
        _log_value(
            getattr(getattr(decision, "activation_recommendation", None), "value", None)
        ),
        _log_value(
            getattr(decision, "justification", None)
            or getattr(decision, "hard_block_reason", None)
        ),
    )
    sizing = _record_dump(getattr(decision, "sizing", None))
    if sizing is not None:
        logger.info(
            "SIZING %s p_post=%s k=%s k_source=%s prob_net_ev_positive=%s "
            "kelly_fraction=%s kelly_size_usd=%s probe_usd=%s final_size_usd=%s "
            "binding=%s reason=%s",
            common,
            _log_value(sizing.get("p_post")),
            _log_value(sizing.get("k")),
            _log_value(sizing.get("k_source")),
            _log_value(sizing.get("prob_net_ev_positive")),
            _log_value(sizing.get("kelly_fraction")),
            _log_value(sizing.get("kelly_size_usd")),
            _log_value(sizing.get("probe_usd")),
            _log_value(sizing.get("final_size_usd")),
            _log_value(sizing.get("binding")),
            _log_value(sizing.get("reason")),
        )
    drawdown = _record_dump(getattr(decision, "drawdown", None))
    if drawdown is not None:
        logger.info(
            "DRAWDOWN %s sigma=%s components_missing=%s reduce_at=%s halt_at=%s "
            "drawdown=%s action=%s source=%s",
            common,
            _log_value(drawdown.get("sigma")),
            _log_value(drawdown.get("components_missing")),
            _log_value(drawdown.get("reduce_threshold")),
            _log_value(drawdown.get("halt_threshold")),
            _log_value(drawdown.get("drawdown")),
            _log_value(drawdown.get("action")),
            _log_value(drawdown.get("sigma_source")),
        )
    gate = _record_dump(getattr(decision, "net_ev_gate", None))
    if gate is not None:
        logger.info(
            "NET_EV_GATE %s action=%s result=%s outcome=%s reason=%s "
            "prob_net_ev_positive=%s",
            common,
            _log_value(action.value),
            _log_value(gate.get("result")),
            _log_value(gate.get("outcome")),
            _log_value(gate.get("reason")),
            _log_value(gate.get("prob_edge")),
        )


if TYPE_CHECKING:
    from cio.core.auto_resume import LLMPauseRegistry, PauseEntry
    from cio.core.position_review_loop import PositionReviewLoop


# Lifecycle ActionType values (per #114 P1.2). Kept as a module-level set so the
# router's elif chain can use a single membership check instead of six branches.
_LIFECYCLE_ACTIONS = frozenset(
    {
        ActionType.ADMIT,
        ActionType.ADMIT_SMALL,
        ActionType.REJECT,
        ActionType.PROMOTE,
        ActionType.DEMOTE,
        ActionType.RETIRE,
    }
)

# P1.4-AC5 (#134, FR59): in-position governance actions. Each emits on
# `cio.position.<action_value>.<strategy_id>` with the full DecisionResult
# payload — downstream `petrosa-tradeengine` (consumer-side ticket, filed
# as the AC5.c follow-up) translates each subject into a Binance order
# modification / exit / partial-close. Audit copy is the generic
# `cio.decision.audit.<action>` already emitted further down (AC6.a).
_POSITION_ACTIONS = frozenset(
    {
        ActionType.MODIFY_STOPS,
        ActionType.EXIT_NOW,
        ActionType.SCALE_OUT,
    }
)


class NATSClientProtocol(Protocol):
    """Structural protocol for NATS client to ensure testability."""

    async def publish(self, subject: str, payload: bytes) -> None: ...

    async def flush(self) -> None: ...


class OutputRouter:
    """
    Dispatches final DecisionResults to the Petrosa ecosystem via NATS.
    Implements the 'T-Junction' split for legacy and modern path alignment.
    """

    def __init__(
        self,
        nats_client: NATSClientProtocol,
        vector_client: VectorClientProtocol,
        ta_bot_url: str | None = None,
        realtime_strategies_url: str | None = None,
        cache: AsyncRedisCache | None = None,
        authority_store: Any = None,
        decision_store: "DecisionStore | None" = None,
        pause_registry: "LLMPauseRegistry | None" = None,
        drawdown_lifecycle_store: Any | None = None,
        evaluator_subscriber: Any = None,
        position_review_loop: "PositionReviewLoop | None" = None,
        decision_log: Any | None = None,
        data_manager_url: str | None = None,
    ):
        self.nats_client = nats_client
        self.vector_client = vector_client
        # Per-action authority (P1.3, #115). When None, the router behaves as
        # if every action were ENABLED — preserving pre-P1.3 behavior and
        # keeping the construction surface backwards-compatible.
        self.authority_store = authority_store
        self.decision_store = decision_store
        self.decision_log = decision_log
        # Allow explicit arguments to override environment-based configuration.
        self.ta_bot_url = ta_bot_url or os.getenv("TA_BOT_URL", "")
        self.realtime_strategies_url = realtime_strategies_url or os.getenv(
            "REALTIME_STRATEGIES_URL", ""
        )
        self.data_manager_url = (
            data_manager_url
            or os.getenv("DATA_MANAGER_URL")
            or "http://petrosa-data-manager:80"
        )
        # Used without a pause registry, see _pause_lock.
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # The running writes of emergency-pause markers; a task needs a reference to live.
        self._marker_writes: set[asyncio.Task[None]] = set()
        self.realtime_pause_mode = self._realtime_mode("CIO_REALTIME_PAUSE_MODE")
        # When each emergency-pause alert was last sent, per strategy and result (petrosa-cio#531).
        self._fail_safe_alerts: dict[tuple[str, bool | str], float] = {}
        # Strategies whose last told result is an accepted pause.
        self._fail_safe_told_accepted: set[str] = set()
        # CIO_REALTIME_PARAMS_MODE: the same shadow/apply switch for MODIFY_PARAMS aimed at realtime strategies
        # (default shadow: log what would change, no HTTP call, no freeze key).
        self.realtime_params_mode = self._realtime_mode("CIO_REALTIME_PARAMS_MODE")
        self.cache = cache
        self.pause_registry = pause_registry
        self.drawdown_lifecycle_store = drawdown_lifecycle_store
        self._pending_lifecycle: Any | None = None
        self.evaluator_subscriber = evaluator_subscriber
        self.position_review_loop = position_review_loop

        if not self.ta_bot_url:
            logger.warning(
                "CONFIG_WARNING: TA bot URL is not configured. "
                "HTTP calls for TA bot routing may fail."
            )

        if not self.realtime_strategies_url:
            logger.warning(
                "CONFIG_WARNING: Realtime strategies URL is not configured. "
                "HTTP calls for realtime strategies routing may fail."
            )

        token = os.getenv("PETROSA_INTERNAL_TOKEN", "")
        if not token:
            logger.warning(
                "SECURITY_WARNING: PETROSA_INTERNAL_TOKEN is not set. "
                "All internal HTTP requests from OutputRouter will be unauthenticated."
            )

        self.http_client = httpx.AsyncClient(
            headers={
                "X-Petrosa-Issuer": "CIO",
                "X-Petrosa-Internal-Token": token,
            },
            timeout=httpx.Timeout(15.0, connect=15.0, read=15.0, write=15.0),
            transport=ReadRetryTransport(),
        )

    @staticmethod
    def _realtime_mode(name: str) -> str:
        """``shadow`` (default) or ``apply`` from the environment variable ``name``; anything else is shadow."""
        mode = os.getenv(name, "shadow").strip().lower()
        if mode not in {"shadow", "apply"}:
            logger.warning("CONFIG_WARNING: %s=%s is invalid; using shadow", name, mode)
            return "shadow"
        return mode

    def _register_executed_position(
        self, context: TriggerContext, correlation_id: str
    ) -> None:
        """Register a position with the in-position review loop, only for an EXECUTE that is really dispatched
        (not dry-run, not downgraded by the authority store, translated to a signal). The key is the synthetic
        ``position_id`` the listener gives every intent (echoed by the trade engine as ``client_order_id``, which
        retires it on the close event). A context WITHOUT a ``position_id`` is not registered: falling back to the
        strategy id would merge distinct positions of one strategy under one key."""
        loop = self.position_review_loop
        if loop is None:
            return
        position_id = getattr(context, "position_id", None)
        if not position_id:
            logger.warning(
                "REVIEW_LOOP_NOT_REGISTERED: EXECUTE for %s has no position_id; the position will not be "
                "re-reviewed",
                context.strategy_id,
                extra={"correlation_id": correlation_id},
            )
            return
        loop.add_position(
            context.strategy_id, position_id, symbol=_decision_symbol(context)
        )

    async def close(self) -> None:
        """Closes internal resources."""
        await self.http_client.aclose()

    @staticmethod
    def _resolve_routing_strategy_id(
        context: TriggerContext, fallback_strategy_id: str
    ) -> str:
        """
        petrosa-cio#200: prefer the canonical strategy id carried in the
        original trigger payload's ``metadata.strategy_id`` (set by
        producers such as petrosa-realtime-strategies) over the top-level
        field, which may be a human display name (e.g. "Iceberg Order
        Detector" instead of "iceberg_detector"). Falls back to
        ``fallback_strategy_id`` (context.strategy_id) when no valid
        metadata override is present. Defensive against test doubles where
        ``trigger_payload`` is not a real dict.
        """
        payload = getattr(context, "trigger_payload", None)
        metadata = payload.get("metadata") if isinstance(payload, dict) else None
        candidate = metadata.get("strategy_id") if isinstance(metadata, dict) else None
        if isinstance(candidate, str) and candidate.strip():
            return candidate
        return fallback_strategy_id

    def _resolve_base_url_for_dispatch(
        self,
        *,
        context: TriggerContext,
        strategy_id: str,
        correlation_id: str,
        action_name: str,
    ) -> str | None:
        """
        Resolves TargetServiceResolver -> base_url for a REST dispatch
        branch. Returns None (and logs an error) when the strategy cannot
        be routed to either known service — callers MUST skip the REST
        call in that case rather than guessing a target (petrosa-cio#200):
        defaulting an unrecognised strategy to a concrete service can route
        freeze/pause actions at the wrong service.
        """
        routing_id = self._resolve_routing_strategy_id(context, strategy_id)
        target_service = TargetServiceResolver.resolve(routing_id)

        if target_service == ServiceType.UNKNOWN:
            logger.error(
                "UNROUTABLE_STRATEGY: cannot resolve target service for '%s' "
                "(routing id '%s') during %s; skipping REST dispatch to "
                "avoid misrouting to the wrong service.",
                strategy_id,
                routing_id,
                action_name,
                extra={"correlation_id": correlation_id, "strategy_id": strategy_id},
            )
            return None

        return (
            self.ta_bot_url
            if target_service == ServiceType.TA_BOT
            else self.realtime_strategies_url
        )

    async def _persist_drawdown_lifecycle(
        self, drawdown: Any, correlation_id: str
    ) -> bool:
        """Save the drawdown lifecycle, retrying; False when it is still not durable (#481)."""
        if self.drawdown_lifecycle_store is None:
            return True
        for attempt in range(1, DRAWDOWN_LIFECYCLE_SAVE_ATTEMPTS + 1):
            try:
                await self.drawdown_lifecycle_store.save(drawdown)
                return True
            except Exception as exc:
                logger.warning(
                    "DRAWDOWN_LIFECYCLE_SAVE_RETRY attempt=%s/%s exc_type=%s",
                    attempt,
                    DRAWDOWN_LIFECYCLE_SAVE_ATTEMPTS,
                    type(exc).__name__,
                    extra={"correlation_id": correlation_id},
                )
                if attempt < DRAWDOWN_LIFECYCLE_SAVE_ATTEMPTS:
                    await asyncio.sleep(
                        DRAWDOWN_LIFECYCLE_SAVE_BACKOFF_SECONDS * attempt
                    )
        try:
            from cio.core.metrics import AUTO_RESUME_EVENTS

            AUTO_RESUME_EVENTS.add(1, {"result": "drawdown_lifecycle_save_failed"})
        except ImportError:
            pass
        return False

    def _hold_after_lifecycle_save_failure(
        self, context: TriggerContext, decision: DecisionResult
    ) -> None:
        """Fail safe: forget the in-memory step and keep the last durable halt (#481).

        The next evaluation reloads the stored lifecycle, so the step is retried. New
        entries are held; closing intents still pass.
        """
        reset_drawdown_lifecycle()
        # Fail closed until a save lands: with no durable halt, a dip under the halt threshold
        # must not let entries through. The failed step is retried on every route().
        latch_entries("lifecycle_save_failed")
        if decision.drawdown is not None:
            self._pending_lifecycle = decision.drawdown
        payload = getattr(context, "trigger_payload", None)
        closing = isinstance(payload, dict) and is_closing_intent(payload)
        action = decision.action or ActionType.SKIP
        if action == ActionType.EXECUTE and not closing:
            decision.action = ActionType.SKIP
            decision.justification = (
                "Drawdown lifecycle state could not be saved; holding new entries"
            )
        logger.error(
            "DRAWDOWN_LIFECYCLE_SAVE_FAILED after %s attempts; in-memory step "
            "discarded, durable state kept, new entries held, retry on next evaluation",
            DRAWDOWN_LIFECYCLE_SAVE_ATTEMPTS,
            extra={"correlation_id": context.correlation_id},
        )

    async def route(self, context: TriggerContext, decision: DecisionResult) -> bool:
        """
        Routes the decision following the T-Junction logic:
        1. Legacy Path -> Translated Signal -> signals.trading (Only for EXECUTE)
        2. Audit Path -> DecisionResult + Context -> Vector DB (Always enabled for all actions)

        petrosa-cio#215: a "Modern Path" branch used to also publish the raw
        DecisionResult on `trade.execute.{id}` for EXECUTE actions. It had zero
        subscribers anywhere in the ecosystem (tradeengine only consumes
        `signals.trading.*`; data-manager only consumes `cio.intent.>` and
        `signals.trading.>`) and was removed. Nothing was lost: the audit path
        below already persists the full `DecisionResult` (including
        `rejection_source`, `thought_trace`, `decided_leverage`) via
        `vector_client.upsert`, which is the same payload the dead branch used
        to publish.
        """
        pending = getattr(self, "_pending_lifecycle", None)
        if pending is not None and self.drawdown_lifecycle_store is not None:
            try:
                await self.drawdown_lifecycle_store.save(pending)
                self._pending_lifecycle = None
                release_entries("lifecycle_save_failed")
            except Exception as exc:
                logger.error(
                    "DRAWDOWN_LIFECYCLE_PENDING_SAVE_FAILED exc_type=%s; new entries stay blocked",
                    type(exc).__name__,
                    extra={"correlation_id": context.correlation_id},
                )
        if not await self._persist_drawdown_lifecycle(
            decision.drawdown, context.correlation_id
        ):
            self._hold_after_lifecycle_save_failure(context, decision)
        correlation_id = context.correlation_id
        decision_id = context.decision_id
        # petrosa-cio#211: producers sometimes emit a human display name
        # ("Iceberg Order Detector  625") instead of a canonical snake_case
        # id. NATS subjects cannot contain whitespace — the parser splits on
        # it and rejects the PUB (processPub Parse Error), silently dropping
        # every downstream subject built from this value (cio.retry.*,
        # signals.trading.*, cio.escalation.*, cio.weight.*,
        # cio.throttle.*, cio.veto.*, cio.lifecycle.*, cio.position.*,
        # cio.failure.*). Reuse the same normaliser already applied to REST
        # routing (TargetServiceResolver._normalize, petrosa-cio#200) once
        # here so every subject built below from `strategy_id` is guaranteed
        # whitespace-free.
        strategy_id = (
            TargetServiceResolver._normalize(context.strategy_id)
            if context.strategy_id
            else context.strategy_id
        )
        action = decision.action or ActionType.SKIP
        is_dry_run = os.getenv("DRY_RUN", "false").lower() == "true"
        qa_intents = os.getenv("NATS_TOPIC_INTENTS", "").startswith("qa.")

        if (
            action == ActionType.EXECUTE
            and getattr(context, "trigger_type", None) == TriggerType.SCHEDULED_REVIEW
            and not _decision_symbol(context)
        ):
            action = ActionType.SKIP
            decision.action = action
            decision.justification = (
                "Scheduled review without a symbol is non-trading; holding decision"
            )

        if action == ActionType.EXECUTE:
            concentration_at = datetime.now(UTC)
            prior_records = (
                self.decision_store.recent(concentration_at - timedelta(hours=1))
                if self.decision_store is not None
                else []
            )
            concentration = evaluate_concentration(
                strategy_id=strategy_id,
                proposed_notional_usd=decision.computed_position_size_usd or 0.0,
                records=prior_records,
                at=concentration_at,
            )
            decision.concentration_cap = concentration.as_reason()
            if concentration.exceeded and concentration.mode == "enforce":
                action = ActionType.SKIP
                decision.action = action
                decision.rejection_source = RejectionSource.CONCENTRATION_CAP
                decision.justification = (
                    "Concentration cap rejected execute: "
                    f"{json.dumps(concentration.as_reason(), sort_keys=True)}"
                )

        # P1.5-AC3 (#137) / #174 — resolve the admission-time leverage
        # decision ONCE per routed decision so the SAME `decided_leverage`
        # value reaches the outbound legacy Signal (translator, below), the
        # decision-store audit row, and (via the dashboard endpoint) the
        # operator UI. Previously this was computed only inside the
        # decision_store block — AFTER the translator had already run — so
        # `decided_leverage` never made it onto the dispatched Signal (#174).
        # Defensive isinstance guards keep this safe against
        # `MagicMock(spec=TriggerContext)` test doubles, which auto-vivify
        # `context.recommended_leverage` as a Mock object rather than
        # raising AttributeError (so a plain `getattr(..., None)` would not
        # fall back to None for those doubles).
        _raw_recommended_leverage = getattr(context, "recommended_leverage", None)
        _raw_strategy_envelope = getattr(context, "strategy_leverage_envelope", None)
        leverage_decision = arbitrate_leverage(
            recommended_leverage=(
                _raw_recommended_leverage
                if isinstance(_raw_recommended_leverage, int)
                else None
            ),
            strategy_envelope=(
                _raw_strategy_envelope
                if isinstance(_raw_strategy_envelope, int)
                else None
            ),
        )
        decision.decided_leverage = leverage_decision.decided_leverage

        # #1125 — `arbitrate_leverage` above only knows about the strategy's
        # static `recommended_leverage`/`strategy_envelope`/`operator_max`;
        # it has no visibility into `decision.leverage`, the *regime-capped*
        # leverage CodeEngine computed for THIS decision
        # (`cio/core/engine.py`: `min(strategy_defaults.leverage,
        # REGIME_LEVERAGE_CAPS[regime])`). Without this clamp,
        # `decided_leverage` can exceed the regime cap and the trade engine
        # ends up executing at the (typically 10x) strategy/operator default
        # even when CodeEngine determined the current regime only supports a
        # lower leverage — reproducible in both bypass mode (#1125) and
        # normal LLM-reasoning mode, since both paths route through this
        # same method. `decision.leverage` is never `None` (model default
        # 1.0), so this always applies once code_result has run.
        _regime_leverage_cap = decision.leverage
        if _regime_leverage_cap is not None and _regime_leverage_cap >= 1:
            _capped_leverage = int(_regime_leverage_cap)
            if decision.decided_leverage > _capped_leverage:
                logger.info(
                    "leverage_regime_cap_applied: arbiter_decided=%s "
                    "regime_cap=%s -> %s",
                    decision.decided_leverage,
                    _capped_leverage,
                    _capped_leverage,
                    extra={
                        "correlation_id": correlation_id,
                        "strategy_id": strategy_id,
                    },
                )
                decision.decided_leverage = _capped_leverage

        # Set OTel decision context attributes on the current span
        try:
            from opentelemetry import trace as _trace
            from petrosa_otel import set_decision_context

            _span = _trace.get_current_span()
            set_decision_context(
                _span,
                decision_id=decision_id,
                strategy_id=redact_url(strategy_id),
                action=action.value,
                symbol=redact_url(str(context.trigger_payload.get("symbol", ""))),
                correlation_id=redact_url(correlation_id),
            )
        except ImportError:
            pass
        except Exception as _otel_exc:
            logger.debug("set_decision_context failed: %s", _otel_exc)

        # 0b. Apply per-action authority (P1.3, #115). When configured, may:
        #     * divert to the pending-approval queue (returns early, no dispatch)
        #     * substitute the action with a next-best safe fallback
        original_action = action
        authority_pending = None
        authority_was_disabled = False
        if self.authority_store is not None:
            from cio.core.authority import apply_authority

            authority_decision = apply_authority(
                self.authority_store,
                action=action,
                strategy_id=strategy_id,
                decision_id=decision_id,
                correlation_id=correlation_id,
                context_payload=context.trigger_payload,
                decision_payload=decision.model_dump(),
            )
            if authority_decision.pending is not None:
                # Divert: record the diversion in the audit trail and stop.
                authority_pending = authority_decision.pending
                await self.vector_client.upsert(
                    strategy_id=strategy_id,
                    payload={
                        "event_type": "decision_pending_approval",
                        "action": original_action.value,
                        "correlation_id": correlation_id,
                        "decision_id": decision_id,
                        "queue_id": authority_pending.queue_id,
                        "summary": decision.justification,
                        "thought_trace": decision.thought_trace,
                        "decision_data": decision.model_dump(),
                    },
                )
                logger.info(
                    "Decision diverted to operator-approval queue",
                    extra={
                        "correlation_id": correlation_id,
                        "action": original_action.value,
                        "strategy_id": strategy_id,
                        "queue_id": authority_pending.queue_id,
                    },
                )
                return True
            if authority_decision.was_disabled:
                action = authority_decision.action
                authority_was_disabled = True
                logger.info(
                    "Action substituted by authority fallback",
                    extra={
                        "correlation_id": correlation_id,
                        "original_action": original_action.value,
                        "fallback_action": action.value,
                        "strategy_id": strategy_id,
                    },
                )

        _emit_final_decision_metrics(action, strategy_id)

        # 1. Prepare Audit Path (Memory storage - Always executed)
        audit_payload: dict[str, Any] = {
            "event_type": "decision",
            "action": action.value,
            "correlation_id": correlation_id,
            "decision_id": decision_id,
            "summary": decision.justification,
            "thought_trace": decision.thought_trace,
            "decision_data": decision.model_dump(),
        }
        if authority_was_disabled:
            audit_payload["authority_fallback_from"] = original_action.value
        context_mode = getattr(context, "context_mode", None)
        execution_service_contacted = getattr(
            context, "execution_service_contacted", None
        )
        if isinstance(context_mode, str) and context_mode:
            audit_payload["context_mode"] = context_mode
            if isinstance(execution_service_contacted, bool):
                audit_payload["execution_service_contacted"] = (
                    execution_service_contacted
                )
        _log_final_decision_observability(context, decision, action)
        audit_task = self.vector_client.upsert(
            strategy_id=strategy_id,
            payload=audit_payload,
        )

        # 2. Prepare NATS Dispatch Path (T-Junction)
        dispatch_tasks_data: list[tuple[str, bytes]] = []

        if action == ActionType.EXECUTE:
            # LEGACY BRANCH: Translate to Signal model and send to legacy topic.
            # Contract: petrosa-tradeengine subscribes to signals.trading.> (wildcard after
            # base). Bare "signals.trading" is NOT matched by that subscription in NATS.
            # Align with TA bot / docs: f"{base_topic}.{strategy_id}".
            base_signals = (
                os.getenv("NATS_TOPIC_SIGNALS") or "signals.trading"
            ).rstrip(".*>")
            legacy_subject = f"{base_signals}.{strategy_id}"
            legacy_data = TradeEngineTranslator.to_legacy_signal(context, decision)
            if legacy_data:
                if _CIO_NATS_INJECT and _inject_trace_context is not None:
                    legacy_data = _inject_trace_context(legacy_data)
                dispatch_tasks_data.append(
                    (legacy_subject, json.dumps(legacy_data).encode())
                )
                if not is_dry_run:
                    self._register_executed_position(context, correlation_id)
            else:
                EXECUTE_SIGNAL_REJECTED.add(1, {"reason": "translation"})
                logger.warning(
                    "Execute decision rejected before signals.trading publication",
                    extra={
                        "correlation_id": correlation_id,
                        "decision_id": decision_id,
                        "strategy_id": strategy_id,
                        "symbol": _decision_symbol(context),
                        "reason": "translation",
                    },
                )

        elif action == ActionType.MODIFY_PARAMS:
            # a. Resolve the base URL via TargetServiceResolver (petrosa-cio#200:
            # returns None and logs when the strategy can't be routed).
            base_url = self._resolve_base_url_for_dispatch(
                context=context,
                strategy_id=strategy_id,
                correlation_id=correlation_id,
                action_name="MODIFY_PARAMS",
            )

            routing_target = TargetServiceResolver.resolve(
                self._resolve_routing_strategy_id(context, strategy_id)
            )
            is_realtime_params_shadow = (
                routing_target == ServiceType.REALTIME_STRATEGIES
                and self.realtime_params_mode == "shadow"
            )
            if base_url is not None:
                # b. Build the payload with parameters, changed_by, reason, validate_only
                params_dict = {}
                if decision.param_change:
                    params_dict = {
                        decision.param_change.param: decision.param_change.new_value
                    }

                payload = {
                    "parameters": params_dict,
                    "changed_by": f"petrosa-cio:{strategy_id}",
                    "reason": decision.justification
                    or "CIO automated parameter adjustment",
                    "validate_only": False,
                }

                # c. Await the POST call (unless in DRY_RUN mode)
                url = f"{base_url}/api/v1/strategies/{strategy_id}/config"
                if is_realtime_params_shadow:
                    # Shadow mode for realtime strategies: no HTTP call, no freeze key, no registry write.
                    logger.info(
                        "SHADOW_PARAMS would change realtime strategy params",
                        extra={
                            "strategy_id": strategy_id,
                            "symbol": context.trigger_payload.get("symbol", ""),
                            "param": decision.param_change.param
                            if decision.param_change
                            else None,
                            "new_value": decision.param_change.new_value
                            if decision.param_change
                            else None,
                            "proposed_change": payload,
                            "target_url": url,
                            "justification": decision.justification,
                            "decision_id": decision_id,
                            "correlation_id": correlation_id,
                        },
                    )
                elif is_dry_run:
                    logger.info(
                        f"[SHADOW MODE] Would have applied parameter change via REST to {url}",
                        extra={
                            "correlation_id": correlation_id,
                            "strategy_id": strategy_id,
                            "payload": payload,
                        },
                    )
                else:
                    try:
                        if routing_target == ServiceType.TA_BOT and params_dict:
                            # The config POST replaces everything stored (petrosa-cio#530).
                            payload["parameters"] = {
                                **await self._stored_parameters(strategy_id),
                                **params_dict,
                            }
                        response = await self.http_client.post(url, json=payload)

                        # petrosa-cio#214 (defect 4): a 2xx status does not
                        # mean success — producers can report a rejected
                        # change in the body. Check both signals before
                        # treating this as SUCCESS.
                        body_failed, body_error = self._response_reports_failure(
                            response
                        )

                        # d. If response status >= 400 OR the body reports
                        # failure: log FAILED_TO_APPLY, do NOT set the
                        # freeze lock — leave CIO free to retry.
                        if response.status_code >= 400 or body_failed:
                            logger.error(
                                "FAILED_TO_APPLY parameter change for %s. Status: %s, "
                                "Body: %s, body_reported_failure=%s, body_error=%s",
                                strategy_id,
                                response.status_code,
                                response.text,
                                body_failed,
                                body_error,
                                extra={
                                    "correlation_id": correlation_id,
                                    "body_reported_failure": body_failed,
                                },
                            )

                            # Handle 429 specifically (AC2, AC4)
                            if response.status_code == 429:
                                await self._apply_rate_limit_freeze(
                                    strategy_id, correlation_id, response
                                )
                            elif (
                                body_failed
                                and isinstance(body_error, dict)
                                and body_error.get("code") == "VALIDATION_ERROR"
                            ):
                                await self._apply_validation_error_freeze(
                                    strategy_id, correlation_id, body_error
                                )
                        else:
                            # e. If response status 2xx AND the body agrees
                            # (or is silent): log SUCCESS, then set param
                            # freeze in Redis
                            logger.info(
                                "SUCCESS: Parameter change applied via REST to %s",
                                strategy_id,
                                extra={"correlation_id": correlation_id},
                            )
                            if self.cache:
                                freeze_key = f"cio:freeze:{strategy_id}"
                                await self.cache.set(freeze_key, "LOCKED", ttl=1800)
                                logger.info(
                                    "Param freeze set for %s (1800s)",
                                    strategy_id,
                                    extra={"correlation_id": correlation_id},
                                )
                            else:
                                logger.warning(
                                    "FREEZE_SKIPPED: cache unavailable for strategy %s. "
                                    "Feedback loop protection is inactive for this change.",
                                    strategy_id,
                                    extra={"correlation_id": correlation_id},
                                )
                    except Exception as e:
                        logger.error(
                            "Error applying parameter change via REST: %s (strategy %s)",
                            str(e) or type(e).__name__,
                            strategy_id,
                            extra={"correlation_id": correlation_id},
                        )

        elif action == ActionType.PAUSE_STRATEGY:
            is_llm_unavailable = (
                decision.rejection_source == RejectionSource.LLM_UNAVAILABLE
            )
            target_service = TargetServiceResolver.resolve(
                self._resolve_routing_strategy_id(context, strategy_id)
            )
            is_realtime_shadow = (
                target_service == ServiceType.REALTIME_STRATEGIES
                and self.realtime_pause_mode == "shadow"
            )
            if is_realtime_shadow:
                logger.info(
                    "SHADOW_PAUSE would pause realtime strategy",
                    extra={
                        "strategy_id": strategy_id,
                        "symbol": context.trigger_payload.get("symbol", ""),
                        "justification": decision.justification,
                        "decision_id": decision_id,
                        "correlation_id": correlation_id,
                    },
                )
            if (
                self.pause_registry is not None
                and is_llm_unavailable
                and not is_dry_run
                and not is_realtime_shadow
            ):
                await self.pause_registry.touch_unavailable(strategy_id)
            # a. Resolve the base URL via TargetServiceResolver (petrosa-cio#200:
            # returns None and logs when the strategy can't be routed).
            base_url = self._resolve_base_url_for_dispatch(
                context=context,
                strategy_id=strategy_id,
                correlation_id=correlation_id,
                action_name="PAUSE_STRATEGY",
            )

            if base_url is not None and not is_realtime_shadow:
                # From the check to the record, so that no automatic resume or other pause comes
                # in between (petrosa-cio#545).
                async with self._pause_lock(target_service.value, strategy_id):
                    use_lifecycle_endpoint = (
                        target_service == ServiceType.REALTIME_STRATEGIES
                    )
                    use_application_config = target_service == ServiceType.TA_BOT
                    in_force: bool | str = False
                    if not is_dry_run:
                        in_force = await self._emergency_pause_in_force(
                            strategy_id, target_service.value, base_url, correlation_id
                        )
                    pause_request_built = in_force is False
                    if not pause_request_built:
                        pass
                    elif use_lifecycle_endpoint:
                        payload = {
                            "state": "paused",
                            "reason": "CIO_PAUSE: "
                            + (decision.justification or "automated pause"),
                            "changed_by": f"petrosa-cio:lifecycle:{strategy_id}",
                            # The expiry the registry will record for this pause, plus the backstop
                            # (#435): realtime-strategies throttles a second lifecycle PUT, so the
                            # first one must already carry an escalated or restarted expiry.
                            # _align_realtime_pause_expiry stays the fallback (#422).
                            "expires_at": await self._planned_upstream_expiry(
                                strategy_id,
                                target_service.value,
                                restart=not is_llm_unavailable,
                            ),
                        }
                        url = f"{base_url}/api/v1/strategies/{strategy_id}/state"
                    elif use_application_config:
                        try:
                            application_url = f"{base_url}/api/v1/config/application"
                            payload = build_ta_bot_pause_payload(
                                await self._timed_pause_config(application_url),
                                strategy_id,
                                "CIO_PAUSE: "
                                + (decision.justification or "automated pause"),
                            )
                            url = application_url
                        except Exception as e:
                            logger.error(
                                "Failed to build strategy pause payload for %s: %s",
                                strategy_id,
                                e,
                                extra={"correlation_id": correlation_id},
                            )
                            pause_request_built = False
                    else:
                        payload = {
                            "parameters": {"enabled": False},
                            "changed_by": f"petrosa-cio:{strategy_id}",
                            "reason": "CIO_PAUSE: "
                            + (decision.justification or "automated pause"),
                            "validate_only": False,
                        }
                        url = f"{base_url}/api/v1/strategies/{strategy_id}/config"

                    # Tuning freezes must never suppress lifecycle pauses. The legacy
                    # TA-bot config path retains its existing deduplication behavior.
                    _pause_already_frozen = False
                    if not use_lifecycle_endpoint:
                        _pause_freeze_key = f"cio:freeze:{strategy_id}"
                        _pause_already_frozen = bool(
                            self.cache and await self.cache.get(_pause_freeze_key)
                        )
                    if not pause_request_built:
                        # Nothing to send, no freeze and no registry entry: the next
                        # decision tries again. The audit steps below still run.
                        pass
                    elif _pause_already_frozen:
                        logger.info(
                            "PAUSE_SKIPPED: strategy %s already frozen — dedup active",
                            strategy_id,
                            extra={"correlation_id": correlation_id},
                        )
                    elif is_dry_run:
                        logger.info(
                            f"[SHADOW MODE] Would have paused strategy via REST to {url}",
                            extra={
                                "correlation_id": correlation_id,
                                "strategy_id": strategy_id,
                                "payload": payload,
                            },
                        )
                    else:
                        try:
                            response = (
                                await self.http_client.put(url, json=payload)
                                if use_lifecycle_endpoint
                                else await self.http_client.post(url, json=payload)
                            )

                            # petrosa-cio#214 (defect 4): same body-vs-status gap
                            # as MODIFY_PARAMS — a 2xx status does not mean the
                            # pause was actually accepted.
                            body_failed, body_error = self._response_reports_failure(
                                response
                            )

                            # d. If response status >= 400 OR the body reports
                            # failure: log FAILED_TO_APPLY, do NOT set the
                            # freeze lock — leave CIO free to retry the pause.
                            if response.status_code >= 400 or body_failed:
                                logger.error(
                                    "FAILED_TO_APPLY strategy pause for %s. Status: %s, "
                                    "Body: %s, Payload: %s, body_reported_failure=%s, "
                                    "validation_detail=%s",
                                    strategy_id,
                                    response.status_code,
                                    self._bounded_text(response.text),
                                    self._bounded_text(payload),
                                    body_failed,
                                    body_error,
                                    extra={
                                        "correlation_id": correlation_id,
                                        "body_reported_failure": body_failed,
                                    },
                                )

                                # The lifecycle endpoint owns pause throttling. Only
                                # the legacy config path writes the tuning freeze.
                                if (
                                    response.status_code == 429
                                    and not use_lifecycle_endpoint
                                ):
                                    await self._apply_rate_limit_freeze(
                                        strategy_id, correlation_id, response
                                    )
                                elif (
                                    not use_lifecycle_endpoint
                                    and body_failed
                                    and isinstance(body_error, dict)
                                    and body_error.get("code") == "VALIDATION_ERROR"
                                ):
                                    await self._apply_validation_error_freeze(
                                        strategy_id, correlation_id, body_error
                                    )
                            else:
                                # e. If response 2xx AND the body agrees (or is
                                # silent): log SUCCESS, then set freeze in
                                # Redis (AC3)
                                logger.info(
                                    "SUCCESS: Strategy %s paused via REST",
                                    strategy_id,
                                    extra={"correlation_id": correlation_id},
                                )
                                if self.cache and not use_lifecycle_endpoint:
                                    freeze_key = f"cio:freeze:{strategy_id}"
                                    await self.cache.set(freeze_key, "LOCKED", ttl=1800)
                                    logger.info(
                                        "Pause freeze set for %s (1800s)",
                                        strategy_id,
                                        extra={"correlation_id": correlation_id},
                                    )
                                if self.pause_registry is not None:
                                    service = TargetServiceResolver.resolve(
                                        self._resolve_routing_strategy_id(
                                            context, strategy_id
                                        )
                                    ).value
                                    evidence = (
                                        self.evaluator_subscriber.pause_evidence()
                                        if self.evaluator_subscriber is not None
                                        else {}
                                    )
                                    pause_reason = "automated pause"
                                    if evidence:
                                        pause_reason = "; ".join(
                                            f"{subsystem}: {details.get('reason') or details.get('verdict', 'unhealthy')}"
                                            for subsystem, details in evidence.items()
                                        )
                                    if not is_llm_unavailable:
                                        # Only now: a pause that was not applied must leave the
                                        # entry of an older pause, or nothing ends that one (#527).
                                        from cio.core.auto_resume import (
                                            POLICY_PAUSE_REASON,
                                        )

                                        await self.pause_registry.remove(
                                            strategy_id, POLICY_PAUSE_REASON
                                        )
                                    entry = await self.pause_registry.record_pause(
                                        strategy_id,
                                        service,
                                        reason=pause_reason,
                                        guarded_evidence=evidence,
                                        restart=not is_llm_unavailable,
                                    )
                                    if use_lifecycle_endpoint:
                                        self._log_pause_expiry_sent(
                                            strategy_id, payload, entry, correlation_id
                                        )
                                    if entry is not None and use_lifecycle_endpoint:
                                        await self._align_realtime_pause_expiry(
                                            url, payload, entry, correlation_id
                                        )
                                    if entry is not None:
                                        await self.nats_client.publish(
                                            f"cio.lifecycle.pause.paused.{strategy_id}",
                                            json.dumps(
                                                {
                                                    "event": "paused",
                                                    "strategy_id": strategy_id,
                                                    "service": service,
                                                    "status": entry.status,
                                                    "expires_at": entry.expires_at,
                                                    "next_recheck_at": entry.next_recheck_at,
                                                    "reason": entry.pause_reason,
                                                    "guarded_evidence": entry.guarded_evidence,
                                                }
                                            ).encode(),
                                        )
                                elif use_lifecycle_endpoint:
                                    self._log_pause_expiry_sent(
                                        strategy_id, payload, None, correlation_id
                                    )
                        except Exception as e:
                            # #209 (AC4): several httpx exceptions (and some
                            # connection-reset errors) stringify to "" — logging
                            # bare str(e) then produces the misleading empty-tail
                            # "Error applying strategy pause via REST: " line
                            # that gives on-call zero signal. Same pattern as
                            # context_builder.py's _fetch_strategy_stats /
                            # _fetch_regime exc_type+detail logging (#197).
                            exc_type = type(e).__name__
                            detail = str(e) or "<empty>"
                            logger.error(
                                "Error applying strategy pause via REST: "
                                "exc_type=%s detail=%s",
                                exc_type,
                                detail,
                                extra={
                                    "correlation_id": correlation_id,
                                    "exc_type": exc_type,
                                },
                            )
                if isinstance(in_force, str):
                    # After the lock: an emergency pause takes it itself.
                    self._start_emergency_pause(
                        context,
                        base_url,
                        strategy_id,
                        f"{in_force}; a timed pause was asked for: "
                        + (decision.justification or "automated pause"),
                        in_force,
                        decision_id,
                        correlation_id,
                    )
        elif action == ActionType.ESCALATE:
            dispatch_tasks_data.append(
                (f"cio.escalation.{strategy_id}", decision.model_dump_json().encode())
            )
        elif action == ActionType.RETRY_SAFE:
            # Proactive retry signal for transient timeouts
            dispatch_tasks_data.append(
                (f"cio.retry.{strategy_id}", decision.model_dump_json().encode())
            )
        elif action == ActionType.DOWN_WEIGHT:
            # Governance: reduce strategy's per-decision allocation. Subscribers
            # (lifecycle authority, dashboard) consume cio.weight.{strategy_id}
            # to adjust per-decision sizing without halting signal flow.
            dispatch_tasks_data.append(
                (f"cio.weight.{strategy_id}", decision.model_dump_json().encode())
            )
        elif action == ActionType.THROTTLE:
            # Governance: rate-limit a strategy's signals over a window.
            dispatch_tasks_data.append(
                (f"cio.throttle.{strategy_id}", decision.model_dump_json().encode())
            )
        elif action == ActionType.VETO:
            # Governance: reject this specific intent without changing the strategy's
            # standing weight. Distinct from SKIP in that downstream subscribers are
            # notified (audit/dashboard) instead of silently dropping the intent.
            dispatch_tasks_data.append(
                (f"cio.veto.{strategy_id}", decision.model_dump_json().encode())
            )
        elif action in _LIFECYCLE_ACTIONS:
            # Lifecycle (per #114 P1.2): every transition emitted by the strategy
            # lifecycle state machine publishes on `cio.lifecycle.<kind>.<sid>`.
            # Subscribers (data-manager audit-trail, dashboard, lifecycle reader)
            # observe the standing-state changes without touching the per-intent
            # signal path.
            dispatch_tasks_data.append(
                (
                    f"cio.lifecycle.{action.value}.{strategy_id}",
                    decision.model_dump_json().encode(),
                )
            )
        elif action in _POSITION_ACTIONS:
            # P1.4-AC5 (#134, FR59): in-position governance actions emit on
            # `cio.position.<kind>.<sid>`. tradeengine subscribers translate
            # each subject into a Binance order modification / market exit /
            # partial-close. The producer side is owned here; the consumer
            # handlers in tradeengine are the AC5.c follow-up child ticket.
            body = decision.model_dump_json()
            if action == ActionType.EXIT_NOW and decision.position_id:
                # Names the position, so the trade engine closes only that one (petrosa-tradeengine#1001).
                body = json.dumps(
                    {**json.loads(body), "position_id": decision.position_id}
                )
            dispatch_tasks_data.append(
                (
                    f"cio.position.{action.value}.{strategy_id}",
                    body.encode(),
                )
            )
        elif action == ActionType.FAIL_SAFE:
            if self.pause_registry is not None and not is_dry_run:
                await self.pause_registry.remove(
                    strategy_id, "non_llm_pause action=fail_safe"
                )
            # 1. NATS Failure Signal
            dispatch_tasks_data.append(
                (f"cio.failure.{strategy_id}", decision.model_dump_json().encode())
            )
            # 2. Trigger Strategy Pause via REST (Double-lock). petrosa-cio#200:
            # skip the REST call (rather than guessing a target) when the
            # strategy can't be routed — the NATS failure signal above still
            # fires either way.
            base_url = self._resolve_base_url_for_dispatch(
                context=context,
                strategy_id=strategy_id,
                correlation_id=correlation_id,
                action_name="FAIL_SAFE",
            )
            if not is_dry_run:
                # We don't await the pause or its alert here to not block the NATS publish
                self._start_emergency_pause(
                    context,
                    base_url,
                    strategy_id,
                    decision.justification or "system failure",
                    decision.failure_cause
                    or "not an error, the decision step asked for the pause",
                    decision_id,
                    correlation_id,
                )

        # 2b. Audit copy on cio.decision.audit.<action> — feeds the CIO
        # health evaluator (P7.1, #610) and is the Phase-2 substrate for
        # decision/outcome correlation. Published for *every* action so
        # the evaluator can compute reasoning-context presence and
        # FAIL_SAFE/SKIP dominance over a sliding window.
        audit_copy_payload = {
            "decision_id": decision_id,
            "correlation_id": correlation_id,
            "strategy_id": strategy_id,
            "action": action.value,
            "thought_trace": decision.thought_trace,
            "justification": decision.justification,
            "rejection_source": (
                decision.rejection_source.value
                if decision.rejection_source is not None
                else None
            ),
            "hard_block_reason": decision.hard_block_reason,
            "arbiter": decision.arbiter,
        }
        if authority_was_disabled:
            audit_copy_payload["authority_fallback_from"] = original_action.value
        if isinstance(context_mode, str) and context_mode:
            audit_copy_payload["context_mode"] = context_mode
            if isinstance(execution_service_contacted, bool):
                audit_copy_payload["execution_service_contacted"] = (
                    execution_service_contacted
                )
        audit_base = os.getenv("NATS_TOPIC_DECISION_AUDIT")
        if not audit_base:
            audit_base = "qa.cio.decision.audit" if qa_intents else "cio.decision.audit"
        dispatch_tasks_data.append(
            (
                f"{audit_base.rstrip('.>')}.{action.value}",
                json.dumps(audit_copy_payload).encode(),
            )
        )

        # 3. Handle Dispatch execution (Checking DRY_RUN)
        nats_publish_tasks = []

        for subject, msg_bytes in dispatch_tasks_data:
            if is_dry_run and not subject.startswith("qa."):
                logger.info(
                    f"[SHADOW MODE] Would have published to {subject}",
                    extra={
                        "correlation_id": correlation_id,
                        "action": action.value,
                        "strategy_id": strategy_id,
                        "payload_preview": msg_bytes.decode()[:300],
                    },
                )
            else:
                nats_publish_tasks.append(self.nats_client.publish(subject, msg_bytes))

        # 4. Synchronize all operations (Audit + Publishes)
        # We use gather to fire both the audit write and the NATS publishes concurrently
        results = await asyncio.gather(
            audit_task, *nats_publish_tasks, return_exceptions=True
        )

        # A failed publish on an in-position subject (exit_now, scale_out, modify_stops) is reported to the caller.
        position_publish_failed = (
            not is_dry_run
            and len(results) == len(dispatch_tasks_data) + 1
            and any(
                subject.startswith("cio.position.")
                and isinstance(results[index + 1], Exception)
                for index, (subject, _) in enumerate(dispatch_tasks_data)
            )
        )

        # Check for gathered errors
        for res in results:
            if isinstance(res, Exception):
                logger.error(
                    f"Background routing task failed: {res}",
                    extra={"correlation_id": correlation_id},
                )

        if nats_publish_tasks and not is_dry_run:
            signal_subjects = [
                subject
                for index, (subject, _) in enumerate(dispatch_tasks_data)
                if subject.startswith("signals.trading.")
                and not isinstance(results[index + 1], Exception)
            ]
            if signal_subjects:
                try:
                    await self.nats_client.flush()
                except Exception as exc:
                    logger.error(
                        "NATS execute publication boundary failed",
                        extra={
                            "correlation_id": correlation_id,
                            "message_id": correlation_id,
                            "subject_count": len(signal_subjects),
                            "exc_type": type(exc).__name__,
                        },
                    )
                else:
                    EXECUTE_SIGNAL_PUBLISHED.add(
                        len(signal_subjects), {"outcome": "published"}
                    )
                    logger.info(
                        "NATS execute publication boundary confirmed",
                        extra={
                            "correlation_id": correlation_id,
                            "message_id": correlation_id,
                            "subject_count": len(signal_subjects),
                        },
                    )

        # 5. Audit log for no-publish actions
        if not dispatch_tasks_data and action in (ActionType.SKIP, ActionType.BLOCK):
            logger.info(
                "Action completed (no-publish required)",
                extra={
                    "correlation_id": correlation_id,
                    "action": action.value,
                    "strategy_id": strategy_id,
                    "subject": "no-publish",
                },
            )
        elif not is_dry_run and nats_publish_tasks:
            logger.info(
                "T-Junction dispatch successful",
                extra={
                    "correlation_id": correlation_id,
                    "action": action.value,
                    "strategy_id": strategy_id,
                    "targets": [t[0] for t in dispatch_tasks_data],
                },
            )

        # Record in the dashboard decision store (#654).
        if self.decision_store is not None or self.decision_log is not None:
            _confidence_map = {"HIGH": 0.9, "MEDIUM": 0.6, "LOW": 0.3}
            # FR53 / P3.4 (#130): surface structured rejection_source +
            # strategy_revision_id so the operator dashboard can show "why" +
            # which revision the intent claimed vs the one characterizations
            # are bound to.
            rejection_source_value = (
                decision.rejection_source.value
                if decision.rejection_source is not None
                else None
            )
            # P1.4-AC4 (#132): carry the PreDecisionContext snapshot into the
            # ring buffer so /api/dashboard/decisions/recent can return it
            # verbatim. Pre-EPIC-#122 historical records have no bundle —
            # the dashboard renders them with null context.
            # P1.5-AC3 (#137) / #174 — `leverage_decision` was already
            # resolved once at the top of `route()` (single source of truth
            # shared with the translator dispatch below); reuse it here
            # rather than recomputing.
            logger.info(
                "leverage_arbiter decision_id=%s branch=%s decided=%s bound=%s",
                decision_id,
                leverage_decision.branch,
                leverage_decision.decided_leverage,
                leverage_decision.per_strategy_bound,
                extra={"correlation_id": correlation_id},
            )

            decision_record = DecisionRecord(
                strategy_id=strategy_id,
                action=action.value,
                reasoning_trace=(
                    decision.thought_trace or decision.justification or ""
                ),
                confidence=_confidence_map.get(
                    getattr(decision.regime_confidence, "value", "").upper(), 0.5
                ),
                arbiter=decision.arbiter,
                decision_id=decision_id,
                rejection_source=rejection_source_value,
                strategy_revision_id=getattr(context, "strategy_revision_id", None),
                pre_decision_context=getattr(context, "pre_decision_context", None),
                decided_leverage=leverage_decision.decided_leverage,
                sizing=decision.sizing
                if isinstance(decision.sizing, BaseModel)
                else None,
                drawdown=decision.drawdown
                if isinstance(decision.drawdown, BaseModel)
                else None,
                net_ev_gate=decision.net_ev_gate
                if isinstance(decision.net_ev_gate, BaseModel)
                else None,
                new_notional_usd=(
                    decision.computed_position_size_usd or 0.0
                    if action == ActionType.EXECUTE
                    else 0.0
                ),
            )
            if self.decision_store is not None:
                self.decision_store.record(decision_record)
            if self.decision_log is not None:
                # Fire and forget: enqueue never awaits and never raises.
                trigger = getattr(context, "trigger_payload", None)
                timeframe = (
                    trigger.get("timeframe") if isinstance(trigger, dict) else None
                )
                self.decision_log.enqueue(
                    build_entry(
                        decision_record,
                        _decision_symbol(context),
                        timeframe if isinstance(timeframe, str) else None,
                    )
                )

        # P8-AC2b (#139): emit `alerts.cio.<action>.<strategy_id>` for every
        # governance ActionType (VETO / DEMOTE / RETIRE / EXIT_NOW). Best-effort
        # — fires AFTER the decision_store record so the alert is the last side
        # effect of dispatch; an unhealthy NATS does not block the decision
        # path. Lower-cased action_value matches the subject family in
        # `cio/core/alerting/fr66_alerts.py::CIO_ALERT_ACTIONS`.
        action_value = action.value.lower()
        if action_value in CIO_ALERT_ACTIONS and not is_dry_run:
            alert_payload = build_cio_action_alert(
                action=action_value,
                strategy_id=strategy_id,
                decision_id=decision_id,
                justification=(decision.thought_trace or decision.justification or ""),
            )
            await publish_fr66_alert(
                self.nats_client,
                subject=cio_action_subject(action_value, strategy_id),
                payload=alert_payload,
            )

        return not position_publish_failed

        # petrosa-cio#215: `cio.context.gap.<surface>` used to be published here
        # per P1.4-AC2.b (#132) on the (incorrect) claim that "data-manager's
        # FR12 audit-trail consumer subscribes to `cio.context.gap.>` and
        # persists each event keyed by decision_id". That consumer was never
        # built (data-manager's subscriber inventory has no `cio.context.gap.*`
        # entry) and CIO's own test admitted the scope gap explicitly. The
        # publish was removed rather than wired to a real consumer because the
        # same gap data (`pre_decision_context.gaps`) is already captured
        # without NATS via `decision_store.record(...)` a few lines below,
        # which feeds `/api/dashboard/decisions/recent` — so removing this
        # dead publish loses no data. If a real FR12 NATS-driven audit-trail
        # consumer is wanted in data-manager, file it as a follow-up feature
        # ticket rather than resurrecting an unconsumed publish.

    @staticmethod
    def _response_reports_failure(response: httpx.Response) -> tuple[bool, Any]:
        """Body-vs-status failure detection (petrosa-cio#214, defect 4).

        Producers (ta_bot/api/config_routes.py, realtime-strategies
        strategies/api/config_routes.py) return HTTP 200 with a
        ``{"success": false, "error": {...}}`` body on validation failure —
        the REST framework never surfaces this as a 4xx. Relying on
        ``status_code`` alone made a REJECTED parameter change look
        identical to an ACCEPTED one: CIO logged SUCCESS, set a 30-minute
        ``cio:freeze:`` lock, and stopped retrying, while the strategy kept
        running its old parameters — silent divergence between CIO's model
        of the world and reality.

        Returns ``(reports_failure, error_detail)``. A non-JSON body, a
        JSON body that isn't a dict, or a dict without a ``"success"`` key
        are all treated as "no body opinion" (``reports_failure=False``) —
        this check only ever makes failure detection LOUDER than the
        pre-existing status-code check, never more silent. Callers should
        OR this with the status-code check, not replace it.
        """
        try:
            body = response.json()
        except Exception:
            return False, None
        if not isinstance(body, dict) or "success" not in body:
            return False, None
        if body.get("success"):
            return False, None
        return True, body.get("error")

    async def _planned_upstream_expiry(
        self, strategy_id: str, service: str, *, restart: bool
    ) -> float:
        """The upstream expiry for a realtime pause about to be sent (petrosa-cio#435).

        The registry's planned expiry plus the backstop; the first-pause length when there is no
        registry, it can't be read, or the plan is not a pause still in force.
        """
        now = datetime.now(UTC).timestamp()
        fallback = now + _first_upstream_pause_seconds()
        plan_pause = getattr(self.pause_registry, "plan_pause", None)
        if plan_pause is None:
            return fallback
        try:
            planned = await plan_pause(strategy_id, service, restart=restart)
        except Exception as exc:
            logger.warning(
                "PAUSE_EXPIRY_PLAN_FAILED strategy_id=%s exc_type=%s",
                strategy_id,
                type(exc).__name__,
            )
            return fallback
        expires_at = getattr(planned, "expires_at", None)
        if (
            getattr(planned, "status", None) != "paused"
            or not isinstance(expires_at, int | float)
            or isinstance(expires_at, bool)
            or expires_at <= now
        ):
            return fallback
        return expires_at + _upstream_backstop_seconds()

    @staticmethod
    def _log_pause_expiry_sent(
        strategy_id: str,
        payload: dict[str, Any],
        entry: Any,
        correlation_id: str | None,
    ) -> None:
        """petrosa-cio#433: record the expiry each successful realtime pause sent upstream.

        PAUSE_EXPIRY_ALIGNED follows when the registry's expiry replaces it.
        """
        logger.info(
            "PAUSE_EXPIRY_SENT strategy_id=%s expires_at=%s paused_at=%s min_pause_s=%s "
            "flap_count=%s registry_status=%s",
            strategy_id,
            payload.get("expires_at"),
            getattr(entry, "paused_at", None),
            getattr(entry, "min_pause_seconds", None),
            getattr(entry, "flap_count", None),
            getattr(entry, "status", None),
            extra={"correlation_id": correlation_id},
        )

    async def _align_realtime_pause_expiry(
        self,
        url: str,
        payload: dict[str, Any],
        entry: Any,
        correlation_id: str | None,
    ) -> None:
        """Send the registry's expiry (plus the backstop) to realtime-strategies when it differs
        from the one sent (#422).

        realtime-strategies ends a pause by itself at ``expires_at``. An escalated pause (after a
        flap) or one already in force carries another expiry than the first-pause length. An
        entry whose own expiry has passed (CIO's resume is pending) keeps the expiry just sent.
        """
        expires_at = getattr(entry, "expires_at", None)
        sent = payload.get("expires_at")
        if (
            getattr(entry, "status", None) != "paused"
            or not isinstance(expires_at, int | float)
            or not isinstance(sent, int | float)
            or expires_at <= datetime.now(UTC).timestamp()
        ):
            return
        target = expires_at + _upstream_backstop_seconds()
        if abs(target - sent) <= 5:
            return
        aligned = {**payload, "expires_at": target}
        try:
            response = await self.http_client.put(url, json=aligned)
            failed, _ = self._response_reports_failure(response)
            if response.status_code >= 400 or failed:
                detail = f"status={response.status_code}"
            else:
                logger.info(
                    "PAUSE_EXPIRY_ALIGNED strategy_id=%s expires_at=%s paused_at=%s "
                    "min_pause_s=%s flap_count=%s",
                    entry.strategy_id,
                    target,
                    getattr(entry, "paused_at", None),
                    getattr(entry, "min_pause_seconds", None),
                    getattr(entry, "flap_count", None),
                    extra={"correlation_id": correlation_id},
                )
                return
        except Exception as exc:
            detail = f"exc_type={type(exc).__name__}"
        logger.warning(
            "PAUSE_EXPIRY_ALIGN_FAILED strategy_id=%s expires_at=%s %s",
            entry.strategy_id,
            target,
            detail,
            extra={"correlation_id": correlation_id},
        )

    @staticmethod
    def _bounded_text(value: Any, limit: int = 2000) -> str:
        """Render diagnostic data without allowing an error response to flood logs."""
        text = value if isinstance(value, str) else repr(value)
        return text if len(text) <= limit else text[:limit] + "…"

    async def _apply_rate_limit_freeze(
        self, strategy_id: str, correlation_id: str, response: httpx.Response
    ) -> None:
        """Helper to parse 429 retry-after and set Redis freeze with clamping."""
        if not self.cache:
            return

        retry_after = 3600
        try:
            body = response.json()
            raw_val = body.get("retry_after", 3600)
            # Coerce and clamp (AC2, PR Review)
            retry_after = int(float(raw_val))
            retry_after = max(1, min(retry_after, 86400))  # 1s to 24h
        except Exception:
            pass

        freeze_key = f"cio:freeze:{strategy_id}"
        await self.cache.set(freeze_key, "LOCKED", ttl=retry_after)
        logger.info(
            "Rate limit freeze set for %s (%ss) due to 429",
            strategy_id,
            retry_after,
            extra={"correlation_id": correlation_id},
        )

    async def _apply_validation_error_freeze(
        self, strategy_id: str, correlation_id: str, body_error: dict[str, Any]
    ) -> None:
        """Bound retries for deterministic config validation failures."""
        if not self.cache:
            return

        rejected_parameter = body_error.get("parameter") or body_error.get(
            "message", "unknown"
        )
        await self.cache.set(
            f"cio:freeze:{strategy_id}",
            "LOCKED",
            ttl=VALIDATION_ERROR_FREEZE_TTL_SECONDS,
        )
        logger.warning(
            "VALIDATION_ERROR_FREEZE: strategy %s pause did NOT take effect; "
            "rejected parameter/error=%s; retry bounded to %ss",
            strategy_id,
            rejected_parameter,
            VALIDATION_ERROR_FREEZE_TTL_SECONDS,
            extra={"correlation_id": correlation_id},
        )

    async def _stored_parameters(self, strategy_id: str) -> dict[str, Any]:
        """A strategy's stored settings; raises when they cannot be read or there are none (petrosa-cio#530).

        Nothing stored also raises: data-manager can answer a failed read that way, and a change worked out
        from CIO's fallback values must not become the only stored setting.
        """
        response = await self.http_client.get(
            f"{self.data_manager_url}/api/v1/config/strategies/{strategy_id}",
            headers=internal_headers(),
        )
        failed, error = self._response_reports_failure(response)
        if response.status_code >= 400 or failed:
            raise RuntimeError(
                "failed to read stored strategy settings: "
                f"status={response.status_code}, error={error}"
            )
        body = response.json()
        data = body.get("data") if isinstance(body, dict) else None
        stored = data.get("parameters") if isinstance(data, dict) else None
        if not isinstance(stored, dict) or not stored:
            raise RuntimeError("no stored strategy settings to keep")
        return stored

    async def _application_config(
        self, application_url: str, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """The ta-bot application settings; raises when they cannot be read.

        ``headers`` is for data-manager only: the normal pause reads from ta-bot, which must not get the
        data-manager token (petrosa-cio#547).
        """
        response = await self.http_client.get(application_url, headers=headers)
        failed, error = self._response_reports_failure(response)
        if response.status_code >= 400 or failed:
            raise RuntimeError(
                "failed to read target application config: "
                f"status={response.status_code}, error={error}"
            )
        body = response.json()
        return body.get("data", {}) if isinstance(body, dict) else {}

    async def _timed_pause_config(self, application_url: str) -> dict[str, Any]:
        """ta-bot's settings for a timed pause.

        Right after an emergency pause a ta-bot pod can still answer with the older list. Sent back, it would
        switch that strategy on again, so the list then comes from data-manager (petrosa-cio#538).
        """
        registry = self.pause_registry
        if registry is not None and registry.ta_bot_list_may_be_old() is True:
            return await self._stored_application_config()
        return await self._application_config(application_url)

    async def _stored_application_config(self) -> dict[str, Any]:
        return await self._application_config(
            f"{self.data_manager_url}/api/v1/config/application",
            headers=internal_headers(),
        )

    def _pause_lock(self, service: str, strategy_id: str) -> asyncio.Lock:
        """The lock that timed pauses, emergency pauses of ta-bot strategies and automatic resumes share."""
        from cio.core.auto_resume import pause_lock_key

        locks = (
            self._locks if self.pause_registry is None else self.pause_registry.locks
        )
        return locks[pause_lock_key(service, strategy_id)]

    async def _emergency_pause_in_force(
        self, strategy_id: str, service: str, base_url: str, correlation_id: str
    ) -> bool | str:
        """Whether a timed pause would give an emergency pause an end, so it must not be sent (petrosa-cio#538).

        False when nothing speaks for an emergency pause or the service shows that the strategy was switched
        on again. True when one is in force. A text when that is in doubt, with the reason: the strategy then
        gets a pause without an end.
        """
        from cio.core.auto_resume import (
            EMERGENCY,
            EMERGENCY_SENDING,
            EMERGENCY_STATUSES,
        )

        registry = self.pause_registry
        marker: PauseEntry | None = None
        doubt = ""
        if registry is not None:
            try:
                found = await registry.emergency(strategy_id)
                if getattr(found, "status", None) in EMERGENCY_STATUSES:
                    marker = found
            except Exception:
                doubt = "CIO could not read its pause list"
        if marker is not None and marker.status not in (EMERGENCY, EMERGENCY_SENDING):
            doubt = "an earlier emergency pause was not confirmed"
        on: bool | None
        if marker is not None and marker.status == EMERGENCY_SENDING:
            on = False
        elif service == ServiceType.REALTIME_STRATEGIES.value:
            on = await self._realtime_is_on(
                f"{base_url}/api/v1/strategies/{strategy_id}/state", marker
            )
        elif marker is None and not doubt:
            on = True
        else:
            try:
                config = await self._stored_application_config()
                listed = config["enabled_strategies"]
                # data-manager can answer a failed read with an empty list.
                on = strategy_id in listed if listed else None
            except Exception:
                on = None
        in_force: bool | str = not on
        if on is None:
            in_force = (
                f"{doubt}, and the service does not show whether that pause is in force"
                if doubt
                else marker is not None
            )
        if in_force:
            logger.warning(
                "PAUSE_HELD_BY_EMERGENCY strategy_id=%s: no timed pause sent, only a person ends the "
                "emergency pause%s",
                strategy_id,
                f". In doubt: {in_force}" if isinstance(in_force, str) else "",
                extra={"correlation_id": correlation_id},
            )
        elif marker is not None and registry is not None:
            registry.end_emergency(marker)
        return in_force

    async def _realtime_is_on(
        self, url: str, marker: "PauseEntry | None"
    ) -> bool | None:
        """True when a timed pause may be sent, False when the strategy is paused without an end, None when the
        answer proves neither.

        The state realtime-strategies stores is asked every time: it also shows an emergency pause that CIO has
        no marker of, and a pause or a switch-on by a person.
        """
        from cio.core.auto_resume import EMERGENCY, AutoResumeLoop

        try:
            response = await self.http_client.get(url)
            failed, _ = self._response_reports_failure(response)
            state = response.json()["data"]
            if response.status_code >= 400 or failed or not isinstance(state, dict):
                return None
        except Exception:
            return None
        if state.get("state") == "paused" and state.get("expires_at") is None:
            return False
        confirmed = marker is not None and marker.status == EMERGENCY
        if state.get("state") != "running" and (
            state.get("state") != "paused" or confirmed
        ):
            return None  # a newer pause with an end is no sign that a person ended a confirmed one
        # The service answers "running" without a time when it cannot read its store, and up to a minute
        # old answers from its cache: only a change after the marker counts.
        since = 0.0 if marker is None else marker.paused_at
        if AutoResumeLoop._changed_after_pause(state.get("changed_at"), since):
            return True
        return None

    def _start_emergency_pause(
        self,
        context: TriggerContext,
        base_url: str | None,
        strategy_id: str,
        justification: str,
        cause: str,
        decision_id: str,
        correlation_id: str,
    ) -> None:
        """Send a pause without an end and tell a person, both on the side."""
        pause_task: asyncio.Task[bool | str] | None = None
        if base_url is not None:
            target_service = TargetServiceResolver.resolve(
                self._resolve_routing_strategy_id(context, strategy_id)
            )
            reason = FAIL_SAFE_REASON_PREFIX + justification
            send: Callable[[], Coroutine[Any, Any, bool | str]]
            if target_service == ServiceType.REALTIME_STRATEGIES:
                send = partial(
                    self._send_fail_safe_pause,
                    f"{base_url}/api/v1/strategies/{strategy_id}/state",
                    {
                        "state": "paused",
                        "changed_by": f"petrosa-cio:lifecycle:{strategy_id}",
                        "reason": reason,
                    },
                    strategy_id,
                    correlation_id,
                    "PUT",
                )
            else:
                send = partial(
                    self._send_ta_bot_fail_safe_pause,
                    f"{base_url}/api/v1/config/application",
                    reason,
                    strategy_id,
                    correlation_id,
                )
            fail_safe_task = self._send_and_mark_emergency(
                send, target_service.value, strategy_id
            )
            try:
                pause_task = asyncio.create_task(fail_safe_task)
            except Exception as e:
                fail_safe_task.close()
                logger.error(f"Failed to fire fail-safe REST pause: {e}")
        alert = self._alert_fail_safe(
            pause_task, strategy_id, cause, decision_id, correlation_id
        )
        try:
            asyncio.create_task(alert)
        except Exception as e:
            alert.close()
            logger.error(f"Failed to fire emergency-pause alert: {e}")

    async def _send_and_mark_emergency(
        self,
        send: Callable[[], Coroutine[Any, Any, bool | str]],
        service: str,
        strategy_id: str,
    ) -> bool | str:
        """Send an emergency pause and keep its marker, so that only a person ends it (petrosa-cio#538)."""
        registry = self.pause_registry
        if registry is None:
            return await send()
        marker = registry.begin_emergency(strategy_id, service)
        outcome: bool | str = False
        try:
            # A realtime emergency pause does not wait for a request on its way, it goes out again after it.
            lock = self._pause_lock(service, strategy_id)
            crossed = (
                service == ServiceType.REALTIME_STRATEGIES.value
                and lock.locked() is True
            )
            outcome = await send()
            if crossed:
                outcome = False
                async with lock:
                    outcome = await send()
            return outcome
        finally:
            # Not awaited: a slow store must not delay the alert.
            write = asyncio.create_task(
                registry.settle_emergency(marker, outcome in (True, ALREADY_OFF))
            )
            self._marker_writes.add(write)
            write.add_done_callback(self._marker_writes.discard)

    async def _send_ta_bot_fail_safe_pause(
        self, url: str, reason: str, strategy_id: str, correlation_id: str
    ) -> bool | str:
        """Take the strategy off ta-bot's list, as the normal pause does (petrosa-cio#530).

        True when ta-bot accepted it, ``ALREADY_OFF`` when the stored list was read and does not name the
        strategy, false in every other case.

        A save that was not confirmed is repeated once, from a new read: the same request again would undo what
        another write changed meanwhile (petrosa-cio#553).
        """
        async with self._pause_lock(ServiceType.TA_BOT.value, strategy_id):
            outcome = await self._take_off_ta_bot_list(
                url, reason, strategy_id, correlation_id
            )
            if outcome != NOT_SAVED:
                return outcome
            await asyncio.sleep(NOT_SAVED_REPEAT_SECONDS)
            logger.warning(
                "FAIL_SAFE_REPEAT %s, the first save was not confirmed",
                strategy_id,
                extra={"correlation_id": correlation_id},
            )
            outcome = await self._take_off_ta_bot_list(
                url, reason, strategy_id, correlation_id
            )
            # Off the list now: the first save was stored after all.
            return outcome in (True, ALREADY_OFF)

    async def _take_off_ta_bot_list(
        self, url: str, reason: str, strategy_id: str, correlation_id: str
    ) -> bool | str:
        """One read and at most one save; also ``NOT_SAVED``.

        The list comes from data-manager: ta-bot can answer with a minute-old copy or its built-in list, and
        what is sent here gets saved.
        """
        try:
            config = await self._stored_application_config()
            payload = build_ta_bot_pause_payload(config, strategy_id, reason)
            if not config.get("enabled_strategies"):
                raise ValueError("the stored list is empty")
        except Exception as exc:
            logger.error(
                "FAILED_TO_APPLY fail-safe strategy pause for %s: %s",
                strategy_id,
                str(exc) or type(exc).__name__,
                extra={"correlation_id": correlation_id},
            )
            return False
        if strategy_id not in config["enabled_strategies"]:
            logger.warning(
                "FAIL_SAFE_ALREADY_OFF %s is not on the stored list, nothing sent",
                strategy_id,
                extra={"correlation_id": correlation_id},
            )
            return ALREADY_OFF
        return await self._send_fail_safe_pause(
            url, payload, strategy_id, correlation_id
        )

    async def _send_fail_safe_pause(
        self,
        url: str,
        payload: dict[str, Any],
        strategy_id: str,
        correlation_id: str,
        method: str = "POST",
    ) -> bool | str:
        """Send the fail-safe pause without blocking the NATS dispatch; true when the service accepted it.

        ``NOT_SAVED`` when ta-bot says so, false for every other refusal.
        """
        response = (
            await self.http_client.put(url, json=payload)
            if method == "PUT"
            else await self.http_client.post(url, json=payload)
        )
        body_failed, body_error = self._response_reports_failure(response)
        if response.status_code >= 400 or body_failed:
            logger.error(
                "FAILED_TO_APPLY fail-safe strategy pause for %s. Status: %s, "
                "Body: %s, body_reported_failure=%s, body_error=%s",
                strategy_id,
                response.status_code,
                response.text,
                body_failed,
                body_error,
                extra={
                    "correlation_id": correlation_id,
                    "body_reported_failure": body_failed,
                },
            )
            if response.status_code == 429 and method != "PUT":
                await self._apply_rate_limit_freeze(
                    strategy_id, correlation_id, response
                )
            elif method != "PUT" and (
                body_failed
                and isinstance(body_error, dict)
                and body_error.get("code") == "VALIDATION_ERROR"
            ):
                await self._apply_validation_error_freeze(
                    strategy_id, correlation_id, body_error
                )
            elif method != "PUT" and (
                isinstance(body_error, dict) and body_error.get("code") == NOT_SAVED
            ):
                return NOT_SAVED
            return False
        return True

    async def _alert_fail_safe(
        self,
        pause_task: asyncio.Task[bool | str] | None,
        strategy_id: str,
        cause: str,
        decision_id: str,
        correlation_id: str,
    ) -> None:
        """Tell a person about an emergency pause once its result is known (petrosa-cio#531).

        Only an explicit ``True`` counts as accepted. Even then the text does not say that the strategy is off:
        an accepted request is no proof of that. ``ALREADY_OFF`` is silent only after an accepted pause that the
        person was told about; anything unknown counts as not confirmed.
        """
        outcome: bool | str = False
        if pause_task is not None:
            try:
                answer = await pause_task
                outcome = answer if answer == ALREADY_OFF else answer is True
            except Exception as exc:
                logger.error(
                    "FAILED_TO_APPLY fail-safe strategy pause for %s: %s",
                    strategy_id,
                    str(exc) or type(exc).__name__,
                    extra={"correlation_id": correlation_id},
                )
        if outcome == ALREADY_OFF and strategy_id in self._fail_safe_told_accepted:
            return
        key, now = (strategy_id, outcome), time.monotonic()
        last = self._fail_safe_alerts.get(key)
        if last is not None and now - last < FAIL_SAFE_ALERT_REPEAT_SECONDS:
            return
        self._fail_safe_alerts[key] = now
        # A changed result is always told, also when it changes back: the last message read is the newest result.
        others: set[bool | str] = {True, False, ALREADY_OFF}
        for other in others - {outcome}:
            self._fail_safe_alerts.pop((strategy_id, other), None)
        if outcome is not True:
            self._fail_safe_told_accepted.discard(strategy_id)
        if outcome is True:
            result = (
                "CIO sent an emergency pause and the service accepted it. Check now whether the strategy is on. "
                "This pause has no end time: if the strategy is off, it stays off until a person switches it on."
            )
        elif outcome == ALREADY_OFF:
            result = (
                "CIO wanted an emergency pause, but the strategy is already off ta-bot's list, so nothing was "
                "sent. Check now whether the strategy is really off."
            )
        else:
            result = (
                "CIO wanted an emergency pause, but it was not confirmed. The strategy may still be trading. "
                "Check now whether the strategy is on."
            )
        sent = await publish_fr66_alert(
            self.nats_client,
            subject=cio_action_subject("fail_safe", strategy_id),
            payload=build_cio_action_alert(
                action="fail_safe",
                strategy_id=strategy_id,
                decision_id=decision_id,
                justification=(
                    f"{result} "
                    f"Cause: {cause} "
                    f"(CIO log, correlation id {correlation_id})."
                ),
            ),
        )
        if not sent:
            self._fail_safe_alerts.pop(key, None)
        elif outcome is True and key in self._fail_safe_alerts:
            # Still the newest result: a failure told meanwhile would have removed the key.
            self._fail_safe_told_accepted.add(strategy_id)
