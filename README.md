# kite-algo

kite-algo is a command line for Zerodha's Kite Connect API. It reads your account, fetches prices, works out option Greeks and places orders. There are 68 commands. Answers can come as JSON, and one command describes all the others to an AI agent.

It covers NSE, BSE, NFO, BFO, MCX and CDS. Orders are off until you change three settings, and each order also needs a `--yes`.

## Try it without an account

You need Python 3.11 or newer.

```bash
git clone https://github.com/mahimn01/kite-algo.git
cd kite-algo
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

The option calculator works offline. This prices a NIFTY 25,200 call with the index at 25,000, five days to go and volatility at 13%:

```bash
python -m kite_algo.kite_tool calc-price --spot 25000 --strike 25200 --dte 5 --iv 13 --right CE
```

```
delta     gamma     iv    iv_pct  price      rho       theta       vega
--------  --------  ----  ------  ---------  --------  ----------  ---------
0.323633  0.000945  0.13  13.0    79.688111  1.097415  -15.093504  10.512973
```

`calc-iv` goes the other way, from a price to the volatility behind it.

## Connect your account

1. Create an app at [developers.kite.trade](https://developers.kite.trade/apps) and set its redirect URL to `http://127.0.0.1:5000/`.
2. Run `cp .env.example .env` and fill in `KITE_API_KEY` and `KITE_API_SECRET`.
3. Log in and look around:

```bash
python -m kite_algo.kite_tool login
python -m kite_algo.kite_tool holdings
python -m kite_algo.kite_tool ltp --symbols NSE:RELIANCE,NSE:INFY
```

Zerodha's free Personal plan covers orders, alerts, margins and your portfolio. Live and past prices need the Connect plan, which costs ₹500 a month per app ([Zerodha's prices](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/what-are-the-charges-for-kite-apis)).

Kite ends every session in the morning, by 07:30 IST, and has no way to renew one, so you log in once a day. You sign in on Zerodha's own page, and the tool catches the answer on your computer, the way `gh auth login` does. [docs/LOGIN.md](docs/LOGIN.md) explains how to log in from another computer or a phone.

## Commands

Add `--help` to any of them. `--format` takes `json`, `csv` or `table`.

| Group | Commands |
|---|---|
| Session | `login`, `logout`, `session`, `profile`, `health`, `status`, `time` |
| Account | `margins`, `holdings`, `positions`, `portfolio`, `pnl`, `convert-position` |
| Prices | `ltp`, `ohlc`, `quote`, `depth`, `stream`, `tail-ticks`, `history`, `watch` |
| Instruments | `instruments`, `search`, `contract` |
| Options | `expiries`, `chain`, `option-quote`, `calc-price`, `calc-iv` |
| Orders | `place`, `modify`, `cancel`, `cancel-all`, `orders`, `open-orders`, `trades`, `order-history`, `order-trades` |
| Orders with several legs | `group-start`, `group-status`, `group-cancel` |
| Margin needed | `margin-calc`, `basket-margin` |
| GTT (orders that wait for a price) | `gtt-list`, `gtt-get`, `gtt-create`, `gtt-modify`, `gtt-delete` |
| Alerts | `alerts-list`, `alerts-get`, `alerts-create`, `alerts-modify`, `alerts-delete`, `alerts-history` |
| Mutual funds | `mf-holdings`, `mf-orders`, `mf-sips`, `mf-instruments`, `mf-place`, `mf-cancel`, `mf-sip-create`, `mf-sip-modify`, `mf-sip-cancel` |
| Safety and records | `halt`, `resume`, `events`, `reconcile` |
| For AI agents | `tools-describe` |

Kite doesn't send Greeks, so `chain` and `option-quote` work them out with the Black-Scholes formula. [docs/CLI_REFERENCE.md](docs/CLI_REFERENCE.md) has examples for most commands.

## Use it from an AI agent

```bash
python -m kite_algo.kite_tool tools-describe --format json
```

This prints a `name`, a `description` and an `input_schema` for every command, which are the three things a tool needs in the Claude API. They are read from the program's own command list each time.

Three more options help when a program is typing the commands:

