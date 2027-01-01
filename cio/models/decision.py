from pydantic import BaseModel, Field

from cio.models.enums import (
    ActionType,
    ActivationRecommendation,
    ConfidenceLevel,
    HealthStatus,
    OrderType,
    RegimeEnum,
    RegimeFit,
    RejectionSource,
    VolatilityLevel,
)
from cio.models.net_ev import DrawdownDecision, NetEvGate, SizingRecord
from cio.models.regime import RegimeResult
from cio.models.strategy import AppliedParamChange, StrategyResult


class ActionResult(BaseModel):
    """Lightweight result from the Action Classifier LLM."""

    action: ActionType
    justification: str = Field(..., max_length=200)
    thought_trace: str = Field(
        ...,
        max_length=120,
        description="Omitted in minimal capability profile responses",
    )


class DecisionResult(BaseModel):
    """
    Final synthesis object for a CIO decision iteration.
    Acts as the handoff between the Decision Assembler and the Action Classifier.
    """

    # 1. Hard Gate Flags
    hard_blocked: bool
    hard_block_reason: str | None = None

    # 2. EV and Cost Analysis
    ev_passes: bool
    cost_viable: bool
    net_ev_usd: float | None = None
    # The net-EV gate record: p_be, the cost components and their sources, P(win rate > p_be), alpha
    # and the result (petrosa-cio#296).
    net_ev_gate: NetEvGate | None = None
    # How the order was sized (p_post, k and its source, P(net EV > 0), Kelly fraction, final size)
    sizing: SizingRecord | None = None
    # The drawdown step in force: sigma and its components, the thresholds, the drawdown and the action
    drawdown: DrawdownDecision | None = None
    total_cost_usd: float | None = None

    # 3. LLM Classification Results
    regime_confidence: ConfidenceLevel
    regime_fit: RegimeFit
    strategy_health: HealthStatus
    activation_recommendation: ActivationRecommendation

    # 4. Parameter Change
    param_change: AppliedParamChange | None = None

    # 5. Final Trade Parameters
    computed_position_size_usd: float | None = None
    stop_loss_pct: float | None = None
    take_profit_pct: float | None = None
    leverage: float = 1.0
    # P1.5-AC3 (#137) / #174 — the admission-time leverage decided by
    # `arbitrate_leverage`, distinct from `leverage` above (which is the
    # regime-capped strategy default computed by CodeEngine). Set by
    # `OutputRouter.route` before dispatch so it reaches both the outbound
    # `Signal.leverage` (translator) and the dashboard decision feed.
    decided_leverage: int | None = None
    order_type: OrderType = OrderType.LIMIT
    split_order: bool = False
    entry_offset_pct: float = 0.0

    # 6. Warnings
    risk_warnings: list[str] = Field(default_factory=list)

    # 7. Final Action
    action: ActionType | None = None
    justification: str | None = None
    thought_trace: str | None = None
    arbiter: str | None = None

    # 8. Structured rejection metadata (FR53 / P3.4, #130).
    # When `action` is a refusal (REJECT / BLOCK / FAIL_SAFE), `rejection_source`
    # records the structured reason so audit-trail consumers and the operator
    # dashboard can group refusals without parsing `hard_block_reason`.
    rejection_source: RejectionSource | None = None
    concentration_cap: dict[str, object] | None = None
    # The position an EXIT_NOW is for (max-hold close). Not part of the model dump: the router adds it to the
    # exit_now message only, so every other subject is unchanged.
    position_id: str | None = Field(default=None, exclude=True)
    # The error type behind a FAIL_SAFE, for the operator alert only; not part of the model dump either.
    failure_cause: str | None = Field(default=None, exclude=True)


# SAFE_DEFAULTS: Authoritative source for parse failure fallbacks
SAFE_DEFAULTS: dict[str, BaseModel] = {
    "PETROSA_PROMPT_REGIME_CLASSIFIER": RegimeResult(
        regime=RegimeEnum.CHOPPY,
        regime_confidence=ConfidenceLevel.LOW,
        volatility_level=VolatilityLevel.MEDIUM,
        primary_signal="FALLBACK",
        thought_trace="PARSE_FAILURE",
    ),
    "PETROSA_PROMPT_STRATEGY_ASSESSOR": StrategyResult(
        health=HealthStatus.FAILING,
        regime_fit=RegimeFit.POOR,
        activation_recommendation=ActivationRecommendation.PAUSE,
        param_change=None,
        thought_trace="PARSE_FAILURE",
    ),
    "PETROSA_PROMPT_ACTION_CLASSIFIER": ActionResult(
        action=ActionType.SKIP,
        justification="Action skipped: classifier parse failure",
        thought_trace="PARSE_FAILURE",
    ),
}

# Top-level fallback for the Orchestrator
SAFE_DECISION_RESULT = DecisionResult(
    hard_blocked=False,
    ev_passes=False,
    cost_viable=False,
    regime_confidence=ConfidenceLevel.LOW,
    regime_fit=RegimeFit.NEUTRAL,
    strategy_health=HealthStatus.HEALTHY,
    activation_recommendation=ActivationRecommendation.RUN,
    action=ActionType.SKIP,
    justification="Critical failure: returning safe default decision",
    thought_trace="SYSTEM_ERROR",
)

TIMEOUT_RETRY_RESULT = DecisionResult(
    hard_blocked=False,
    ev_passes=False,
    cost_viable=False,
    regime_confidence=ConfidenceLevel.LOW,
    regime_fit=RegimeFit.NEUTRAL,
    strategy_health=HealthStatus.HEALTHY,
    activation_recommendation=ActivationRecommendation.RUN,
    action=ActionType.RETRY_SAFE,
    justification="TIMEOUT_GUARD: Audit exceeded time limit. Safe-failing to RETRY_SAFE.",
    thought_trace="TIMEOUT_ENFORCEMENT",
)

CRITICAL_FAILURE_RESULT = DecisionResult(
    hard_blocked=True,
    ev_passes=False,
    cost_viable=False,
    regime_confidence=ConfidenceLevel.LOW,
    regime_fit=RegimeFit.NEUTRAL,
    strategy_health=HealthStatus.FAILING,
    activation_recommendation=ActivationRecommendation.PAUSE,
    action=ActionType.FAIL_SAFE,
    justification="CRITICAL_FAILURE: System error or unhandled exception. Safe-failing to FAIL_SAFE.",
    thought_trace="CRITICAL_FAILURE_ENFORCEMENT",
)

LLM_UNAVAILABLE_TRACE = "LLM_UNAVAILABLE"


def is_safe_default(prompt_id: str, result: BaseModel) -> bool:
    """Return whether ``result`` is the identity of the outage fallback."""
    fallback = SAFE_DEFAULTS.get(prompt_id)
    return fallback is not None and result is fallback
