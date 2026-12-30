"""
Unit tests for #236: ContextBuilder._fetch_portfolio_and_risk connect-error
retry with short backoff.

petrosa-cio#236's incident log showed:
  "Failed to fetch portfolio/risk: All connection attempts failed"
— httpx.ConnectError, a fast TCP-level failure. Previously a single failed
attempt fell straight through to the conservative safe-default fallback
(gross_exposure=1.0, orders=999 — a trigger-blocking response) even for a
one-off transient blip. This adds a short, bounded retry scoped to
httpx.ConnectError specifically (not httpx.ReadTimeout — #199 already
trimmed the read timeout to keep the decision window tight, and retrying a
slow timeout would reintroduce that burn).

Covers:
  - A transient ConnectError that clears within the retry budget returns the
    real portfolio/risk data (no gap recorded, no fallback defaults).
  - A persistent ConnectError across all attempts still falls back to the
    existing conservative defaults, with the existing gap/availability
    contract unchanged, after exhausting the retry budget (not on the first
    failure).
  - A non-ConnectError exception (e.g. httpx.ReadTimeout, a generic
    exception) is NOT retried — single attempt only, preserving #199's
    timeout-budget precedent.
"""

import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from cio.core import context_builder as context_builder_module
from cio.core.context_builder import ContextBuilder
from cio.models import ContextGap

_PORTFOLIO_SUCCESS_PAYLOAD = {
    "portfolio": {
        "gross_exposure": 0.2,
        "same_asset_pct": 0.1,
        "open_positions_count": 2,
    },
    "risk_limits": {
        "max_drawdown_pct": 0.1,
        "max_orders_global": 50,
        "max_orders_per_symbol": 5,
        "max_position_size_usd": 1000.0,
    },
    "env_stats": {"available_capital_usd": 5000.0},
}


def _make_builder(clock=None) -> ContextBuilder:
    return ContextBuilder(
        data_manager_url="http://dm",
        tradeengine_url="http://te",
        clock=clock,
    )


def _success_response():
    from unittest.mock import MagicMock

    return MagicMock(
        raise_for_status=lambda: None,
        json=lambda: _PORTFOLIO_SUCCESS_PAYLOAD,
    )


@pytest.mark.asyncio
async def test_transient_connect_error_recovers_within_retry_budget():
    builder = _make_builder()
    builder.client.get = AsyncMock(
        side_effect=[
            httpx.ConnectError("All connection attempts failed"),
            _success_response(),
        ]
    )

    gaps: list[ContextGap] = []
    availability = {"portfolio": True}
    portfolio, risk, env_stats = await builder._fetch_portfolio_and_risk(
        "BTCUSDT", "cid-1", gaps=gaps, availability=availability
    )

    assert portfolio.gross_exposure == 0.2
    assert portfolio.open_positions_count == 2
    assert risk.max_orders_global == 50
    assert env_stats["available_capital_usd"] == 5000.0
    assert not gaps, "a recovered transient failure must not record a gap"
    assert availability["portfolio"] is True
    assert builder.client.get.await_count == 2

    await builder.close()


@pytest.mark.asyncio
async def test_signal_stop_contract_is_requested_with_state_context():
    builder = _make_builder()
    response = _success_response()
    response.json = lambda: {
        **_PORTFOLIO_SUCCESS_PAYLOAD,
        "risk_limits": {
            **_PORTFOLIO_SUCCESS_PAYLOAD["risk_limits"],
            "stop_contract": {
                "version": 1,
                "stop_pct": 0.03,
                "source": "derived",
                "placeable": True,
            },
        },
    }
    builder.client.get = AsyncMock(return_value=response)

    _, risk, _ = await builder._fetch_portfolio_and_risk(
        "BTCUSDT",
        "cid-contract",
        side="LONG",
        stop_loss_pct=0.02,
        reference_price=50_000.0,
        timeframe="5m",
        strategy_id="strategy-a",
    )

    request_url = builder.client.get.await_args.args[0]
    assert "stop_contract_version=1" in request_url
    assert "stop_loss_pct=0.02" in request_url
    assert "reference_price=50000.0" in request_url
    assert "timeframe=5m" in request_url
    assert "strategy_id=strategy-a" in request_url
    assert risk.stop_contract["stop_pct"] == pytest.approx(0.03)

    await builder.close()


