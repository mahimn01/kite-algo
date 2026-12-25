"""Rate limiter, retry, and idempotent order placer."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any
from unittest.mock import Mock

import pytest

from kite_algo import resilience
from kite_algo.halt import HaltActive, write_halt
from kite_algo.market_rules import IST
from kite_algo.resilience import (
    IdempotentOrderPlacer,
    KiteRateLimiter,
    ModificationLimitExceeded,
    OrderbookLookupError,
    OrderNotListed,
    OrderOutcomeUnknown,
    RateLimitedKiteClient,
    SlidingWindowLimiter,
    TokenBucket,
    _is_transient_error,
    find_sent_order,
    get_modification_count,
    new_order_tag,
    record_modification,
    reset_modification_counts,
    retry_with_backoff,
    was_refused,
)


# ---------------------------------------------------------------------------
# TokenBucket
# ---------------------------------------------------------------------------

class TestTokenBucket:
    def test_initial_capacity(self) -> None:
        b = TokenBucket(rate_per_sec=10.0)
        # Should be able to acquire up to capacity without waiting
        t0 = time.monotonic()
        for _ in range(10):
            assert b.acquire(block=False)
        assert time.monotonic() - t0 < 0.05

    def test_blocks_when_empty(self) -> None:
        b = TokenBucket(rate_per_sec=20.0, capacity=2)
        b.acquire()
        b.acquire()
        # Third acquire should block ~50ms (1/20s = 0.05)
        t0 = time.monotonic()
        b.acquire()
        elapsed = time.monotonic() - t0
        assert 0.03 < elapsed < 0.15

    def test_refills_over_time(self) -> None:
        b = TokenBucket(rate_per_sec=50.0, capacity=1)
        b.acquire()
        assert not b.acquire(block=False)  # empty
        time.sleep(0.05)
        assert b.acquire(block=False)  # refilled

    def test_rejects_zero_rate(self) -> None:
        with pytest.raises(ValueError):
            TokenBucket(rate_per_sec=0)

    def test_rejects_negative_rate(self) -> None:
        with pytest.raises(ValueError):
            TokenBucket(rate_per_sec=-1.0)

    def test_rejects_over_capacity_request(self) -> None:
        b = TokenBucket(rate_per_sec=10.0, capacity=5)
        with pytest.raises(ValueError):
            b.acquire(tokens=10)

    def test_deficit_clamp_prevents_huge_wait(self) -> None:
        """Under floating-point drift, `tokens - _tokens` can be tiny-negative.
        The clamp to >= 0 keeps `wait` bounded; acquire returns promptly.
        """
        b = TokenBucket(rate_per_sec=100.0, capacity=5)
        # Drain
        for _ in range(5):
            b.acquire()
        # Nudge _tokens to a hair above 1.0 via manual refill math — simulates
        # the floating-point drift scenario.
        b._tokens = 1.0 + 1e-15  # type: ignore[attr-defined]
        # Should still block the next over-budget acquire without exploding.
        t0 = time.monotonic()
        b.acquire(tokens=1)  # gets the hair-above-1 token immediately
        elapsed = time.monotonic() - t0
        assert elapsed < 0.05, f"unexpected wait: {elapsed}"

    def test_wait_never_exceeds_full_refill_window(self) -> None:
        """Max wait is bounded by capacity/rate, even with weird deficit math."""
        b = TokenBucket(rate_per_sec=10.0, capacity=5)
        for _ in range(5):
            b.acquire()
        # 6th acquire should wait at most capacity/rate = 0.5s, not seconds.
        t0 = time.monotonic()
        b.acquire()
        elapsed = time.monotonic() - t0
        assert elapsed < 0.6, f"acquire took {elapsed}s, expected <0.6s"


# ---------------------------------------------------------------------------
# SlidingWindowLimiter
# ---------------------------------------------------------------------------

class TestSlidingWindowLimiter:
    def test_allows_up_to_max(self) -> None:
        lim = SlidingWindowLimiter(max_requests=5, window_seconds=1.0)
        for _ in range(5):
            assert lim.acquire(block=False)

    def test_blocks_beyond_max(self) -> None:
        lim = SlidingWindowLimiter(max_requests=3, window_seconds=1.0)
        for _ in range(3):
            lim.acquire(block=False)
        assert not lim.acquire(block=False)

    def test_slides_after_window(self) -> None:
        lim = SlidingWindowLimiter(max_requests=2, window_seconds=0.1)
        lim.acquire()
        lim.acquire()
        assert not lim.acquire(block=False)
        time.sleep(0.12)
        assert lim.acquire(block=False)


# ---------------------------------------------------------------------------
# KiteRateLimiter — smoke test
# ---------------------------------------------------------------------------

class TestKiteRateLimiter:
    def test_all_buckets_exist(self) -> None:
        lim = KiteRateLimiter()
        assert lim.general.rate == 10.0
        assert lim.historical.rate == 3.0
        assert lim.quote.rate == 1.0  # per Kite official docs
        assert lim.orders_sec.rate == 10.0
        assert lim.orders_min.max == 200
        assert lim.orders_day.max == 3000

    def test_wait_methods_dont_raise(self) -> None:
        lim = KiteRateLimiter()
        lim.wait_general()
        lim.wait_historical()
        lim.wait_quote()
        lim.wait_order()

    def test_quote_bucket_is_1_per_sec(self) -> None:
        """/quote is officially 1 req/s — bucket must reflect that."""
        lim = KiteRateLimiter()
        # Drain the quote bucket (capacity=2)
        lim.quote.acquire()
        lim.quote.acquire()
        # Third acquire: must wait ~1s (1 req/s).
        t0 = time.monotonic()
        lim.quote.acquire()
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.5, f"quote bucket not throttling: {elapsed}"


# ---------------------------------------------------------------------------
# Transient error detection
# ---------------------------------------------------------------------------

class TestTransientErrorDetection:
    def test_network_exception_transient(self) -> None:
        exc = type("NetworkException", (Exception,), {})("timeout")
        assert _is_transient_error(exc)

    def test_data_exception_transient(self) -> None:
        exc = type("DataException", (Exception,), {})("parse error")
        assert _is_transient_error(exc)

    def test_rate_limit_message_transient(self) -> None:
        assert _is_transient_error(Exception("429 too many requests"))
        assert _is_transient_error(Exception("rate limit exceeded"))

    def test_5xx_transient(self) -> None:
        assert _is_transient_error(Exception("502 bad gateway"))
        assert _is_transient_error(Exception("503 service unavailable"))
        assert _is_transient_error(Exception("504 timeout"))

    def test_input_exception_not_transient(self) -> None:
        exc = type("InputException", (Exception,), {})("bad quantity")
        assert not _is_transient_error(exc)

    def test_token_exception_not_transient(self) -> None:
        exc = type("TokenException", (Exception,), {})("session expired")
        assert not _is_transient_error(exc)


# ---------------------------------------------------------------------------
# Retry decorator
# ---------------------------------------------------------------------------

class TestRetryWithBackoff:
    def test_success_no_retry(self) -> None:
        calls = []

        @retry_with_backoff(max_attempts=3, initial_delay=0.01)
        def fn() -> str:
            calls.append(1)
            return "ok"

        assert fn() == "ok"
        assert len(calls) == 1

    def test_retries_on_transient(self) -> None:
        calls = []

        @retry_with_backoff(max_attempts=3, initial_delay=0.01, jitter=False)
        def fn() -> str:
            calls.append(1)
            if len(calls) < 3:
                raise Exception("503 try again")
            return "ok"

        assert fn() == "ok"
        assert len(calls) == 3

    def test_no_retry_on_permanent(self) -> None:
        calls = []
        InputException = type("InputException", (Exception,), {})

        @retry_with_backoff(max_attempts=3, initial_delay=0.01)
        def fn() -> str:
            calls.append(1)
            raise InputException("bad input")

        with pytest.raises(Exception):
            fn()
        assert len(calls) == 1

    def test_gives_up_after_max(self) -> None:
        calls = []

        @retry_with_backoff(max_attempts=3, initial_delay=0.01, jitter=False)
        def fn() -> str:
            calls.append(1)
            raise Exception("503")

        with pytest.raises(Exception):
            fn()
        assert len(calls) == 3


# ---------------------------------------------------------------------------
# Idempotent tag generation + orderbook search
# ---------------------------------------------------------------------------

class TestOrderTag:
    def test_tag_format(self) -> None:
        tag = new_order_tag()
        assert len(tag) <= 20
        assert tag.isalnum()
        assert tag.startswith("KA")

    def test_custom_prefix(self) -> None:
        tag = new_order_tag(prefix="T1")
        assert tag.startswith("T1")

    def test_uniqueness(self) -> None:
        tags = {new_order_tag() for _ in range(500)}
        assert len(tags) == 500


# ---------------------------------------------------------------------------
# Did Kite refuse the order?
# ---------------------------------------------------------------------------

def _kite_error(name: str, message: str, code: int | None = None) -> Exception:
    """An error as the Kite library raises it. `code` is the HTTP status of the answer."""
    return type(name, (Exception,), {} if code is None else {"code": code})(message)


# Zerodha has sent this with code 400 for orders that went through.
_TIMED_OUT = "Order request timed out. Please check the order book and confirm before placing again"


class TestWasRefused:
    @pytest.mark.parametrize("name, message, code", [
        ("InputException", "Invalid `quantity`", 400),
        ("OrderException", "Price is outside the circuit limits", 400),
        ("GeneralException", "Insufficient funds. Check the orderbook for open orders.", 400),
        ("TokenException", "Incorrect `api_key` or `access_token`", 403),
        ("NetworkException", "Too many requests", 429),
    ])
    def test_kite_said_no(self, name: str, message: str, code: int) -> None:
        assert was_refused(_kite_error(name, message, code))

    @pytest.mark.parametrize("name, message, code", [
        ("OrderException", _TIMED_OUT, 400),
        ("GeneralException", _TIMED_OUT, 400),
        ("NetworkException", "No response from server with error code: ECONNABORTED", 400),
        ("NetworkException", "Service unavailable", 503),
        ("OrderException", "Something went wrong", 500),
        ("GeneralException", "Something went wrong", 500),
        ("DataException", "Unknown Content-Type (text/html)", 502),
        ("ReadTimeout", "Read timed out. (read timeout=7)", None),
        ("ConnectionError", "Connection aborted.", None),
        ("KeyError", "order_id", None),
    ])
    def test_kite_may_have_taken_it(self, name: str, message: str, code: int | None) -> None:
        assert not was_refused(_kite_error(name, message, code))


# ---------------------------------------------------------------------------
# Finding an order that was sent
# ---------------------------------------------------------------------------

_SENT_AT = datetime(2026, 12, 24, 10, 0, 0, 400_000, tzinfo=IST).timestamp()
_SENT = {
    "variety": "regular", "exchange": "NSE", "tradingsymbol": "RELIANCE",
    "transaction_type": "BUY", "quantity": 1, "product": "CNC",
    "order_type": "LIMIT", "price": 1340.0, "tag": "KA1",
}


def _row(**changes: Any) -> dict[str, Any]:
    """The order above as Kite's order list shows it."""
    return {
        **_SENT, "order_id": "O1", "status": "OPEN", "tags": ["KA1"], "modified": False,
        "order_timestamp": "2026-12-24 10:00:01", "exchange_timestamp": "2026-12-24 10:00:01",
        **changes,
    }


