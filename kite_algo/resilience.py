"""Resilience layer: rate limiting, retry with backoff, idempotent orders.

Kite Connect has no server-side idempotency and strict rate limits. This
module adds:

* Token-bucket rate limiter with multiple buckets:
    - general (10/s): portfolio, orders read, user endpoints
    - historical (3/s): /instruments/historical/...
    - quote (1/s): /quote, /ohlc, /ltp — per Kite's official docs. Community
      reports tolerate up to 10/s but we stay at the documented ceiling to
      avoid silent account blocks.
    - orders-sec (10/s) + orders-min (200/60s sliding) + orders-day (3000/24h
      sliding): /orders/:variety writes. SEBI (April 2026) capped this at 10/s
      per user — higher throughput requires exchange-registered strategies.
* Retry with exponential backoff for transient exceptions
  (NetworkException, DataException, 429, 5xx, timeouts). GeneralException
  is explicitly NOT retried — it is the catch-all for account blocks and
  risk-management rejections that must not be silently replayed.
* Orders are sent once. Every order gets a unique tag (secrets-derived,
  14-char alphanumeric within Kite's 20-char limit). If Kite's answer
  doesn't come through, the order is looked for in Kite's order list for
  about 7.5 seconds. If it isn't there either, nobody knows whether Kite
  took it: it can still show up minutes later. Then an
  `OrderOutcomeUnknown` says so and nothing is sent again.

Official Kite guidance: "Never retry POST orders without checking the
orderbook first."
"""

from __future__ import annotations

import collections
import functools
import logging
import math
import random
import secrets
import threading
import time
from datetime import datetime
from typing import Any, Callable, TypeVar

from kite_algo.halt import assert_not_halted
from kite_algo.market_rules import IST, ensure_ist, now_ist

log = logging.getLogger(__name__)

T = TypeVar("T")


# ---------------------------------------------------------------------------
# Rate limiter — token bucket with Condition variable
# ---------------------------------------------------------------------------

class TokenBucket:
    """Thread-safe token bucket using a Condition variable.

    Consumers wait on the condition until enough tokens are available or
    the bucket is refilled. Avoids the starvation pattern of naive
    sleep-outside-lock implementations.

    Hardening:
    - Floating-point drift can push `_tokens` slightly negative under heavy
      contention. We clamp the deficit to `>= 0` so `wait` never explodes
      to a giant value from a tiny negative `_tokens`.
    """

    def __init__(self, rate_per_sec: float, capacity: float | None = None):
        if rate_per_sec <= 0:
            raise ValueError(f"rate_per_sec must be positive, got {rate_per_sec}")
        self.rate = rate_per_sec
        self.capacity = capacity if capacity is not None else max(1.0, rate_per_sec)
        self._tokens = float(self.capacity)
        self._last = time.monotonic()
        self._cond = threading.Condition()

    def _refill(self) -> None:
        """Caller must hold self._cond."""
        now = time.monotonic()
        elapsed = now - self._last
        self._last = now
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)

    def acquire(self, tokens: float = 1.0, block: bool = True) -> bool:
        """Remove `tokens`; wait on the Condition if needed."""
        if tokens > self.capacity:
            raise ValueError(
                f"requested {tokens} tokens but bucket capacity is {self.capacity}"
            )
        with self._cond:
            while True:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    self._cond.notify_all()
                    return True
                if not block:
                    return False
                # Clamp deficit to non-negative; floating-point drift can make
                # `_tokens` marginally larger than `tokens` briefly, which would
                # leave us in the loop with a tiny-negative deficit that inflates
                # through division.
                deficit = max(0.0, tokens - self._tokens)
                # +1ms floor, small jitter to break synchronisation storms,
                # hard ceiling so we can't sleep longer than one full refill.
                expected = deficit / self.rate if self.rate > 0 else 0.1
                wait = max(0.001, min(expected, self.capacity / self.rate)) \
                    + random.random() * 0.005
                self._cond.wait(timeout=wait)


