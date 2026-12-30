import logging
import os
import time
import weakref
from typing import TYPE_CHECKING, Any

from opentelemetry.metrics import CallbackOptions, Observation

from cio.clients.factory import ClientFactory
from cio.core import stage_timing
from cio.core.assembler import DecisionAssembler
from cio.core.characterization_stale_gate import is_characterization_stale
from cio.core.confidence_calibration import (
    ConfidenceCalibrationService,
    calibration_mode,
    effective_confidence,
)
from cio.core.context_gate import apply_context_gate
from cio.core.engine import REGIME_HARD_BLOCKS, CodeEngine
from cio.core.leverage_arbiter import arbitrate_leverage
from cio.core.llm_fallback import llm_fallback_mode
from cio.core.metrics import meter
from cio.core.net_ev import gate_enforced, prefilter_mode
from cio.core.portfolio_tracker import PortfolioTracker
from cio.core.portfolio_tracker import portfolio_tracker as _default_portfolio_tracker
from cio.core.regime_policy import regime_availability
from cio.core.spend_tracker import LlmSpendTracker
from cio.models import (
    SAFE_DECISION_RESULT,
    ActionType,
    ActivationRecommendation,
    ConfidenceLevel,
    DecisionResult,
    HealthStatus,
    RegimeEnum,
    RegimeFit,
    RegimeResult,
    StrategyResult,
    TriggerContext,
    TriggerType,
    VolatilityLevel,
)
from cio.models.decision import is_safe_default
from cio.models.enums import RejectionSource
from cio.models.net_ev import NetEvGate
from cio.output.translator import resolve_direction_token
from cio.personas.action_classifier import PROMPT_ID as ACTION_PROMPT_ID
from cio.personas.action_classifier import ActionClassifier
from cio.personas.strategy_assessor import PROMPT_ID as STRATEGY_PROMPT_ID
from cio.personas.strategy_assessor import StrategyAssessor

if TYPE_CHECKING:
    from cio.core.position_review_loop import PositionReviewLoop

logger = logging.getLogger(__name__)
SEQUENTIAL_LLM_STAGES = 2


BYPASS_REASONS = ("env", "ceiling")

# petrosa-cio#426: the orchestrator serving decisions, read by /api/dashboard/llm-spend and the
# bypass gauge at request / scrape time (a weak reference: tests build many orchestrators).
_LIVE_ORCHESTRATOR: "weakref.ref[Orchestrator] | None" = None


def llm_mode_snapshot() -> dict[str, Any]:
    """Whether the live orchestrator calls the LLM, and why not if it doesn't (#426).

    ``bypass_reason`` is ``env`` (NURSE_USE_LLM_REASONING=false), ``ceiling`` (FR63 spend
    ceiling) or None; ``bypass_since`` is the UTC ISO time the bypass began. All None before an
    orchestrator exists.
    """
    orchestrator = _LIVE_ORCHESTRATOR() if _LIVE_ORCHESTRATOR is not None else None
    if orchestrator is None:
        return {"use_llm_reasoning": None, "bypass_reason": None, "bypass_since": None}
    reason = orchestrator.bypass_reason
    since = orchestrator._bypass_since if reason is not None else None
    return {
        "use_llm_reasoning": bool(orchestrator.use_llm_reasoning),
        "bypass_reason": reason,
        "bypass_since": (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))
            if since is not None
            else None
        ),
    }


def _observe_llm_bypass(_options: CallbackOptions) -> list[Observation]:
    """1 for the active bypass reason, 0 for the others (#426)."""
    reason = llm_mode_snapshot()["bypass_reason"]
    return [
        Observation(1.0 if reason == candidate else 0.0, {"reason": candidate})
        for candidate in BYPASS_REASONS
    ]


# OpenTelemetry like every exported CIO metric (CIO serves no Prometheus /metrics).
meter.create_observable_gauge(
    "petrosa_cio_llm_bypass_active",
    callbacks=[_observe_llm_bypass],
    description="1 while CIO decides without the LLM (deterministic bypass), by reason: env or ceiling",
)


