"""Expected blocks are logged once per decision, at INFO (#515)."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from test_posterior_sizing_297 import _context as sizing_context
from test_posterior_sizing_297 import _rounds
from test_regime_policy_294 import _context as regime_context
from test_regime_policy_294 import _regime

from cio.core.confidence_calibration import ConfidenceCalibrationService
from cio.core.engine import REGIME_HARD_BLOCKS
from cio.core.orchestrator import Orchestrator
from cio.models import DecisionResult, RegimeEnum, TriggerContext, TriggerType


class _Calibration:
    async def status(self, strategy_id: str) -> dict:
        return {"strategy_id": strategy_id, "calibrated": False}


def _decide(
    context: TriggerContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: str | None = "log_only",
) -> DecisionResult:
    """Run the real engine. In ``log_only``, the default, it runs twice per decision.

    A ``mode`` of None means no calibration service: one run, never calibrated.
    """
    monkeypatch.setenv("CIO_CALIBRATION_MODE", mode or "log_only")
    calibration = cast(ConfidenceCalibrationService, _Calibration()) if mode else None
    with (
        patch("cio.core.orchestrator.StrategyAssessor") as strategy,
        patch("cio.core.orchestrator.ActionClassifier") as classifier,
        caplog.at_level(logging.DEBUG),
    ):
        strategy.return_value.assess = AsyncMock(return_value=MagicMock())
        classifier.return_value.classify = AsyncMock(return_value=MagicMock())
        orchestrator = Orchestrator(calibration_service=calibration)
        return asyncio.run(orchestrator.run(context))


def _levels(caplog: pytest.LogCaptureFixture, *texts: str) -> list[int]:
    return [
        record.levelno
        for record in caplog.records
        if any(text in record.getMessage() for text in texts)
    ]


@pytest.mark.parametrize("kind", [RegimeEnum.CHOPPY, RegimeEnum.CAPITULATION])
def test_a_regime_block_is_logged_once_at_info(kind, monkeypatch, caplog):
    context = regime_context(_regime(kind=kind, age=timedelta(minutes=2)))
    decision = _decide(context, monkeypatch, caplog)

    assert decision.hard_blocked is True
    assert decision.hard_block_reason == REGIME_HARD_BLOCKS[kind]
    assert _levels(caplog, "HARD BLOCK", "hard block") == [logging.INFO]
    assert f"Reason: {REGIME_HARD_BLOCKS[kind]}" in caplog.text


def test_a_data_integrity_flag_is_logged_once_at_info(monkeypatch, caplog):
    context = sizing_context(
        wins=180,
        losses=20,
        rounds=_rounds(
            oldest_open_round_opened_at=datetime.now(UTC) - timedelta(days=3),
            median_holding_seconds=4 * 3600,
        ),
    )
    _decide(context, monkeypatch, caplog)

    assert _levels(caplog, "DATA_INTEGRITY") == [logging.INFO]


@pytest.mark.parametrize("mode", [None, "log_only", "enforce"])
def test_a_review_skipped_on_a_stale_regime_still_logs_the_flag(
    mode, monkeypatch, caplog
):
    context = sizing_context(
        wins=180,
        losses=20,
        rounds=_rounds(
            oldest_open_round_opened_at=datetime.now(UTC) - timedelta(days=3),
            median_holding_seconds=4 * 3600,
        ),
    ).model_copy(
        update={
            "trigger_type": TriggerType.SCHEDULED_REVIEW,
            "regime": _regime(age=timedelta(days=1)),
        }
    )
    decision = _decide(context, monkeypatch, caplog, mode)

    assert decision.thought_trace == "REVIEW_REGIME_UNAVAILABLE"
    assert _levels(caplog, "DATA_INTEGRITY") == [logging.INFO]


def test_a_flag_on_a_decision_that_sized_nothing_is_not_logged(monkeypatch, caplog):
    """Without a win rate there is no size, so the flag changed nothing."""
    context = sizing_context(
        wins=0,
        losses=0,
        rounds=_rounds(
            oldest_open_round_opened_at=datetime.now(UTC) - timedelta(days=3),
            median_holding_seconds=4 * 3600,
        ),
    )
    _decide(context, monkeypatch, caplog)

    assert _levels(caplog, "DATA_INTEGRITY") == []


def test_a_risk_limit_block_stays_a_warning(monkeypatch, caplog):
    context = regime_context(_regime(age=timedelta(minutes=2)))
    context = context.model_copy(
        update={"global_drawdown_pct": context.risk_limits.max_drawdown_pct}
    )
    decision = _decide(context, monkeypatch, caplog)

    assert decision.hard_blocked is True
    assert _levels(caplog, "HARD BLOCK DETECTED") == [logging.WARNING]
    assert logging.WARNING in _levels(caplog, "Risk gate triggered")