def _at(when: str | None) -> dict[str, str | None]:
    return {"order_timestamp": when, "exchange_timestamp": when}


class TestFindSentOrder:
    @pytest.fixture(autouse=True)
    def a_minute_later(self, monkeypatch) -> None:
        monkeypatch.setattr(resilience, "now_ist", lambda: datetime(2026, 12, 24, 10, 1, tzinfo=IST))

    def _find(self, *rows: dict[str, Any], order: dict[str, Any] = _SENT) -> str:
        client = Mock()
        client.orders.return_value = list(rows)
        return find_sent_order(client, order, _SENT_AT)

    @pytest.mark.parametrize("changes", [
        {},
        {"tag": "ka1", "tags": None},
        {"tag": None, "tags": ["mktp", "KA1"]},                      # Kite adds tags of its own
        {"price": 1340},
        _at("2026-12-24 10:02:30"),                                  # it can show up minutes later
        {"order_timestamp": datetime(2026, 12, 24, 10, 0, 1)},       # the library makes datetimes
        {"status": "REJECTED", "exchange_timestamp": None},
    ])
    def test_takes_the_order_that_fits(self, changes: dict[str, Any]) -> None:
        assert self._find(_row(**changes)) == "O1"

    def test_market_order_that_is_listed_with_a_price(self) -> None:
        order = {k: v for k, v in _SENT.items() if k != "price"} | {"order_type": "MARKET"}
        assert self._find(_row(order_type="LIMIT", price=1353.4), order=order) == "O1"

    def test_iceberg_order_is_listed_with_the_size_of_one_leg(self) -> None:
        order = {**_SENT, "variety": "iceberg", "quantity": 1000, "iceberg_quantity": 200}
        assert self._find(_row(quantity=200), order=order) == "O1"

    @pytest.mark.parametrize("changes", [
        {"tag": "OTHER", "tags": ["OTHER"]},
        {"tag": None, "tags": None},
        {"exchange": "BSE"},
        {"tradingsymbol": "INFY"},
        {"transaction_type": "SELL"},
        _at("2026-12-24 09:15:38"),
        # Cancelled just now, which moves order_timestamp, but older than ours.
        {"status": "CANCELLED", "order_timestamp": "2026-12-24 10:00:02",
         "exchange_timestamp": "2026-12-24 09:15:38"},
    ])
    def test_does_not_take_another_order(self, changes: dict[str, Any]) -> None:
        with pytest.raises(OrderNotListed):
            self._find(_row(**changes))

    @pytest.mark.parametrize("changes", [
        {"quantity": 2},
        {"price": 1341.0},
        {"product": "MIS"},
        {"modified": True},
        {"status": "CANCELLED", "exchange_timestamp": None},
        _at("2026-12-24 09:59:58"),
        _at("2026-12-24 11:00:00"),
        _at(None),
    ])
    def test_names_an_order_that_could_be_it(self, changes: dict[str, Any]) -> None:
        with pytest.raises(OrderOutcomeUnknown, match="O1") as info:
            self._find(_row(**changes))
        assert not isinstance(info.value, OrderNotListed)

    def test_two_orders_that_fit(self) -> None:
        with pytest.raises(OrderOutcomeUnknown, match="O1.*O2"):
            self._find(_row(), _row(order_id="O2"))

    def test_the_one_that_fits_among_others(self) -> None:
        older = _row(order_id="O0", **_at("2026-12-24 09:15:38"))
        bigger = _row(order_id="O2", quantity=2)
        assert self._find(older, bigger, _row()) == "O1"

    @pytest.mark.parametrize("rows, expected", [
        ([], "minutes later"),
        ([_row(order_id="O0", **_at("2026-12-24 09:15:38"))], "older.*O0"),
    ])
    def test_says_why_a_missing_order_can_still_exist(
        self, rows: list[dict[str, Any]], expected: str,
    ) -> None:
        with pytest.raises(OrderNotListed, match=expected):
            self._find(*rows)

    def test_list_of_another_day_says_nothing(self, monkeypatch) -> None:
        """Kite empties the list every day, and the order may have been filled."""
        monkeypatch.setattr(resilience, "now_ist", lambda: datetime(2026, 12, 25, 9, 0, tzinfo=IST))
        with pytest.raises(OrderOutcomeUnknown, match="2026-12-24.*positions") as info:
            self._find()
        assert not isinstance(info.value, OrderNotListed)

    def test_list_that_cannot_be_read(self) -> None:
        client = Mock()
        client.orders.side_effect = Exception("API down")
        with pytest.raises(OrderbookLookupError, match="API down"):
            find_sent_order(client, _SENT, _SENT_AT)


