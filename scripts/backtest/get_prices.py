"""Fetches the three price files that run_jaimin_backtest needs, with your own Kite login.

They aren't in the repository, because Zerodha doesn't allow showing its prices on other platforms.

    python -m kite_algo.kite_tool login
    python -m scripts.backtest.get_prices

It needs Zerodha's Connect plan. It only reads prices and places no orders. It writes nifty_1h.parquet,
nifty_1d.parquet and india_vix_1d.parquet to data/ and replaces older ones. They end on 28 April 2026, like the
results in the README. --until takes another day.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta

import pandas as pd

from kite_algo.backtest.data import _DEFAULT_DATA_DIR
from kite_algo.kite_tool import _fetch_historical_chunked, _new_client, _resolve_token

# file, index, interval, first day that Kite has
FILES = (
    ("nifty_1h", "NIFTY 50", "60minute", "2015-01-09"),
    ("nifty_1d", "NIFTY 50", "day", "2000-01-03"),
    ("india_vix_1d", "INDIA VIX", "day", "2009-03-02"),
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--until", type=datetime.fromisoformat, default="2026-04-28", metavar="YYYY-MM-DD")
    until = parser.parse_args().until

    client = _new_client()
    _DEFAULT_DATA_DIR.mkdir(exist_ok=True)
    for name, index, interval, first in FILES:
        bars = _fetch_historical_chunked(
            client, token=_resolve_token(client, index, "NSE"),
            from_d=datetime.fromisoformat(first), to_d=until + timedelta(days=1, seconds=-1),
            interval=interval, continuous=False, oi=False,
        )
        prices = pd.DataFrame(bars)
        prices["date"] = pd.to_datetime(prices["date"], utc=True).dt.tz_convert("Asia/Kolkata")
        prices.to_parquet(_DEFAULT_DATA_DIR / f"{name}.parquet", index=False)
        print(f"{name}: {len(prices):,} bars, {prices['date'].min():%d %B %Y} to {prices['date'].max():%d %B %Y}")


if __name__ == "__main__":
    main()