@pytest.mark.asyncio
async def test_persistent_connect_error_exhausts_retries_then_falls_back(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="cio.core.context_builder")
    builder = _make_builder()
    builder.client.get = AsyncMock(
        side_effect=httpx.ConnectError("All connection attempts failed")
    )

    gaps: list[ContextGap] = []
    availability = {"portfolio": True}
    portfolio, risk, env_stats = await builder._fetch_portfolio_and_risk(
        "BTCUSDT", "cid-2", gaps=gaps, availability=availability
    )

    # Existing safe-default contract (P1.4-AC2, #132) is unchanged.
    assert portfolio.gross_exposure == 1.0
    assert portfolio.open_positions_count == 999
    assert risk.max_orders_global == 0
    assert env_stats["open_orders_global"] == 999
    assert len(gaps) == 1
    assert gaps[0].surface == "portfolio"
    assert gaps[0].reason.startswith("fetch_error:")
    assert availability["portfolio"] is False

    # te#840: retries run until the time budget (75 s by default) is spent, on the fake clock.
    attempts = builder.client.get.await_count
    assert attempts > 3
    retry_records = [
        r for r in caplog.records if "PORTFOLIO_FETCH_CONNECT_RETRY" in r.message
    ]
    assert len(retry_records) == attempts - 1, "one retry log per retried attempt"
    assert all("exc_type=ConnectError" in r.getMessage() for r in retry_records)
    assert context_builder_module._monotonic() <= (
        context_builder_module._PORTFOLIO_CONNECT_RETRY_BUDGET_S
    )

    error_records = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "Failed to fetch portfolio/risk" in r.message
    ]
    assert error_records, "final exhaustion must still log the existing ERROR line"
    assert "exc_type=ConnectError" in error_records[-1].getMessage()

    await builder.close()


@pytest.mark.asyncio
async def test_read_timeout_is_not_retried():
    """A slow failure (ReadTimeout) must fall straight to the existing
    fallback in a single attempt — retrying it would reintroduce the
    decision-window burn #199 fixed."""
    builder = _make_builder()
    builder.client.get = AsyncMock(side_effect=httpx.ReadTimeout(""))

    gaps: list[ContextGap] = []
    portfolio, risk, env_stats = await builder._fetch_portfolio_and_risk(
        "BTCUSDT", "cid-3", gaps=gaps
    )

    assert portfolio.open_positions_count == 999
    assert len(gaps) == 1
    assert builder.client.get.await_count == 1, (
        "ReadTimeout must not be retried, only httpx.ConnectError"
    )

    await builder.close()


@pytest.mark.asyncio
async def test_generic_exception_is_not_retried():
    builder = _make_builder()
    builder.client.get = AsyncMock(side_effect=RuntimeError("boom"))

    gaps: list[ContextGap] = []
    portfolio, _risk, _env_stats = await builder._fetch_portfolio_and_risk(
        "BTCUSDT", "cid-4", gaps=gaps
    )

    assert portfolio.open_positions_count == 999
    assert builder.client.get.await_count == 1

    await builder.close()


@pytest.mark.asyncio
async def test_without_gaps_collector_preserves_legacy_contract():
    """Existing direct-call test paths (no gaps kwarg) must keep working."""
    builder = _make_builder()
    builder.client.get = AsyncMock(
        side_effect=httpx.ConnectError("All connection attempts failed")
    )

    portfolio, risk, env_stats = await builder._fetch_portfolio_and_risk(
        "BTCUSDT", "cid-5"
    )
    assert portfolio.open_positions_count == 999
    assert risk.max_orders_global == 0
    assert env_stats["open_orders_global"] == 999

    await builder.close()


