"""Indian-market-specific trading rules.

This module encodes the rules an agent must obey when trading on NSE/BSE/NFO
/BFO/MCX/CDS through Kite Connect. Kite's OMS will eventually reject orders
that violate these rules, but the round-trip wastes API quota and produces
opaque `InputException` / `OrderException` messages. Checking locally means
we fail fast with a clear reason.

What's here:

* `is_market_open(exchange, now_ist)` — per-exchange trading hours.
* `mis_cutoff_warning(now_ist)` — MIS positions are auto-squared at 15:20
  IST; agents should stop placing new MIS orders well before that.
* `freeze_qty(underlying, tradingsymbol)` — the most that the exchange takes in
  one order. Kite's API doesn't have these limits, so they are a table here,
  taken from the exchanges' own files.
* `lot_size_multiple_of(quantity, lot_size)` — F&O quantities must be an
  integral multiple of the contract lot size.
* `weekly_expiry_day(exchange)` — current weekly-expiry day of week (NSE:
  Tuesday, BSE: Thursday post-Sep 2025).
* `session_rotation_window_ist()` — daily access-token rotation happens
  between 06:45 and 07:30 IST; code should re-auth after 07:30.

Everything here is pure data + pure functions — no network, no side effects,
no state. Easy to test and easy to update for rule changes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal

# -----------------------------------------------------------------------------
# Timezone
# -----------------------------------------------------------------------------

IST = timezone(timedelta(hours=5, minutes=30), name="IST")


def now_ist() -> datetime:
    """Current time in IST (Asia/Kolkata). Always timezone-aware."""
    return datetime.now(tz=IST)


def ensure_ist(dt: datetime) -> datetime:
    """Coerce a naive or UTC `datetime` to IST-aware."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


# -----------------------------------------------------------------------------
# Market hours
# -----------------------------------------------------------------------------

Exchange = Literal["NSE", "BSE", "NFO", "BFO", "MCX", "CDS", "BCD"]


@dataclass(frozen=True)
class Session:
    """A single contiguous trading window (start inclusive, end inclusive).
    All times are IST."""
    start: time
    end: time

    def contains(self, t: time) -> bool:
        # `start <= t <= end` — but has to wrap correctly if end < start
        # (none of the Indian segments cross midnight in practice).
        if self.start <= self.end:
            return self.start <= t <= self.end
        return t >= self.start or t <= self.end


# Regular trading sessions per segment (2026).
#
# NSE / BSE equity:       09:15–15:30
# NFO / BFO derivatives:  09:15–15:30
# MCX commodities:        09:00–23:30 (winter: 09:00–23:55 for energy; we use
#                                      23:30 as the conservative bound.)
# CDS / BCD currencies:   09:00–17:00
#
# Pre-open on equity (09:00–09:15): order entry allowed as AMO / pre-open
# variety. We do not treat pre-open as "market open" for MARKET/LIMIT
# regular orders — that has to go through `variety=amo`.
_REGULAR_SESSIONS: dict[str, tuple[Session, ...]] = {
    "NSE": (Session(time(9, 15), time(15, 30)),),
    "BSE": (Session(time(9, 15), time(15, 30)),),
    "NFO": (Session(time(9, 15), time(15, 30)),),
    "BFO": (Session(time(9, 15), time(15, 30)),),
    "MCX": (Session(time(9, 0), time(23, 30)),),
    "CDS": (Session(time(9, 0), time(17, 0)),),
    "BCD": (Session(time(9, 0), time(17, 0)),),
}


def _is_weekend(d: date) -> bool:
    return d.weekday() >= 5  # Sat=5, Sun=6


def is_market_open(exchange: str, when: datetime | None = None) -> bool:
    """Is `exchange` in its regular trading session at `when` (IST)?

    `when` defaults to now (IST). Weekends always return False. Indian
    national holidays are NOT encoded here — holiday calendars change
    annually and we don't want stale data silently greenlighting an order
    on a holiday. Callers that need holiday-aware checks should layer them
    in via the orchestrator/persistence layer.
    """
    if exchange not in _REGULAR_SESSIONS:
        raise ValueError(f"unknown exchange: {exchange}")
    when = ensure_ist(when) if when is not None else now_ist()
    if _is_weekend(when.date()):
        return False
    t = when.time()
    return any(s.contains(t) for s in _REGULAR_SESSIONS[exchange])


def market_close_time(exchange: str) -> time:
    """Regular-session close time for `exchange`, IST. Raises on unknown."""
    sessions = _REGULAR_SESSIONS.get(exchange)
    if not sessions:
        raise ValueError(f"unknown exchange: {exchange}")
    return sessions[-1].end


