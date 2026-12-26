"""Tests for the Engine polling loop."""

from __future__ import annotations

from unittest.mock import MagicMock, Mock

import pytest

from kite_algo.broker.base import OrderResult
from kite_algo.broker.sim import SimBroker
from kite_algo.config import KiteConfig, TradingConfig
from kite_algo.engine import Engine, StrategyContext
from kite_algo.halt import clear_halt, read_halt, write_halt
from kite_algo.instruments import InstrumentSpec
from kite_algo.orders import TradeIntent
from kite_algo.persistence import SqliteStore
from kite_algo.resilience import OrderNotListed
from kite_algo.risk import RiskLimits, RiskManager


def _cfg(*, dry_run: bool = True, db_path: str | None = None) -> TradingConfig:
    return TradingConfig(
        broker="sim", dry_run=dry_run,
        db_path=db_path or "",
        poll_seconds=0,
        kite=KiteConfig(api_key="K", api_secret="S", access_token="T", user_id="U"),
    )


def _intent(**overrides) -> TradeIntent:
    d = dict(
        instrument=InstrumentSpec(symbol="RELIANCE", exchange="NSE"),
        side="BUY", quantity=1, order_type="LIMIT",
        product="CNC", limit_price=100.0,
    )
    d.update(overrides)
    return TradeIntent(**d)


def _lax_risk() -> RiskManager:
    """RiskManager with permissive limits so test intents pass."""
    return RiskManager(RiskLimits(
        max_order_quantity=1_000_000,
        max_single_order_inr=1e12,
        max_abs_position_per_symbol=1_000_000,
        max_notional_exposure_inr=1e12,
        max_leverage=100.0,
        max_margin_utilization=1.0,
        max_daily_loss_inr=1e12,
        respect_mis_cutoff=False,
        respect_market_hours=False,
        respect_freeze_qty=False,
        respect_lot_size=False,
    ))


class _Strat:
    name = "test"
    def __init__(self, intents_per_tick: list[list[TradeIntent]]):
        self._plan = iter(intents_per_tick)

    def on_tick(self, ctx: StrategyContext) -> list[TradeIntent]:
        try:
            return next(self._plan)
        except StopIteration:
            return []


# -----------------------------------------------------------------------------
# Run-once
# -----------------------------------------------------------------------------

class TestRunOnce:
    def test_dry_run_no_orders(self) -> None:
        broker = SimBroker()
        strategy = _Strat([[_intent()]])
        engine = Engine(
            broker=broker, config=_cfg(dry_run=True),
            strategy=strategy, risk=_lax_risk(),
        )
        engine.run_once()
        assert broker.get_positions() == []

    def test_live_run_produces_order(self) -> None:
        broker = SimBroker()
        strategy = _Strat([[_intent()]])
        engine = Engine(
            broker=broker, config=_cfg(dry_run=False),
            strategy=strategy, risk=_lax_risk(),
        )
        engine.run_once()
        # SimBroker fills; positions should reflect.
        pos = broker.get_positions()
        assert len(pos) == 1
        assert pos[0].quantity == 1

    def test_live_kite_engine_consumes_confirmation_token(self) -> None:
        broker = MagicMock()
        cfg = TradingConfig(
            broker="kite",
            dry_run=False,
            allow_live=True,
            live_enabled=True,
            confirm_token_required=True,
            order_token="EXPECTED",
            kite=KiteConfig(
                api_key="K", api_secret="S", access_token="T", user_id="U",
            ),
        )
        engine = Engine(
            broker=broker,
            config=cfg,
            strategy=_Strat([[]]),
            risk=_lax_risk(),
            confirm_token="WRONG",
        )

        with pytest.raises(SystemExit, match="did not match"):
            engine.run_once()
        broker.connect.assert_not_called()

        engine.confirm_token = "EXPECTED"
        engine.run_once()
        broker.connect.assert_called_once()
        broker.disconnect.assert_called_once()

    def test_persistence_logs_decision_and_order(self, tmp_path) -> None:
        db = tmp_path / "trading.sqlite"
        broker = SimBroker()
        strategy = _Strat([[_intent(strategy="testing")]])
        engine = Engine(
            broker=broker,
            config=_cfg(dry_run=False, db_path=str(db)),
            strategy=strategy, risk=_lax_risk(),
        )
        engine.run_once()

        store = SqliteStore(db)
        # At least one decision.
        decisions = store.query("SELECT * FROM decisions")
        assert len(decisions) >= 1
        # At least one order row.
        orders = store.query("SELECT * FROM orders")
        assert len(orders) >= 1

    def test_risk_rejection_persisted(self, tmp_path) -> None:
        """When risk vetos, we persist accepted=0 and don't call broker."""
        db = tmp_path / "trading.sqlite"
        broker = SimBroker()
        broker.place_order = MagicMock()  # ensure not called
        strategy = _Strat([[_intent(quantity=10_000_000)]])
        strict = RiskManager(RiskLimits(
            max_order_quantity=1,  # reject quantity > 1
            max_single_order_inr=1e12,
            max_abs_position_per_symbol=1_000_000,
            respect_mis_cutoff=False, respect_market_hours=False,
            respect_freeze_qty=False, respect_lot_size=False,
        ))
        engine = Engine(
            broker=broker, config=_cfg(dry_run=False, db_path=str(db)),
            strategy=strategy, risk=strict,
        )
        engine.run_once()

        broker.place_order.assert_not_called()
        store = SqliteStore(db)
        decisions = store.query("SELECT * FROM decisions WHERE accepted=0")
        assert len(decisions) == 1

    def test_a_strategy_can_sell_after_the_loss_limit(self) -> None:
        """And it can't buy any more."""
        broker = SimBroker()
        risk = RiskManager(RiskLimits(max_daily_loss_inr=1_000, respect_mis_cutoff=False, respect_market_hours=False))
        held: list[int] = []
        for side, quantity in ("BUY", 10), ("BUY", 5), ("SELL", 4), ("SELL", 6):
            Engine(
                broker=broker, config=_cfg(dry_run=False), risk=risk,
                strategy=_Strat([[_intent(side=side, quantity=quantity)]]),
            ).run_once()
            broker._cash = 900_000
            held.append(sum(p.quantity for p in broker.get_positions()))
        assert held == [10, 10, 6, 0]

    def test_empty_intents_no_error(self) -> None:
        broker = SimBroker()
        strategy = _Strat([[]])
        engine = Engine(
            broker=broker, config=_cfg(dry_run=False),
            strategy=strategy, risk=_lax_risk(),
        )
        engine.run_once()  # no errors