@pytest.mark.asyncio
async def test_recent_cache_is_used_after_connect_error(monkeypatch, caplog):
    monkeypatch.setattr(context_builder_module, "_PORTFOLIO_FETCH_MAX_RETRIES", 0)
    now = [100.0]
    builder = _make_builder(clock=lambda: now[0])
    builder.client.get = AsyncMock(
        side_effect=[
            _success_response(),
            httpx.ConnectError("All connection attempts failed"),
        ]
    )

    await builder._fetch_portfolio_and_risk("BTCUSDT", "cid-cache-1")
    now[0] = 101.5
    gaps: list[ContextGap] = []
    availability = {"portfolio": True}
    portfolio, risk, env_stats = await builder._fetch_portfolio_and_risk(
        "BTCUSDT", "cid-cache-2", gaps=gaps, availability=availability
    )

    assert portfolio.gross_exposure == 0.2
    assert risk.max_orders_global == 50
    assert env_stats["available_capital_usd"] == 5000.0
    assert [gap.reason for gap in gaps] == ["portfolio_state_stale_cache"]
    assert availability["portfolio"] is False
    assert any(
        "PORTFOLIO_FETCH_STALE_CACHE_USED age_s=1.500" in r.message
        for r in caplog.records
    )

    await builder.close()


@pytest.mark.asyncio
async def test_expired_cache_keeps_fail_closed_fallback(monkeypatch):
    monkeypatch.setattr(context_builder_module, "_PORTFOLIO_FETCH_MAX_RETRIES", 0)
    now = [100.0]
    builder = _make_builder(clock=lambda: now[0])
    builder.client.get = AsyncMock(
        side_effect=[
            _success_response(),
            httpx.ConnectError("All connection attempts failed"),
        ]
    )

    await builder._fetch_portfolio_and_risk("BTCUSDT", "cid-expired-1")
    now[0] = 220.0
    portfolio, risk, env_stats = await builder._fetch_portfolio_and_risk(
        "BTCUSDT", "cid-expired-2"
    )

    assert portfolio.gross_exposure == 1.0
    assert portfolio.open_positions_count == 999
    assert risk.max_orders_global == 0
    assert env_stats["open_orders_global"] == 999

    await builder.close()


@pytest.mark.asyncio
async def test_cache_is_scoped_per_symbol(monkeypatch):
    monkeypatch.setattr(context_builder_module, "_PORTFOLIO_FETCH_MAX_RETRIES", 0)
    now = [100.0]
    builder = _make_builder(clock=lambda: now[0])
    builder.client.get = AsyncMock(
        side_effect=[
            _success_response(),
            httpx.ConnectError("All connection attempts failed"),
        ]
    )

    await builder._fetch_portfolio_and_risk("BTCUSDT", "cid-symbol-1")
    now[0] = 101.0
    portfolio, _risk, env_stats = await builder._fetch_portfolio_and_risk(
        "ETHUSDT", "cid-symbol-2"
    )

    assert portfolio.gross_exposure == 1.0
    assert portfolio.open_positions_count == 999
    assert env_stats["open_orders_global"] == 999

    await builder.close()


@pytest.mark.asyncio
async def test_qa_shadow_mode_uses_neutral_context_without_execution_service(
    monkeypatch,
):
    monkeypatch.setenv("QA_SHADOW_MODE", "true")
    monkeypatch.setenv("NATS_TOPIC_INTENTS", "qa.cio.intent.trading")
    monkeypatch.setattr(context_builder_module, "_PORTFOLIO_FETCH_MAX_RETRIES", 0)
    builder = _make_builder()
    builder.client.get = AsyncMock(
        side_effect=httpx.ConnectError("execution service unavailable")
    )

    portfolio, risk, env_stats = await builder._fetch_portfolio_and_risk(
        "BTCUSDT", "cid-shadow", provenance={}
    )

    assert portfolio.gross_exposure == 0.0
    assert portfolio.open_positions_count == 0
    assert risk.max_orders_global == 50
    assert env_stats["open_orders_global"] == 0
    assert "_context_mode" not in env_stats
    assert "_execution_service_contacted" not in env_stats
    builder.client.get.assert_awaited_once()
    await builder.close()


