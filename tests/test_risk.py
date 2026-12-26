"""Tests for RiskManager + RiskLimits + RiskViolation taxonomy."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import Mock

import pytest

from kite_algo.broker.base import AccountSnapshot, MarketDataSnapshot, Position
from kite_algo.instruments import InstrumentSpec
from kite_algo.market_rules import IST
from kite_algo.orders import TradeIntent
from kite_algo.risk import (
    RiskLimits,
    RiskManager,
    RiskViolation,
    _underlying_for,
    risk_limits_from_env,
)


def _spec(symbol="RELIANCE", exchange="NSE") -> InstrumentSpec:
    return InstrumentSpec(symbol=symbol, exchange=exchange)


def _account(*, net=1_000_000.0, used=0.0, avail=1_000_000.0) -> AccountSnapshot:
    return AccountSnapshot(
        user_id="U", net_liquidation=net, available_cash=avail,
        margin_used=used, margin_available=avail, currency="INR",
    )


def _snap(spec, last=1340.0) -> MarketDataSnapshot:
    return MarketDataSnapshot(
        instrument=spec, last=last, bid=last - 0.5, ask=last + 0.5,
        volume=100, open=last, high=last, low=last, close=last,
    )


def _make_broker(positions=None, account=None) -> Mock:
    b = Mock()
    b.get_positions.return_value = positions or []
    b.get_holdings.return_value = []
    b.get_account_snapshot.return_value = account or _account()
    return b


def _intent(**overrides) -> TradeIntent:
    defaults = dict(
        instrument=_spec(),
        side="BUY", quantity=1, order_type="LIMIT",
        product="CNC", limit_price=1340.0,
    )
    defaults.update(overrides)
    return TradeIntent(**defaults)


@pytest.fixture
def rm() -> RiskManager:
    return RiskManager(RiskLimits(
        max_order_quantity=100,
        max_single_order_inr=500_000.0,
        max_abs_position_per_symbol=500,
        max_notional_exposure_inr=10_000_000.0,
        max_margin_utilization=0.8,
        max_daily_loss_inr=50_000.0,
        allow_short=False,
        respect_mis_cutoff=False,  # tests don't run at market hours
        respect_market_hours=False,
        respect_freeze_qty=True,
        respect_lot_size=True,
    ))


class TestOrderShape:
    def test_zero_quantity_rejected(self, rm) -> None:
        with pytest.raises(RiskViolation, match="QUANTITY_NOT_POSITIVE"):
            rm.validate(_intent(quantity=0), _make_broker(), _snap_fn())

    def test_negative_quantity_rejected(self, rm) -> None:
        with pytest.raises(RiskViolation):
            rm.validate(_intent(quantity=-1), _make_broker(), _snap_fn())

    def test_over_max_order_qty(self, rm) -> None:
        with pytest.raises(RiskViolation, match="ORDER_QTY_EXCEEDED"):
            rm.validate(_intent(quantity=1000), _make_broker(), _snap_fn())


class TestSingleOrderNotional:
    def test_large_notional_rejected(self, rm) -> None:
        with pytest.raises(RiskViolation, match="SINGLE_ORDER_NOTIONAL_EXCEEDED"):
            # 50 * 50_000 = 2.5M > 500k cap
            rm.validate(
                _intent(quantity=50, limit_price=50_000),
                _make_broker(), _snap_fn(50_000),
            )

    def test_within_cap_allowed(self, rm) -> None:
        # 10 * 1340 = 13400, well under 500k
        rm.validate(_intent(quantity=10), _make_broker(), _snap_fn())


class TestPositionCeiling:
    def test_resulting_over_ceiling_rejected(self, rm) -> None:
        pos = [Position(instrument=_spec(), product="CNC",
                        quantity=495, avg_price=1300, last_price=1340)]
        with pytest.raises(RiskViolation, match="POSITION_CEILING"):
            rm.validate(_intent(quantity=10), _make_broker(positions=pos),
                        _snap_fn())


class TestShortAllowed:
    def test_short_rejected_by_default(self, rm) -> None:
        with pytest.raises(RiskViolation, match="SHORT_NOT_ALLOWED"):
            rm.validate(_intent(side="SELL", quantity=1), _make_broker(),
                        _snap_fn())

    def test_short_allowed_with_flag(self) -> None:
        rm = RiskManager(RiskLimits(
            allow_short=True, max_order_quantity=10,
            max_single_order_inr=1e9, max_abs_position_per_symbol=10_000,
            respect_mis_cutoff=False, respect_market_hours=False,
            respect_freeze_qty=False, respect_lot_size=False,
        ))
        rm.validate(_intent(side="SELL", quantity=1), _make_broker(),
                    _snap_fn())


class TestExposure:
    def test_total_exposure_rejected(self) -> None:
        rm = RiskManager(RiskLimits(
            max_order_quantity=1_000_000,
            max_single_order_inr=1e12,
            max_abs_position_per_symbol=1_000_000,
            max_notional_exposure_inr=100_000.0,
            respect_mis_cutoff=False, respect_market_hours=False,
            respect_freeze_qty=False, respect_lot_size=False,
        ))
        acct = _account(used=50_000, avail=1e9)
        with pytest.raises(RiskViolation, match="NOTIONAL_EXPOSURE_EXCEEDED"):
            # used 50k + 75*1340=100.5k > 100k cap
            rm.validate(_intent(quantity=75), _make_broker(account=acct),
                        _snap_fn())


class TestMarginUtilization:
    def test_util_rejected(self) -> None:
        rm = RiskManager(RiskLimits(
            max_order_quantity=1_000_000,
            max_single_order_inr=1e12, max_notional_exposure_inr=1e12,
            max_abs_position_per_symbol=1_000_000,
            max_margin_utilization=0.5,
            respect_mis_cutoff=False, respect_market_hours=False,
            respect_freeze_qty=False, respect_lot_size=False,
        ))
        acct = _account(used=800_000, avail=200_000)  # 80% util
        with pytest.raises(RiskViolation, match="MARGIN_UTIL_EXCEEDED"):
            rm.validate(_intent(), _make_broker(account=acct), _snap_fn())


class TestDailyLoss:
    def test_circuit_breaker_fires(self) -> None:
        rm = RiskManager(RiskLimits(
            max_order_quantity=1_000_000,
            max_single_order_inr=1e12, max_notional_exposure_inr=1e12,
            max_abs_position_per_symbol=1_000_000,
            max_daily_loss_inr=10_000.0,
            respect_mis_cutoff=False, respect_market_hours=False,
            respect_freeze_qty=False, respect_lot_size=False,
        ))
        # First call establishes session-start NL.
        broker = _make_broker(account=_account(net=1_000_000))
        rm.validate(_intent(), broker, _snap_fn())
        # Now simulate a 20k drawdown.
        broker2 = _make_broker(account=_account(net=980_000))
        with pytest.raises(RiskViolation, match="DAILY_LOSS"):
            rm.validate(_intent(), broker2, _snap_fn())


class TestFreezeAndLot:
    @pytest.mark.parametrize("exchange, symbol, quantity, check_limit, allowed", [
        ("NFO", "NIFTY27JAN26000CE", 1755, True, True),     # 27 lots, the limit is 1800
        ("NFO", "NIFTY27JAN26000CE", 1820, True, False),
        ("NFO", "NIFTY27JAN26000CE", 1820, False, True),
        ("BFO", "SENSEX27JANFUT", 500, True, True),
        ("BFO", "SENSEX27JANFUT", 525, True, False),        # the options may have 1000
    ])
    def test_order_above_the_exchange_limit_is_refused(
        self, exchange: str, symbol: str, quantity: int, check_limit: bool, allowed: bool,
    ) -> None:
        rm = RiskManager(RiskLimits(
            respect_mis_cutoff=False, respect_market_hours=False, respect_freeze_qty=check_limit,
        ))
        intent = _intent(
            instrument=_spec(symbol, exchange),
            product="NRML", quantity=quantity, limit_price=50,
        )
        if allowed:
            rm.validate(intent, _make_broker(), _snap_fn())
        else:
            with pytest.raises(RiskViolation, match="FREEZE_QTY_EXCEEDED"):
                rm.validate(intent, _make_broker(), _snap_fn())

    def test_lot_size_mismatch_blocks(self) -> None:
        """NIFTY lot = 65. 100 is not a multiple → block."""
        rm = RiskManager(RiskLimits(
            max_order_quantity=1_000_000,
            max_single_order_inr=1e12,
            max_notional_exposure_inr=1e12,
            max_abs_position_per_symbol=1_000_000,
            respect_mis_cutoff=False, respect_market_hours=False,
            respect_freeze_qty=True, respect_lot_size=True,
        ))
        with pytest.raises(RiskViolation, match="LOT_SIZE_MISMATCH"):
            rm.validate(
                _intent(
                    instrument=_spec("NIFTY26APR24000CE", "NFO"),
                    product="NRML",
                    quantity=100, limit_price=50,  # not a multiple of 65
                ),
                _make_broker(), _snap_fn(),
            )

    def test_valid_lot_multiple_allowed(self) -> None:
        rm = RiskManager(RiskLimits(
            max_order_quantity=1_000_000,
            max_single_order_inr=1e12,
            max_notional_exposure_inr=1e12,
            max_abs_position_per_symbol=1_000_000,
            respect_mis_cutoff=False, respect_market_hours=False,
            respect_freeze_qty=True, respect_lot_size=True,
        ))
        rm.validate(
            _intent(
                instrument=_spec("NIFTY26APR24000CE", "NFO"),
                product="NRML",
                quantity=130, limit_price=50,  # 2 * 65
            ),
            _make_broker(), _snap_fn(),
        )


    @pytest.mark.parametrize("symbol, listed_lot, quantity, allowed", [
        ("SENSEX26DEC85000CE", None, 20, True),   # expires on 31 December 2026
        ("SENSEX26DEC85000CE", None, 25, False),
        ("SENSEX2710785000CE", None, 25, True),
        ("HDFCBANK27JANFUT", 750, 750, True),
        ("HDFCBANK27JANFUT", 750, 650, False),
        ("HDFCBANK27JANFUT", None, 650, True),    # size unknown, Kite decides
    ])
    def test_lot_size_of_the_contract_is_used(
        self, symbol: str, listed_lot: int | None, quantity: int, allowed: bool,
    ) -> None:
        rm = RiskManager(RiskLimits(respect_mis_cutoff=False, respect_market_hours=False))
        exchange = "BFO" if symbol.startswith("SENSEX") else "NFO"
        intent = _intent(
            instrument=InstrumentSpec(symbol=symbol, exchange=exchange, lot_size=listed_lot),
            product="NRML", quantity=quantity, limit_price=50,
        )
        if allowed:
            rm.validate(intent, _make_broker(), _snap_fn())
        else:
            with pytest.raises(RiskViolation, match="LOT_SIZE_MISMATCH"):
                rm.validate(intent, _make_broker(), _snap_fn())


class TestStrategyCap:
    def test_cap_fires(self) -> None:
        rm = RiskManager(RiskLimits(
            max_order_quantity=1_000_000,
            max_single_order_inr=1e12,
            max_notional_exposure_inr=1e12,
            max_abs_position_per_symbol=1_000_000,
            strategy_notional_cap_inr=20_000.0,
            respect_mis_cutoff=False, respect_market_hours=False,
            respect_freeze_qty=False, respect_lot_size=False,
        ))
        rm.validate(_intent(quantity=10, strategy="s1"), _make_broker(), _snap_fn())
        # First 10 × 1340 = 13400; a second 10 would push to 26800 > 20000.
        with pytest.raises(RiskViolation, match="STRATEGY_CAP"):
            rm.validate(_intent(quantity=10, strategy="s1"),
                        _make_broker(), _snap_fn())


class TestClosingOrders:
    """An order that only makes a position smaller skips our own limits.

    After the daily loss limit the loop refused to sell what was losing.
    """

    @staticmethod
    def _after_a_bad_day(**limits) -> RiskManager:
        """Every limit is reached."""
        rm = RiskManager(RiskLimits(
            max_order_quantity=0, max_single_order_inr=0, max_abs_position_per_symbol=0,
            max_notional_exposure_inr=0, max_margin_utilization=0, max_daily_loss_inr=0,
            strategy_notional_cap_inr=1, respect_mis_cutoff=False, respect_market_hours=False, **limits,
        ))
        rm._session_start_equity = 2_000_000.0
        return rm

    @staticmethod
    def _broker(symbol: str, exchange: str, product: str, held: int) -> Mock:
        broker = _make_broker(positions=[Position(
            instrument=_spec(symbol, exchange), product=product, quantity=held, avg_price=1300, last_price=1340,
        )])
        broker.get_account_snapshot.side_effect = RuntimeError("no answer")
        return broker

    @pytest.mark.parametrize("symbol, exchange, product, held, side, quantity", [
        ("RELIANCE", "NSE", "CNC", 300, "SELL", 300),
        ("RELIANCE", "NSE", "CNC", 300, "SELL", 50),
        ("RELIANCE", "NSE", "MIS", -300, "BUY", 300),
        ("NIFTY27JAN26000CE", "NFO", "NRML", -650, "BUY", 650),
        ("NIFTY27JAN26000CE", "NFO", "NRML", 650, "SELL", 65),
    ])
    def test_no_limit_stops_it(
        self, symbol: str, exchange: str, product: str, held: int, side: str, quantity: int,
    ) -> None:
        """Not even if there is no price and Kite doesn't say how much money there is."""
        no_price = Mock(side_effect=RuntimeError("no price"))
        self._after_a_bad_day().validate(
            _intent(instrument=_spec(symbol, exchange), product=product, side=side, quantity=quantity,
                    order_type="MARKET", limit_price=None, strategy="s1"),
            self._broker(symbol, exchange, product, held), no_price,
        )

    @pytest.mark.parametrize("limit, value", [
        ("max_order_quantity", 1), ("max_single_order_inr", 1), ("max_abs_position_per_symbol", 1),
        ("max_notional_exposure_inr", 1), ("max_margin_utilization", 0.1), ("max_daily_loss_inr", 1),
        ("strategy_notional_cap_inr", 1),
    ])
    @pytest.mark.parametrize("product, exchange, held, side, quantity", [
        ("MIS", "NSE", 300, "BUY", 5),        # makes it bigger
        ("MIS", "NSE", 300, "SELL", 305),     # sells more than there is
        ("MIS", "NSE", -300, "BUY", 305),
        ("MIS", "NSE", 0, "SELL", 5),
        ("MIS", "BSE", 300, "SELL", 5),       # an intraday position on the other exchange is another one
        ("CNC", "NSE", 300, "SELL", 5),       # shares for delivery stay when an intraday order sells
    ])
    def test_every_limit_still_stops_everything_else(
        self, limit: str, value: float, product: str, exchange: str, held: int, side: str, quantity: int,
    ) -> None:
        rm = RiskManager(RiskLimits(
            allow_short=True, respect_mis_cutoff=False, respect_market_hours=False, **{limit: value},
        ))
        rm._session_start_equity = 1_000_100.0
        broker = _make_broker(
            positions=[Position(
                instrument=_spec(exchange=exchange), product=product, quantity=held, avg_price=1300, last_price=1340,
            )],
            account=_account(used=500_000),
        )
        with pytest.raises(RiskViolation):
            rm.validate(_intent(product="MIS", side=side, quantity=quantity, strategy="s1"), broker, _snap_fn())

    def test_the_loss_of_the_day_counts_from_a_closing_order_too(self) -> None:
        """Only an order that opened a position noted what the account was worth. A loss before it was forgotten."""
        broker = self._broker("RELIANCE", "NSE", "CNC", 300)
        broker.get_account_snapshot.side_effect = [RuntimeError("no answer"), _account(), _account(net=940_000)]
        rm = RiskManager(RiskLimits(respect_market_hours=False))
        for _ in range(2):  # the first goes out too, although nobody knows what the account is worth
            rm.validate(_intent(side="SELL", quantity=100), broker, _snap_fn())
        with pytest.raises(RiskViolation, match="DAILY_LOSS_CIRCUIT_BREAKER"):
            rm.validate(_intent(), broker, _snap_fn())

    @pytest.mark.parametrize("answer, problem", [
        (RuntimeError("no answer"), "no answer"), (_account(net=0), "Kite shows no free money"),
    ])
    def test_a_day_without_a_starting_value_is_logged(
        self, answer: object, problem: str, caplog: pytest.LogCaptureFixture,
    ) -> None:
        broker = self._broker("RELIANCE", "NSE", "CNC", 300)
        broker.get_account_snapshot.side_effect = [answer]
        RiskManager(RiskLimits(respect_market_hours=False)).validate(
            _intent(side="SELL", quantity=100), broker, _snap_fn())
        assert f"counts from a later order: {problem}" in caplog.text

    @pytest.mark.parametrize("held, order", [
        (300, {"side": "SELL", "variety": "co"}),  # a cover order leaves a stop order behind
        (-300, {"side": "BUY", "variety": "co"}),
        (-300, {"side": "sell"}),                  # looked like a purchase, but Kite would sell
    ])
    def test_only_a_plain_order_counts_as_closing(self, held: int, order: dict[str, str]) -> None:
        broker = self._broker("RELIANCE", "NSE", "MIS", held)
        broker.get_account_snapshot.side_effect = None
        with pytest.raises(RiskViolation):
            self._after_a_bad_day(allow_short=True).validate(
                _intent(product="MIS", quantity=300, **order), broker, _snap_fn())

    @pytest.mark.parametrize("quantity, code", [
        (1820, "FREEZE_QTY_EXCEEDED"), (100, "LOT_SIZE_MISMATCH"), (0, "QUANTITY_NOT_POSITIVE"),
    ])
    def test_the_rules_of_the_exchange_stay(self, quantity: int, code: str) -> None:
        broker = self._broker("NIFTY27JAN26000CE", "NFO", "NRML", 6500)
        intent = _intent(instrument=_spec("NIFTY27JAN26000CE", "NFO"), product="NRML", side="SELL", quantity=quantity)
        with pytest.raises(RiskViolation, match=code):
            RiskManager(RiskLimits(respect_market_hours=False)).validate(intent, broker, _snap_fn())

    @pytest.mark.parametrize("product, when, code", [
        ("CNC", datetime(2026, 12, 27, 11, 0, tzinfo=IST), "MARKET_CLOSED"),       # a Sunday
        ("MIS", datetime(2026, 12, 28, 15, 25, tzinfo=IST), "MIS_PAST_CUTOFF"),
    ])
    def test_the_hours_of_the_market_stay(
        self, monkeypatch: pytest.MonkeyPatch, product: str, when: datetime, code: str,
    ) -> None:
        monkeypatch.setattr("kite_algo.risk.now_ist", lambda: when)
        broker = self._broker("RELIANCE", "NSE", product, 300)
        with pytest.raises(RiskViolation, match=code):
            RiskManager().validate(_intent(product=product, side="SELL", quantity=300), broker, _snap_fn())

    def test_an_intraday_sale_of_delivery_shares_is_a_short(self, rm) -> None:
        """Kite keeps the two products apart. The shares would stay, and a short position would be added."""
        broker = self._broker("RELIANCE", "NSE", "CNC", 300)
        broker.get_account_snapshot.side_effect = None
        with pytest.raises(RiskViolation, match="SHORT_NOT_ALLOWED"):
            rm.validate(_intent(product="MIS", side="SELL", quantity=5), broker, _snap_fn())