# ---------------------------------------------------------------------------
# IdempotentOrderPlacer
# ---------------------------------------------------------------------------

class TestIdempotentOrderPlacer:
    @pytest.fixture(autouse=True)
    def no_waiting(self, monkeypatch) -> None:
        monkeypatch.setattr(resilience, "_ORDERBOOK_POLL_DELAYS", (0.0,) * 5)

    def _kite_without_an_answer(self, error: Exception, *looks: Exception | bool) -> Mock:
        """Kite, with `error` in place of its answer to an order.

        `looks` is what the order list does each time: fail, show the order or not.
        """
        client = Mock()
        client.place_order.side_effect = error

        def look(result: Exception | bool) -> list[dict[str, Any]]:
            if isinstance(result, Exception):
                raise result
            now = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
            tag = client.place_order.call_args.kwargs["tag"]
            return [_row(tag=tag, **_at(now))] if result else []

        steps = iter(looks)
        client.orders.side_effect = lambda: look(next(steps))
        return client

    def _base_args(self):
        return {
            "variety": "regular",
            "exchange": "NSE",
            "tradingsymbol": "RELIANCE",
            "transaction_type": "BUY",
            "quantity": 1,
            "product": "CNC",
            "order_type": "LIMIT",
            "price": 1340.0,
        }

    def test_happy_path_places_once(self) -> None:
        client = Mock()
        client.place_order.return_value = "ORD_123"
        placer = IdempotentOrderPlacer(client)

        order_id = placer.place(**self._base_args())

        assert order_id == "ORD_123"
        assert client.place_order.call_count == 1

    def test_auto_generates_tag(self) -> None:
        client = Mock()
        client.place_order.return_value = "ORD_1"
        placer = IdempotentOrderPlacer(client)

        placer.place(**self._base_args())

        _, kwargs = client.place_order.call_args
        assert "tag" in kwargs
        assert kwargs["tag"].startswith("KA")

    def test_respects_custom_tag(self) -> None:
        client = Mock()
        client.place_order.return_value = "ORD_1"
        placer = IdempotentOrderPlacer(client)

        placer.place(**self._base_args(), tag="MY_TAG")

        _, kwargs = client.place_order.call_args
        assert kwargs["tag"] == "MY_TAG"

    @pytest.mark.parametrize("wrapped", [False, True])
    def test_halt_stops_an_order_that_waits_for_the_rate_limiter(self, wrapped) -> None:
        """The limiter is the last thing an order waits for before it is sent."""
        client, limiter = Mock(), Mock()
        limiter.wait_order.side_effect = lambda: write_halt(reason="test", by="pytest")
        placer = IdempotentOrderPlacer(
            RateLimitedKiteClient(client, limiter) if wrapped else client,
            rate_limiter=limiter,
        )

        with pytest.raises(HaltActive):
            placer.place(**self._base_args())
        limiter.wait_order.assert_called_once()
        client.place_order.assert_not_called()

    def test_no_retry_on_input_exception(self) -> None:
        client = Mock()
        client.place_order.side_effect = _kite_error("InputException", "bad quantity", 400)
        placer = IdempotentOrderPlacer(client)

        with pytest.raises(Exception):
            placer.place(**self._base_args())
        assert client.place_order.call_count == 1
        client.orders.assert_not_called()  # No orderbook check on hard errors

    def test_no_retry_on_order_exception(self) -> None:
        client = Mock()
        client.place_order.side_effect = _kite_error("OrderException", "insufficient margin", 400)
        placer = IdempotentOrderPlacer(client)

        with pytest.raises(Exception):
            placer.place(**self._base_args())
        assert client.place_order.call_count == 1

    @pytest.mark.parametrize("looks", [
        [True],
        [False, False, True],
        [Exception("flaky"), Exception("flaky"), True],
    ])
    def test_order_without_an_answer_is_found_in_the_list(self, looks) -> None:
        """The answer got lost, but Kite has the order."""
        client = self._kite_without_an_answer(_kite_error("ReadTimeout", "Read timed out."), *looks)

        assert IdempotentOrderPlacer(client).place(**self._base_args()) == "O1"
        assert client.place_order.call_count == 1
        assert client.orders.call_count == len(looks)

    def test_order_that_is_not_in_the_list_is_not_sent_again(self) -> None:
        """It can still show up there after the last look."""
        client = self._kite_without_an_answer(
            _kite_error("NetworkException", "connection dropped", 503), *[False] * 5,
        )
        with pytest.raises(OrderNotListed, match="BUY 1 NSE:RELIANCE, tag KA1"):
            IdempotentOrderPlacer(client).place(**self._base_args(), tag="KA1")
        assert client.place_order.call_count == 1

    def test_older_order_with_the_same_tag_is_not_taken(self) -> None:
        client = self._kite_without_an_answer(_kite_error("ReadTimeout", "Read timed out."))
        client.orders.side_effect = None
        client.orders.return_value = [_row(**_at("2026-12-24 09:15:38"))]
        with pytest.raises(OrderNotListed):
            IdempotentOrderPlacer(client).place(**self._base_args(), tag="KA1")

    def test_timeout_that_looks_like_a_refusal(self) -> None:
        client = self._kite_without_an_answer(_kite_error("OrderException", _TIMED_OUT, 400), True)
        assert IdempotentOrderPlacer(client).place(**self._base_args()) == "O1"

    def test_general_exception_is_not_transient(self) -> None:
        """GeneralException must NOT trigger retry (reviewer finding #9)."""
        client = Mock()
        client.place_order.side_effect = _kite_error("GeneralException", "account blocked", 403)
        placer = IdempotentOrderPlacer(client)

        with pytest.raises(Exception, match="account blocked"):
            placer.place(**self._base_args())
        assert client.place_order.call_count == 1
        client.orders.assert_not_called()

    def test_keyboard_interrupt_propagates_immediately(self) -> None:
        """KeyboardInterrupt must not be treated as transient."""
        client = Mock()
        client.place_order.side_effect = KeyboardInterrupt()
        placer = IdempotentOrderPlacer(client)

        with pytest.raises(KeyboardInterrupt):
            placer.place(**self._base_args())
        assert client.place_order.call_count == 1

    def test_list_that_cannot_be_read_at_the_last_look(self) -> None:
        """An empty list from seconds ago doesn't say that the order isn't there now."""
        client = self._kite_without_an_answer(
            _kite_error("ReadTimeout", "Read timed out."), *[False] * 4, Exception("API down"),
        )
        with pytest.raises(OrderbookLookupError):
            IdempotentOrderPlacer(client).place(**self._base_args())
        assert client.place_order.call_count == 1