# -----------------------------------------------------------------------------
# Strategy exception handling
# -----------------------------------------------------------------------------

class TestStrategyExceptions:
    def test_strategy_exception_logged_not_raised(self, tmp_path) -> None:
        class Bad:
            name = "bad"
            def on_tick(self, ctx):
                raise RuntimeError("strategy bug")

        broker = SimBroker()
        db = tmp_path / "t.sqlite"
        engine = Engine(
            broker=broker, config=_cfg(dry_run=False, db_path=str(db)),
            strategy=Bad(), risk=_lax_risk(),
        )
        engine.run_once()  # no exception

        store = SqliteStore(db)
        errors = store.query("SELECT * FROM errors")
        assert any("strategy bug" in e["message"] for e in errors)

    def test_token_exception_halts_and_reraises(self, tmp_path, monkeypatch) -> None:
        """TokenException on order placement should trigger the halt
        sentinel + propagate (so the caller exits and re-runs login).
        """
        halt_file = tmp_path / "HALTED"
        monkeypatch.setenv("KITE_HALT_PATH", str(halt_file))

        TokenException = type("TokenException", (Exception,), {})
        broker = MagicMock()
        broker.place_order.side_effect = TokenException("expired")
        broker.get_positions.return_value = []
        broker.get_holdings.return_value = []
        broker.get_account_snapshot.return_value = Mock(
            user_id="U", net_liquidation=100_000,
            available_cash=100_000, margin_used=0, margin_available=100_000,
            currency="INR",
        )

        strategy = _Strat([[_intent()]])
        engine = Engine(
            broker=broker, config=_cfg(dry_run=False),
            strategy=strategy, risk=_lax_risk(),
        )
        with pytest.raises(Exception):
            engine.run_once()

        from kite_algo.halt import read_halt
        halt = read_halt()
        assert halt is not None
        assert "TokenException" in halt.reason


# -----------------------------------------------------------------------------
# Halt
# -----------------------------------------------------------------------------

class _BuysOnce:
    """Counts its trade as done as soon as it decides on it, as a real strategy may."""
    name = "buys-once"

    def __init__(self) -> None:
        self.bought = False

    def on_tick(self, ctx: StrategyContext) -> list[TradeIntent]:
        if self.bought:
            return []
        self.bought = True
        return [_intent()]


def _broker_with_open_order() -> MagicMock:
    """Takes every order as O1 and says that it is still open."""
    broker = MagicMock()
    broker.get_positions.return_value = []
    broker.get_holdings.return_value = []
    broker.get_account_snapshot.return_value = Mock(
        user_id="U", net_liquidation=100_000,
        available_cash=100_000, margin_used=0, margin_available=100_000,
        currency="INR",
    )
    broker.place_order.return_value = OrderResult(order_id="O1", status="SUBMITTED")
    broker.get_order_status.return_value = OrderResult(order_id="O1", status="OPEN")
    return broker


