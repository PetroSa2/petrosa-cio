import asyncio
import logging
import math
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

try:
    from datetime import UTC
except ImportError:  # pragma: no cover — py310 compatibility
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017

import httpx

from cio.core.arbiter import _PAUSE_GUARD_POLICY
from cio.core.drawdown import latch_entries, release_entries
from cio.core.evaluator_subscriber import PAUSE_GUARD_SUBSYSTEMS
from cio.core.http_transport import ReadRetryTransport
from cio.core.internal_headers import internal_headers
from cio.core.metrics import REPORT_AGE, REPORT_REFRESH
from cio.core.order_levels import carried_order_distances
from cio.core.position_review_loop import REVIEW_SYMBOL_KEY
from cio.core.report_freshness import (
    backoff_seconds,
    computed_at_of,
    report_age_seconds,
    report_fetch_timeout_seconds,
    report_max_age_seconds,
)
from cio.core.service_resolver import TargetServiceResolver
from cio.core.vector import VectorClientProtocol
from cio.models import (
    CharacterizationRef,
    CommissionRates,
    ContextGap,
    DrawdownState,
    EvaluatorVerdict,
    MarketSignals,
    MarketState,
    PnlTrend,
    PortfolioState,
    PortfolioSummary,
    PreDecisionContext,
    PriorStrength,
    RegimeAPIResponse,
    RegimeResult,
    RiskInputs,
    RiskLimits,
    SlippageEstimate,
    StrategyDefaults,
    StrategyRounds,
    StrategyStats,
    TriggerContext,
    TriggerType,
    VolatilityLevel,
)
from cio.models.context import (
    FALLBACK_LEVERAGE,
    FALLBACK_MAX_HOLD_HOURS,
    FALLBACK_STOP_LOSS_PCT,
    FALLBACK_TAKE_PROFIT_PCT,
)

logger = logging.getLogger(__name__)

# Key of the pooled all-regime entry in the slippage cache
_POOLED_KEY = "*"

# Categorize triggers into reasoning paths
COLD_TRIGGERS = {
    TriggerType.SCHEDULED_REVIEW,
    TriggerType.PARAMETER_OPTIMIZATION,
    TriggerType.ESCALATION,
}

# #202 — placeholder defaults for the regime-classifier profile fields.
# When the trigger payload carries none of the real producing fields, these
# are emitted so the LLM never sees a "neutral-looking" profile presented as
# observation; the fallback is instead flagged via degraded_fields + a gap.
_DEFAULT_SIGNAL_SUMMARY = "Manual trigger"
_DEFAULT_VOLATILITY_PERCENTILE = 0.5
_DEFAULT_TREND_STRENGTH = 0.0
_DEFAULT_PRICE_ACTION = "Neutral"


#: The absolute rate of change (percent) at which data-manager calls a trend; it maps to a strength of 0.5.
_TREND_RATE_OF_CHANGE_PCT = 2.0

_TREND_DIRECTION_TO_PRICE_ACTION = {
    "bullish": "Bullish",
    "bearish": "Bearish",
    "neutral": "Neutral",
}


def _finite(raw: Any) -> float | None:
    """``raw`` as a finite float, or None."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def review_market_data(symbol: str, regime: Any) -> dict[str, Any]:
    """The market-data block of a position review, from the measurements behind the fetched regime.

    Only what was measured is filled; a missing measurement keeps its field out, so ``_build_market_signals``
    reports it as a placeholder. No price is included: data-manager's regime has none.

    ``volatility_percentile`` is the annualized volatility placed between data-manager's own low (0) and high
    (1) thresholds. ``trend_strength`` is signed, -1 to 1, with 0.5 at the rate of change that counts as a trend.
    """
    from cio.core.regime_policy import regime_availability

    inputs = regime.inputs
    if not isinstance(inputs, dict):
        return {}
    # Old or undated measurements are not the market now. A low-confidence regime is still a measurement.
    state = regime_availability(regime)
    if state.age_seconds is None or state.age_seconds > state.stale_after_seconds:
        return {}
    data: dict[str, Any] = {}
    facts: list[str] = []

    volatility = _finite(inputs.get("annualized_volatility"))
    if volatility is not None:
        facts.append(f"annualized volatility {volatility:.1%}")
        thresholds = inputs.get("thresholds")
        thresholds = thresholds if isinstance(thresholds, dict) else {}
        low, high = (
            _finite(thresholds.get("vol_low")),
            _finite(thresholds.get("vol_high")),
        )
        if low is not None and high is not None and high > low:
            position = (volatility - low) / (high - low)
            data["volatility_percentile"] = round(min(1.0, max(0.0, position)), 4)

    change = _finite(inputs.get("rate_of_change"))
    if change is not None:
        facts.append(f"rate of change {change:+.2f}%")
        strength = change / (2 * _TREND_RATE_OF_CHANGE_PCT)
        data["trend_strength"] = round(min(1.0, max(-1.0, strength)), 4)
        price_action = _TREND_DIRECTION_TO_PRICE_ACTION.get(
            str(regime.trend_direction).lower()
        )
        if price_action is not None:
            data["price_action_character"] = price_action

    volume = _finite(inputs.get("volume_spike_ratio"))
    if volume is not None:
        facts.append(f"volume {volume:.2f}x baseline")

    if facts:
        data["signal_summary"] = (
            f"Position review on {symbol}: {regime.data_manager_regime} regime, "
            + ", ".join(facts)
        )
    return data


def _derive_signal_summary(
    payload: dict[str, Any], metadata: dict[str, Any]
) -> str | None:
    """Build a useful summary from the common producer contract fields.

    TA-bot publishes indicator metadata without prose, while realtime-strategies
    commonly publishes ``metadata.reasoning``.  The latter is preferred above;
    this fallback keeps the former from becoming a placeholder when its core
    signal fields are present.
    """
    strategy = (
        payload.get("strategy_id")
        or metadata.get("strategy_id")
        or payload.get("strategy")
        or payload.get("source")
    )
    action = payload.get("action") or payload.get("side") or payload.get("signal_type")
    symbol = payload.get("symbol")
    timeframe = payload.get("timeframe")
    confidence = payload.get("confidence")

    if not (strategy and action and symbol):
        return None

    details = [f"{str(strategy).replace('_', ' ')} {str(action).lower()} signal"]
    details.append(f"on {str(symbol).upper()}")
    if timeframe:
        details.append(f"({timeframe})")
    if isinstance(confidence, int | float) and not isinstance(confidence, bool):
        details.append(f"with {float(confidence):.0%} confidence")
    return " ".join(details)


DM_PERFORMANCE_COMPUTED_SOURCE = "data-manager-pnl-calculator"


def classify_strategy_history(raw: dict) -> str:
    """Classify the completeness and provenance of performance history.

    ``computed`` needs the win rate and the consecutive losses plus a basis for the win-rate change: a delta,
    or the window it was tested over. A delta of ``null`` with its ``win_rate_delta_window`` present means
    data-manager found no statistically significant change in the win rate (petrosa-data-manager#579), not
    that the history is missing. An older data-manager (no window key) with a null delta has too few closed
    trades for a delta at all, as before.
    """
    stats = raw.get("stats")
    if not isinstance(stats, dict):
        return "unavailable"

    required_fields = ("win_rate", "win_rate_delta", "consecutive_losses")
    window = stats.get("win_rate_delta_window")
    delta_basis = stats.get("win_rate_delta") is not None or (
        isinstance(window, int) and not isinstance(window, bool) and window >= 1
    )
    if (
        stats.get("win_rate") is not None
        and stats.get("consecutive_losses") is not None
        and delta_basis
    ):
        return "computed"

    metadata = raw.get("metadata")
    fills_replayed = (
        metadata.get("fills_replayed") if isinstance(metadata, dict) else None
    )
    if (
        isinstance(metadata, dict)
        and metadata.get("source") == DM_PERFORMANCE_COMPUTED_SOURCE
        and all(field in stats for field in required_fields)
        and isinstance(fills_replayed, int)
        and not isinstance(fills_replayed, bool)
        and fills_replayed >= 0
    ):
        return "insufficient_history"
    return "unavailable"


# #236: "Failed to fetch portfolio/risk: All connection attempts failed" is
# httpx.ConnectError — a fast TCP-level failure (connection refused / no
# route), not a slow read timeout. #199 already trimmed CIO_CONTEXT_FETCH
# _TIMEOUT_S specifically to stop retries-via-timeout from burning the
# decision window, so retrying here is deliberately scoped to *only* the
# fast connect-failure case, with a short capped backoff — a transient NATS
# / tradeengine network blip self-heals without adding meaningful latency to
# the decision path, while a persistent outage still falls back to the
# existing conservative defaults after retries are exhausted.
#
# petrosa-tradeengine#840: a tradeengine rollout (one replica, no surge) refuses connections for
# ~50-63 s (measured 2026-11-06), so the connect-failure retry is bounded by a time budget that
# covers that gap instead of ~0.75 s. Only ConnectError is retried (#199 still holds for timeouts),
# and tradeengine rejects signals older than its max_signal_age_seconds (300 s), which the budget
# stays well inside.
_PORTFOLIO_FETCH_MAX_RETRIES = int(os.getenv("CIO_PORTFOLIO_FETCH_RETRIES", "30"))
_PORTFOLIO_FETCH_RETRY_BACKOFF_S = float(
    os.getenv("CIO_PORTFOLIO_FETCH_RETRY_BACKOFF_S", "0.25")
)
#: Labelled fallback: the measured tradeengine rollout gap (50-63 s) plus margin.
_PORTFOLIO_CONNECT_RETRY_BUDGET_S = float(
    os.getenv("CIO_PORTFOLIO_CONNECT_RETRY_BUDGET_S", "75")
)
#: A connect retry this early is normal while tradeengine rolls out, so it is logged at INFO; a
#: retry that is still failing after it is a WARNING. Changes the log level only.
_PORTFOLIO_CONNECT_RETRY_QUIET_S = float(
    os.getenv("CIO_PORTFOLIO_CONNECT_RETRY_QUIET_S", "30")
)
_PORTFOLIO_FETCH_RETRY_BACKOFF_CAP_S = 5.0
#: Labelled fallback: tradeengine's default ``max_signal_age_seconds`` (a signal older than this is stale).
_SIGNAL_MAX_AGE_S = float(os.getenv("CIO_SIGNAL_MAX_AGE_S", "300"))
# Labelled fallback: evaluator verdicts older than five minutes are unknown.
_EVALUATOR_VERDICT_MAX_AGE_S = 300.0
_EVALUATOR_VERDICT_MAX_AGE_ENV = "CIO_EVALUATOR_VERDICT_MAX_AGE_S"
#: Labelled fallback: time kept for the rest of the decision (LLM, routing) after the /state fetch.
_DECISION_RESERVE_S = float(os.getenv("CIO_DECISION_RESERVE_S", "60"))
SIGNAL_FRESHNESS_DEADLINE = "signal_freshness_deadline"


def signal_age_seconds(
    payload: dict[str, Any], now: float | None = None
) -> float | None:
    """Age of the intent from its ``timestamp`` (ISO, epoch seconds or epoch ms); None if unknown."""
    raw = payload.get("timestamp")
    stamp: float | None = None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        stamp = float(raw) / 1000.0 if raw > 1e12 else float(raw)
    elif isinstance(raw, str) and raw:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        stamp = parsed.timestamp()
    if stamp is None:
        return None
    return (time.time() if now is None else now) - stamp


def freshness_budget_seconds(
    payload: dict[str, Any], now: float | None = None
) -> float | None:
    """Seconds the /state fetch may still spend before the signal would be stale; None if unknown."""
    age = signal_age_seconds(payload, now)
    if age is None:
        return None
    return max(0.0, _SIGNAL_MAX_AGE_S - _DECISION_RESERVE_S - age)


_monotonic = time.monotonic
_sleep = asyncio.sleep
_PORTFOLIO_STALE_MAX_S = float(os.getenv("CIO_PORTFOLIO_STALE_MAX_S", "120"))

_SIGNAL_STRENGTH_TO_TREND = {
    "weak": 0.25,
    "medium": 0.5,
    "strong": 0.75,
    "extreme": 0.95,
}

_SIGNAL_ACTION_TO_PRICE_ACTION = {
    "buy": "Bullish",
    "long": "Bullish",
    "sell": "Bearish",
    "short": "Bearish",
    "hold": "Neutral",
    "close": "Neutral",
}


def _report_budget_s() -> float:
    """The longest a decision waits for a cold data-manager report (``CIO_REPORT_FETCH_BUDGET_S``, default 2 s)."""
    try:
        value = float(os.environ["CIO_REPORT_FETCH_BUDGET_S"])
    except (KeyError, ValueError):
        return 2.0
    return value if value > 0 else 2.0


#: The cached data-manager reports: name -> (cache attribute, the payload of an empty cache entry). An entry is
#: ``(expires_at, *payload)``; the last good payload survives a failed refresh while it is young enough.
_REPORTS: dict[str, tuple[str, tuple[Any, ...]]] = {
    "slippage": ("_slippage_cache", ({},)),
    "risk_inputs": ("_risk_inputs_cache", (None,)),
    "rounds": ("_rounds_cache", ({}, None)),
}


#: The ``ContextGap.surface`` of a signal whose own stop tradeengine refused (petrosa-cio#395).
SIGNAL_STOP_SURFACE = "signal_stop"


def _stop_not_protective_detail(exc: Exception) -> str | None:
    """The detail of tradeengine's 422 ``stop_not_protective`` answer, or None for any other failure."""
    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code != 422:
        return None
    try:
        body = exc.response.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, dict) or detail.get("error") != "stop_not_protective":
        return None
    return (
        f"side={detail.get('side')} stop_loss={detail.get('stop_loss')} "
        f"reference_price={detail.get('reference_price')}"
    )