class TestPriceResolution:
    def test_limit_price_used_when_set(self, rm) -> None:
        """When limit_price is present, we don't need a snapshot at all."""
        snap_fn = Mock()  # would raise if called
        rm.validate(_intent(limit_price=1500), _make_broker(), snap_fn)
        snap_fn.assert_not_called()

    def test_snapshot_last_used_for_market_order(self, rm) -> None:
        rm.validate(
            _intent(order_type="MARKET", limit_price=None, product="MIS"),
            _make_broker(), _snap_fn(),
        )

    def test_no_priceable_snapshot_raises(self, rm) -> None:
        spec = _spec()
        def snap_fn(s):
            return MarketDataSnapshot(
                instrument=spec, last=None, bid=None, ask=None,
                volume=0, open=None, high=None, low=None, close=None,
                market_closed=True,
            )
        with pytest.raises(RiskViolation, match="NO_PRICEABLE_SNAPSHOT"):
            rm.validate(
                _intent(order_type="MARKET", limit_price=None, product="MIS"),
                _make_broker(), snap_fn,
            )


class TestEnvConfig:
    def test_env_overrides(self, monkeypatch) -> None:
        monkeypatch.setenv("KITE_RISK_MAX_ORDER_QTY", "42")
        monkeypatch.setenv("KITE_RISK_ALLOW_SHORT", "true")
        monkeypatch.setenv("KITE_STRATEGY_NOTIONAL_CAP_INR", "123456.7")
        lim = risk_limits_from_env()
        assert lim.max_order_quantity == 42
        assert lim.allow_short is True
        assert lim.strategy_notional_cap_inr == pytest.approx(123456.7)


class TestUnderlyingFor:
    def test_nfo_nifty(self) -> None:
        assert _underlying_for(_spec("NIFTY26APR24000CE", "NFO")) == "NIFTY"

    def test_bfo_sensex(self) -> None:
        assert _underlying_for(_spec("SENSEX26APR80000CE", "BFO")) == "SENSEX"

    def test_nfo_midcpnifty_not_confused_with_nifty(self) -> None:
        """Prefix 'MIDCPNIFTY' must match before 'NIFTY'."""
        assert _underlying_for(_spec("MIDCPNIFTY26APR11000CE", "NFO")) == "MIDCPNIFTY"

    def test_cash_equity_returns_none(self) -> None:
        assert _underlying_for(_spec("RELIANCE", "NSE")) is None

    def test_mcx_returns_none(self) -> None:
        assert _underlying_for(_spec("CRUDEOIL26APRFUT", "MCX")) is None


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

def _snap_fn(last: float = 1340.0):
    def f(spec):
        return _snap(spec, last)
    return f
