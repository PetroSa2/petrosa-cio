import asyncio
import logging
import os
import time

from cio.clients.llm_client import DECISION_ID, set_audit_deadline
from cio.core.alerting.manager import AlertManager
from cio.core.log_redaction import redact_exception, redact_url
from cio.core.orchestrator import Orchestrator
from cio.models import (
    CRITICAL_FAILURE_RESULT,
    TIMEOUT_RETRY_RESULT,
    DecisionResult,
    TriggerContext,
)

# Optional OpenTelemetry imports
try:
    from opentelemetry.trace import StatusCode
    from opentelemetry.trace.status import Status
    from petrosa_otel import get_tracer

    tracer = get_tracer("petrosa-cio")
except ImportError:
    tracer = None
    StatusCode = None
    Status = None

logger = logging.getLogger(__name__)

# Global configuration for Nurse Enforcer
AUDIT_TIMEOUT_DEFAULT_MS = 60000
AUDIT_TIMEOUT_MIN_MS = AUDIT_TIMEOUT_DEFAULT_MS


def _resolve_audit_timeout_seconds() -> float:
    configured_ms = os.environ.get("LLM_AUDIT_TIMEOUT_MS")
    try:
        timeout_ms = (
            AUDIT_TIMEOUT_DEFAULT_MS if configured_ms is None else int(configured_ms)
        )
    except (TypeError, ValueError):
        logger.warning(
            "Invalid LLM_AUDIT_TIMEOUT_MS; using the safe default",
            extra={"configured_timeout_ms": configured_ms},
        )
        timeout_ms = AUDIT_TIMEOUT_DEFAULT_MS

    if timeout_ms < AUDIT_TIMEOUT_MIN_MS:
        logger.warning(
            "LLM_AUDIT_TIMEOUT_MS below the safe minimum; clamping value",
            extra={
                "configured_timeout_ms": timeout_ms,
                "minimum_timeout_ms": AUDIT_TIMEOUT_MIN_MS,
            },
        )
        timeout_ms = AUDIT_TIMEOUT_MIN_MS

    return timeout_ms / 1000.0


AUDIT_TIMEOUT_SECONDS: float = _resolve_audit_timeout_seconds()


class NurseEnforcer:
    """
    Enforces strict audit rules on trading intents.
    Wrapped in a timeout guard to ensure low-latency fail-safe.
    """

    def __init__(self, orchestrator: Orchestrator):
        self.orchestrator = orchestrator

    async def _run_within_budget(self, context: TriggerContext) -> DecisionResult:
        # Set inside the task wait_for creates, so it ends with the decision (#432).
        set_audit_deadline(AUDIT_TIMEOUT_SECONDS)
        DECISION_ID.set(getattr(context, "decision_id", None))
        return await self.orchestrator.run(context)

    async def audit(self, context: TriggerContext) -> DecisionResult:
        """
        Executes the reasoning loop via Orchestrator with a timeout guard.
        If the timeout is hit, returns RETRY_SAFE to the fleet.
        If a critical exception occurs, returns FAIL_SAFE.
        """
        start_time = time.perf_counter()
        correlation_id = context.correlation_id

        # AC 4: Latency Instrumentation via petrosa-otel span
        if tracer:
            span = tracer.start_span("cio.nurse.audit")
            span.set_attribute("correlation_id", redact_url(correlation_id))
            span.set_attribute(
                "symbol",
                redact_url(str(context.trigger_payload.get("symbol", "N/A"))),
            )
        else:
            span = None

        try:
            # AC 1: Wrap in a timeout guard
            # AC 2: Return standardized RETRY_SAFE on timeout
            decision = await asyncio.wait_for(
                self._run_within_budget(context), timeout=AUDIT_TIMEOUT_SECONDS
            )

            # Record final latency
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            logger.info(
                "Audit successful",
                extra={
                    "correlation_id": correlation_id,
                    "latency_ms": latency_ms,
                    "action": str(decision.action),
                },
            )

            if span:
                span.set_attribute("latency_ms", latency_ms)
                span.set_attribute("action", str(decision.action))
                span.end()

            return decision

        except asyncio.TimeoutError:  # noqa: UP041
            # AC 2: Proactively returns RETRY_SAFE
            latency_ms = int((time.perf_counter() - start_time) * 1000)

            # AC 3: Dispatch RED alert upon timeout (backgrounded to keep enforcer responsive)
            timeout_limit_ms = int(AUDIT_TIMEOUT_SECONDS * 1000)
            asyncio.create_task(
                AlertManager.dispatch_critical_alert(
                    f"Audit Timeout: Exceeded {timeout_limit_ms}ms ({latency_ms}ms)",
                    context={
                        "correlation_id": correlation_id,
                        "latency_ms": latency_ms,
                        "strategy_id": context.strategy_id,
                    },
                )
            )

            if span and Status and StatusCode:
                span.set_status(Status(StatusCode.ERROR))
                span.set_attribute("latency_ms", latency_ms)
                span.set_attribute("timeout", True)
                span.end()

            return TIMEOUT_RETRY_RESULT

        except Exception as e:
            # AC 2: Standardized FAIL_SAFE for other critical failures
            logger.exception(
                f"CRITICAL_ENFORCER_FAILURE: {str(e)}",
                extra={"correlation_id": correlation_id},
            )

            if span and Status and StatusCode:
                span.set_status(Status(StatusCode.ERROR))
                span.record_exception(redact_exception(e))
                span.end()

            return CRITICAL_FAILURE_RESULT.model_copy(
                update={"failure_cause": type(e).__name__}
            )