class SlidingWindowLimiter:
    """Sliding-window limiter (for 'N requests per M seconds' rules).

    Hardening: the deque is bounded by `max_requests` plus a grace multiplier,
    so a stuck-in-contention scenario cannot leak memory indefinitely. Events
    outside the window are always pruned at acquire time, but we add a
    belt-and-braces `maxlen` just in case.
    """

    def __init__(self, max_requests: int, window_seconds: float):
        self.max = max_requests
        self.window = window_seconds
        # maxlen = 2*max is generous; acquire() prunes anything outside window.
        self._events: collections.deque[float] = collections.deque(
            maxlen=max_requests * 2
        )
        self._lock = threading.Lock()

    def acquire(self, block: bool = True) -> bool:
        while True:
            with self._lock:
                now = time.monotonic()
                cutoff = now - self.window
                while self._events and self._events[0] < cutoff:
                    self._events.popleft()
                if len(self._events) < self.max:
                    self._events.append(now)
                    return True
                wait = self._events[0] + self.window - now
            if not block:
                return False
            time.sleep(max(0.01, wait) + 0.001)


class KiteRateLimiter:
    """Kite-specific rate limits per the 2026 official docs.

    Per https://kite.trade/docs/connect/v3/ and the April 2026 SEBI framework:
    * /quote, /ohlc, /ltp: **1 req/sec** (official; forum reports 10/s
      tolerated but we assume the documented limit).
    * /historical: 3 req/sec.
    * Order endpoints: 10 req/sec, 200/min, 3000/day.
    * Everything else: 10 req/sec.
    """

    def __init__(self) -> None:
        self.general = TokenBucket(rate_per_sec=10.0, capacity=10)
        self.historical = TokenBucket(rate_per_sec=3.0, capacity=3)
        # Quote bucket: 1/s is the documented rate. Small burst of 2 lets us
        # absorb occasional back-to-back snapshot pairs (e.g. LTP + quote for
        # the same symbol on one tool call) without stalling.
        self.quote = TokenBucket(rate_per_sec=1.0, capacity=2)
        self.orders_sec = TokenBucket(rate_per_sec=10.0, capacity=10)
        self.orders_min = SlidingWindowLimiter(max_requests=200, window_seconds=60.0)
        # Per-day cap (3000 orders). Use a long sliding window.
        self.orders_day = SlidingWindowLimiter(
            max_requests=3000, window_seconds=24 * 60 * 60.0
        )

    def wait_general(self) -> None:
        self.general.acquire()

    def wait_quote(self) -> None:
        self.quote.acquire()
        self.general.acquire()

    def wait_historical(self) -> None:
        self.historical.acquire()
        self.general.acquire()  # counts against general too

    def wait_order(self) -> None:
        self.orders_sec.acquire()
        self.orders_min.acquire()
        self.orders_day.acquire()
        self.general.acquire()


# ---------------------------------------------------------------------------
# Rate-limited client wrapper
# ---------------------------------------------------------------------------

# Method-name classification for automatic bucket selection.
_ORDER_METHODS = frozenset({
    "place_order", "modify_order", "cancel_order",
    "place_gtt", "modify_gtt", "delete_gtt",
    "place_mf_order", "cancel_mf_order",
    "place_mf_sip", "modify_mf_sip", "cancel_mf_sip",
    "convert_position",
})
_HISTORICAL_METHODS = frozenset({"historical_data"})
_QUOTE_METHODS = frozenset({"quote", "ohlc", "ltp"})


class RateLimitedKiteClient:
    """Proxy that rate-limits every call to the wrapped KiteConnect client.

    Automatically picks the right bucket based on method name:
    * order-write methods → wait_order()
    * historical_data    → wait_historical()
    * quote/ohlc/ltp     → wait_quote() (1 req/s bucket)
    * everything else    → wait_general()

    Class attributes (e.g. KiteConnect.GTT_TYPE_SINGLE) are delegated
    transparently via __getattr__.
    """

    def __init__(self, client: Any, rate_limiter: KiteRateLimiter):
        # Use object.__setattr__ to bypass our own __setattr__ (if any).
        object.__setattr__(self, "_client", client)
        object.__setattr__(self, "_rate_limiter", rate_limiter)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._client, name)
        if not callable(attr):
            return attr
        if name in _ORDER_METHODS:
            waiter = self._rate_limiter.wait_order
        elif name in _HISTORICAL_METHODS:
            waiter = self._rate_limiter.wait_historical
        elif name in _QUOTE_METHODS:
            waiter = self._rate_limiter.wait_quote
        else:
            waiter = self._rate_limiter.wait_general

        @functools.wraps(attr)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            waiter()
            return attr(*args, **kwargs)

        return wrapped


# ---------------------------------------------------------------------------
# Retry with exponential backoff
# ---------------------------------------------------------------------------