def market_open_time(exchange: str) -> time:
    sessions = _REGULAR_SESSIONS.get(exchange)
    if not sessions:
        raise ValueError(f"unknown exchange: {exchange}")
    return sessions[0].start


# -----------------------------------------------------------------------------
# MIS auto-squareoff
# -----------------------------------------------------------------------------

# MIS positions are auto-squared off by Zerodha's RMS at 15:20 IST on the
# same trading day (earlier for commodity: 23:25 IST for MCX).
#
# We use two thresholds:
# - WARN at 15:05  — agent should start winding down MIS exposure.
# - CUTOFF at 15:20 — refuse new MIS orders; they would be auto-squared
#                    before getting a chance to work.
MIS_SQUAREOFF_CUTOFF_EQUITY = time(15, 20)
MIS_SQUAREOFF_WARN_EQUITY = time(15, 5)

# For MCX commodity, MIS auto-squareoff is 23:25 IST (or slightly earlier
# for short-DTE contracts). Conservative warn at 23:10.
MIS_SQUAREOFF_CUTOFF_MCX = time(23, 25)
MIS_SQUAREOFF_WARN_MCX = time(23, 10)


def mis_cutoff_for(exchange: str) -> time:
    if exchange == "MCX":
        return MIS_SQUAREOFF_CUTOFF_MCX
    return MIS_SQUAREOFF_CUTOFF_EQUITY


def mis_warn_for(exchange: str) -> time:
    if exchange == "MCX":
        return MIS_SQUAREOFF_WARN_MCX
    return MIS_SQUAREOFF_WARN_EQUITY


def mis_status(exchange: str, when: datetime | None = None) -> str:
    """Return one of 'ok', 'warn', 'refuse' for placing a MIS order now."""
    when = ensure_ist(when) if when is not None else now_ist()
    t = when.time()
    if t >= mis_cutoff_for(exchange):
        return "refuse"
    if t >= mis_warn_for(exchange):
        return "warn"
    return "ok"


# -----------------------------------------------------------------------------
# Freeze quantity
# -----------------------------------------------------------------------------

# Exchange freeze quantity per underlying — the max quantity that can go
# through in a single order. Kite does NOT expose this via API, so refresh
# these when an exchange changes them, which happens often.
#
# All of them are from the contract files that the exchanges publish without a
# login, as they were on 24 December 2026. The column is `MaxTradQty` in both.
# NSE's number is the limit plus one, BSE's is the limit itself.
# https://nsearchives.nseindia.com/content/fo/NSE_FO_contract_24122026.csv.gz
# https://www.bseindia.com/downloads1/Live_Masters_for_Equity_Derivatives.zip
#
# Kite splits a larger order only if it is sent with `autoslice`. This tool never
# does that, because such an order can end with only some of its parts placed.
# So a larger order is refused here.
_FREEZE_QTY_DATE = "24 December 2026"
_FREEZE_QTY: dict[str, int] = {
    # Indices (NFO)
    "NIFTY": 1800,
    "BANKNIFTY": 600,
    "FINNIFTY": 1200,
    "MIDCPNIFTY": 2800,
    "NIFTYNXT50": 600,
    "NIFTYFPI": 8500,
    # BFO
    "SENSEX": 1000,
    "BANKEX": 900,
    "SENSEX50": 1800,
    # Ten stocks on NSE. BSE has other limits for them. No order is checked
    # against these yet, because `underlying_of` only knows the indices.
    "RELIANCE": 20_000,
    "HDFCBANK": 30_000,
    "TCS": 10_000,
    "INFY": 20_000,
    "ICICIBANK": 14_000,
    "ITC": 79_000,
    "SBIN": 22_500,
    "AXISBANK": 18_750,
    "KOTAKBANK": 60_000,
    "BAJFINANCE": 22_500,
}

# BSE allows less in one order for the futures of these two than for their options.
_FUTURES_FREEZE_QTY: dict[str, int] = {"SENSEX": 500, "BANKEX": 600}


def freeze_qty(underlying: str | None, tradingsymbol: str | None = None) -> int | None:
    """Known freeze quantity for `underlying`, or for its contract `tradingsymbol`.

    Returning None explicitly signals "I don't know this underlying's freeze
    limit" — caller should allow the order through and let Kite's server
    enforce. Returning a conservative estimate would create false-positive
    rejects on unlisted names.
    """
    name = (underlying or "").upper()
    if (tradingsymbol or "").upper().endswith("FUT") and name in _FUTURES_FREEZE_QTY:
        return _FUTURES_FREEZE_QTY[name]
    return _FREEZE_QTY.get(name)