@pytest.mark.asyncio
async def test_qa_shadow_mode_with_non_qa_intent_keeps_fail_safe_defaults(monkeypatch):
    monkeypatch.setenv("QA_SHADOW_MODE", "true")
    monkeypatch.setenv("NATS_TOPIC_INTENTS", "cio.intent.trading")
    monkeypatch.setattr(context_builder_module, "_PORTFOLIO_FETCH_MAX_RETRIES", 0)
    builder = _make_builder()
    builder.client.get = AsyncMock(
        side_effect=httpx.ConnectError("execution service unavailable")
    )

    portfolio, risk, env_stats = await builder._fetch_portfolio_and_risk(
        "BTCUSDT", "cid-shadow-production-subject"
    )

    assert portfolio.gross_exposure == 1.0
    assert portfolio.open_positions_count == 999
    assert risk.max_orders_global == 0
    assert env_stats["open_orders_global"] == 999
    builder.client.get.assert_awaited_once()
    await builder.close()


@pytest.mark.asyncio
async def test_intent_prefix_without_qa_shadow_mode_keeps_fail_safe_defaults(
    monkeypatch,
):
    monkeypatch.delenv("QA_SHADOW_MODE", raising=False)
    monkeypatch.setenv("NATS_TOPIC_INTENTS", "qa.cio.intent.trading")
    monkeypatch.setattr(context_builder_module, "_PORTFOLIO_FETCH_MAX_RETRIES", 0)
    builder = _make_builder()
    builder.client.get = AsyncMock(
        side_effect=httpx.ConnectError("execution service unavailable")
    )

    portfolio, risk, env_stats = await builder._fetch_portfolio_and_risk(
        "BTCUSDT", "cid-prefix-only"
    )

    assert portfolio.gross_exposure == 1.0
    assert portfolio.open_positions_count == 999
    assert risk.max_orders_global == 0
    assert env_stats["open_orders_global"] == 999
    await builder.close()


# --- petrosa-tradeengine#840: the rollout gap and typed failures ------------------------------


@pytest.mark.asyncio
async def test_rollout_gap_of_a_minute_is_bridged_by_the_connect_retry(
    fake_portfolio_retry_clock,
):
    """A one-replica tradeengine rollout refuses connections for ~50-63 s (measured 2026-11-06)."""
    builder = _make_builder()
    clock = fake_portfolio_retry_clock

    async def get(url):
        if clock[0] < 60.0:
            raise httpx.ConnectError("All connection attempts failed")
        return _success_response()

    builder.client.get = AsyncMock(side_effect=get)
    gaps: list[ContextGap] = []
    availability = {"portfolio": True}
    portfolio, risk, _env = await builder._fetch_portfolio_and_risk(
        "BTCUSDT", "cid-rollout", gaps=gaps, availability=availability
    )

    assert portfolio.gross_exposure == 0.2  # the real state, not the blocking defaults
    assert portfolio.open_positions_count == 2
    assert gaps == [] and availability["portfolio"] is True
    assert 60.0 <= clock[0] <= context_builder_module._PORTFOLIO_CONNECT_RETRY_BUDGET_S

    await builder.close()


@pytest.mark.asyncio
async def test_connect_retry_stops_at_the_configured_budget(
    monkeypatch, fake_portfolio_retry_clock
):
    monkeypatch.setattr(
        context_builder_module, "_PORTFOLIO_CONNECT_RETRY_BUDGET_S", 3.0
    )
    builder = _make_builder()
    builder.client.get = AsyncMock(side_effect=httpx.ConnectError("refused"))

    portfolio, _risk, _env = await builder._fetch_portfolio_and_risk("BTCUSDT", "cid-b")

    assert portfolio.open_positions_count == 999  # the fail-safe block is unchanged
    assert fake_portfolio_retry_clock[0] <= 3.0
    # backoffs 0.25 + 0.5 + 1 = 1.75 s fit, the next (2 s) would exceed 3 s
    assert builder.client.get.await_count == 4

    await builder.close()


@pytest.mark.asyncio
async def test_a_timeout_is_logged_with_its_type_not_an_empty_message(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="cio.core.context_builder")
    builder = _make_builder()
    builder.client.get = AsyncMock(side_effect=httpx.ReadTimeout(""))
    gaps: list[ContextGap] = []

    await builder._fetch_portfolio_and_risk("BTCUSDT", "cid-t", gaps=gaps)

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any(
        "Failed to fetch portfolio/risk: exc_type=ReadTimeout detail=<empty>" in m
        for m in errors
    )
    assert gaps[0].reason == "fetch_error: ReadTimeout: <empty>"
    assert builder.client.get.await_count == 1  # #199: timeouts are still not retried

    await builder.close()


