# Safety Model

Kite is live-money from day one; there is no broker-provided paper account.
Use `SimBroker` for offline execution tests.

## Live-write authorization

Every live write through either `kite_tool` or the strategy engine must pass
all applicable layers:

1. **Environment gates**
   - `TRADING_BROKER=kite`
   - `TRADING_ALLOW_LIVE=true`
   - `TRADING_LIVE_ENABLED=true`
   - `TRADING_DRY_RUN=false`
2. **Invocation gate**
   - Every `kite_tool` write command requires `--yes`.
   - If `TRADING_CONFIRM_TOKEN_REQUIRED=true`, `--confirm-token` must match
     `TRADING_ORDER_TOKEN`.
3. **Destructive-operation acknowledgements**
   - `cancel-all` additionally requires `--confirm-panic`.
   - `convert-position` additionally requires `--confirm-convert`.
4. **Kill switch**
   - While a halt is set (`data/HALTED`), nothing can be placed or changed.
     Reading works.
   - Commands that only take orders away work too: `cancel`, `cancel-all`,
     `group-cancel`, `gtt-delete`, `alerts-delete`, `mf-cancel` and
     `mf-sip-cancel`. They still have to pass layers 1 to 3.
   - Closing a position takes a new order. Run `resume` first or close it in
     the Kite app.
   - The `run` loop pauses. It doesn't ask its strategy, keeps checking the
     orders it placed, and goes on when the halt is over.
5. **Broker adapter gate**
   - `KiteBroker` rechecks dry-run and both live flags for every write, and the
     halt before it places or changes an order.

`TRADING_DRY_RUN=true` forces `place` into the read-only `order_margins()`
preview path even when `--dry-run` was omitted. Other write commands fail
closed while dry-run is active because cancel/modify/GTT/MF writes do not have
a meaningful preview operation.

Defaults are deliberately inert:

```dotenv
TRADING_BROKER=kite
TRADING_ALLOW_LIVE=false
TRADING_LIVE_ENABLED=false
TRADING_DRY_RUN=true
TRADING_CONFIRM_TOKEN_REQUIRED=false
```

## Validation and resilience

- Local order validation rejects malformed payloads before any API call.
- Market-hours, MIS-cutoff, freeze-quantity, and lot-size checks run before
  placement unless an operator explicitly uses `--skip-market-rules`.
- An order above the exchange's quantity limit is refused, because this tool
  doesn't split orders. The limits are known for index contracts only.
- The `run` loop has limits of its own on the size of an order, the position,
  the margin in use and the day's loss (`kite_algo/risk.py`). They don't apply
  to an order that only makes a position smaller: the same contract, the same
  product, and not more of it than the account holds. Market hours, the MIS
  cutoff, lot sizes and the exchange's quantity limits still apply to it, and a
  halt stops it too. A cover order never counts as such an order, because [a stop
  order always comes with it](https://support.zerodha.com/category/trading-and-markets/charts-and-orders/order/articles/what-are-cover-orders-and-how-to-use-them).
- These limits look at what the account holds, not at orders that are still
  open. Two orders that each sell the same 100 shares both pass. With `MIS` or
  `NRML` the second one leaves you short.
- The loop can still refuse to sell three kinds of your own shares: those whose
  name differs between NSE and BSE, those you bought on an earlier day with
  Zerodha's loan (MTF), and those you have pledged. Sell them in the Kite app.
  While Kite doesn't answer the request for your holdings, the loop can't buy or
  sell any delivery shares (`CNC`). That includes selling those you bought today.
- MARKET and SL-M orders receive `market_protection=-1` unless overridden.
- Placement uses deterministic/idempotent tags and a durable replay cache.
- Write traffic is limited to 10 requests/second, 200/minute, and 3000/day;
  historical, quote, and general traffic use separate buckets.
- An order is sent once. If Kite's answer doesn't come through, the tool looks
  for the order in today's order list for about 7.5 seconds. If it isn't found,
  nobody knows whether Kite took it, and the tool doesn't send it again by
  itself. `place` ends with exit code 14 and the `run` loop sets a halt.
  [What to do then](CLI_REFERENCE.md#exit-code-14-on-place).

## Where the files are

The halt, the login, the records of used keys and order groups, the audit log
and the saved contract lists are in the `data` folder of the repository, from
whichever folder the tool is started. `KITE_HALT_PATH`, `KITE_SESSION_PATH` and
`KITE_AUDIT_DIR` move the halt, the login and the audit log elsewhere.

A second copy of the repository has its own `data` folder, so a halt in one
copy doesn't stop the other. To share a halt, set `KITE_HALT_PATH` to the same
full path in both.

`.env` is read from the folder the tool is started in.

## Audit and reconciliation

Every normal `kite_tool` invocation appends one redacted NDJSON record under
`data/audit/YYYY-MM-DD.jsonl` with mode `0600`. Write outcomes include broker
order IDs or the relevant GTT/SIP/alert identifiers when available, plus the
configured Kite user ID. Confirmation tokens and broker secrets are never
persisted.

The strategy engine can additionally persist decisions, requests, responses,
and status transitions to SQLite when `TRADING_DB_PATH` is configured.

The local NDJSON files are an operator-side observability and reconciliation
artifact. They are not WORM storage and do not replace Zerodha/exchange audit
records. Production operators should back them up to access-controlled,
retention-managed storage and periodically run `reconcile`.

## Authentication

Kite sessions expire daily. Login remains a human OAuth/2FA action: the tool
may capture the loopback callback and exchange the one-time request token, but
it never automates credentials or TOTP. The session is written atomically with
mode `0600` to `data/session.json`, or to `KITE_SESSION_PATH` when configured.

## External compliance dependency

As of April 2026, Kite order placement must originate from a static public IP
whitelisted in the Kite developer account. Read-only endpoints do not prove
that this is configured. Verify primary/secondary IPs in
`developers.kite.trade`; the broker will reject order writes from unapproved
IPs.
