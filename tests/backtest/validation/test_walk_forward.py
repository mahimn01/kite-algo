from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from kite_algo.backtest.metrics import compute_metrics
from kite_algo.backtest.models import (
    BacktestConfig,
    BacktestResults,
    DailyResult,
    EquityPoint,
)
from kite_algo.backtest.validation.walk_forward import WalkForwardValidator

from tests.backtest.validation.conftest import _zero_metrics


def _fake_run(df: pd.DataFrame, strategy: object, cfg: BacktestConfig) -> BacktestResults:
    # Deterministic synthetic Sharpe based on slice mean of column "x".
    if "x" in df.columns and len(df) >= 2:
        x = df["x"].to_numpy(dtype=float)
        mu = float(x.mean())
        sd = float(x.std(ddof=1))
        sharpe = (mu / sd) if sd > 1e-12 else 0.0
    else:
        sharpe = 0.0

    daily_results: list[DailyResult] = []
    equity = cfg.initial_capital
    eq_points: list[EquityPoint] = [
        EquityPoint(ts=df.index[0], equity=equity, cash=equity, position_value=0.0, drawdown_pct=0.0)
    ]
    for ts, row in df.iterrows():
        r = float(row.get("x", 0.0)) * 0.001
        equity *= (1.0 + r)
        daily_results.append(
            DailyResult(d=ts.date(), daily_return=r, daily_pnl=r * equity, end_equity=equity, n_trades_closed=0)
        )
        eq_points.append(
            EquityPoint(ts=ts, equity=equity, cash=equity, position_value=0.0, drawdown_pct=0.0)
        )

    metrics = _zero_metrics(sharpe=sharpe, n_years=len(df) / 252.0)
    return BacktestResults(
        config=cfg,
        trades=[],
        equity_curve=eq_points,
        daily_results=daily_results,
        metrics=metrics,
    )


class _DummyStrategy:
    name = "dummy"

    def on_bar(self, bar, history):  # noqa: ANN001
        return []


def _strategy_factory() -> _DummyStrategy:
    return _DummyStrategy()


def test_walk_forward_partitions_correctly() -> None:
    n = 1000
    rng = np.random.default_rng(0)
    idx = pd.date_range("2022-01-03", periods=n, freq="D")
    df = pd.DataFrame({"x": rng.normal(0.0, 1.0, size=n)}, index=idx)

    wfv = WalkForwardValidator(
        train_window_days=200,
        test_window_days=60,
        step_days=60,
        mode="rolling",
        purge_days=2,
        embargo_days=0,
    )
    cfg = BacktestConfig(initial_capital=1_000_000.0, bars_per_year=252.0)
    res = wfv.run(df, _strategy_factory, cfg, _fake_run)

    assert len(res.windows) >= 5
    for w in res.windows:
        assert w.train_end > w.train_start
        assert w.test_start >= w.train_end + pd.Timedelta(days=2)  # purge
        assert w.test_end > w.test_start
    # Aggregate fields populated.
    assert isinstance(res.aggregate_test_sharpe, float)
    assert -1.0 <= res.is_oos_correlation <= 1.0
    assert res.aggregate_test_max_dd_pct <= 0.0


def test_aggregate_sharpe_is_measured_like_every_other_sharpe() -> None:
    # Hourly bars (1,750 a year) but daily returns: only the days may be annualised.
    idx = pd.date_range("2022-01-03", periods=300, freq="D")
    df = pd.DataFrame({"x": np.random.default_rng(1).normal(0.5, 5.0, size=300)}, index=idx)
    cfg = BacktestConfig(bars_per_year=1750.0, warmup_bars=0)
    runs: list[BacktestResults] = []

    def run(window: pd.DataFrame, strategy: object, config: BacktestConfig) -> BacktestResults:
        runs.append(_fake_run(window, strategy, config))
        return runs[-1]

    wfv = WalkForwardValidator(
        train_window_days=200, test_window_days=60, step_days=60, purge_days=2, embargo_days=0,
    )
    res = wfv.run(df, _strategy_factory, cfg, run)

    assert len(res.windows) == 1
    only_test_run = runs[-1]
    expected = compute_metrics([], only_test_run.equity_curve, only_test_run.daily_results, cfg)
    assert res.aggregate_test_sharpe == pytest.approx(expected.sharpe)


def test_warm_up_bars_come_from_before_the_test_window() -> None:
    idx = pd.date_range("2022-01-03", periods=300, freq="D")
    df = pd.DataFrame({"x": np.random.default_rng(1).normal(0.5, 5.0, size=300)}, index=idx)
    cfg = BacktestConfig(warmup_bars=50)

    def run(window: pd.DataFrame, strategy: object, config: BacktestConfig) -> BacktestResults:
        # Like the real engine, this can't trade in its first warmup_bars bars.
        window = window.copy()
        window.iloc[: config.warmup_bars] = 0.0
        return _fake_run(window, strategy, config)

    wfv = WalkForwardValidator(
        train_window_days=200, test_window_days=60, step_days=60, purge_days=2, embargo_days=0,
    )
    res = wfv.run(df, _strategy_factory, cfg, run)

    (w,) = res.windows
    whole_window = _fake_run(df.loc[w.test_start : w.test_end], None, cfg)
    expected = compute_metrics([], whole_window.equity_curve, whole_window.daily_results, cfg)
    assert res.aggregate_test_sharpe == pytest.approx(expected.sharpe)
    assert w.test_metrics.sharpe == pytest.approx(expected.sharpe)


def test_walk_forward_anchored_keeps_train_start_fixed() -> None:
    n = 800
    idx = pd.date_range("2022-01-03", periods=n, freq="D")
    df = pd.DataFrame({"x": np.zeros(n)}, index=idx)
    wfv = WalkForwardValidator(
        train_window_days=180, test_window_days=60, step_days=60,
        mode="anchored", purge_days=1, embargo_days=0,
    )
    cfg = BacktestConfig()
    res = wfv.run(df, _strategy_factory, cfg, _fake_run)
    starts = {w.train_start for w in res.windows}
    assert len(starts) == 1, f"anchored mode must have one train_start, got {starts}"