# --- the signal's freshness bounds the retry (te#840) -----------------------------------------


@pytest.mark.parametrize(
    ("timestamp", "expected_age"),
    [
        ("2026-11-06T20:00:00+00:00", 100.0),
        ("2026-11-06T20:00:00Z", 100.0),
        ("2026-11-06T20:00:00", 100.0),  # naive is UTC
        (1793995200.0, 100.0),  # epoch seconds
        (1793995200000, 100.0),  # epoch milliseconds
    ],
)
def test_signal_age_from_the_intent_timestamp(timestamp, expected_age):
    now = 1793995300.0  # 2026-11-06T20:01:40Z
    age = context_builder_module.signal_age_seconds({"timestamp": timestamp}, now=now)
    assert age == pytest.approx(expected_age)


@pytest.mark.parametrize("raw", [None, "", "not a time", True])
def test_unknown_signal_age_gives_no_freshness_budget(raw):
    payload = {} if raw is None else {"timestamp": raw}
    assert context_builder_module.signal_age_seconds(payload) is None
    assert context_builder_module.freshness_budget_seconds(payload) is None


def test_freshness_budget_is_max_age_minus_reserve_minus_age():
    now = 1793995300.0
    budget = context_builder_module.freshness_budget_seconds(
        {"timestamp": now - 200.0}, now=now
    )
    # 300 s max age (tradeengine's default) - 60 s decision reserve - 200 s already old
    assert budget == pytest.approx(40.0)
    assert (
        context_builder_module.freshness_budget_seconds(
            {"timestamp": now - 400.0}, now=now
        )
        == 0.0
    )


@pytest.mark.asyncio
async def test_retry_stops_at_the_signal_deadline_with_a_named_block(
    caplog, fake_portfolio_retry_clock
):
    import logging

    caplog.set_level(logging.INFO, logger="cio.core.context_builder")
    builder = _make_builder()
    builder.client.get = AsyncMock(side_effect=httpx.ConnectError("refused"))
    gaps: list[ContextGap] = []
    availability = {"portfolio": True}

    portfolio, risk, _env = await builder._fetch_portfolio_and_risk(
        "BTCUSDT",
        "cid-fresh",
        strategy_id="iceberg_detector",
        gaps=gaps,
        availability=availability,
        freshness_budget_s=10.0,
    )

    assert portfolio.open_positions_count == 999 and risk.max_orders_global == 0
    assert availability["portfolio"] is False
    assert len(gaps) == 1
    assert gaps[0].reason.startswith("signal_freshness_deadline:")
    assert (
        fake_portfolio_retry_clock[0] <= 10.0
    )  # never waited past the signal's freshness
    assert any(
        "PORTFOLIO_FETCH_SIGNAL_DEADLINE" in r.getMessage() for r in caplog.records
    )

    await builder.close()


@pytest.mark.asyncio
async def test_a_fresh_signal_keeps_the_full_retry_budget(fake_portfolio_retry_clock):
    builder = _make_builder()
    clock = fake_portfolio_retry_clock

    async def get(url):
        if clock[0] < 60.0:
            raise httpx.ConnectError("refused")
        return _success_response()

    builder.client.get = AsyncMock(side_effect=get)
    gaps: list[ContextGap] = []
    portfolio, _risk, _env = await builder._fetch_portfolio_and_risk(
        "BTCUSDT", "cid-ok", gaps=gaps, freshness_budget_s=230.0
    )

    assert portfolio.open_positions_count == 2 and gaps == []

    await builder.close()


# --- quiet connect retries during a tradeengine rollout ---------------------------------------


