import json
import logging
import os
import statistics
import time
from collections import Counter
from contextlib import contextmanager
from threading import Lock

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

meter = metrics.get_meter("cio")

logger = logging.getLogger(__name__)
NATS_SIZE_BUCKETS = (256, 1024, 4096, 16384, 65536, 262144, 1048576)
NATS_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)

DECISION_LABELS = frozenset({"action", "reason", "outcome"})
LLM_CALL_LABELS = frozenset({"route", "outcome", "provider"})
LLM_LATENCY_LABELS = frozenset({"route", "provider"})
_concentration_shares: dict[str, float] = {}
PETROSA_CIO_DECISIONS_NAME = "petrosa_cio_decisions_total"
PETROSA_CIO_LLM_CALLS_NAME = "petrosa_cio_llm_calls_total"
PETROSA_CIO_LLM_LATENCY_NAME = "petrosa_cio_llm_latency_seconds"

PETROSA_CIO_DECISIONS_TOTAL = meter.create_counter(
    PETROSA_CIO_DECISIONS_NAME,
    description="CIO decisions by action, reason, and outcome",
)
PETROSA_CIO_LLM_CALLS_TOTAL = meter.create_counter(
    PETROSA_CIO_LLM_CALLS_NAME,
    description="CIO LLM calls by route, outcome, and provider",
)
PETROSA_CIO_LLM_LATENCY_SECONDS = meter.create_histogram(
    PETROSA_CIO_LLM_LATENCY_NAME,
    description="CIO LLM call latency in seconds",
    unit="s",
)

NATS_MESSAGE_SIZE_BYTES = meter.create_histogram(
    "petrosa_nats_message_size_bytes",
    description="NATS message payload size at the CIO listener boundary",
    unit="By",
    explicit_bucket_boundaries_advisory=NATS_SIZE_BUCKETS,
)
NATS_CONSUMER_LATENCY_SECONDS = meter.create_histogram(
    "petrosa_nats_consumer_latency_seconds",
    description="CIO NATS consumer processing latency",
    unit="s",
    explicit_bucket_boundaries_advisory=NATS_LATENCY_BUCKETS,
)

# Redis call latency (petrosa-cio#458). Labels are bounded: a fixed operation family and the deployment tier.
# Never a key, value, key pattern or database name.
REDIS_LATENCY_BUCKETS = (
    0.0005,
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1,
    2.5,
)
REDIS_OPERATION_FAMILIES = frozenset({"read", "write", "delete", "expire", "other"})
_REDIS_OPERATION_FAMILY = {
    "get": "read",
    "set": "write",
    "delete": "delete",
    "expire": "expire",
}
PETROSA_CIO_REDIS_OPERATION_NAME = "petrosa_cio_redis_operation_seconds"
PETROSA_CIO_REDIS_OPERATION_SECONDS = meter.create_histogram(
    PETROSA_CIO_REDIS_OPERATION_NAME,
    description="CIO Redis call latency by operation family",
    unit="s",
    explicit_bucket_boundaries_advisory=REDIS_LATENCY_BUCKETS,
)


def redis_operation_family(operation: str) -> str:
    return _REDIS_OPERATION_FAMILY.get(operation, "other")


@contextmanager
def observe_redis_operation(operation: str):
    """Time one Redis call. Metrics never change the call's result or raise."""
    started = time.perf_counter()
    try:
        yield
    finally:
        try:
            environment = os.getenv("DEPLOYMENT_TIER")
            PETROSA_CIO_REDIS_OPERATION_SECONDS.record(
                time.perf_counter() - started,
                {
                    "operation_family": redis_operation_family(operation),
                    "environment": environment
                    if environment in {"qa", "production"}
                    else "unknown",
                },
            )
        except Exception:  # pragma: no cover - telemetry must not affect Redis callers
            logger.debug("redis latency metric failed", exc_info=True)


def nats_metrics_callback(callback, *, environment, meter_provider=None):
    metric_meter = (meter_provider or metrics.get_meter_provider()).get_meter("cio")
    message_size = metric_meter.create_histogram(
        "petrosa_nats_message_size_bytes",
        description="NATS message payload size at the CIO listener boundary",
        unit="By",
        explicit_bucket_boundaries_advisory=NATS_SIZE_BUCKETS,
    )
    consumer_latency = metric_meter.create_histogram(
        "petrosa_nats_consumer_latency_seconds",
        description="CIO NATS consumer processing latency",
        unit="s",
        explicit_bucket_boundaries_advisory=NATS_LATENCY_BUCKETS,
    )

    async def wrapped(msg):
        from time import perf_counter

        labels = {
            "environment": environment,
            "service": "petrosa-cio",
            "nats_subject_family": "qa"
            if (msg.subject or "").startswith("qa.")
            else "production",
        }
        message_size.record(len(msg.data), labels)
        started = perf_counter()
        try:
            return await callback(msg)
        finally:
            consumer_latency.record(perf_counter() - started, labels)

    return wrapped