def too_large_for_one_order(
    quantity: int, underlying: str | None, tradingsymbol: str | None, lot: int | None,
) -> str | None:
    """Why the exchange doesn't take `quantity` in one order. None if it does or
    if its limit is unknown."""
    limit = freeze_qty(underlying, tradingsymbol)
    if limit is None or quantity <= limit:
        return None
    return (
        f"quantity {quantity} is above the exchange's limit of {limit} for one "
        f"{tradingsymbol or underlying} order (as of {_FREEZE_QTY_DATE}). This tool doesn't "
        f"split orders, so send several of at most {limit - limit % (lot or 1)}."
    )


# -----------------------------------------------------------------------------
# Lot sizes + multiples
# -----------------------------------------------------------------------------

# Lot sizes from Zerodha's contract lists of 24 December 2026, which need no
# login: https://api.kite.trade/instruments/NFO and /BFO. Refresh them when an
# exchange changes them.
_LOT_SIZES: dict[str, int] = {
    "NIFTY": 65,
    "BANKNIFTY": 30,
    "FINNIFTY": 60,
    "MIDCPNIFTY": 120,
    "NIFTYNXT50": 25,
    "NIFTYFPI": 1100,
    "SENSEX": 25,
    "SENSEX50": 75,
    "BANKEX": 30,
}

# Contracts that still trade in an older size, by index and by the year in their
# symbol. SENSEX went from 20 to 25 with the January 2027 contracts. No other
# index in the lists had two sizes on 24 December 2026.
_OLDER_LOT_SIZES: dict[tuple[str, str], int] = {("SENSEX", "26"): 20}

# An index symbol is the name, the year and the month or week: SENSEX26DEC... or
# SENSEX27107... Longer names go first, because SENSEX50 is not SENSEX.
_INDEX_SYMBOL = re.compile(
    rf"({'|'.join(sorted(_LOT_SIZES, key=len, reverse=True))})"
    r"\d\d([A-Z]{3}|[1-9OND]\d\d)"
)


def underlying_of(exchange: str, tradingsymbol: str) -> str | None:
    """Index that an NFO or BFO contract belongs to. None for everything else."""
    if exchange not in ("NFO", "BFO"):
        return None
    match = _INDEX_SYMBOL.match((tradingsymbol or "").upper())
    return match[1] if match else None


def lot_size(underlying: str | None, tradingsymbol: str | None = None) -> int | None:
    """Known lot size for `underlying`, or for its contract `tradingsymbol`.

    None if unknown. The `lot_size` column of the instruments list has the size
    of every contract."""
    name = (underlying or "").upper()
    year = (tradingsymbol or "")[len(name):len(name) + 2]
    return _OLDER_LOT_SIZES.get((name, year), _LOT_SIZES.get(name))


def is_valid_lot_multiple(quantity: int, lot_size_value: int) -> bool:
    """F&O quantities must be integer multiples of the lot size. Lot size
    sourced from /instruments dump per-symbol, not hardcoded."""
    if lot_size_value <= 0:
        raise ValueError(f"lot_size must be positive, got {lot_size_value}")
    return quantity > 0 and quantity % lot_size_value == 0


# -----------------------------------------------------------------------------
# Weekly expiry day
# -----------------------------------------------------------------------------

# Post September 1, 2025 SEBI circular:
#   NSE benchmark weekly (NIFTY): Tuesday
#   BSE benchmark weekly (SENSEX): Thursday
# All other weeklies (BANKNIFTY, FINNIFTY, MIDCPNIFTY, BANKEX) have been
# discontinued — only monthly / quarterly remain on those.

_WEEKLY_EXPIRY_WEEKDAY: dict[str, int] = {
    "NSE": 1,  # Tuesday = 1
    "NFO": 1,
    "BSE": 3,  # Thursday = 3
    "BFO": 3,
}


def weekly_expiry_weekday(exchange: str) -> int | None:
    """Monday=0 … Sunday=6. Returns None for non-equity-derivatives exchanges."""
    return _WEEKLY_EXPIRY_WEEKDAY.get(exchange)