# ---------------------------------------------------------------------------
# TokenBucket thread-safety
# ---------------------------------------------------------------------------

class TestTokenBucketThreading:
    def test_aggregate_rate_under_contention(self) -> None:
        """10 threads hammering a 50/s bucket should NOT exceed the rate
        meaningfully over a wall-clock window.
        """
        b = TokenBucket(rate_per_sec=50.0, capacity=5)
        acquisitions: list[float] = []
        lock = threading.Lock()
        stop = threading.Event()

        def worker() -> None:
            while not stop.is_set():
                b.acquire()
                with lock:
                    acquisitions.append(time.monotonic())

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(10)]
        t0 = time.monotonic()
        for t in threads:
            t.start()
        time.sleep(1.0)  # 1 second test window
        stop.set()
        for t in threads:
            t.join(timeout=2.0)
        elapsed = time.monotonic() - t0

        # Over 1s at 50/s we should see ~50 + capacity (5) ≈ 55 acquisitions.
        # Allow generous tolerance for CI variance.
        count = len(acquisitions)
        expected_max = int(elapsed * 50 + 10)
        assert count <= expected_max, f"rate limit violated: {count} in {elapsed:.2f}s (max {expected_max})"
        assert count >= 30, f"suspiciously low acquisitions: {count} (expected ~50)"

    def test_no_deadlock_on_notify(self) -> None:
        """If one thread notifies another, no deadlock."""
        b = TokenBucket(rate_per_sec=100.0, capacity=1)

        # Drain the bucket
        b.acquire()

        # Start a waiter
        got = threading.Event()
        def waiter() -> None:
            b.acquire()
            got.set()

        t = threading.Thread(target=waiter, daemon=True)
        t.start()

        # Wait up to 1s for the refill; at 100/s, refill takes 10ms.
        assert got.wait(timeout=1.0), "waiter did not progress — possible deadlock"