class SummaryLog:
    """Bounded, process-local aggregation for the five-minute SUMMARY record."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._started = clock()
        self._decisions: Counter[str] = Counter()
        self._llm_calls: Counter[str] = Counter()
        self._latencies: list[float] = []
        self._lock = Lock()

    def decision(self, action: str, reason: str, outcome: str) -> None:
        with self._lock:
            self._decisions[f"{action}:{reason}:{outcome}"] += 1

    def llm_call(self, outcome: str, latency_seconds: float) -> None:
        with self._lock:
            self._llm_calls[outcome] += 1
            self._latencies.append(max(0.0, latency_seconds))

    def emit(self, *, force: bool = False) -> dict[str, object] | None:
        with self._lock:
            window = self._clock() - self._started
            if not force and window < 300:
                return None
            latencies = sorted(self._latencies)
            summary: dict[str, object] = {
                "event": "SUMMARY",
                "window_seconds": 300,
                "service": "petrosa-cio",
                "decisions": dict(self._decisions),
                "llm_calls": dict(self._llm_calls),
                "latency_seconds": {
                    "p50": _percentile(latencies, 0.50),
                    "p95": _percentile(latencies, 0.95),
                },
            }
            self._started = self._clock()
            self._decisions.clear()
            self._llm_calls.clear()
            self._latencies.clear()
        logger.info(json.dumps(summary, separators=(",", ":")))
        return summary


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    return (
        round(
            statistics.quantiles(values, n=100, method="inclusive")[
                int(percentile * 100) - 1
            ],
            6,
        )
        if len(values) > 1
        else values[0]
    )


SUMMARY = SummaryLog()

# Regime freshness and availability (petrosa-cio#326): how old the regime that informed a decision was, and how
# often it was unavailable (stale, low confidence or missing) and the order went at probe size only
REGIME_AGE = meter.create_histogram(
    "cio_regime_age_seconds",
    description="Age of the data-manager regime (now minus its computation time) at decision time",
    unit="s",
)
REGIME_UNAVAILABLE = meter.create_counter(
    "cio_regime_unavailable_total",
    description="Decisions whose regime was unavailable (reason: regime_stale, regime_low_confidence, regime_missing)",
)
# Data-manager reports refreshed in the background (petrosa-cio#312 follow-up): refresh outcomes and the age of
# the report a decision used (judged from data-manager's computation time when it says so)
REPORT_REFRESH = meter.create_counter(
    "cio_report_refresh_total",
    description="Background refreshes of a data-manager report (report: slippage, risk_inputs, rounds, calibration)",
)
REPORT_AGE = meter.create_histogram(
    "cio_report_age_seconds",
    description="Age of the data-manager report a decision used",
    unit="s",
)
# LLM Performance Metrics
LLM_LATENCY = meter.create_histogram(
    "cio_llm_latency_seconds",
    description="Latency of LLM calls in seconds",
    unit="s",
)

LLM_TOKENS = meter.create_counter(
    "cio_llm_tokens_total",
    description="Total number of tokens used",
)

LLM_CALLS = meter.create_counter(
    "cio_llm_calls_total",
    description="Total number of LLM calls by route and outcome",
)

# CIO Decision Metrics
DECISION_ACTIONS = meter.create_counter(
    "cio_decision_actions_total",
    description="Total number of final decisions by action type",
)

DRAWDOWN_EVENTS = meter.create_counter(
    "cio_drawdown_events_total",
    description="Drawdown halt, cooling resume, and re-halt lifecycle events",
)

CONCENTRATION_CAP_TOTAL = meter.create_counter(
    "cio_concentration_cap_total",
    description="Per-strategy rolling-hour concentration cap results",
    unit="1",
)


def record_concentration_share(strategy_id: str, share: float) -> None:
    _concentration_shares[strategy_id] = share


def _observe_concentration_shares(_options: CallbackOptions):
    return [
        Observation(share, {"strategy_id": strategy_id})
        for strategy_id, share in _concentration_shares.items()
    ]


meter.create_observable_gauge(
    "cio_concentration_share",
    callbacks=[_observe_concentration_shares],
    description="Current rolling-hour new-notional share by strategy",
)

NON_ACTIONABLE_INTENTS = meter.create_counter(
    "cio_non_actionable_intents_total",
    description="Trade intents skipped before reasoning because their token is non-actionable",
)

INTENTS_WITHOUT_STRATEGY = meter.create_counter(
    "cio_intents_without_strategy_total",
    description="Opening trade intents refused because they name no strategy",
)

EXECUTE_SIGNAL_PUBLISHED = meter.create_counter(
    "cio_execute_signal_published_total",
    description="Execute decisions published to the tradeengine signals subject",
)

EXECUTE_SIGNAL_REJECTED = meter.create_counter(
    "cio_execute_signal_rejected_total",
    description="Execute decisions rejected before tradeengine signal publication",
)

# LLM Validation Failures
LLM_VALIDATION_FAILURES = meter.create_counter(
    "cio_llm_validation_failures_total",
    description="Total number of LLM response schema validation failures",
)

LLM_FALLBACK_SKIPS = meter.create_counter(
    "cio_llm_fallback_skips_total",
    description="Total SAFE_DEFAULT fallbacks that force SKIP-like behavior",
)

# #187 — recovered responses: the raw LLM content failed strict
# model_validate_json() (prose-wrapped JSON and/or an over-length string
# field vs. the prompt's stated char budget) but was salvaged by
# brace-extraction + string-field clamping, avoiding a SAFE_DEFAULTS(SKIP)
# fallback that a structurally sound decision did not warrant.
LLM_RESPONSE_RECOVERED = meter.create_counter(
    "cio_llm_response_recovered_total",
    description=(
        "Total LLM responses salvaged via brace-extraction/field-clamping "
        "after failing strict schema validation on first pass"
    ),
)

# Risk-Gate Provenance Metrics (#172) — distinguishes a hard block caused by
# a context-fetch failure (ContextBuilder fell back to conservative safe
# defaults) from a hard block backed by real, live portfolio/risk data.
# Without this split, a `/state` fetch outage is indistinguishable in
# monitoring from a genuine drawdown/order-limit breach.
RISK_GATE_CONTEXT_FALLBACK = meter.create_counter(
    "cio_risk_gate_context_fallback_total",
    description=(
        "Risk-gate hard blocks caused by portfolio/risk context-fetch "
        "fallback defaults, not a real risk breach"
    ),
)

RISK_GATE_REAL_BREACH = meter.create_counter(
    "cio_risk_gate_real_breach_total",
    description="Risk-gate hard blocks backed by live portfolio/risk data",
)

# #189 — the model self-reporting its own documented input-contract sentinel
# (ABSOLUTE RULE 4 in every CIO prompt: `{"error": "MISSING_INPUT"}` when
# required fields are absent) is NOT a schema parse failure — it is the model
# behaving exactly as instructed. Pre-#189 this was indistinguishable from a
# genuinely malformed/undisciplined response and inflated
# cio_llm_fallback_skips_total / LLM_PARSE_FAILURE_SKIP with a condition that
# a fallback-model retry can never fix (same incomplete context, same model,
# same self-reported error). Tracked separately so on-call can tell "context
# builder is producing incomplete input" apart from "model output is
# malformed".
LLM_MISSING_INPUT_SKIPS = meter.create_counter(
    "cio_llm_missing_input_skips_total",
    description=(
        "Total SAFE_DEFAULT fallbacks triggered by the model's own "
        "self-reported MISSING_INPUT contract sentinel, not a schema "
        "parse failure"
    ),
)

LLM_UNAVAILABLE_DECISIONS = meter.create_counter(
    "cio_llm_unavailable_decisions_total",
    description="Decisions forced by an LLM outage (a persona stage returned SAFE_DEFAULTS)",
)

ARBITER_FALLBACK_TOTAL = meter.create_counter(
    "cio_arbiter_fallback_total",
    description="Deterministic arbiter fallbacks caused by LLM unavailability (attribute: reason)",
)

AUTO_RESUME_EVENTS = meter.create_counter(
    "cio_auto_resume_events_total",
    description="Auto-resume outcomes for LLM_UNAVAILABLE pauses (attribute: result)",
)

AUTO_RESUME_REGISTRY_WRITES = meter.create_counter(
    "cio_auto_resume_registry_writes_total",
    description="Durable auto-resume registry write outcomes (attribute: result)",
)

LLM_HEALTH_PROBES = meter.create_counter(
    "cio_llm_health_probes_total",
    description="Active LLM health probes sent by the auto-resume loop (attribute: result)",
)