# Hard-error exception class names — never retry.
_HARD_ERROR_NAMES = frozenset({
    "InputException", "OrderException", "TokenException", "PermissionException",
    "MarginException", "HoldingException", "UserException",
    "KeyboardInterrupt", "SystemExit",
})

# Transient-by-class names.
_TRANSIENT_EXCEPTION_NAMES = frozenset({
    "NetworkException", "DataException",
})


def _is_transient_error(exc: BaseException) -> bool:
    """Classify error as transient (retryable) or permanent.

    Kite guidance:
    - NetworkException, DataException: transient.
    - InputException, OrderException, TokenException, PermissionException,
      MarginException, HoldingException, UserException: NEVER retry.
    - GeneralException: NOT transient. It is the catch-all for unclassified
      errors including account-level blocks — retrying can silently replay
      an already-rejected action.
    """
    name = type(exc).__name__
    if name in _HARD_ERROR_NAMES:
        return False
    if name in _TRANSIENT_EXCEPTION_NAMES:
        return True
    msg = str(exc).lower()
    transient_markers = (
        "timeout", "timed out", "connection reset", "temporarily unavailable",
        "429", "500", "502", "503", "504",
        "rate limit", "too many requests",
    )
    return any(m in msg for m in transient_markers)


def retry_with_backoff(
    max_attempts: int = 3,
    initial_delay: float = 0.5,
    max_delay: float = 10.0,
    jitter: bool = True,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Decorator: retry transient exceptions with exponential backoff.

    Catches `Exception`, NOT `BaseException` — so KeyboardInterrupt and
    SystemExit propagate immediately.
    """

    def decorator(fn: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> T:
            delay = initial_delay
            last_exc: Exception | None = None
            for attempt in range(1, max_attempts + 1):
                try:
                    return fn(*args, **kwargs)
                except Exception as exc:
                    last_exc = exc
                    if not _is_transient_error(exc) or attempt == max_attempts:
                        raise
                    sleep_for = min(max_delay, delay)
                    if jitter:
                        sleep_for *= 0.5 + random.random()
                    log.warning(
                        "transient error on %s attempt %d/%d: %s (sleeping %.2fs)",
                        fn.__name__, attempt, max_attempts, exc, sleep_for,
                    )
                    time.sleep(sleep_for)
                    delay *= 2
            assert last_exc is not None
            raise last_exc

        return wrapper

    return decorator


# ---------------------------------------------------------------------------
# Idempotent order placement
# ---------------------------------------------------------------------------

# 16-char alphanumeric alphabet (uppercase + digits). Kite allows 20 chars.
_TAG_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def new_order_tag(prefix: str = "KA") -> str:
    """Generate a unique order tag within Kite's 20-char alphanumeric limit.

    Uses the `secrets` module (cryptographically strong PRNG, OS entropy)
    rather than `random` — matters when multiple processes start at the
    same millisecond and could otherwise seed identically.

    Format: {prefix}{12 random chars from [A-Z0-9]}. Default length: 14.
    """
    body = "".join(secrets.choice(_TAG_ALPHABET) for _ in range(12))
    tag = f"{prefix}{body}"
    assert len(tag) <= 20 and tag.isalnum(), f"bad tag: {tag!r}"
    return tag


class OrderOutcomeUnknown(RuntimeError):
    """An order was sent and nobody knows whether Kite took it.

    Sending it again can fill it twice, so only a person may do that.
    """
    def __init__(self, order: dict[str, Any], why: str):
        super().__init__(
            f"It is unknown whether Kite took this order: {order['transaction_type']} "
            f"{order['quantity']} {order['exchange']}:{order['tradingsymbol']}, "
            f"tag {order['tag']}. This tool does not send it again on its own. {why}"
        )


class OrderbookLookupError(OrderOutcomeUnknown):
    """Kite's order list couldn't be read."""


class OrderNotListed(OrderOutcomeUnknown):
    """Nothing in Kite's order list can be the order, at least not yet."""


class ModificationLimitExceeded(RuntimeError):
    """Raised when an order has been modified close to Kite's ~20-25 cap.

    Hit this and the server returns InputException "Maximum allowed order
    modifications exceeded". Cancel + re-place instead.
    """


# Per-process modification counter, keyed by order_id.
# Thread-safe via a simple lock. Resets on process restart — acceptable
# because a) Kite also doesn't persist this across OMS restarts and b) a
# restart-across-boundary risk is far smaller than the bug of silent
# retry-the-modify loops.
_modification_counts: dict[str, int] = {}
_modification_counts_lock = threading.Lock()


def record_modification(order_id: str) -> int:
    """Increment and return the modification count for `order_id`.

    Raises `ModificationLimitExceeded` if the count would exceed the
    conservative ceiling (20 — Kite's hard limit is ~25 but we leave
    headroom for the final MODIFIED state transition).
    """
    from kite_algo.validation import MAX_MODIFICATIONS_PER_ORDER
    with _modification_counts_lock:
        current = _modification_counts.get(order_id, 0)
        if current >= MAX_MODIFICATIONS_PER_ORDER:
            raise ModificationLimitExceeded(
                f"order {order_id} has been modified {current} times — "
                f"Kite caps modifications at ~25. Cancel and re-place instead."
            )
        _modification_counts[order_id] = current + 1
        return current + 1


def get_modification_count(order_id: str) -> int:
    with _modification_counts_lock:
        return _modification_counts.get(order_id, 0)


def reset_modification_counts() -> None:
    """Clear the modification counter (test support, daily reset)."""
    with _modification_counts_lock:
        _modification_counts.clear()


# HTTP codes with which Kite turns a request down, from its API documentation.
_REFUSED_CODES = frozenset({400, 403, 404, 405, 410, 429})


def was_refused(exc: Exception) -> bool:
    """True if Kite's answer says that it did not take the order.

    Everything else leaves that open: no answer, a server error, or a timeout
    on their side. Zerodha has sent "Order request timed out" with code 400
    for orders that went through:
    https://forum.kite.trade/t/why-order-failed-in-api-but-actually-trigered/6601
    """
    code = getattr(exc, "code", None)  # the Kite library puts the HTTP code here
    if code == 429:  # too many requests
        return True
    text = str(exc).lower()
    return (
        code in _REFUSED_CODES
        and type(exc).__name__ not in _TRANSIENT_EXCEPTION_NAMES
        and not any(marker in text for marker in ("timed out", "timeout", "time out"))
    )


# How far the time of an order in Kite's list can be from the time it was sent.
# Orders have arrived more than two minutes late, and this computer's clock can
# be wrong.
_TIME_TOLERANCE_SECONDS = 300


def _placed_at(row: dict[str, Any]) -> float | None:
    """When Kite got an order from its list, None if that can't be read.

    Takes the earlier of the two times, because order_timestamp moves when
    the order is cancelled. Both are IST.
    """
    times = []
    for field in ("order_timestamp", "exchange_timestamp"):
        try:
            times.append(ensure_ist(datetime.fromisoformat(str(row.get(field)))).timestamp())
        except ValueError:
            pass  # empty if the order never got that far
    return min(times, default=None)


def _is_similar(row: dict[str, Any], order: dict[str, Any]) -> bool:
    """Same tag, contract and side. Kite adds tags of its own to `tags`."""
    tags = {tag.upper() for tag in [row.get("tag"), *(row.get("tags") or [])] if tag}
    return order["tag"].upper() in tags and all(
        str(row.get(field)).upper() == order[field].upper()
        for field in ("exchange", "tradingsymbol", "transaction_type")
    )


def _fits(row: dict[str, Any], order: dict[str, Any], sent_at: float) -> bool:
    """Is a similar order surely the one that was sent at `sent_at`?"""
    placed_at = _placed_at(row)
    return (
        placed_at is not None
        and int(sent_at) <= placed_at <= sent_at + _TIME_TOLERANCE_SECONDS
        # These have other times and values than when they were sent.
        and row.get("status") != "CANCELLED"
        and not row.get("modified")
        # An iceberg order is listed leg by leg.
        and row.get("quantity") == (order.get("iceberg_quantity") or order["quantity"])
        and row.get("product") == order["product"]
        # A market order is listed with a price that nobody sent.
        and ("price" not in order
             or math.isclose(row.get("price") or 0, order["price"], abs_tol=1e-6))
    )


def _describe(rows: list[dict[str, Any]]) -> str:
    return ", ".join(
        f"{row.get('order_id')} ({row.get('status')}, {row.get('order_timestamp')})" for row in rows
    )


def find_sent_order(client: Any, order: dict[str, Any], sent_at: float) -> str:
    """Look once for an order in Kite's order list and return its order_id.

    `order` is what was sent, `sent_at` is when (epoch seconds). The tag alone
    doesn't identify it, because a tag can be used again.

    Raises:
        `OrderNotListed`: nothing in the list can be the order.
        `OrderbookLookupError`: the list can't be read.
        `OrderOutcomeUnknown`: the list has orders that could be it, or it is
            the list of another day.
    """
    look = "Look for it with `orders` or in the Kite app."
    try:
        similar = [row for row in client.orders() or [] if _is_similar(row, order)]
    except Exception as exc:
        raise OrderbookLookupError(
            order, f"Kite's order list could not be read ({type(exc).__name__}: {exc}). {look}",
        ) from exc

    found = [row for row in similar if _fits(row, order, sent_at)]
    if len(found) == 1:
        return found[0]["order_id"]

    older = [
        row for row in similar
        if (_placed_at(row) or sent_at) < sent_at - _TIME_TOLERANCE_SECONDS
    ]
    unclear = [row for row in similar if row not in older]
    if unclear:
        raise OrderOutcomeUnknown(
            order, f"These orders in Kite's order list could be it: {_describe(unclear)}. {look}",
        )
    sent_on = datetime.fromtimestamp(sent_at, IST).date()
    if sent_on != now_ist().date():
        raise OrderOutcomeUnknown(
            order, f"It was sent on {sent_on} and Kite's order list only has the orders of "
                   f"today. Look for it in your positions and holdings.",
        )
    others = f" There are only older orders with this tag: {_describe(older)}." if older else ""
    raise OrderNotListed(
        order, f"It is not in Kite's order list, but orders have shown up there minutes "
               f"later.{others} {look}",
    )


# Kite's order list can lag behind. Seconds to wait before each look at it.
_ORDERBOOK_POLL_DELAYS = (0.5, 1.0, 1.5, 2.0, 2.5)


class IdempotentOrderPlacer:
    """Send an order once with client.place_order() and find out what became of it.

    1. Generate a tag if one isn't provided.
    2. Send the order.
    3. If Kite refuses it, that error goes to the caller.
    4. If Kite's answer doesn't come through, look for the order in the order
       list for about 7.5 seconds and return its order_id. If it isn't found,
       raise `OrderOutcomeUnknown`. It is never sent again here.
    """

    def __init__(self, client: Any, rate_limiter: KiteRateLimiter | None = None):
        self.client = client
        self.rate_limiter = rate_limiter or KiteRateLimiter()

    def place(
        self,
        *,
        variety: str,
        exchange: str,
        tradingsymbol: str,
        transaction_type: str,
        quantity: int,
        product: str,
        order_type: str,
        tag: str | None = None,
        **extra: Any,
    ) -> str:
        """Send an order once. Returns order_id."""
        if tag is None:
            tag = new_order_tag()

        payload: dict[str, Any] = {
            "variety": variety,
            "exchange": exchange,
            "tradingsymbol": tradingsymbol,
            "transaction_type": transaction_type,
            "quantity": quantity,
            "product": product,
            "order_type": order_type,
            "tag": tag,
            **{k: v for k, v in extra.items() if v is not None},
        }

        # Wait for the rate limiter here and not inside the client's call,
        # because a halt can start during the wait.
        client, limiter = self.client, self.rate_limiter
        if isinstance(client, RateLimitedKiteClient):
            client, limiter = client._client, client._rate_limiter
        limiter.wait_order()
        assert_not_halted()

        sent_at = time.time()
        try:
            order_id = client.place_order(**payload)
            log.info("order placed: id=%s tag=%s", order_id, tag)
            return order_id
        except Exception as exc:
            if was_refused(exc):
                log.error("order refused (%s): %s", type(exc).__name__, exc)
                raise
            log.warning(
                "no clear answer from Kite (%s: %s), looking for tag %s in the order list",
                type(exc).__name__, exc, tag,
            )
        return self.find_sent(payload, sent_at)

    def find_sent(self, order: dict[str, Any], sent_at: float) -> str:
        """Look for an order for about 7.5 seconds and return its order_id.

        If it doesn't show up, raises what the last look said. See
        `find_sent_order`.
        """
        for delay in _ORDERBOOK_POLL_DELAYS:
            time.sleep(delay)
            try:
                return find_sent_order(self.client, order, sent_at)
            except OrderOutcomeUnknown as exc:
                unknown = exc
        raise unknown
