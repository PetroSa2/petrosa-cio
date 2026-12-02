import json
import logging
import os
import uuid
from time import perf_counter
from typing import Protocol

from nats.aio.client import Client as NATS
from nats.aio.msg import Msg

from cio.core import stage_timing
from cio.core.arbiter import SignalArbiter
from cio.core.context_builder import ContextBuilder
from cio.core.drawdown import is_closing_intent
from cio.core.metrics import NATS_CONSUMER_LATENCY_SECONDS, NATS_MESSAGE_SIZE_BYTES
from cio.core.router import OutputRouter
from cio.models import DecisionResult, TriggerContext, TriggerType

logger = logging.getLogger(__name__)


def deployment_environment() -> str:
    environment = os.getenv("DEPLOYMENT_TIER")
    if environment not in {"qa", "production"}:
        raise RuntimeError("DEPLOYMENT_TIER must be qa or production")
    return environment


class EnforcerProtocol(Protocol):
    """Protocol for the NurseEnforcer."""

    async def audit(self, context: TriggerContext) -> DecisionResult: ...


class NATSListener:
    """
    NATS Subscriber for the Petrosa CIO.
    Listens for trade intents and triggers the reasoning loop.
    """

    def __init__(
        self,
        nats_client: NATS,
        enforcer: EnforcerProtocol,
        context_builder: ContextBuilder,
        router: OutputRouter,
        arbiter: SignalArbiter | None = None,
    ):
        self.nc = nats_client
        self.enforcer = enforcer
        self.context_builder = context_builder
        self.router = router
        self.arbiter = arbiter
        self.subscription = None

    async def start(self, subject: str = "trade.intent.*"):
        """Starts the NATS subscription."""
        self.subscription = await self.nc.subscribe(subject, cb=self._handle_message)
        logger.info(f"NATS Listener started on subject: {subject}")

    async def stop(self):
        """Drains and stops the subscription."""
        if self.subscription:
            await self.subscription.unsubscribe()
            logger.info("NATS Listener subscription drained and stopped.")

    async def _handle_message(self, msg: Msg):
        """
        Core message handler.
        Extracts correlation_id and triggers the reasoning loop.
        """
        started = perf_counter()
        subject_family = "qa" if (msg.subject or "").startswith("qa.") else "production"
        labels = {
            "environment": deployment_environment(),
            "service": "petrosa-cio",
            "nats_subject_family": subject_family,
        }
        NATS_MESSAGE_SIZE_BYTES.record(len(msg.data), labels)
        try:
            await self._process_message(msg)
        finally:
            NATS_CONSUMER_LATENCY_SECONDS.record(perf_counter() - started, labels)

    async def _process_message(self, msg: Msg):
        # 1. Extract Correlation ID from headers or generate new one.
        correlation_id = msg.headers.get("correlation_id") if msg.headers else None
        if not correlation_id:
            correlation_id = uuid.uuid4().hex
            logger.debug(f"No correlation_id in headers. Generated: {correlation_id}")

        # 2. Parse payload.
        try:
            payload_raw = msg.data.decode()
            payload = json.loads(payload_raw)
            logger.info(
                f"Received NATS payload on {msg.subject}: {payload_raw}",
                extra={
                    "correlation_id": correlation_id,
                    "symbol": payload.get("symbol"),
                    "action": payload.get("action"),
                },
            )
        except Exception as e:
            logger.error(
                f"Failed to parse NATS payload: {e}",
                extra={"correlation_id": correlation_id},
            )
            return

        stage_timing.begin()
        # 3. Signal Arbitration (dedup + conflict resolution)
        if self.arbiter:
            symbol = payload.get("symbol") or ""
            action = (
                payload.get("side")
                or payload.get("action")
                or payload.get("signal_type")
                or ""
            )
            raw_confidence = payload.get("confidence", 0.5)
            try:
                confidence = float(raw_confidence)
            except (TypeError, ValueError):
                logger.warning(
                    f"ARBITER: non-numeric confidence {raw_confidence!r}; defaulting to 0.5",
                    extra={"correlation_id": correlation_id},
                )
                confidence = 0.5
            strategy_id_raw = payload.get("strategy_id") or payload.get(
                "strategy", "unknown"
            )
            with stage_timing.stage("arbiter"):
                allowed, arb_reason = await self.arbiter.check(
                    symbol=symbol,
                    action=action,
                    confidence=confidence,
                    strategy_id=strategy_id_raw,
                    correlation_id=correlation_id,
                    # petrosa-cio#406: if Redis is unreachable, closes and reduce-only intents still pass.
                    closing=is_closing_intent(payload),
                )
            if not allowed:
                logger.info(
                    "ARBITER_SUPPRESSED: %s arbiter=%s",
                    arb_reason,
                    stage_timing.summary(),
                    extra={"correlation_id": correlation_id},
                )
                return

        # 4. Assemble Context
        decision_id = uuid.uuid4().hex
        # petrosa_k8s#1127: generate a synthetic position_id at admission time so
        # tradeengine can echo it as client_order_id for CIO position correlation.
        position_id = uuid.uuid4().hex[:16]
        try:
            # For trade.intent.*, we assume TriggerType.TRADE_INTENT.
            with stage_timing.stage("context"):
                context = await self.context_builder.build(
                    correlation_id=correlation_id,
                    decision_id=decision_id,
                    source_subject=msg.subject,
                    trigger_type=TriggerType.TRADE_INTENT,
                    payload=payload,
                )
            context.position_id = position_id
        except Exception as e:
            logger.error(
                f"Failed to build context: {e}",
                extra={"correlation_id": correlation_id},
            )
            return

        # 5. Run NurseEnforcer with a timeout guard.
        try:
            with stage_timing.stage("decision"):
                decision = await self.enforcer.audit(context)
        except Exception as e:
            logger.error(
                f"Enforcer critical failure: {e}",
                extra={"correlation_id": correlation_id},
            )
            return

        # 6. Route output.
        try:
            with stage_timing.stage("route"):
                await self.router.route(context, decision)
            logger.info(
                "DECISION_TIMING strategy=%s decision=%s symbol=%s stages=%s",
                context.strategy_id,
                context.decision_id,
                payload.get("symbol", "-"),
                stage_timing.summary(),
                extra={"correlation_id": correlation_id},
            )
        except Exception as e:
            logger.error(
                f"OutputRouter critical failure: {e}",
                extra={"correlation_id": correlation_id},
            )