- `--explain` says what a command would do, what it needs first and whether it can be undone. It never contacts Kite. So far that is written for 23 of the 68 commands, `place` among them.
- `--idempotency-key` on `place` makes a repeat safe, because one key sends one order. If Kite took the order, the same key shows the first answer again. If nobody can tell, `place` ends with exit code 14 and the same key only looks for the order. Once you've checked that Kite doesn't have it, `--confirm-resend` sends it again.
- `--summary` and `--fields` cut long answers down.

## Orders are off by default

An order goes out only when all of this is true:

- `.env` has `TRADING_ALLOW_LIVE=true`, `TRADING_LIVE_ENABLED=true` and `TRADING_DRY_RUN=false`. Out of the box all three are the other way round.
- The command has `--yes`.
- Nobody has run `halt`. It stops everything that places or changes something, until `resume --confirm-resume`. Cancelling still works.
- The order passes checks for market hours and, for contracts on nine indices such as NIFTY and SENSEX, for lot size and the exchange's quantity limit. `--skip-market-rules` turns these off.

While `TRADING_DRY_RUN` is on, `place` shows the margin the order would need and stops there. Kite has no practice accounts, so the first order you let through uses real money.

Since 1 April 2026 Zerodha takes API orders only from a fixed IP address that you've registered with them. Reading works from anywhere ([Zerodha's page on this](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/static-ip)).

Each command you run adds a line to `data/audit/` on your computer, with keys and tokens removed. [docs/SAFETY.md](docs/SAFETY.md) has the full list of checks.

## Strategies and backtests

`python -m kite_algo run --strategy your_module:YourClass` runs a strategy in a loop with risk limits and order tracking. It pauses during a halt. If nobody can tell whether Kite took an order, it sets a halt itself and waits for you to look.

With `TRADING_BROKER=sim` and `TRADING_DRY_RUN=false` the orders go to a simulator. It fills a limit order at your price and any other order at ₹100, so it only shows that your code runs.

`kite_algo/backtest` tests a strategy on past prices. It charges Indian taxes and fees and checks whether a good result could be luck. There is one worked example, on 11 years of hourly NIFTY prices. The prices aren't in the repo, because Zerodha doesn't allow showing them on other platforms. The first command fetches them with your login and needs the Connect plan. The second takes about 20 seconds:

```bash
python -m scripts.backtest.get_prices
python -m scripts.backtest.run_jaimin_backtest
```

The example buys NIFTY futures when the SuperTrend indicator turns green above the 200-period average, and sells when it turns red. From 2015 to April 2026 that made 4.9% a year, and the worst drop was 8%. Holding one lot in the same ₹10 lakh account made 7.1% a year with a worst drop of 27%. The index itself grew 9.9% a year and fell 38.5% at its worst. The test sets the risk-free rate at 6.5%, so the rule didn't pay for its risk.

The two options studies next to it price options with a formula, because Kite deletes old option prices. Treat their results as rough.

## Coming from Interactive Brokers

| | Interactive Brokers | Kite |
|---|---|---|
| Session | Lasts while TWS or Gateway runs | Ends every morning, and you log in again |
| Past statements | Flex Web Service | Download from the Console website |
| Greeks | Sent by the API | Worked out here |
| Limits | About 50 requests a second | Quotes 1 a second, history 3, orders 10 (200 a minute, 3,000 a day), the rest 10 |
| Finding a contract | Live lookup | One large list, refreshed every morning |
| Product types | Margin or cash | `CNC` for delivery, `MIS` for the same day (closed for you at 15:20), `NRML` for futures and options |

[trading-algo](https://github.com/mahimn01/trading-algo) is the same idea for Interactive Brokers.

## Known issues

- The daily loss limit of the `run` loop looks at the money that is still free. Money spent on shares, or blocked for futures and options, counts as a loss too. So the loop can stop opening positions although it hasn't lost anything. Orders that close a position still go out.
- The `run` loop doesn't tell its strategy what became of an order. After a halt the strategy can ask for the same order again.
- `modify`, `gtt-create` and `gtt-modify` don't check market hours, lot size or the quantity limit. Only `place` does.
- The tool doesn't know market holidays. It also counts MCX as closed from 23:30, although some contracts trade until 23:55 in winter.

## Tests

```bash
python -m pytest -q
```

The tests use made-up answers from Kite, so they need no account.

kite-algo is a personal project and isn't made or endorsed by Zerodha.

[MIT licence](LICENSE).