# ---------------------------------------------------------------------------
# RateLimitedKiteClient
# ---------------------------------------------------------------------------

class TestRateLimitedKiteClient:
    def test_delegates_methods(self) -> None:
        raw = Mock()
        raw.profile.return_value = {"user_id": "X"}
        rl = KiteRateLimiter()
        client = RateLimitedKiteClient(raw, rl)
        assert client.profile() == {"user_id": "X"}
        raw.profile.assert_called_once()

    def test_delegates_class_attributes(self) -> None:
        raw = Mock()
        raw.GTT_TYPE_SINGLE = "single"
        raw.GTT_TYPE_OCO = "two-leg"
        rl = KiteRateLimiter()
        client = RateLimitedKiteClient(raw, rl)
        assert client.GTT_TYPE_SINGLE == "single"
        assert client.GTT_TYPE_OCO == "two-leg"

    def test_order_methods_use_orders_bucket(self) -> None:
        """place_order should wait on the orders bucket before call."""
        raw = Mock()
        raw.place_order.return_value = "ORD_1"
        rl = KiteRateLimiter()

        bucket_hits = {"order": 0, "general": 0, "historical": 0, "quote": 0}
        def track(name):
            orig = getattr(rl, name)
            def wrapper():
                bucket_hits[name.replace("wait_", "")] += 1
                return orig()
            return wrapper
        rl.wait_order = track("wait_order")
        rl.wait_general = track("wait_general")
        rl.wait_historical = track("wait_historical")
        rl.wait_quote = track("wait_quote")

        client = RateLimitedKiteClient(raw, rl)
        client.place_order(variety="regular", tradingsymbol="RELIANCE")
        client.profile()
        raw.historical_data.return_value = []
        client.historical_data(instrument_token=1, from_date=1, to_date=2, interval="day")

        assert bucket_hits["order"] == 1
        assert bucket_hits["historical"] == 1
        assert bucket_hits["general"] >= 1

    def test_quote_methods_use_quote_bucket(self) -> None:
        """ltp/ohlc/quote must route to the 1-req/s quote bucket, not general."""
        raw = Mock()
        raw.ltp.return_value = {}
        raw.ohlc.return_value = {}
        raw.quote.return_value = {}
        rl = KiteRateLimiter()

        hits = {"quote": 0, "general": 0}
        def track(name):
            orig = getattr(rl, name)
            def w():
                hits[name.replace("wait_", "")] += 1
                return orig()
            return w
        rl.wait_quote = track("wait_quote")
        rl.wait_general = track("wait_general")

        client = RateLimitedKiteClient(raw, rl)
        client.ltp(["NSE:RELIANCE"])
        client.ohlc(["NSE:RELIANCE"])
        client.quote(["NSE:RELIANCE"])

        # Each of the three methods hits the quote bucket.
        assert hits["quote"] == 3


# ---------------------------------------------------------------------------
# Modification counter
# ---------------------------------------------------------------------------

class TestModificationCounter:
    def setup_method(self):
        reset_modification_counts()

    def test_first_mod_returns_1(self) -> None:
        assert record_modification("ORD_1") == 1

    def test_counts_are_per_order_id(self) -> None:
        record_modification("A")
        record_modification("A")
        record_modification("B")
        assert get_modification_count("A") == 2
        assert get_modification_count("B") == 1
        assert get_modification_count("MISSING") == 0

    def test_raises_at_cap(self) -> None:
        for _ in range(20):
            record_modification("O")
        with pytest.raises(ModificationLimitExceeded):
            record_modification("O")

    def test_reset_clears_state(self) -> None:
        record_modification("X")
        reset_modification_counts()
        assert get_modification_count("X") == 0