class Orchestrator:
    """
    The central intelligence unit for the Petrosa CIO.
    Coordinates the Reasoning Loop, Code Engine, and Persona calls.
    """

    def __init__(
        self,
        llm_client=None,
        cache=None,
        portfolio_tracker: PortfolioTracker | None = None,
        position_review_loop: "PositionReviewLoop | None" = None,
        calibration_service: ConfidenceCalibrationService | None = None,
    ):
        self.client = llm_client or ClientFactory.create()
        self.cache = cache
        self.strategy_assessor = StrategyAssessor(self.client)
        self.action_classifier = ActionClassifier(self.client)
        # P1.5-AC5 (#138) — module singleton by default so a default-
        # constructed Orchestrator participates in the same aggregate
        # ledger as the rest of the process. Tests inject a fresh
        # tracker to isolate state.
        self.portfolio_tracker = (
            portfolio_tracker
            if portfolio_tracker is not None
            else _default_portfolio_tracker
        )
        # #175 — optional collaborator so admission also registers the
        # position with the in-position re-evaluation cadence loop. None
        # in local-dev / tests that don't wire it (legacy behavior: no
        # scheduled re-review, matching pre-#175 behavior).
        self.position_review_loop = position_review_loop
        self.calibration_service = calibration_service

        # Read governance flags from environment (Ticket #334/337)
        self.use_llm_reasoning = (
            os.getenv("NURSE_USE_LLM_REASONING", "true").lower() == "true"
        )
        if not self.use_llm_reasoning:
            logger.warning(
                "⚠️ NURSE_USE_LLM_REASONING is disabled. CIO will operate in deterministic bypass mode."
            )
        # FR63: track whether ceiling triggered the bypass so period-reset can restore it.
        self._ceiling_triggered_bypass = False
        # petrosa-cio#423: the UTC period in which the ceiling triggered the bypass.
        self._ceiling_bypass_period: object | None = None
        # petrosa-cio#426: when the current bypass began (epoch seconds), for the dashboard.
        self._bypass_since: float | None = (
            None if self.use_llm_reasoning else time.time()
        )
        global _LIVE_ORCHESTRATOR
        _LIVE_ORCHESTRATOR = weakref.ref(self)

    @property
    def bypass_reason(self) -> str | None:
        """``env``, ``ceiling`` or None while the LLM is in use (#426)."""
        if self.use_llm_reasoning:
            return None
        return "ceiling" if self._ceiling_triggered_bypass else "env"

    async def _calibration_status(
        self, context: TriggerContext
    ) -> dict[str, object] | None:
        if self.calibration_service is None:
            return None
        try:
            status = await self.calibration_service.status(context.strategy_id)
        except Exception as exc:  # noqa: BLE001 - calibration cannot stop decisions
            logger.warning(
                "Confidence calibration status unavailable",
                extra={"strategy_id": context.strategy_id, "error": str(exc)},
            )
            status = None
        try:
            raw = float(context.trigger_payload.get("confidence", 0.5))
        except (TypeError, ValueError):
            raw = 0.5
        effective = effective_confidence(raw, status)
        logger.info(
            "Confidence calibration inputs",
            extra={
                "strategy_id": context.strategy_id,
                "calibrated": bool(status and status.get("calibrated") is True),
                "raw_confidence": raw,
                "neutral_prior": effective
                if not status or status.get("calibrated") is not True
                else None,
                "effective_confidence": effective,
                "mode": calibration_mode(),
            },
        )
        return status

    @staticmethod
    def _calibrated_context(
        context: TriggerContext, calibration_status: dict[str, object] | None
    ) -> TriggerContext:
        try:
            raw = float(context.trigger_payload.get("confidence", 0.5))
        except (TypeError, ValueError):
            raw = 0.5
        calibrated = effective_confidence(raw, calibration_status)
        return context.model_copy(
            update={
                "strategy_stats": context.strategy_stats.model_copy(
                    update={"win_rate": calibrated}
                )
            }
        )

    async def run(self, context: TriggerContext) -> DecisionResult:
        """
        Executes the reasoning loop for a given trigger context.
        Follows the HOT / WARM / COLD path logic.
        """
        start_time = time.perf_counter()
        provider_name = self.client.__class__.__name__

        intent_token = (
            context.trigger_payload.get("side")
            or context.trigger_payload.get("action")
            or context.trigger_payload.get("signal_type")
        )
        resolved_intent = (
            resolve_direction_token(intent_token) if intent_token is not None else None
        )
        if resolved_intent is not None and resolved_intent[0] == "non_actionable":
            token = str(intent_token).lower()
            logger.debug(
                "NON_ACTIONABLE_INTENT: short-circuiting reasoning loop; "
                f"token={intent_token!r} payload_keys={list(context.trigger_payload.keys())}",
                extra={
                    "correlation_id": context.correlation_id,
                    "strategy_id": context.strategy_id,
                    "token": token,
                },
            )
            try:
                from cio.core.metrics import NON_ACTIONABLE_INTENTS

                NON_ACTIONABLE_INTENTS.add(
                    1, {"strategy_id": context.strategy_id, "token": token}
                )
            except ImportError:
                pass
            decision = DecisionResult(
                hard_blocked=False,
                ev_passes=False,
                cost_viable=False,
                regime_confidence=ConfidenceLevel.LOW,
                regime_fit=RegimeFit.NEUTRAL,
                strategy_health=HealthStatus.HEALTHY,
                activation_recommendation=ActivationRecommendation.RUN,
                computed_position_size_usd=0.0,
                action=ActionType.SKIP,
                justification="NON_ACTIONABLE_INTENT",
                thought_trace="NON_ACTIONABLE_INTENT",
            )
            return decision

        # petrosa-cio#423: the bypass path never reaches the post-LLM ceiling check, so a
        # ceiling-triggered bypass is re-checked here or it would never end.
        if self._ceiling_triggered_bypass:
            await self._check_spend_ceiling(context.correlation_id)

        logger.info(
            f"🧠 STARTING REASONING LOOP | Provider: {provider_name} | CID: {context.correlation_id} | Use LLM: {self.use_llm_reasoning}",
            extra={
                "correlation_id": context.correlation_id,
                "trigger_type": context.trigger_type.value,
                "strategy_id": context.strategy_id,
                "llm_provider": provider_name,
                "use_llm_reasoning": self.use_llm_reasoning,
            },
        )

        # #199 — context-completeness gate. Runs BEFORE anything else
        # (including CodeEngine and the stale-characterization gate):
        # when >= N pre-decision context surfaces timed out concurrently
        # this cycle (a CONTEXT_FETCH_TIMEOUT_STORM), the LLM is not
        # trustworthy to reason with degraded/empty context, so it is
        # never invoked. The verdict is non-authoritative — the caller
        # (router/dispatch) must hold the previous state rather than
        # treat CONTEXT_UNAVAILABLE as a fresh directive.
        context_gate_result = await apply_context_gate(context, self.cache)
        if context_gate_result is not None:
            return context_gate_result

        # FR53 / P3.4 (#130) — stale-characterization refusal gate. Only runs
        # on trade-intent triggers that actually carry a revision id; legacy
        # intents (no revision id) and non-intent triggers pass through.
        if (
            context.trigger_type == TriggerType.TRADE_INTENT
            and context.strategy_revision_id
        ):
            try:
                stale = await is_characterization_stale(
                    strategy_id=context.strategy_id,
                    strategy_revision_id=context.strategy_revision_id,
                )
            except Exception as gate_exc:  # noqa: BLE001 — fail-open, never crash
                logger.warning(
                    "stale-characterization gate raised — failing open",
                    extra={
                        "correlation_id": context.correlation_id,
                        "error": str(gate_exc),
                    },
                )
                stale = False
            if stale:
                reason = (
                    f"stale_characterization: no Characterization for "
                    f"strategy_id={context.strategy_id} "
                    f"strategy_revision_id={context.strategy_revision_id}"
                )
                logger.warning(
                    "🛑 REJECTING INTENT: stale characterization",
                    extra={
                        "correlation_id": context.correlation_id,
                        "strategy_id": context.strategy_id,
                        "strategy_revision_id": context.strategy_revision_id,
                    },
                )
                return DecisionResult(
                    hard_blocked=True,
                    hard_block_reason=reason,
                    ev_passes=False,
                    cost_viable=False,
                    regime_confidence=ConfidenceLevel.LOW,
                    regime_fit=RegimeFit.NEUTRAL,
                    strategy_health=HealthStatus.HEALTHY,
                    activation_recommendation=ActivationRecommendation.PAUSE,
                    action=ActionType.REJECT,
                    justification=reason,
                    thought_trace="STALE_CHARACTERIZATION",
                    rejection_source=RejectionSource.STALE_CHARACTERIZATION,
                )

        try:
            calibration_status = await self._calibration_status(context)
            # Placeholder results for deterministic bypass (Ticket #334/337)
            # Use explicit "bypass" placeholders instead of SAFE_DEFAULTS to avoid "PARSE_FAILURE" trace
            bypass_regime = RegimeResult(
                regime=RegimeEnum.RANGING,
                regime_confidence=ConfidenceLevel.HIGH,
                volatility_level=VolatilityLevel.MEDIUM,
                primary_signal="DETERMINISTIC_BYPASS",
                confidence=1.0,
                fit=RegimeFit.GOOD,
                thought_trace="DETERMINISTIC_BYPASS",
            )
            bypass_strategy = StrategyResult(
                strategy_id=context.strategy_id,
                health=HealthStatus.HEALTHY,
                activation_recommendation=ActivationRecommendation.RUN,
                regime_fit=RegimeFit.GOOD,
                confidence=1.0,
                thought_trace="DETERMINISTIC_BYPASS",
            )

            # The open cold-start notional the net-EV gate's probation limits need (petrosa-cio#296)
            try:
                own_cold, total_cold = await self.portfolio_tracker.cold_start_notional(
                    context.strategy_id
                )
                context = context.model_copy(
                    update={
                        "cold_start_open_notional_usd": float(own_cold),
                        "cold_start_total_notional_usd": float(total_cold),
                    }
                )
            except Exception as exc:
                logger.warning("COLD_START_NOTIONAL_UNAVAILABLE: %s", exc)
            # 1. CODE ENGINE: Hard Limits (S2)
            # In bypass mode, substitute bypass_regime so that policy-based regime hard
            # blocks (CHOPPY / CAPITULATION) do not fire. Risk-gate hard limits (drawdown,
            # open orders) still apply because they are derived from env_stats/risk_limits,
            # not from the regime field.
            if not self.use_llm_reasoning:
                engine_context = context.model_copy(
                    update={
                        "regime": bypass_regime,
                        "volatility_level": bypass_regime.volatility_level,
                    }
                )
            else:
                engine_context = context

            if calibration_status is not None and calibration_mode() == "enforce":
                context = self._calibrated_context(context, calibration_status)
                engine_context = self._calibrated_context(
                    engine_context, calibration_status
                )
            with stage_timing.stage("gate"):
                code_result = CodeEngine.run(engine_context)
            if calibration_status is not None and calibration_mode() == "log_only":
                calibrated_result = CodeEngine.run(
                    self._calibrated_context(engine_context, calibration_status)
                )
                logger.info(
                    "Confidence calibration EV/sizing diagnostics",
                    extra={
                        "strategy_id": context.strategy_id,
                        "raw_ev": code_result.gross_ev,
                        "raw_size_usd": code_result.kelly_position_usd,
                        "calibrated_ev": calibrated_result.gross_ev,
                        "calibrated_size_usd": calibrated_result.kelly_position_usd,
                    },
                )
            # petrosa-cio#507: a position review whose own regime is unavailable (missing, low confidence, stale or
            # undated) ends here, before any LLM call and before an admission is recorded. For an entry such a
            # regime means probe size; a review has nothing to size, and reviews share the LLM account with live
            # signals. The deterministic bypass calls no LLM and is unchanged.
            if (
                self.use_llm_reasoning
                and context.trigger_type == TriggerType.SCHEDULED_REVIEW
                and not code_result.hard_blocked
            ):
                review_regime = regime_availability(context.regime)
                if not review_regime.available:
                    detail = (
                        f"REVIEW_REGIME_UNAVAILABLE: {review_regime.reason}; "
                        "review skipped before the LLM"
                    )
                    logger.info(
                        detail,
                        extra={
                            "correlation_id": context.correlation_id,
                            "strategy_id": context.strategy_id,
                            "regime_reason": review_regime.reason,
                            "regime_confidence": review_regime.confidence_value,
                        },
                    )
                    return DecisionResult(
                        hard_blocked=False,
                        ev_passes=False,
                        cost_viable=False,
                        regime_confidence=context.regime.regime_confidence,
                        regime_fit=RegimeFit.NEUTRAL,
                        strategy_health=HealthStatus.HEALTHY,
                        activation_recommendation=ActivationRecommendation.RUN,
                        computed_position_size_usd=0.0,
                        action=ActionType.SKIP,
                        drawdown=code_result.drawdown,
                        justification=detail,
                        thought_trace="REVIEW_REGIME_UNAVAILABLE",
                    )
            # Cost-share pre-filter (petrosa-cio#296, rule 19), before any LLM call and before the
            # admission is recorded: skip when c/S > p_ref (R + 1) - 1. Log-only by default.
            gate = code_result.net_ev_gate
            if (
                isinstance(gate, NetEvGate)
                and gate.integrity is not None
                and code_result.sizing is not None
            ):
                # Expected and handled (sized at the probe), and it repeats on every review (#515).
                logger.info(
                    "DATA_INTEGRITY strategy=%s %s",
                    context.strategy_id,
                    gate.integrity.model_dump_json(),
                    extra={"correlation_id": context.correlation_id},
                )
            if (
                self.use_llm_reasoning
                and not code_result.hard_blocked
                and isinstance(gate, NetEvGate)
                and gate.cost_share_skip
                and prefilter_mode() != "off"
            ):
                limit = (
                    gate.cost_share_limit if gate.cost_share_limit is not None else 0.0
                )
                detail = (
                    f"cost_share_prefilter: c/S={gate.cost_share:.3f} > "
                    f"p_ref*(R+1)-1={limit:.3f}"
                )
                if prefilter_mode() == "enforce":
                    logger.info(
                        "COST_SHARE_PREFILTER skip",
                        extra={
                            "correlation_id": context.correlation_id,
                            "detail": detail,
                        },
                    )
                    _prefiltered = DecisionAssembler.assemble(
                        context=context,
                        code_result=code_result,
                        regime_result=bypass_regime,
                        strategy_result=bypass_strategy,
                        llm_action=ActionType.SKIP,
                        llm_justification=detail,
                        calibration_status=(
                            calibration_status
                            if calibration_mode() == "enforce"
                            else None
                        ),
                    )
                    return _prefiltered
                logger.info(
                    "COST_SHARE_PREFILTER would skip (log-only)",
                    extra={"correlation_id": context.correlation_id, "detail": detail},
                )

            # P1.5-AC5 (#138) — portfolio aggregate leverage ceiling. Runs
            # AFTER the code engine (so we know kelly_position_usd) but
            # BEFORE the persona LLM work (so a guaranteed-REJECT doesn't
            # burn LLM spend). Hard-blocks fall through this gate — the
            # block flow below already short-circuits to the action
            # classifier with the existing reason.
            if not code_result.hard_blocked:
                new_position_size_usd = float(code_result.kelly_position_usd or 0.0)
                if new_position_size_usd > 0:
                    leverage_decision = arbitrate_leverage(
                        recommended_leverage=getattr(
                            context, "recommended_leverage", None
                        ),
                        strategy_envelope=getattr(
                            context, "strategy_leverage_envelope", None
                        ),
                    )
                    equity = float(context.available_capital_usd or 0.0)
                    ceiling_check = await self.portfolio_tracker.would_breach_ceiling(
                        new_position_size_usd=new_position_size_usd,
                        new_leverage=leverage_decision.decided_leverage,
                        equity=equity,
                    )
                    logger.info(
                        "portfolio_ceiling check: %s",
                        ceiling_check.reason,
                        extra={"correlation_id": context.correlation_id},
                    )
                    if ceiling_check.would_breach:
                        reason = (
                            "AGGREGATE_LEVERAGE_CEILING: admission rejected. "
                            f"current={ceiling_check.current_aggregate:.4f}, "
                            f"projected={ceiling_check.projected_aggregate:.4f}, "
                            f"ceiling={ceiling_check.ceiling:.4f}, "
                            f"new_size_usd={new_position_size_usd}, "
                            f"new_leverage={leverage_decision.decided_leverage}"
                        )
                        logger.warning(
                            "🛑 REJECTING INTENT: aggregate leverage ceiling",
                            extra={
                                "correlation_id": context.correlation_id,
                                "strategy_id": context.strategy_id,
                                "current_aggregate": (ceiling_check.current_aggregate),
                                "projected_aggregate": (
                                    ceiling_check.projected_aggregate
                                ),
                                "ceiling": ceiling_check.ceiling,
                            },
                        )
                        return DecisionResult(
                            hard_blocked=True,
                            hard_block_reason=reason,
                            ev_passes=False,
                            cost_viable=False,
                            regime_confidence=ConfidenceLevel.LOW,
                            regime_fit=RegimeFit.NEUTRAL,
                            strategy_health=HealthStatus.HEALTHY,
                            activation_recommendation=(ActivationRecommendation.PAUSE),
                            action=ActionType.REJECT,
                            justification=reason,
                            thought_trace="AGGREGATE_LEVERAGE_CEILING",
                            rejection_source=(
                                RejectionSource.AGGREGATE_LEVERAGE_CEILING
                            ),
                        )
                    # Within ceiling — record the admission so subsequent
                    # checks include this position. Recorded here (not in
                    # router) so the ledger stays consistent even if a
                    # later step in the persona pipeline aborts: the
                    # admission decision *has* been committed by the
                    # time we move on.
                    await self.portfolio_tracker.record_admit(
                        strategy_id=context.strategy_id,
                        position_size_usd=new_position_size_usd,
                        leverage=leverage_decision.decided_leverage,
                    )
                    # The position is NOT registered with the in-position review loop here: this runs before the
                    # final decision, so every sized intent (probe size included) was registered even when the
                    # decision was skip, pause or block, and nothing ever retired it (no order, no close event).
                    # ``OutputRouter`` registers it when an EXECUTE is actually dispatched.
            if (
                code_result.hard_blocked is True
                and code_result.block_context_fallback is True
            ):
                logger.warning(
                    f"⛔ HARD BLOCK (PORTFOLIO_CONTEXT_UNAVAILABLE) | "
                    f"Reason: {code_result.block_reason} | skipping "
                    "Action Classifier LLM call",
                    extra={"correlation_id": context.correlation_id},
                )
                _fallback_decision = DecisionAssembler.assemble(
                    context=context,
                    code_result=code_result,
                    regime_result=bypass_regime,
                    strategy_result=bypass_strategy,
                    calibration_status=(
                        calibration_status if calibration_mode() == "enforce" else None
                    ),
                )
                return _fallback_decision

            if code_result.hard_blocked:
                # A regime block is an expected decision; the other blocks are limits or faults (#515).
                expected = code_result.block_reason in REGIME_HARD_BLOCKS.values()
                logger.log(
                    logging.INFO if expected else logging.WARNING,
                    f"⛔ HARD BLOCK DETECTED | Reason: {code_result.block_reason}",
                    extra={
                        "correlation_id": context.correlation_id,
                        "block_reason": code_result.block_reason,
                    },
                )
                return DecisionAssembler.assemble(
                    context=context,
                    code_result=code_result,
                    regime_result=bypass_regime,
                    strategy_result=bypass_strategy,
                    calibration_status=(
                        calibration_status if calibration_mode() == "enforce" else None
                    ),
                )

            # NEW: DETERMINISTIC BYPASS (Ticket #334/337)
            if not self.use_llm_reasoning:
                logger.info(
                    "Deterministic bypass active. Skipping LLM personas.",
                    extra={"correlation_id": context.correlation_id},
                )
                # In bypass mode we "blindly" trust the intent when risk gates pass.
                _bypass_decision = await self.action_classifier.classify(
                    context,
                    code_result,
                    bypass_regime,
                    bypass_strategy,
                    bypass_mode=True,
                    calibration_status=(
                        calibration_status if calibration_mode() == "enforce" else None
                    ),
                )
                await self._record_cold_start(context, _bypass_decision)
                return _bypass_decision

            # 2. STRATEGY ASSESSMENT (S3-S5); the regime comes from data-manager (#394).
            # Check cache first for HOT path.
            cached_strategy_result: StrategyResult | None = None
            if self.cache:
                cached_strategy = await self.cache.get(
                    f"strategy:{context.strategy_id}"
                )
                if cached_strategy:
                    try:
                        cached_strategy_result = StrategyResult.model_validate_json(
                            cached_strategy
                        )
                        logger.debug("Strategy cache hit. Using cached result.")
                    except Exception as e:
                        logger.warning(f"Failed to validate cached strategy: {e}")

            async def _resolve_strategy() -> StrategyResult:
                if cached_strategy_result is not None:
                    return cached_strategy_result
                logger.info(
                    "Running Strategy Assessor (LLM)...",
                    extra={"correlation_id": context.correlation_id},
                )
                started = time.perf_counter()
                result = await self.strategy_assessor.assess(context)
                self._observe_llm_call(
                    "strategy",
                    provider_name,
                    started,
                    "fallback"
                    if is_safe_default(STRATEGY_PROMPT_ID, result)
                    else "success",
                )
                if self.cache and not is_safe_default(STRATEGY_PROMPT_ID, result):
                    await self.cache.set(
                        f"strategy:{context.strategy_id}",
                        result.model_dump_json(),
                        ttl=900,
                    )
                return result

            # The regime is data-manager's (context.regime, read by the context builder); a missing, stale or
            # low-confidence one is handled by regime_policy (probe size, never an invented regime) (#394).
            regime = context.regime
            with stage_timing.stage("llm_regime_strategy"):
                strategy = await _resolve_strategy()

            failed = (
                [STRATEGY_PROMPT_ID]
                if is_safe_default(STRATEGY_PROMPT_ID, strategy)
                else []
            )
            if failed:
                decision = DecisionAssembler.assemble_llm_unavailable(
                    context=context,
                    code_result=code_result,
                    regime_result=regime,
                    strategy_result=strategy,
                    failed_stages=failed,
                    fallback_mode=llm_fallback_mode(),
                    calibration_status=(
                        calibration_status if calibration_mode() == "enforce" else None
                    ),
                )
                await self._check_spend_ceiling(context.correlation_id)
                return decision

            # 4. ACTION CLASSIFICATION
            logger.info(
                "Running Final Action Classifier (LLM)...",
                extra={"correlation_id": context.correlation_id},
            )
            action_started = time.perf_counter()
            with stage_timing.stage("llm_action"):
                decision = await self.action_classifier.classify(
                    context,
                    code_result,
                    regime,
                    strategy,
                    calibration_status=(
                        calibration_status if calibration_mode() == "enforce" else None
                    ),
                )
            self._observe_llm_call(
                "action",
                provider_name,
                action_started,
                "fallback"
                if is_safe_default(ACTION_PROMPT_ID, decision)
                else "success",
            )

            # FR63 / AC4 — ceiling check after each LLM decision cycle.
            await self._check_spend_ceiling(context.correlation_id)

            await self._record_cold_start(context, decision)
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            logger.info(
                f"✅ REASONING LOOP COMPLETE | Action: {decision.action} | Latency: {latency_ms}ms | "
                f"stages: {stage_timing.summary()}",
                extra={
                    "correlation_id": context.correlation_id,
                    "latency_ms": latency_ms,
                    "action": str(decision.action),
                    "llm_provider": provider_name,
                },
            )
            return decision

        except Exception as e:
            logger.exception(
                f"Critical failure in reasoning loop: {str(e)}",
                extra={"correlation_id": context.correlation_id},
            )
            return SAFE_DECISION_RESULT

    async def _record_cold_start(
        self, context: TriggerContext, decision: DecisionResult
    ) -> None:
        """Mark the strategy's open position as cold-start notional when the net-EV gate let a failing
        order through at probe size (petrosa-cio#296)."""
        gate = decision.net_ev_gate
        if (
            gate is None
            or gate.outcome != "probe"
            or not gate_enforced()
            or decision.action not in (ActionType.EXECUTE, ActionType.MODIFY_PARAMS)
        ):
            return
        try:
            await self.portfolio_tracker.record_admit(
                strategy_id=context.strategy_id,
                position_size_usd=float(decision.computed_position_size_usd or 0.0),
                leverage=float(decision.leverage or 1.0),
                cold_start=True,
            )
        except Exception as exc:
            logger.warning("COLD_START_RECORD_FAILED: %s", exc)

    @staticmethod
    def _observe_llm_call(
        route: str, provider: str, started: float, outcome: str
    ) -> None:
        try:
            from cio.core.metrics import (
                PETROSA_CIO_LLM_CALLS_TOTAL,
                PETROSA_CIO_LLM_LATENCY_SECONDS,
                SUMMARY,
            )

            elapsed = max(0.0, time.perf_counter() - started)
            attrs = {"route": route, "outcome": outcome, "provider": provider}
            PETROSA_CIO_LLM_CALLS_TOTAL.add(1, attrs)
            PETROSA_CIO_LLM_LATENCY_SECONDS.record(
                elapsed, {"route": route, "provider": provider}
            )
            SUMMARY.llm_call(outcome, elapsed)
        except ImportError:
            pass

    async def _check_spend_ceiling(self, correlation_id: str) -> None:
        """FR63 / AC4: check LLM spend ceiling; transition to deterministic bypass on breach.

        On period roll (new UTC day), restore LLM reasoning if the ceiling previously
        triggered the bypass (AC5 recovery path).
        """
        tracker = LlmSpendTracker.instance()
        breached, total_cost, projected = tracker.check_ceiling()
        period = tracker._current.period_date

        if (
            not breached
            and self._ceiling_triggered_bypass
            and period != self._ceiling_bypass_period
        ):
            # New period: projected spend reset below ceiling — restore LLM mode.
            self._ceiling_triggered_bypass = False
            self._ceiling_bypass_period = None
            self.use_llm_reasoning = True
            self._bypass_since = None
            logger.info(
                "FR63: New UTC period — LLM reasoning re-enabled after ceiling reset.",
                extra={"total_cost_usd": total_cost, "correlation_id": correlation_id},
            )
            return

        if breached and self.use_llm_reasoning:
            # Transition to deterministic fallback for the rest of the period.
            self.use_llm_reasoning = False
            self._ceiling_triggered_bypass = True
            self._ceiling_bypass_period = period
            self._bypass_since = time.time()
            logger.warning(
                "FR63: LLM spend ceiling breached — switching to deterministic bypass (FR13).",
                extra={
                    "projected_daily_usd": projected,
                    "ceiling_usd": tracker._current.ceiling_usd_per_day,
                    "correlation_id": correlation_id,
                },
            )
            try:
                from cio.core.alerting.manager import AlertManager

                await AlertManager.dispatch_critical_alert(
                    "LLM daily spend ceiling breached — CIO switched to deterministic-fallback mode.",
                    context={
                        "alert_type": "RED",
                        "correlation_id": correlation_id,
                        "projected_daily_usd": projected,
                        "ceiling_usd": tracker._current.ceiling_usd_per_day,
                        "fr": "FR63+FR66",
                    },
                )
            except Exception as alert_err:
                logger.error(
                    "FR63: Failed to dispatch ceiling-breach alert: %s", alert_err
                )