def next_weekly_expiry(exchange: str, from_date: date | None = None) -> date | None:
    """Next weekly expiry date for `exchange`, strictly after `from_date`.

    Does NOT account for holidays (an expiry falling on a trading holiday
    shifts to the previous trading day per SEBI). Callers that need
    holiday-aware expiry dates should layer a holiday calendar on top.
    """
    wd = weekly_expiry_weekday(exchange)
    if wd is None:
        return None
    d = from_date or now_ist().date()
    # Days until next weekly weekday; if today IS the weekday we return next
    # week's, not today — "next" is strictly future.
    days_ahead = (wd - d.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return d + timedelta(days=days_ahead)


# -----------------------------------------------------------------------------
# Session rotation window
# -----------------------------------------------------------------------------

# Kite rotates access tokens daily between 06:45 and 07:30 IST (per Zerodha
# support, forum 7610). The safe "session is definitely valid today" signal
# is a successful /profile call after 07:30 IST.
SESSION_ROTATION_START_IST = time(6, 45)
SESSION_ROTATION_END_IST = time(7, 30)


def in_token_rotation_window(when: datetime | None = None) -> bool:
    """Is `when` within the daily access-token rotation window?

    If True, a fresh `login` is recommended before trusting the session.
    Returns True even on weekends — tokens rotate every day, including
    Saturday/Sunday.
    """
    when = ensure_ist(when) if when is not None else now_ist()
    t = when.time()
    return SESSION_ROTATION_START_IST <= t <= SESSION_ROTATION_END_IST


def session_end_after(login: datetime) -> datetime:
    """Earliest time at which the token from this login can end: the next start
    of the rotation window. A login without a time zone counts as this computer's
    own time, because that is how older session files saved it."""
    login = login.astimezone(IST)
    end = datetime.combine(login.date(), SESSION_ROTATION_START_IST, tzinfo=IST)
    return end if login < end else end + timedelta(days=1)


def safe_login_time_today(when: datetime | None = None) -> datetime:
    """Earliest safe login time today (07:30 IST). For scheduling automated
    re-auth."""
    when = ensure_ist(when) if when is not None else now_ist()
    return datetime.combine(when.date(), SESSION_ROTATION_END_IST, tzinfo=IST)


# -----------------------------------------------------------------------------
# Combined pre-flight check
# -----------------------------------------------------------------------------

@dataclass(frozen=True)
class MarketRuleViolation:
    code: str         # machine-readable code e.g. "MARKET_CLOSED"
    message: str      # human-readable
    severity: str     # "error" (block) | "warn" (log but allow)


def check_market_rules(
    *,
    exchange: str,
    product: str,
    quantity: int,
    tradingsymbol: str | None = None,
    underlying: str | None = None,
    contract_lot_size: int | None = None,
    allow_amo: bool = False,
    when: datetime | None = None,
) -> list[MarketRuleViolation]:
    """Run all market-rule checks for an order about to be placed.

    `contract_lot_size` is the contract's own size from the instruments list.
    Without it the size comes from the table in this module.

    Returns a list of violations. Empty list = all clear. Callers decide
    whether to block (any `severity="error"`) or merely surface warnings.
    """
    when = ensure_ist(when) if when is not None else now_ist()
    out: list[MarketRuleViolation] = []

    if exchange in _REGULAR_SESSIONS:
        if not is_market_open(exchange, when):
            if not allow_amo:
                out.append(MarketRuleViolation(
                    "MARKET_CLOSED",
                    f"{exchange} regular session is closed at {when.time().isoformat(timespec='minutes')} IST. "
                    f"Use --variety amo for after-market orders.",
                    "error",
                ))

    if product == "MIS":
        status = mis_status(exchange, when)
        if status == "refuse":
            out.append(MarketRuleViolation(
                "MIS_PAST_CUTOFF",
                f"MIS orders on {exchange} after {mis_cutoff_for(exchange).isoformat()} IST "
                f"will be auto-squared immediately. Use CNC/NRML or wait for next session.",
                "error",
            ))
        elif status == "warn":
            out.append(MarketRuleViolation(
                "MIS_APPROACHING_CUTOFF",
                f"MIS auto-squareoff at {mis_cutoff_for(exchange).isoformat()} IST is close. "
                f"Remaining intraday window is short.",
                "warn",
            ))

    ls = contract_lot_size or lot_size(underlying, tradingsymbol)
    too_large = too_large_for_one_order(quantity, underlying, tradingsymbol, ls)
    if too_large:
        out.append(MarketRuleViolation(
            "FREEZE_QTY_EXCEEDED",
            f"{too_large} If the limit has been raised since, --skip-market-rules skips this "
            f"check, together with the ones for trading hours and lot size.",
            "error",
        ))

    if ls is not None and not is_valid_lot_multiple(quantity, ls):
        out.append(MarketRuleViolation(
            "LOT_SIZE_MISMATCH",
            f"quantity {quantity} is not a multiple of {tradingsymbol or underlying} lot size {ls}.",
            "error",
        ))

    return out