async def _fetch_with_te_down_for(
    down_s: float, clock: Any, caplog: Any, budget_s: float | None = None
) -> tuple[Any, list[tuple[int, float]], list[Any], int]:
    """Fetch while tradeengine refuses connections for ``down_s`` seconds of the fake clock.

    Returns the portfolio, (level, elapsed_s) of each retry line, the other WARNING+ records and
    the number of HTTP attempts.
    """
    caplog.set_level(logging.DEBUG, logger="cio.core.context_builder")
    builder = _make_builder()

    async def get(url: Any) -> Any:
        if clock[0] < down_s:
            raise httpx.ConnectError("All connection attempts failed")
        return _success_response()

    with patch.object(builder.client, "get", AsyncMock(side_effect=get)) as mocked:
        portfolio, _risk, _env = await builder._fetch_portfolio_and_risk(
            "BTCUSDT", "cid-quiet", freshness_budget_s=budget_s
        )
        attempts = mocked.await_count
    await builder.close()
    records = [r for r in caplog.records if r.name == "cio.core.context_builder"]
    is_retry = [
        r.getMessage().startswith("PORTFOLIO_FETCH_CONNECT_RETRY") for r in records
    ]
    retries = [
        (r.levelno, float(r.getMessage().split("elapsed_s=")[1].split()[0]))
        for r, retry in zip(records, is_retry, strict=True)
        if retry
    ]
    others = [
        r
        for r, retry in zip(records, is_retry, strict=True)
        if not retry and r.levelno >= logging.WARNING
    ]
    return portfolio, retries, others, attempts


@pytest.mark.asyncio
async def test_a_short_rollout_gap_logs_no_warning(
    caplog: Any, fake_portfolio_retry_clock: Any
) -> None:
    """The 2026-12-30 08:53Z rollout: retries 1 to 5 in about 4 s, then a normal answer."""
    portfolio, retries, others, attempts = await _fetch_with_te_down_for(
        4.0, fake_portfolio_retry_clock, caplog
    )

    assert portfolio.gross_exposure == 0.2
    assert attempts == 6
    assert [level for level, _elapsed in retries] == [logging.INFO] * 5
    assert others == []


@pytest.mark.asyncio
async def test_a_retry_still_failing_after_the_quiet_window_is_a_warning(
    caplog: Any, fake_portfolio_retry_clock: Any
) -> None:
    portfolio, retries, _others, _attempts = await _fetch_with_te_down_for(
        60.0, fake_portfolio_retry_clock, caplog
    )

    assert portfolio.gross_exposure == 0.2
    early = [level for level, elapsed in retries if elapsed < 30.0]
    late = [level for level, elapsed in retries if elapsed >= 30.0]
    assert early == [logging.INFO] * 10
    assert late == [logging.WARNING] * 6


@pytest.mark.asyncio
async def test_the_quiet_window_does_not_change_the_retries_or_the_final_error(
    caplog: Any, fake_portfolio_retry_clock: Any
) -> None:
    runs = []
    for quiet_s in (0.0, 30.0):
        caplog.clear()
        fake_portfolio_retry_clock[0] = 0.0
        with patch.object(
            context_builder_module, "_PORTFOLIO_CONNECT_RETRY_QUIET_S", quiet_s
        ):
            portfolio, retries, others, attempts = await _fetch_with_te_down_for(
                1e9, fake_portfolio_retry_clock, caplog
            )
        assert portfolio.open_positions_count == 999  # the fail-safe block
        assert [(r.levelno, r.getMessage().split(":")[0]) for r in others] == [
            (logging.ERROR, "Failed to fetch portfolio/risk")
        ]
        runs.append((attempts, [elapsed for _level, elapsed in retries]))
    assert runs[0] == runs[1]


@pytest.mark.asyncio
async def test_a_failure_inside_the_quiet_window_still_ends_in_an_error(
    caplog: Any, fake_portfolio_retry_clock: Any
) -> None:
    """A signal with 10 s left is blocked while every retry was quiet: the ERROR must remain."""
    portfolio, retries, others, _attempts = await _fetch_with_te_down_for(
        1e9, fake_portfolio_retry_clock, caplog, budget_s=10.0
    )

    assert portfolio.open_positions_count == 999
    assert retries and {level for level, _elapsed in retries} == {logging.INFO}
    assert [r.levelno for r in others] == [logging.ERROR]
    assert others[0].getMessage().startswith("PORTFOLIO_FETCH_SIGNAL_DEADLINE")