def _run_loop(engine: Engine, monkeypatch, *between_passes) -> None:
    """Run the loop with one step between two passes, and stop it after the last."""
    steps = iter(between_passes)
    monkeypatch.setattr(
        "kite_algo.engine.time.sleep", lambda _seconds: next(steps, engine.stop)(),
    )
    engine.run_forever()


class TestHaltPausesTheLoop:
    def test_strategy_is_asked_again_after_resume(self, monkeypatch, caplog) -> None:
        broker, strategy = SimBroker(), _BuysOnce()
        engine = Engine(
            broker=broker, config=_cfg(dry_run=False),
            strategy=strategy, risk=_lax_risk(),
        )
        bought: list[bool] = []

        def look() -> None:
            bought.append(strategy.bought)

        write_halt(reason="test", by="pytest")
        _run_loop(engine, monkeypatch, look, look, clear_halt, look)

        assert bought == [False, False, True]
        assert len(broker.get_positions()) == 1
        assert caplog.text.count("HALTED") == 1, "say it once, not at every pass"

    def test_run_once_does_not_ask_the_strategy(self) -> None:
        broker, strategy = SimBroker(), _BuysOnce()
        write_halt(reason="test", by="pytest")
        Engine(
            broker=broker, config=_cfg(dry_run=False),
            strategy=strategy, risk=_lax_risk(),
        ).run_once()
        assert not strategy.bought
        assert broker.get_positions() == []

    @pytest.mark.parametrize("seconds,checks", [(0, [1, 2, 3]), (60, [1, 1, 1])])
    def test_open_orders_are_still_followed(self, monkeypatch, seconds, checks) -> None:
        """At most once per interval, however fast the loop runs."""
        monkeypatch.setattr("kite_algo.engine._HALTED_ORDER_CHECK_SECONDS", seconds)
        broker = _broker_with_open_order()
        engine = Engine(
            broker=broker, config=_cfg(dry_run=False),
            strategy=_Strat([[_intent()]]), risk=_lax_risk(),
        )
        seen: list[int] = []

        def halt() -> None:
            broker.get_order_status.reset_mock()
            write_halt(reason="test", by="pytest")

        def count() -> None:
            seen.append(broker.get_order_status.call_count)

        _run_loop(engine, monkeypatch, halt, count, count, count)
        assert seen == checks

    def test_halt_during_a_pass_stops_the_orders_that_are_left(self, tmp_path) -> None:
        db = tmp_path / "trading.sqlite"
        broker = _broker_with_open_order()

        def place_and_halt(req) -> OrderResult:
            write_halt(reason="test", by="pytest")
            return OrderResult(order_id="O1", status="SUBMITTED")

        broker.place_order.side_effect = place_and_halt
        Engine(
            broker=broker, config=_cfg(dry_run=False, db_path=str(db)),
            strategy=_Strat([[_intent(), _intent()]]), risk=_lax_risk(),
        ).run_once()

        assert broker.place_order.call_count == 1
        refused = SqliteStore(db).query("SELECT * FROM decisions WHERE accepted=0")
        assert len(refused) == 1
        assert "HALTED" in refused[0]["reason"]

    def test_unknown_order_outcome_halts(self, monkeypatch) -> None:
        """The strategy doesn't see the order and would send it again."""
        order = {"transaction_type": "BUY", "quantity": 1, "exchange": "NSE",
                 "tradingsymbol": "RELIANCE", "tag": "KA1"}
        broker = _broker_with_open_order()
        broker.place_order.side_effect = OrderNotListed(order, "It is not in the order list.")
        engine = Engine(
            broker=broker, config=_cfg(dry_run=False),
            strategy=_Strat([[_intent(), _intent()], [_intent()]]), risk=_lax_risk(),
        )
        _run_loop(engine, monkeypatch, lambda: None)

        assert broker.place_order.call_count == 1
        halt = read_halt()
        assert halt is not None
        assert "BUY 1 NSE:RELIANCE, tag KA1" in halt.reason


# -----------------------------------------------------------------------------
# run_forever termination
# -----------------------------------------------------------------------------

class TestRunForever:
    def test_stop_exits_loop(self) -> None:
        broker = SimBroker()
        strategy = _Strat([[_intent()], [_intent()], [_intent()]])

        engine = Engine(
            broker=broker, config=_cfg(dry_run=True),
            strategy=strategy, risk=_lax_risk(),
        )

        # Call stop() in a separate thread after first tick.
        import threading, time as _t
        def killer():
            _t.sleep(0.05)
            engine.stop()
        threading.Thread(target=killer, daemon=True).start()

        engine.run_forever()  # should exit within ~poll interval after stop
        # Broker should have disconnected; calling connect again should work.
        broker.connect()