def _blocking_portfolio_defaults() -> tuple[
    PortfolioSummary, RiskLimits, dict[str, Any]
]:
    """Conservative portfolio/risk values that trip every risk gate (the fail-safe)."""
    return (
        PortfolioSummary(
            gross_exposure=1.0,
            same_asset_pct=1.0,
            open_positions_count=999,
        ),
        RiskLimits(
            max_drawdown_pct=0.0,
            max_orders_global=0,
            max_orders_per_symbol=0,
            max_position_size_usd=0.0,
        ),
        {
            "global_drawdown_pct": 1.0,
            "open_orders_global": 999,
            "available_capital_usd": 0.0,
        },
    )


class ContextBuilder:
    """
    Assembles the complete TriggerContext for a reasoning loop iteration.
    Orchestrates calls to external Petrosa microservices.
    """

    def __init__(
        self,
        data_manager_url: str,
        tradeengine_url: str,
        vector_client: VectorClientProtocol | None = None,
        evaluator_subscriber: Any | None = None,
        clock: Callable[[], float] | None = None,
        intent_subject: str | None = None,
        drawdown_lifecycle_store: Any | None = None,
    ):
        self.data_manager_url = data_manager_url
        self.tradeengine_url = tradeengine_url
        self.intent_subject = intent_subject or os.getenv(
            "NATS_TOPIC_INTENTS", "cio.intent.trading"
        )
        self.qa_shadow_fallback_enabled = os.getenv(
            "QA_SHADOW_MODE", "false"
        ).lower() == "true" and self.intent_subject.startswith("qa.")
        self.vector_client = vector_client
        self.drawdown_lifecycle_store = drawdown_lifecycle_store
        self._clock = clock or time.monotonic
        # Measured slippage per data-manager regime: (expires_at, {regime: (median_bp, count)})
        self._slippage_cache: tuple[float, dict[str, tuple[float, int]]] | None = None
        # data-manager's round report: (expires_at, {strategy: StrategyRounds}, PriorStrength)
        # data-manager's risk inputs: (expires_at, RiskInputs | None)
        self._risk_inputs_cache: tuple[float, RiskInputs | None] | None = None
        # strategy_id -> its probation loss budget in USD (the keep/kill job, petrosa-cio#299)
        self.probation_budget_provider: Callable[[str], float | None] | None = None
        self._rounds_cache: (
            tuple[float, dict[str, StrategyRounds], PriorStrength] | None
        ) = None
        # The report refreshes in flight, by name (petrosa-cio#312): a decision never waits for a data-manager
        # report longer than the budget, and one refresh serves every decision that needs it.
        self._refresh_tasks: dict[str, asyncio.Future[None]] = {}
        self._budget_missed: set[str] = set()
        # per report: when CIO fetched the last good one (self._clock) and when data-manager computed it
        self._report_meta: dict[str, tuple[float, datetime | None]] = {}
        self._report_failures: dict[str, int] = {}
        self._report_budget_s = _report_budget_s()
        self._portfolio_cache: dict[
            str, tuple[float, PortfolioSummary, RiskLimits, dict[str, Any]]
        ] = {}
        # P1.4-AC1 (#131): wired in by main.py at startup so the
        # PreDecisionContext bundle can read live evaluator verdicts
        # without coupling to NATS in this layer. ``None`` is the legacy
        # path — the bundle is then assembled with an empty verdicts
        # dict and downstream stories (122.2) handle the fallback.
        self.evaluator_subscriber = evaluator_subscriber
        # #199: previously hardcoded to 30s. Three concurrent 30s
        # ReadTimeouts (market/strategy_stats/strategy_defaults, the
        # CONTEXT_FETCH_TIMEOUT_STORM pattern) burn most of the decision
        # window before the fallback defaults even kick in. Reduced
        # default to 10s — data-manager's steady-state p99 is well under
        # that; env-overridable so a slow-cluster deploy can raise it
        # back without a code change.
        timeout_s = float(os.getenv("CIO_CONTEXT_FETCH_TIMEOUT_S", "10.0"))
        self.client = httpx.AsyncClient(
            timeout=timeout_s,
            headers=internal_headers(),
            transport=ReadRetryTransport(),
        )

    async def build(
        self,
        correlation_id: str,
        source_subject: str,
        trigger_type: TriggerType,
        payload: dict[str, Any],
        decision_id: str | None = None,
    ) -> TriggerContext:
        """
        Assembles a full TriggerContext.

        Orchestration Logic:
        1. Fetch Regime, Portfolio/Risk, and Strategy data in parallel.
        2. If trigger is COLD, fetch historical context from Vector DB.
        3. Combine into TriggerContext.
        """
        logger.info(
            "Building trigger context",
            extra={
                "correlation_id": correlation_id,
                "trigger_type": trigger_type.value,
            },
        )
        symbol = payload.get("symbol", "BTCUSDT")
        # A position review reads the regime of its own market. Everything else keeps using ``symbol``, so the
        # portfolio and risk inputs of a review are unchanged.
        review_symbol = payload.get(REVIEW_SYMBOL_KEY)
        # petrosa-cio#212: the raw payload value may be a human display name
        # ("Spread Liquidity Monitor" instead of "spread_liquidity") — the
        # routing path already normalizes via the same resolver
        # (router.py:_resolve_routing_strategy_id / TargetServiceResolver),
        # but this context path previously used the raw value verbatim for
        # every downstream fetch key and URL (_fetch_strategy_data,
        # vector_client.query, and /analysis/performance/{strategy_id} in
        # _fetch_strategy_stats). A display-name id there is a guaranteed
        # data-manager URL miss -> empty stats -> pause_strategy bias.
        strategy_id = TargetServiceResolver.canonicalize(
            payload.get("strategy_id", "unknown")
        )

        # 1. Parallelize independent fetches to reduce total latency (max vs sum)
        # P1.4-AC2 (#132): per-build gap collector — passed to fetches so they
        # can record "this surface fell back to safe defaults" events without
        # changing their existing return types (tests still mock _fetch_*
        # directly). Same per-build availability map keys are read by
        # assemble_pre_decision_context to set the *_available flags.
        gaps: list[ContextGap] = []
        availability: dict[str, bool] = {
            "market": True,
            "portfolio": True,
            "evaluators": True,
            "characterization": True,
            "market_signals": True,
        }
        provenance: dict[str, str | bool] = {}
        fetch_tasks = [
            self._fetch_regime(
                review_symbol or symbol,
                correlation_id,
                gaps=gaps,
                availability=availability,
            ),
            self._fetch_portfolio_and_risk(
                symbol,
                correlation_id,
                side=(
                    "LONG"
                    if payload.get("action") in ("buy", "BUY", "long", "LONG")
                    else "SHORT"
                    if payload.get("action") in ("sell", "SELL", "short", "SHORT")
                    else None
                ),
                stop_loss=payload.get("stop_loss"),
                stop_loss_pct=payload.get("stop_loss_pct"),
                reference_price=payload.get("entry_price")
                or payload.get("current_price"),
                timeframe=payload.get("timeframe"),
                strategy_id=strategy_id,
                gaps=gaps,
                availability=availability,
                freshness_budget_s=freshness_budget_seconds(payload),
                provenance=provenance,
            ),
            self._fetch_strategy_data(strategy_id, correlation_id, gaps=gaps),
        ]

        # 2. Add Vector retrieval if COLD path
        vector_task = None
        if trigger_type in COLD_TRIGGERS and self.vector_client:
            logger.info(
                "COLD trigger detected; adding historical context task",
                extra={"correlation_id": correlation_id, "strategy_id": strategy_id},
            )
            vector_task = self.vector_client.query(strategy_id)
            fetch_tasks.append(vector_task)

        # 3. Synchronize all gathers
        results = await asyncio.gather(*fetch_tasks)

        regime = results[0]
        self._note_regime_unavailable(regime, gaps)
        portfolio, risk, env_stats = results[1]
        stats, defaults = results[2]
        historical_context = results[3] if vector_task else None
        context_mode = provenance.get("context_mode")
        execution_service_contacted = provenance.get("execution_service_contacted")

        commission = self._commission_from(env_stats.get("commission"))
        persisted_lifecycle = await self._load_drawdown_lifecycle()
        drawdown_state = self._drawdown_from(
            self._merge_drawdown_lifecycle(
                env_stats.get("drawdown"), persisted_lifecycle
            )
        )
        slippage, (prior_strength, strategy_rounds), risk_inputs = await asyncio.gather(
            self._fetch_slippage(regime, correlation_id),
            self._fetch_rounds(strategy_id, correlation_id),
            self._fetch_risk_inputs(correlation_id),
        )

        # AC2 (#197): a single upstream outage (data-manager unreachable/slow)
        # commonly times out regime + strategy_stats + strategy_defaults
        # concurrently, since all three hit the same host under the same
        # asyncio.gather(). Detect that pattern from the per-surface gaps
        # recorded by the individual _fetch_* methods and emit ONE
        # correlated summary line — instead of forcing an operator to piece
        # together three separate per-surface log lines — while the
        # individual WARNING lines (AC1/AC3) remain for per-surface detail.
        self._log_timeout_storm_if_concurrent(gaps, correlation_id)

        # Assemble TriggerContext
        # Pass decision_id only when provided; TriggerContext.default_factory generates one otherwise
        extra = {"decision_id": decision_id} if decision_id is not None else {}

        # P1.5-AC3 (#137) / #174 — surface the strategy's configured leverage
        # (fetched from data-manager's strategy config, `defaults.leverage`)
        # as `recommended_leverage` so `arbitrate_leverage` exercises its
        # primary accept/override branches instead of permanently falling
        # back to the operator-max-only path. `strategy_leverage_envelope`
        # is left None until petrosa-data-manager#179 ships the per-strategy
        # characterization-derived envelope field.
        recommended_leverage: int | None = None
        if defaults.leverage is not None and defaults.leverage >= 1:
            recommended_leverage = int(round(defaults.leverage))

        signal_source = payload
        if review_symbol and "market_data" not in payload:
            signal_source = {
                **payload,
                "market_data": review_market_data(review_symbol, regime),
            }
        market_signals = self._build_market_signals(
            signal_source, correlation_id, gaps=gaps
        )
        availability["market_signals"] = not market_signals.is_placeholder
        self._record_level_gaps(
            defaults,
            payload,
            market_signals.current_price,
            gaps,
            correlation_id=correlation_id,
            strategy_id=strategy_id,
        )

        # P1.4-AC1 (#131) — assemble the structured PreDecisionContext
        # bundle from the components already fetched above plus the
        # evaluator-subscriber snapshot + a characterization-ref fetch.
        # P1.4-AC2 (#132) — pass the accumulated gap collector + availability
        # map so the bundle carries per-surface flags and an audit-trail-ready
        # gaps list.
        strategy_revision_id = payload.get("strategy_revision_id")
        pre_decision_context = await self.assemble_pre_decision_context(
            correlation_id=correlation_id,
            regime=regime,
            market_signals=market_signals,
            portfolio=portfolio,
            env_stats=env_stats,
            strategy_id=strategy_id,
            strategy_revision_id=strategy_revision_id,
            gaps=gaps,
            availability=availability,
            symbol=symbol,
        )

        return TriggerContext(
            correlation_id=correlation_id,
            source_subject=source_subject,
            **extra,
            trigger_type=trigger_type,
            trigger_payload=payload,
            regime=regime,
            volatility_level=regime.volatility_level,
            market_signals=market_signals,
            strategy_id=strategy_id,
            strategy_revision_id=strategy_revision_id,
            strategy_stats=stats,
            strategy_defaults=defaults,
            recommended_leverage=recommended_leverage,
            global_drawdown_pct=env_stats.get("global_drawdown_pct", 0.0),
            open_orders_global=env_stats.get("open_orders_global", 0),
            open_orders_symbol=env_stats.get("open_orders_symbol", 0),
            available_capital_usd=env_stats.get("available_capital_usd", 0.0),
            portfolio=portfolio,
            risk_limits=risk,
            context_mode=context_mode,
            execution_service_contacted=execution_service_contacted,
            commission=commission,
            slippage=slippage,
            prior_strength=prior_strength,
            drawdown_state=drawdown_state,
            probation_budget_usd=self._probation_budget(strategy_id),
            risk_inputs=risk_inputs,
            strategy_rounds=strategy_rounds,
            historical_context=historical_context,
            pre_decision_context=pre_decision_context,
        )

    @staticmethod
    def _commission_from(raw: Any) -> CommissionRates | None:
        """tradeengine's ``/state`` commission block, or None when absent or malformed."""
        if not isinstance(raw, dict):
            return None
        try:
            return CommissionRates(**raw)
        except Exception:
            return None

    async def _ensure_report(
        self, name: str, refresh: Any, correlation_id: str
    ) -> None:
        """Make the report available (see ``_ensure_report_cached``), never serving one older than the bound:
        checked before and after, because a refresh that just finished may carry a computation time that is old."""
        try:
            await self._ensure_report_cached(name, refresh, correlation_id)
        finally:
            self._drop_report_if_too_old(name)

    async def _ensure_report_cached(
        self, name: str, refresh: Any, correlation_id: str
    ) -> None:
        """Make sure the ``name`` report is cached, without ever holding a decision for long (#312).

        Fresh: nothing to do. Stale: serve it and refresh in the background. Cold: start (or join) the one
        refresh in flight and wait for it at most the budget; past it the decision goes on with the labelled
        fallbacks (the cache fills when the refresh ends). A budget already missed with the refresh still in
        flight is not waited for again.
        """
        self._drop_report_if_too_old(name)
        cache = getattr(self, f"_{name}_cache")
        age = self._report_age(name)
        if age is not None:
            REPORT_AGE.record(age, {"report": name})
        if cache is not None and self._clock() < cache[0]:
            return
        task = self._refresh_tasks.get(name)
        if task is None or task.done():
            task = asyncio.ensure_future(refresh(correlation_id))
            self._refresh_tasks[name] = task
            self._budget_missed.discard(name)

            def _done(finished: asyncio.Future[None], key: str = name) -> None:
                self._budget_missed.discard(key)
                if not finished.cancelled() and finished.exception() is not None:
                    logger.warning(
                        "REPORT_REFRESH_FAILED report=%s: %s", key, finished.exception()
                    )

            task.add_done_callback(_done)
        if cache is not None or name in self._budget_missed:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=self._report_budget_s)
        except TimeoutError:
            self._budget_missed.add(name)
            logger.warning(
                "REPORT_FETCH_BUDGET_EXCEEDED report=%s budget_s=%.1f: the decision goes on with the "
                "labelled fallbacks",
                name,
                self._report_budget_s,
                extra={"correlation_id": correlation_id},
            )
        except (
            Exception
        ):  # the refresh logs its own failure and caches the empty result
            pass

    def _report_age(self, name: str) -> float | None:
        """The age of the last good ``name`` report (None without one): measured from the time data-manager
        computed it when it says so, never less than the time since CIO fetched it."""
        meta = self._report_meta.get(name)
        if meta is None:
            return None
        fetched_at, computed_at = meta
        return report_age_seconds(
            since_fetch=self._clock() - fetched_at, computed_at=computed_at
        )

    def _drop_report_if_too_old(self, name: str) -> None:
        age = self._report_age(name)
        if age is None or age <= report_max_age_seconds():
            return
        attr, empty = _REPORTS[name]
        current = getattr(self, attr)
        self._report_meta.pop(name, None)
        if current is not None and current[1:] != empty:
            logger.warning(
                "REPORT_TOO_OLD report=%s age_s=%.0f max_age_s=%.0f: back to the labelled fallbacks",
                name,
                age,
                report_max_age_seconds(),
            )
            setattr(self, attr, (current[0], *empty))

    def _commit_report(self, name: str, payload: tuple[Any, ...], body: Any) -> None:
        """A successful refresh: cache it for an hour and remember when it was fetched and computed."""
        attr, _ = _REPORTS[name]
        now = self._clock()
        setattr(self, attr, (now + 3600.0, *payload))
        self._report_meta[name] = (now, computed_at_of(body))
        self._report_failures[name] = 0
        REPORT_REFRESH.add(1, {"report": name, "outcome": "ok"})

    def _fail_report(
        self, name: str, label: str, exc: Exception, correlation_id: str
    ) -> None:
        """A failed refresh keeps the last good report while it is young enough (else the empty one) and retries
        after a growing delay (60 s, 2 min, ... 15 min)."""
        failures = self._report_failures.get(name, 0) + 1
        self._report_failures[name] = failures
        delay = backoff_seconds(failures)
        attr, empty = _REPORTS[name]
        current = getattr(self, attr)
        age = self._report_age(name)
        keep = (
            current is not None
            and current[1:] != empty
            and age is not None
            and age <= report_max_age_seconds()
        )
        if not keep:
            self._report_meta.pop(name, None)
        payload = current[1:] if keep else empty
        setattr(self, attr, (self._clock() + delay, *payload))
        REPORT_REFRESH.add(1, {"report": name, "outcome": "failed"})
        logger.warning(
            "%s: exc_type=%s %s; %s, next attempt in %.0fs",
            label,
            type(exc).__name__,
            exc,
            f"the last good report (age {age:.0f}s) is kept"
            if keep and age is not None
            else "the labelled fallbacks are used",
            delay,
            extra={"correlation_id": correlation_id},
        )

    def warm_reports(self) -> None:
        """Start the report refreshes now (at startup), so the first decision finds them cached or in flight.
        Needs the running loop; never waits."""
        for name, refresh in (
            ("slippage", self._refresh_slippage),
            ("rounds", self._refresh_rounds),
            ("risk_inputs", self._refresh_risk_inputs),
        ):
            task = self._refresh_tasks.get(name)
            if task is None or task.done():
                self._refresh_tasks[name] = asyncio.ensure_future(refresh("startup"))

    async def _refresh_slippage(self, correlation_id: str) -> None:
        """Read the slippage report in the background and cache it for an hour; a failure keeps the last good one."""
        try:
            response = await self.client.get(
                f"{self.data_manager_url}/analysis/slippage-by-regime?window_days=30",
                timeout=report_fetch_timeout_seconds(),
            )
            response.raise_for_status()
            body = response.json()
            table: dict[str, tuple[float, int]] = {}
            for name, stats in (body.get("by_regime") or {}).items():
                table[str(name)] = (float(stats["median_bp"]), int(stats["count"]))
            overall = body.get("overall")
            if isinstance(overall, dict):
                table[_POOLED_KEY] = (
                    float(overall["median_bp"]),
                    int(overall["count"]),
                )
        except Exception as exc:
            self._fail_report("slippage", "SLIPPAGE_FETCH_FAILED", exc, correlation_id)
            return
        self._commit_report("slippage", (table,), body)

    async def _fetch_slippage(
        self, regime: RegimeResult, correlation_id: str
    ) -> SlippageEstimate | None:
        """Measured slippage (bp per fill) from data-manager (#535): the regime in force and the pooled
        all-regime median, the first two steps of the fallback chain.

        The report is cached for an hour (a failed read for a minute); None when the regime is not a
        data-manager one or the report could not be read.
        """
        key = regime.data_manager_regime
        if not key:
            return None
        await self._ensure_report("slippage", self._refresh_slippage, correlation_id)
        if self._slippage_cache is None:
            return None
        table = self._slippage_cache[1]
        if not table:
            return None
        median, count = table.get(key, (None, 0))
        pooled_median, pooled_count = table.get(_POOLED_KEY, (None, 0))
        return SlippageEstimate(
            regime=key,
            median_bp=median,
            count=count,
            pooled_median_bp=pooled_median,
            pooled_count=pooled_count,
        )

    @staticmethod
    def _note_regime_unavailable(regime: RegimeResult, gaps: list[ContextGap]) -> None:
        """A low-confidence or stale regime is unavailable (decisions 22 and 3 of petrosa_k8s#1239): record why.

        A gap with a reason, not a failed surface: the regime data exists, the policy does not trust it, so the
        order goes at probe size only (petrosa-cio#294).
        """
        from cio.core.regime_policy import regime_availability

        state = regime_availability(regime)
        if not state.available and state.reason is not None:
            gaps.append(
                ContextGap(
                    surface="market",
                    reason=f"{state.reason}: confidence={state.confidence} "
                    f"value={state.confidence_value} "
                    f"min_confidence={state.min_confidence}({state.min_confidence_source}) "
                    f"age_s={state.age_seconds} "
                    f"stale_after_s={state.stale_after_seconds:.0f}({state.stale_after_source})",
                )
            )

    def _probation_budget(self, strategy_id: str) -> float | None:
        """The strategy's probation loss budget (USD), when the keep/kill job has one."""
        if self.probation_budget_provider is None:
            return None
        try:
            return self.probation_budget_provider(strategy_id)
        except Exception:
            return None

    async def risk_snapshot(
        self, symbol: str = "BTCUSDT"
    ) -> tuple[float | None, float | None]:
        """(equity in USD, the drawdown reduce-step as a fraction of equity), for the keep/kill job.

        The reduce-step is the one of rule 5 (``evaluate_drawdown``): derived from the portfolio's sigma, or
        the labelled 3% fallback.
        """
        from cio.core.drawdown import evaluate_drawdown

        portfolio, _risk, env_stats = await self._fetch_portfolio_and_risk(
            symbol, "keep-kill"
        )
        equity = env_stats.get("equity") or env_stats.get("available_capital_usd")
        decision = evaluate_drawdown(
            self._drawdown_from(env_stats.get("drawdown")),
            await self._fetch_risk_inputs("keep-kill"),
            portfolio.net_notional_by_symbol,
        )
        return (
            float(equity) if equity else None,
            decision.reduce_threshold,
        )

    async def _load_drawdown_lifecycle(self) -> dict[str, float | None] | None:
        if self.drawdown_lifecycle_store is None:
            return None
        try:
            loaded = await self.drawdown_lifecycle_store.load()
        except Exception as exc:
            latch_entries("lifecycle_load_failed")
            logger.error(
                "DRAWDOWN_LIFECYCLE_LOAD_FAILED exc_type=%s; new entries blocked until the "
                "stored state loads",
                type(exc).__name__,
            )
            return None
        release_entries("lifecycle_load_failed")
        return loaded

    @staticmethod
    def _merge_drawdown_lifecycle(
        raw: Any, persisted: dict[str, float | None] | None
    ) -> Any:
        if persisted is None or not isinstance(raw, dict):
            return raw
        return {**raw, **persisted}

    @staticmethod
    def _drawdown_from(raw: Any) -> DrawdownState | None:
        """tradeengine's ``/state`` drawdown block; ``from_peak_pct`` is a fraction despite its name."""
        if not isinstance(raw, dict):
            return None
        try:
            return DrawdownState(
                from_peak=raw.get("from_peak_pct"),
                equity_now=raw.get("equity_now"),
                equity_peak=raw.get("equity_peak"),
                peak_at=raw.get("peak_at"),
                net_notional_ratio=raw.get("net_notional_ratio"),
                as_of=raw.get("as_of"),
                halt_started_at=raw.get("halt_started_at")
                or raw.get("drawdown_halt_started_at"),
                resumed_drawdown=raw.get("resumed_drawdown"),
                resume_threshold=raw.get("resume_threshold"),
            )
        except Exception:
            return None

    async def _fetch_risk_inputs(self, correlation_id: str) -> RiskInputs | None:
        """data-manager's risk inputs (petrosa-data-manager#538), cached for an hour (a failure for a minute).

        Only sufficient items are kept: a pair's daily sigma, a pair-correlation and the equity-curve sigma.
        """
        await self._ensure_report(
            "risk_inputs", self._refresh_risk_inputs, correlation_id
        )
        if self._risk_inputs_cache is None:
            return None
        return self._risk_inputs_cache[1]

    async def _refresh_risk_inputs(self, correlation_id: str) -> None:
        """Read the risk inputs in the background and cache them for an hour; a failure keeps the last good ones."""
        try:
            response = await self.client.get(
                f"{self.data_manager_url}/api/v1/risk/inputs",
                timeout=report_fetch_timeout_seconds(),
            )
            response.raise_for_status()
            body = response.json()
            sigmas: dict[str, float] = {}
            for symbol, item in (body.get("symbols") or {}).items():
                best = (item or {}).get("sigma_daily_best") or {}
                if best.get("sufficient") and best.get("value"):
                    sigmas[str(symbol)] = float(best["value"])
            corr = body.get("correlation") or {}
            matrix = corr.get("matrix") or {}
            ok = corr.get("sufficient") or {}
            correlation = {
                a: {
                    b: (v if (ok.get(a) or {}).get(b) else None)
                    for b, v in (row or {}).items()
                }
                for a, row in matrix.items()
            }
            equity = body.get("equity") or {}
            params = body.get("params") or {}
            inputs = RiskInputs(
                sigma_daily=sigmas,
                correlation=correlation,
                equity_sigma=equity.get("sigma_daily"),
                equity_sufficient=bool(equity.get("sufficient")),
                equity_window_days=(
                    equity.get("window_days")
                    or equity.get("horizon_days")
                    or params.get("window_days")
                ),
                daily_sigma_horizon_days=(
                    equity.get("daily_sigma_horizon_days")
                    or equity.get("sigma_horizon_days")
                    or params.get("daily_sigma_horizon_days")
                    or params.get("sigma_horizon_days")
                    or 1.0
                ),
            )
        except Exception as exc:
            self._fail_report(
                "risk_inputs", "RISK_INPUTS_FETCH_FAILED", exc, correlation_id
            )
            return
        self._commit_report("risk_inputs", (inputs,), body)

    async def _refresh_rounds(self, correlation_id: str) -> None:
        """Read the round report and cache it for an hour (a failed read for a minute)."""
        table: dict[str, StrategyRounds] = {}
        prior: PriorStrength | None = None
        try:
            response = await self.client.get(
                f"{self.data_manager_url}/analysis/rounds?window_days=30",
                timeout=report_fetch_timeout_seconds(),
            )
            response.raise_for_status()
            body = response.json()
            for name, stats in (body.get("strategies") or {}).items():
                table[str(name)] = StrategyRounds(
                    fills=int(stats.get("fills") or 0),
                    closed_rounds=int(stats.get("closed_rounds") or 0),
                    open_rounds=int(stats.get("open_rounds") or 0),
                    wins=int(stats.get("wins") or 0),
                    losses=int(stats.get("losses") or 0),
                    closed_round_rate_per_day=stats.get("closed_round_rate_per_day"),
                    median_holding_seconds=stats.get("median_holding_seconds"),
                    first_fill_at=stats.get("first_fill_at"),
                    last_closed_at=stats.get("last_closed_at"),
                    oldest_open_round_opened_at=stats.get(
                        "oldest_open_round_opened_at"
                    ),
                )
            from cio.core.net_ev import estimate_prior_strength

            prior = estimate_prior_strength(
                [(r.wins, r.wins + r.losses) for r in table.values()]
            )
        except Exception as exc:
            self._fail_report("rounds", "ROUNDS_FETCH_FAILED", exc, correlation_id)
            return
        self._commit_report("rounds", (table, prior), body)

    async def _fetch_rounds(
        self, strategy_id: str, correlation_id: str
    ) -> tuple[PriorStrength | None, StrategyRounds | None]:
        """The prior strength k and this strategy's closed-round statistics, from data-manager's round
        report (petrosa-data-manager#537), cached for an hour (a failed read for a minute).

        k is estimated across all strategies once enough of them have closed rounds, else the labelled
        fallback of 30. Both are None when the report cannot be read: the gate then uses its own fallbacks.
        """
        await self._ensure_report("rounds", self._refresh_rounds, correlation_id)
        if self._rounds_cache is None:
            return None, None
        _, table, prior = self._rounds_cache
        return prior, table.get(strategy_id)

    def _build_market_signals(
        self,
        payload: dict[str, Any],
        correlation_id: str,
        gaps: list[ContextGap] | None = None,
    ) -> MarketSignals:
        """Build the prompt-facing profile from the explicit market-data boundary.

        Signal metadata remains in the trigger payload for audit and routing,
        but it must not become market context for a later decision cycle.
        Missing market-data fields remain explicit through degraded fields,
        context gaps, and a warning rather than silently using signal values.
        """
        market_data = payload.get("market_data")
        if "market_data" in payload and not isinstance(market_data, dict):
            market_data = {}
        elif "market_data" not in payload:
            market_data = payload
        payload = market_data
        metadata: dict[str, Any] = {}

        signal_summary = payload.get("signal_summary")
        if not signal_summary:
            signal_summary = metadata.get("signal_summary")
        if not signal_summary:
            signal_summary = metadata.get("summary")
        # RTS/ta-bot producers that carry no explicit summary field describe the
        # signal in prose under metadata.reasoning (e.g. the iceberg detector's
        # "Large hidden seller detected at ..."). Derive the profile summary from
        # that so a live signal is not reported as a degraded summary field.
        if not signal_summary:
            signal_summary = payload.get("reasoning")
        if not signal_summary:
            signal_summary = metadata.get("reasoning")
        if not signal_summary:
            signal_summary = metadata.get("reason")
        if not signal_summary:
            signal_summary = _derive_signal_summary(payload, metadata)
        has_summary = bool(signal_summary)
        if not has_summary:
            signal_summary = _DEFAULT_SIGNAL_SUMMARY

        volatility_percentile: float | None = payload.get("volatility_percentile")
        if volatility_percentile is None:
            volatility_percentile = metadata.get("volatility_percentile")
        has_volatility = volatility_percentile is not None
        if not has_volatility:
            confidence = payload.get("confidence")
            if isinstance(confidence, int | float) and 0 < confidence <= 1:
                volatility_percentile = round(float(confidence), 4)
                has_volatility = True
        if volatility_percentile is None:
            volatility_percentile = _DEFAULT_VOLATILITY_PERCENTILE

        trend_strength: float | None = payload.get("trend_strength")
        if trend_strength is None:
            trend_strength = metadata.get("trend_strength")
        has_trend = trend_strength is not None
        if not has_trend:
            strength_key = payload.get("strength")
            if strength_key is None:
                strength_key = metadata.get("strength")
            if strength_key is not None:
                trend_strength = _SIGNAL_STRENGTH_TO_TREND.get(
                    str(strength_key).lower()
                )
                has_trend = trend_strength is not None
        if trend_strength is None:
            trend_strength = _DEFAULT_TREND_STRENGTH

        price_action_character: str | None = payload.get("price_action_character")
        if not price_action_character:
            price_action_character = metadata.get("price_action_character")
        if not price_action_character:
            price_action_character = metadata.get("price_action")
        has_price_action = bool(price_action_character)
        if not has_price_action:
            action_key = (
                payload.get("action")
                or payload.get("side")
                or payload.get("signal_type")
            )
            if action_key is not None:
                price_action_character = _SIGNAL_ACTION_TO_PRICE_ACTION.get(
                    str(action_key).lower()
                )
                has_price_action = price_action_character is not None
        if price_action_character is None:
            price_action_character = _DEFAULT_PRICE_ACTION

        degraded_fields = [
            field
            for field, present in (
                ("signal_summary", has_summary),
                ("volatility_percentile", has_volatility),
                ("trend_strength", has_trend),
                ("price_action_character", has_price_action),
            )
            if not present
        ]

        if degraded_fields:
            logger.warning(
                "MARKET_SIGNALS_PLACEHOLDER_FIELDS: %s",
                ",".join(degraded_fields),
                extra={
                    "correlation_id": correlation_id,
                    "surface": "market_signals",
                    "degraded_fields": degraded_fields,
                },
            )
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="market_signals",
                        reason="placeholder_fields: " + ",".join(degraded_fields),
                    )
                )

        return MarketSignals(
            signal_summary=signal_summary,
            current_price=float(
                payload.get("current_price") or payload.get("price") or 0.0
            ),
            volatility_percentile=float(volatility_percentile),
            trend_strength=float(trend_strength),
            price_action_character=price_action_character,
            degraded_fields=sorted(degraded_fields),
            is_placeholder=bool(degraded_fields),
        )

    async def assemble_pre_decision_context(
        self,
        *,
        correlation_id: str,
        regime: RegimeResult,
        market_signals: MarketSignals,
        portfolio: PortfolioSummary,
        env_stats: dict[str, Any],
        strategy_id: str,
        strategy_revision_id: str | None,
        gaps: list[ContextGap] | None = None,
        availability: dict[str, bool] | None = None,
        symbol: str | None = None,
    ) -> PreDecisionContext:
        """P1.4-AC1 / FR55-FR58 (#131) — assemble the typed PreDecisionContext.

        Reuses subsystem fetches already issued during ``build()`` so the
        bundle does not lengthen the cold path; the only extra call is the
        characterization-ref probe, which is bounded by a short timeout
        and degrades to ``characterization=None`` on any failure (the
        stale-gate at orchestrator.py still owns refusal semantics; this
        method only *observes* what is on record).

        P1.4-AC2 (#132) — when ``gaps``/``availability`` are provided by
        ``build()`` they carry the per-surface state captured during the
        upstream fetches; this method only ADDS to them (it does not reset
        them). When called directly by tests/orchestration on the
        already-fetched path, the caller may supply ``availability=None``
        to keep all surfaces flagged ``True`` and only record evaluator/
        characterization gaps detected here.

        ``symbol`` (#193) is the trigger's symbol, threaded through to
        :meth:`_collect_evaluator_verdicts` so a verdict the publisher
        scoped to a *different* symbol does not bias this signal's LLM
        context. ``None`` (the default, matching every pre-#193 caller)
        keeps the conservative legacy behavior — every unhealthy verdict
        is shown regardless of scope.
        """
        market_state = MarketState(
            regime=regime.regime,
            regime_confidence=regime.regime_confidence,
            volatility_level=regime.volatility_level,
            current_price=market_signals.current_price,
            primary_signal=regime.primary_signal,
        )
        portfolio_state = PortfolioState(
            gross_exposure=portfolio.gross_exposure,
            same_asset_pct=portfolio.same_asset_pct,
            open_positions_count=portfolio.open_positions_count,
            global_drawdown_pct=env_stats.get("global_drawdown_pct", 0.0),
            available_capital_usd=env_stats.get("available_capital_usd", 0.0),
            open_orders_global=env_stats.get("open_orders_global", 0),
            open_orders_symbol=env_stats.get("open_orders_symbol", 0),
        )

        local_gaps: list[ContextGap] = gaps if gaps is not None else []
        evaluator_verdicts = self._collect_evaluator_verdicts(
            gaps=local_gaps, symbol=symbol
        )
        characterization = await self._fetch_characterization_ref(
            strategy_id=strategy_id,
            strategy_revision_id=strategy_revision_id,
            correlation_id=correlation_id,
            gaps=local_gaps,
        )

        # AC2.a — flag synthesis: when the caller did not pass an availability
        # map, default each surface to True and only flip on evidence of a gap
        # surfaced from this method's local fetches (subscriber missing,
        # characterization 404).
        avail = (
            dict(availability)
            if availability is not None
            else {
                "market": True,
                "portfolio": True,
                "evaluators": True,
                "characterization": True,
                "market_signals": True,
            }
        )

        # Evaluators are unavailable when no subscriber is wired OR snapshot
        # raised (the gap collector captured the reason). Empty verdicts with
        # a wired subscriber is *not* a gap — that's the steady-state "no
        # subsystem reported yet".
        if self.evaluator_subscriber is None or any(
            g.surface == "evaluators" for g in local_gaps
        ):
            avail["evaluators"] = False

        # Characterization is unavailable only when the caller supplied a
        # revision id AND the fetch did not surface a ref. The legacy
        # "no revision id" path keeps available=True with characterization=None,
        # which mirrors AC1's contract.
        if strategy_revision_id and characterization is None:
            avail["characterization"] = False

        return PreDecisionContext(
            market_state=market_state,
            portfolio_state=portfolio_state,
            evaluator_verdicts=evaluator_verdicts,
            characterization=characterization,
            market_state_available=avail.get("market", True),
            portfolio_state_available=avail.get("portfolio", True),
            evaluator_verdicts_available=avail.get("evaluators", True),
            characterization_available=avail.get("characterization", True),
            market_signals_available=avail.get("market_signals", True),
            gaps=list(local_gaps),
        )

    def _collect_evaluator_verdicts(
        self,
        gaps: list[ContextGap] | None = None,
        symbol: str | None = None,
    ) -> dict[str, EvaluatorVerdict]:
        """FR57 — project the evaluator subscriber's snapshot into a typed dict.

        Tolerates the legacy "no subscriber wired" case by returning an
        empty dict. The subscriber's snapshot shape is documented at
        ``EvaluatorSubscriber.snapshot``.

        P1.4-AC2 (#132): when the subscriber is missing or ``snapshot()``
        raises, append a ``ContextGap(surface='evaluators')`` to ``gaps`` so
        the bundle's availability flag is flipped and the FR12 audit-trail
        consumer can persist the event.

        Blast-radius scoping (#193): when an entry carries a ``scope``
        (``{"symbols": [...]}``) that does NOT include ``symbol``, the
        verdict is excluded from this signal's context — a fault the
        publisher isolated to another symbol should not bias this
        signal's LLM prompt toward ``pause_strategy``/``skip``, mirroring
        the same narrowing ``SignalArbiter.check`` applies to the hard
        gate. Unscoped verdicts (``scope is None``, the default every
        current publisher emits) and ``symbol=None`` callers keep the
        legacy behavior of always surfacing the verdict.
        """
        sub = self.evaluator_subscriber
        if sub is None:
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="evaluators",
                        reason="subscriber_not_wired",
                    )
                )
            return {}
        try:
            snap = sub.snapshot()
        except Exception as exc:  # noqa: BLE001 — degrade rather than crash assembly
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="evaluators",
                        reason=f"snapshot_error: {exc}",
                    )
                )
            return {}
        out: dict[str, EvaluatorVerdict] = {}
        try:
            max_age_s = float(
                os.getenv(
                    _EVALUATOR_VERDICT_MAX_AGE_ENV, str(_EVALUATOR_VERDICT_MAX_AGE_S)
                )
            )
        except ValueError:
            max_age_s = _EVALUATOR_VERDICT_MAX_AGE_S
        if max_age_s <= 0:
            max_age_s = _EVALUATOR_VERDICT_MAX_AGE_S
        now = datetime.now(UTC)
        for entry in snap.get("verdicts", []) or []:
            subsystem = entry.get("subsystem")
            verdict = entry.get("verdict")
            if not subsystem or not verdict:
                continue
            observed_raw = entry.get("observed_at")
            try:
                observed_at = (
                    datetime.fromisoformat(observed_raw)
                    if isinstance(observed_raw, str)
                    else now
                )
                if observed_at.tzinfo is None:
                    observed_at = observed_at.replace(tzinfo=UTC)
            except ValueError:
                observed_at = now
            # AC3 (cio#169): Exclude CIO's own health from the LLM decision surface.
            # CIOHealthEvaluator emits evaluator.cio.verdict which the EvaluatorSubscriber
            # picks up and feeds back into context. A self-unhealthy verdict causes the LLM
            # to pause strategies on every signal — a circular self-assessment bias.
            # Pod liveness/readiness owns CIO health recovery, not per-signal decisions.
            if subsystem == "cio":
                logger.debug(
                    "EVALUATOR_VERDICT_FILTERED: cio self-health excluded from LLM context"
                )
                continue
            age_s = max(0.0, (now - observed_at).total_seconds())
            if isinstance(observed_raw, str) and age_s > max_age_s:
                verdict = "unknown"
                reason = f"stale evaluator verdict (age_s={age_s:.0f}, max_age_s={max_age_s:.0f})"
            else:
                reason = entry.get("reason") or ""
            override = entry.get("override")
            if override in {"healthy", "unhealthy", "unknown"}:
                reason = (
                    f"overridden to {override}: {reason}"
                    if reason
                    else f"overridden to {override}"
                )
                verdict = override
            informational = (
                subsystem not in PAUSE_GUARD_SUBSYSTEMS
                or _PAUSE_GUARD_POLICY.get(subsystem) == "lax"
                or verdict == "unknown"
            )
            scope = entry.get("scope")
            # #193: a verdict scoped to symbols that do NOT include this
            # trigger's symbol is not relevant to this decision — exclude
            # it so the LLM prompt isn't biased toward pause_strategy/skip
            # for a fault isolated elsewhere. Unscoped (scope is None) or
            # symbol=None (caller doesn't know) keeps the conservative
            # legacy behavior of always surfacing the verdict.
            if (
                verdict == "unhealthy"
                and isinstance(scope, dict)
                and scope.get("symbols")
                and symbol is not None
                and symbol not in scope["symbols"]
            ):
                logger.debug(
                    "EVALUATOR_VERDICT_FILTERED: subsystem=%s unhealthy scoped to "
                    "%s, excluded from context for symbol=%s",
                    subsystem,
                    scope.get("symbols"),
                    symbol,
                )
                continue
            out[subsystem] = EvaluatorVerdict(
                subsystem=subsystem,
                verdict=verdict,
                reason=(f"informational: {reason}" if informational else reason),
                scope=scope if isinstance(scope, dict) else None,
                observed_at=observed_at,
            )
        return out

    async def _fetch_characterization_ref(
        self,
        *,
        strategy_id: str,
        strategy_revision_id: str | None,
        correlation_id: str,
        gaps: list[ContextGap] | None = None,
    ) -> CharacterizationRef | None:
        """FR58 — return a typed reference to the admitted characterization
        for (strategy_id, strategy_revision_id), or ``None`` when the
        intent does not carry a revision id or data-manager has no record.

        This is observation-only — refusal on stale revisions is owned by
        the FR53 / P3.4 stale-gate at ``cio/core/characterization_stale_gate.py``.

        P1.4-AC2 (#132): when a revision id WAS supplied but data-manager
        returns non-200 or the call raises, append a
        ``ContextGap(surface='characterization')`` so the bundle flag is
        flipped. Missing revision id is *not* a gap — the legacy intent
        path is the expected steady-state for unrevisioned strategies.
        """
        if not strategy_revision_id:
            return None
        url = f"{self.data_manager_url}/api/v1/characterizations"
        params = {
            "strategy_id": strategy_id,
            "strategy_revision_id": strategy_revision_id,
        }
        try:
            response = await self.client.get(url, params=params)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "PreDecisionContext: characterization fetch failed — recording None",
                extra={
                    "correlation_id": correlation_id,
                    "strategy_id": strategy_id,
                    "strategy_revision_id": strategy_revision_id,
                    "error": str(exc),
                },
            )
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="characterization",
                        reason=f"fetch_error: {exc}",
                    )
                )
            return None
        if response.status_code != 200:
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="characterization",
                        reason=f"endpoint_{response.status_code}",
                    )
                )
            return None
        return CharacterizationRef(
            strategy_id=strategy_id,
            strategy_revision_id=strategy_revision_id,
        )

    async def _fetch_regime(
        self,
        symbol: str,
        correlation_id: str,
        gaps: list[ContextGap] | None = None,
        availability: dict[str, bool] | None = None,
    ) -> RegimeResult:
        """Fetches and maps regime data from petrosa-data-manager.

        P1.4-AC2 (#132): when the fetch falls back to the safe default
        (HTTP error, exception, or Data-Manager-reported empty regime),
        record a ``ContextGap(surface='market')`` and flip
        ``availability['market']=False`` if the optional collectors were
        supplied by ``build()``. Existing test paths that call this method
        directly (e.g. tests/unit/test_cold_path.py:115) pass no
        collectors, so the existing return contract is preserved.
        """
        url = f"{self.data_manager_url}/analysis/regime?pair={symbol}"
        try:
            response = await self.client.get(url)
            response.raise_for_status()

            data = response.json()
            # Defensive check: Data Manager returns 200 OK with an error message in metadata
            metadata = data.get("metadata", {})
            if (
                metadata
                and "message" in metadata
                and "No regime data" in metadata["message"]
            ):
                if gaps is not None:
                    gaps.append(
                        ContextGap(
                            surface="market",
                            reason=f"data_manager_empty: {metadata['message']}",
                        )
                    )
                if availability is not None:
                    availability["market"] = False
                return RegimeResult(
                    regime="choppy",
                    regime_confidence="low",
                    volatility_level=VolatilityLevel.MEDIUM,
                    primary_signal="data_manager_empty",
                    thought_trace=f"Data Manager reports: {metadata['message']}",
                )

            api_resp = RegimeAPIResponse.model_validate(data)
            return RegimeResult.from_api_response(api_resp)
        except httpx.ReadTimeout:
            # AC1/AC3 (#197): httpx.ReadTimeout.__str__() is '' on 0.28.1 —
            # str(e) alone produces the misleading "Failed to fetch regime: "
            # empty tail. Classify by exception TYPE, log at WARNING (not the
            # generic ERROR path below) with the timeout value + endpoint so
            # the failure is identifiable without a debugger.
            timeout_s = self.client.timeout.read
            logger.warning(
                f"FETCH_TIMEOUT surface=market endpoint={url} "
                f"timeout_s={timeout_s} exc_type=ReadTimeout — data-manager "
                "did not respond within the configured timeout",
                extra={
                    "correlation_id": correlation_id,
                    "surface": "market",
                    "endpoint": url,
                    "timeout_s": timeout_s,
                    "exc_type": "ReadTimeout",
                },
            )
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="market",
                        reason=f"read_timeout endpoint={url} timeout_s={timeout_s}",
                    )
                )
            if availability is not None:
                availability["market"] = False
            return RegimeResult(
                regime="choppy",
                regime_confidence="low",
                volatility_level=VolatilityLevel.MEDIUM,
                primary_signal="timeout",
                thought_trace=f"ReadTimeout after {timeout_s}s calling {url}",
            )
        except Exception as e:
            # AC1: log the exception TYPE, never just str(e) — several httpx
            # exceptions (ReadTimeout among them) stringify to '' and would
            # otherwise mask the failure behind an empty-tail log line.
            exc_type = type(e).__name__
            detail = str(e) or "<empty>"
            logger.error(
                f"Failed to fetch regime: exc_type={exc_type} endpoint={url} "
                f"detail={detail}",
                extra={
                    "correlation_id": correlation_id,
                    "surface": "market",
                    "endpoint": url,
                    "exc_type": exc_type,
                },
            )
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="market",
                        reason=f"fetch_error exc_type={exc_type} detail={detail}",
                    )
                )
            if availability is not None:
                availability["market"] = False
            # Return safe default
            return RegimeResult(
                regime="choppy",
                regime_confidence="low",
                volatility_level=VolatilityLevel.MEDIUM,
                primary_signal="error",
                thought_trace=f"Error fetching regime: exc_type={exc_type} detail={detail}",
            )

    async def _fetch_portfolio_and_risk(
        self,
        symbol: str,
        correlation_id: str,
        side: str | None = None,
        stop_loss: float | None = None,
        stop_loss_pct: float | None = None,
        reference_price: float | None = None,
        timeframe: str | None = None,
        strategy_id: str | None = None,
        gaps: list[ContextGap] | None = None,
        availability: dict[str, bool] | None = None,
        provenance: dict[str, str | bool] | None = None,
        freshness_budget_s: float | None = None,
    ) -> tuple[PortfolioSummary, RiskLimits, dict[str, Any]]:
        """Fetches portfolio and risk data from tradeengine.

        ``freshness_budget_s`` (te#840): how long the connect retry may still wait before the signal
        would be stale. When that, not the retry budget, ends the retry, the result is the blocking
        defaults with the named gap ``signal_freshness_deadline``.

        P1.4-AC2 (#132): when the call falls back to conservative defaults
        (exception path), record a ``ContextGap(surface='portfolio')`` and
        flip ``availability['portfolio']=False`` if the optional collectors
        were supplied. The conservative defaults are still returned so the
        Code Engine's gross_exposure=1.0 / orders=999 trigger-block path
        continues to fire — AC2 is record-not-block.
        """
        params: dict[str, Any] = {"symbol": symbol}
        if side is not None:
            params["side"] = side
            params["stop_contract_version"] = 1
        if stop_loss is not None:
            params["stop_loss"] = stop_loss
        if stop_loss_pct is not None:
            params["stop_loss_pct"] = stop_loss_pct
        if reference_price is not None:
            params["reference_price"] = reference_price
        if timeframe is not None:
            params["timeframe"] = timeframe
        if strategy_id is not None:
            params["strategy_id"] = strategy_id
        url = f"{self.tradeengine_url}/state?{urlencode(params)}"
        last_exc: Exception = RuntimeError("unreachable")
        started = _monotonic()
        budget = _PORTFOLIO_CONNECT_RETRY_BUDGET_S
        deadline_bound = False
        if freshness_budget_s is not None and freshness_budget_s < budget:
            budget, deadline_bound = freshness_budget_s, True
        deadline_hit = False
        for attempt in range(_PORTFOLIO_FETCH_MAX_RETRIES + 1):
            try:
                response = await self.client.get(url)
                response.raise_for_status()
                data = response.json()

                portfolio = PortfolioSummary(**data["portfolio"])
                risk = RiskLimits(**data["risk_limits"])
                env_stats = dict(data["env_stats"])
                if data.get("drawdown") is not None:
                    # tradeengine's drawdown from the equity peak (petrosa-cio#298)
                    env_stats["drawdown"] = data["drawdown"]
                if data.get("commission") is not None:
                    # tradeengine's measured commission for the symbol (the net-EV gate's input)
                    env_stats["commission"] = data["commission"]
                self._portfolio_cache[symbol] = (
                    self._clock(),
                    portfolio.model_copy(deep=True),
                    risk.model_copy(deep=True),
                    dict(env_stats),
                )

                return portfolio, risk, env_stats
            except httpx.ConnectError as e:
                last_exc = e
                backoff = min(
                    _PORTFOLIO_FETCH_RETRY_BACKOFF_S * (2**attempt),
                    _PORTFOLIO_FETCH_RETRY_BACKOFF_CAP_S,
                )
                elapsed = _monotonic() - started
                if (
                    attempt < _PORTFOLIO_FETCH_MAX_RETRIES
                    and elapsed + backoff > budget
                ):
                    deadline_hit = deadline_bound
                    break
                if attempt < _PORTFOLIO_FETCH_MAX_RETRIES:
                    logger.log(
                        logging.INFO
                        if elapsed < _PORTFOLIO_CONNECT_RETRY_QUIET_S
                        else logging.WARNING,
                        "PORTFOLIO_FETCH_CONNECT_RETRY attempt=%d/%d elapsed_s=%.1f "
                        "budget_s=%.0f endpoint=%s exc_type=%s detail=%s",
                        attempt + 1,
                        _PORTFOLIO_FETCH_MAX_RETRIES,
                        elapsed,
                        budget,
                        url,
                        type(e).__name__,
                        str(e) or "<empty>",
                        extra={"correlation_id": correlation_id},
                    )
                    await _sleep(backoff)
                    continue
                break
            except Exception as e:
                last_exc = e
                break

        if deadline_hit:
            # The signal would be stale before tradeengine is back: block it with a named reason
            # instead of acting on a stale signal (te#840).
            logger.error(
                "PORTFOLIO_FETCH_SIGNAL_DEADLINE symbol=%s strategy_id=%s elapsed_s=%.1f "
                "freshness_budget_s=%.1f exc_type=%s",
                symbol,
                strategy_id,
                _monotonic() - started,
                budget,
                type(last_exc).__name__,
                extra={"correlation_id": correlation_id},
            )
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="portfolio",
                        reason=f"{SIGNAL_FRESHNESS_DEADLINE}: freshness_budget_s={budget:.1f}",
                    )
                )
            if availability is not None:
                availability["portfolio"] = False
            return _blocking_portfolio_defaults()
        if isinstance(last_exc, httpx.ConnectError):
            cached = self._portfolio_cache.get(symbol)
            if cached is not None:
                fetched_at, portfolio, risk, env_stats = cached
                age_s = self._clock() - fetched_at
                if 0 <= age_s < _PORTFOLIO_STALE_MAX_S:
                    logger.warning(
                        "PORTFOLIO_FETCH_STALE_CACHE_USED age_s=%.3f symbol=%s",
                        age_s,
                        symbol,
                        extra={"correlation_id": correlation_id},
                    )
                    if gaps is not None:
                        gaps.append(
                            ContextGap(
                                surface="portfolio",
                                reason="portfolio_state_stale_cache",
                            )
                        )
                    if availability is not None:
                        availability["portfolio"] = False
                    return (
                        portfolio.model_copy(deep=True),
                        risk.model_copy(deep=True),
                        dict(env_stats),
                    )

        stop_detail = _stop_not_protective_detail(last_exc)
        if stop_detail is not None:
            # tradeengine answered 422: the signal's own stop is on the wrong side of its entry
            # (te#829). That is a bad signal, not a tradeengine outage: no portfolio gap and no
            # ERROR. The engine blocks the signal on the ``signal_stop`` gap (petrosa-cio#395);
            # the blocking defaults below stay as the fail-safe.
            logger.warning(
                "SIGNAL_STOP_NOT_PROTECTIVE symbol=%s strategy_id=%s detail=%s",
                symbol,
                strategy_id,
                stop_detail,
                extra={"correlation_id": correlation_id},
            )
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface=SIGNAL_STOP_SURFACE,
                        reason=f"stop_not_protective: {stop_detail}",
                    )
                )
            return _blocking_portfolio_defaults()

        e = last_exc
        # The exception type is always named: an httpx timeout's message is empty (te#840).
        logger.error(
            "Failed to fetch portfolio/risk: exc_type=%s detail=%s elapsed_s=%.1f",
            type(e).__name__,
            str(e) or "<empty>",
            _monotonic() - started,
            extra={"correlation_id": correlation_id},
        )
        if self.qa_shadow_fallback_enabled:
            logger.warning(
                "QA_SHADOW_MODE: using isolated neutral portfolio/risk context; "
                "no execution service is contacted",
                extra={"correlation_id": correlation_id},
            )
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="portfolio",
                        reason="qa_shadow_neutral_context",
                    )
                )
            if availability is not None:
                availability["portfolio"] = True
            if provenance is not None:
                provenance["context_mode"] = "qa_shadow_neutral_portfolio"
                provenance["execution_service_contacted"] = False
            return (
                PortfolioSummary(
                    gross_exposure=0.0,
                    same_asset_pct=0.0,
                    open_positions_count=0,
                ),
                RiskLimits(
                    max_drawdown_pct=1.0,
                    max_orders_global=50,
                    max_orders_per_symbol=10,
                    max_position_size_usd=5000.0,
                ),
                {
                    "global_drawdown_pct": 0.0,
                    "open_orders_global": 0,
                    "available_capital_usd": 100000.0,
                    # cio#398: the neutral QA context states a neutral drawdown explicitly, so an
                    # unknown drawdown (which blocks new entries) never comes from this path.
                    "drawdown": {"from_peak_pct": 0.0, "as_of": "qa_shadow_neutral"},
                },
            )
        if gaps is not None:
            gaps.append(
                ContextGap(
                    surface="portfolio",
                    reason=f"fetch_error: {type(e).__name__}: {str(e) or '<empty>'}",
                )
            )
        if availability is not None:
            availability["portfolio"] = False
        # Safe conservative defaults (trigger blocks)
        return _blocking_portfolio_defaults()

    async def _fetch_strategy_data(
        self,
        strategy_id: str,
        correlation_id: str,
        gaps: list[ContextGap] | None = None,
    ) -> tuple[StrategyStats, StrategyDefaults]:
        """
        Fetches strategy performance and DNA from the Data Manager.
        Consolidates analytics and configuration into the CIO context.
        """
        # Parallelize strategy-specific fetches
        tasks = [
            self._fetch_strategy_stats(strategy_id, correlation_id, gaps=gaps),
            self._fetch_strategy_defaults(strategy_id, correlation_id, gaps=gaps),
        ]
        results = await asyncio.gather(*tasks)
        return results[0], results[1]

    async def _fetch_strategy_stats(
        self,
        strategy_id: str,
        correlation_id: str,
        gaps: list[ContextGap] | None = None,
    ) -> StrategyStats:
        """Fetch historical performance metrics and classify their provenance."""
        url = f"{self.data_manager_url}/analysis/performance/{strategy_id}"
        try:
            response = await self.client.get(url)
            response.raise_for_status()
            data = response.json()
            history_status = classify_strategy_history(data)
            stats_data = {
                key: value
                for key, value in data["stats"].items()
                if key not in ("history_status", "fill_count")
            }
            stats = StrategyStats(**stats_data).model_copy(
                update={"history_status": history_status}
            )
            structurally_absent = [
                field
                for field, value in (
                    ("win_rate", stats.win_rate),
                    (
                        "win_rate_delta",
                        # null with a valid window = no significant change (#579), not a gap
                        stats.win_rate_delta
                        if (
                            stats.win_rate_delta_window is None
                            or not isinstance(stats.win_rate_delta_window, int)
                            or isinstance(stats.win_rate_delta_window, bool)
                            or stats.win_rate_delta_window < 1
                        )
                        else 0.0,
                    ),
                    ("consecutive_losses", stats.consecutive_losses),
                )
                if value is None
            ]
            if history_status == "insufficient_history":
                fills_replayed = data["metadata"]["fills_replayed"]
                logger.info(
                    "STRATEGY_STATS_INSUFFICIENT_HISTORY strategy_id=%s "
                    "fills_replayed=%s null_fields=%s",
                    strategy_id,
                    fills_replayed,
                    ",".join(structurally_absent),
                    extra={
                        "correlation_id": correlation_id,
                        "surface": "strategy_stats",
                        "strategy_id": strategy_id,
                        "fills_replayed": fills_replayed,
                        "null_fields": structurally_absent,
                    },
                )
            elif structurally_absent and gaps is not None:
                logger.warning(
                    "STRATEGY_STATS_STRUCTURAL_GAP: fields=%s strategy_id=%s "
                    "endpoint=%s — data-manager returned 200 but these fields "
                    "are not yet computed upstream (see petrosa-data-manager "
                    "follow-up); strategy_assessor will self-report "
                    "MISSING_INPUT for this trigger",
                    ",".join(structurally_absent),
                    strategy_id,
                    url,
                    extra={
                        "correlation_id": correlation_id,
                        "surface": "strategy_stats",
                        "strategy_id": strategy_id,
                        "endpoint": url,
                        "structurally_absent_fields": structurally_absent,
                    },
                )
                gaps.append(
                    ContextGap(
                        surface="strategy_stats",
                        reason=(
                            "structural_gap: "
                            + ",".join(structurally_absent)
                            + " never populated by data-manager"
                        ),
                    )
                )
            return stats
        except httpx.ReadTimeout:
            timeout_s = self.client.timeout.read
            logger.warning(
                f"FETCH_TIMEOUT surface=strategy_stats endpoint={url} "
                f"timeout_s={timeout_s} exc_type=ReadTimeout strategy_id={strategy_id} "
                "— data-manager did not respond within the configured timeout",
                extra={
                    "correlation_id": correlation_id,
                    "surface": "strategy_stats",
                    "endpoint": url,
                    "timeout_s": timeout_s,
                    "exc_type": "ReadTimeout",
                },
            )
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="strategy_stats",
                        reason=f"read_timeout endpoint={url} timeout_s={timeout_s}",
                    )
                )
            return StrategyStats(
                recent_pnl_trend=PnlTrend.NEUTRAL,
                history_status="unavailable",
            )
        except Exception as e:
            exc_type = type(e).__name__
            detail = str(e) or "<empty>"
            logger.warning(
                f"Failed to fetch strategy stats for {strategy_id}: "
                f"exc_type={exc_type} endpoint={url} detail={detail}",
                extra={
                    "correlation_id": correlation_id,
                    "surface": "strategy_stats",
                    "endpoint": url,
                    "exc_type": exc_type,
                },
            )
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="strategy_stats",
                        reason=f"fetch_error exc_type={exc_type} detail={detail}",
                    )
                )
            return StrategyStats(
                recent_pnl_trend=PnlTrend.NEUTRAL,
                history_status="unavailable",
            )

    @staticmethod
    def _positive(*values: Any) -> float | None:
        """The first value that is a positive number, else None."""
        for value in values:
            if isinstance(value, bool) or not isinstance(value, int | float):
                continue
            if value > 0:
                return float(value)
        return None

    @classmethod
    def _defaults_from_parameters(cls, params: dict[str, Any]) -> StrategyDefaults:
        """Read each level field on its own; a missing one is the labelled FALLBACK_* value, flagged."""
        stop = cls._positive(params.get("stop_loss_pct"), params.get("sl_pct"))
        target = cls._positive(params.get("take_profit_pct"), params.get("tp_pct"))
        leverage = cls._positive(params.get("leverage"))
        max_hold = cls._positive(params.get("max_hold_hours"))
        return StrategyDefaults(
            stop_loss_pct=FALLBACK_STOP_LOSS_PCT if stop is None else stop,
            take_profit_pct=FALLBACK_TAKE_PROFIT_PCT if target is None else target,
            leverage=FALLBACK_LEVERAGE if leverage is None else leverage,
            max_hold_hours=FALLBACK_MAX_HOLD_HOURS if max_hold is None else max_hold,
            sl_configured=stop is not None,
            tp_configured=target is not None,
            leverage_configured=leverage is not None,
            max_hold_configured=max_hold is not None,
        )

    @staticmethod
    def _record_level_gaps(
        defaults: StrategyDefaults,
        payload: dict[str, Any],
        current_price: Any,
        gaps: list[ContextGap],
        *,
        correlation_id: str,
        strategy_id: str,
    ) -> None:
        """Gaps for the level keys neither configured nor carried by the order, and for fallbacks."""
        if not defaults.available:
            return  # an empty or unreadable configuration already recorded its own gap
        carried_stop, carried_target = carried_order_distances(payload, current_price)
        missing = [
            key
            for key, configured, carried in (
                ("stop_loss_pct", defaults.sl_configured, carried_stop),
                ("take_profit_pct", defaults.tp_configured, carried_target),
            )
            if not configured and carried is None
        ]
        if missing:
            gaps.append(
                ContextGap(
                    surface="strategy_defaults",
                    reason=f"levels_missing keys={','.join(missing)}",
                )
            )
        fallbacks = [
            key
            for key, configured in (
                ("leverage", defaults.leverage_configured),
                ("max_hold_hours", defaults.max_hold_configured),
            )
            if not configured
        ]
        if fallbacks:
            gaps.append(
                ContextGap(
                    surface="strategy_defaults",
                    reason=f"fallback_used keys={','.join(fallbacks)}",
                )
            )
        if missing or fallbacks:
            logger.warning(
                "Strategy configuration lacks keys",
                extra={
                    "correlation_id": correlation_id,
                    "strategy_id": strategy_id,
                    "surface": "strategy_defaults",
                    "levels_missing": missing,
                    "fallback_used": fallbacks,
                },
            )

    async def _fetch_strategy_defaults(
        self,
        strategy_id: str,
        correlation_id: str,
        gaps: list[ContextGap] | None = None,
    ) -> StrategyDefaults:
        """Fetches strategy DNA (defaults) from Data Manager config API.

        Records a ``ContextGap(surface='strategy_defaults')`` on fallback so
        AC2's concurrent-timeout-storm detection in ``build()`` can see this
        surface alongside market/strategy_stats (AC4 only mandates the
        ``strategy_stats`` surface be tracked; this mirrors it for
        consistency and to support the AC2 correlation check).
        """
        url = f"{self.data_manager_url}/api/v1/config/strategies/{strategy_id}"
        try:
            response = await self.client.get(url)
            response.raise_for_status()
            data = response.json()

            # Map Data Manager parameters to CIO StrategyDefaults
            # Data Manager wraps the config as {success, data: {parameters, ...}};
            # the older flat {parameters: ...} shape is still accepted.
            body = data.get("data", data) if isinstance(data, dict) else {}
            if not isinstance(body, dict):
                body = {}
            params = body.get("parameters") or {}
            if not params:
                if gaps is not None:
                    gaps.append(
                        ContextGap(
                            surface="strategy_defaults",
                            reason="empty_config parameters={}",
                        )
                    )
                logger.warning(
                    "Strategy defaults are unavailable because the configuration is empty",
                    extra={
                        "correlation_id": correlation_id,
                        "strategy_id": strategy_id,
                        "surface": "strategy_defaults",
                    },
                )
                return StrategyDefaults.unavailable()
            return self._defaults_from_parameters(params)
        except httpx.ReadTimeout:
            timeout_s = self.client.timeout.read
            logger.warning(
                f"FETCH_TIMEOUT surface=strategy_defaults endpoint={url} "
                f"timeout_s={timeout_s} exc_type=ReadTimeout strategy_id={strategy_id} "
                "— data-manager did not respond within the configured timeout",
                extra={
                    "correlation_id": correlation_id,
                    "surface": "strategy_defaults",
                    "endpoint": url,
                    "timeout_s": timeout_s,
                    "exc_type": "ReadTimeout",
                },
            )
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="strategy_defaults",
                        reason=f"read_timeout endpoint={url} timeout_s={timeout_s}",
                    )
                )
            return StrategyDefaults.unavailable()
        except Exception as e:
            exc_type = type(e).__name__
            detail = str(e) or "<empty>"
            logger.warning(
                f"Failed to fetch strategy defaults for {strategy_id}: "
                f"exc_type={exc_type} endpoint={url} detail={detail}",
                extra={
                    "correlation_id": correlation_id,
                    "surface": "strategy_defaults",
                    "endpoint": url,
                    "exc_type": exc_type,
                },
            )
            if gaps is not None:
                gaps.append(
                    ContextGap(
                        surface="strategy_defaults",
                        reason=f"fetch_error exc_type={exc_type} detail={detail}",
                    )
                )
            return StrategyDefaults.unavailable()

    @staticmethod
    def _log_timeout_storm_if_concurrent(
        gaps: list[ContextGap], correlation_id: str
    ) -> None:
        """AC2 (#197): when regime + strategy_stats + strategy_defaults all
        time out concurrently (single upstream data-manager outage), emit
        ONE consolidated summary line — timeout duration + affected
        endpoints — instead of forcing an operator to correlate three
        separate per-surface log lines by hand. Fires only when 2+ surfaces
        recorded a ``read_timeout`` gap in the same ``build()`` call; the
        per-surface WARNING lines (AC1/AC3) remain untouched for
        single-surface failures.
        """
        timeout_gaps = [g for g in gaps if g.reason.startswith("read_timeout")]
        if len(timeout_gaps) < 2:
            return
        surfaces = ", ".join(g.surface for g in timeout_gaps)
        endpoints = "; ".join(g.reason for g in timeout_gaps)
        logger.error(
            f"CONTEXT_FETCH_TIMEOUT_STORM surfaces=[{surfaces}] "
            f"count={len(timeout_gaps)} correlation_id={correlation_id} "
            f"details=[{endpoints}] — data-manager appears unreachable or "
            "overloaded; multiple context surfaces degraded concurrently",
            extra={
                "correlation_id": correlation_id,
                "surfaces": [g.surface for g in timeout_gaps],
                "count": len(timeout_gaps),
            },
        )

    async def close(self):
        await self.client.aclose()
