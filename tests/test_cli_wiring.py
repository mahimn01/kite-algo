"""CLI argparse wiring + safety gate tests.

Verifies every subcommand parses correctly, required args are enforced, and
--yes gates refuse without confirmation. Does NOT hit the broker.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import Mock

import pytest

from kite_algo import exit_codes as ec, kite_tool, resilience
from kite_algo.audit import iter_entries
from kite_algo.halt import clear_halt, write_halt
from kite_algo.kite_tool import build_parser
from kite_algo.market_rules import IST


@pytest.fixture
def parser():
    return build_parser()


@pytest.fixture(autouse=True)
def authorized_live_env(monkeypatch):
    """Command-plumbing tests use fakes but must cross the real auth gate."""
    monkeypatch.setenv("TRADING_DRY_RUN", "false")
    monkeypatch.setenv("TRADING_ALLOW_LIVE", "true")
    monkeypatch.setenv("TRADING_LIVE_ENABLED", "true")
    monkeypatch.setenv("TRADING_CONFIRM_TOKEN_REQUIRED", "false")
    monkeypatch.delenv("TRADING_ORDER_TOKEN", raising=False)


class TestParserBuilds:
    def test_parser_constructs(self, parser) -> None:
        assert parser is not None

    def test_all_expected_subcommands_registered(self, parser) -> None:
        # Extract subcommand names from the parser
        subparsers_action = next(
            a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction"
        )
        names = set(subparsers_action.choices.keys())

        expected = {
            # auth
            "login", "profile", "session", "logout",
            # account
            "margins", "holdings", "positions", "convert-position",
            "pnl", "portfolio",
            # orders
            "orders", "open-orders", "trades", "order-history", "order-trades",
            "place", "cancel", "modify", "cancel-all",
            # market data
            "ltp", "ohlc", "quote", "depth", "stream",
            # historical + instruments
            "history", "instruments", "search", "contract",
            # options
            "expiries", "chain", "option-quote", "calc-iv", "calc-price",
            # gtt
            "gtt-list", "gtt-get", "gtt-create", "gtt-modify", "gtt-delete",
            # margin
            "margin-calc", "basket-margin",
            # mf
            "mf-holdings", "mf-orders", "mf-sips", "mf-instruments",
            "mf-place", "mf-cancel", "mf-sip-create", "mf-sip-modify", "mf-sip-cancel",
        }
        missing = expected - names
        assert not missing, f"missing subcommands: {missing}"


class TestPlaceOrderParsing:
    def test_valid_limit_order_parses(self, parser) -> None:
        args = parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "1", "--product", "CNC", "--price", "1340",
        ])
        assert args.exchange == "NSE"
        assert args.tradingsymbol == "RELIANCE"
        assert args.transaction_type == "BUY"
        assert args.order_type == "LIMIT"
        assert args.quantity == 1
        assert args.product == "CNC"
        assert args.price == 1340
        assert args.yes is False  # default

    def test_market_protection_flag_parses(self, parser) -> None:
        args = parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "MARKET",
            "--quantity", "1", "--product", "MIS",
            "--market-protection", "2.0",
        ])
        assert args.market_protection == 2.0

    def test_market_protection_defaults_to_none(self, parser) -> None:
        args = parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "MARKET",
            "--quantity", "1", "--product", "MIS",
        ])
        # cmd_place will fill in -1 before passing to validator.
        assert args.market_protection is None

    def test_missing_required_args_fails(self, parser) -> None:
        with pytest.raises(SystemExit):
            parser.parse_args(["place", "--exchange", "NSE"])

    def test_invalid_exchange_choice_fails(self, parser) -> None:
        with pytest.raises(SystemExit):
            parser.parse_args([
                "place", "--exchange", "INVALID",
                "--tradingsymbol", "RELIANCE", "--transaction-type", "BUY",
                "--order-type", "MARKET", "--quantity", "1", "--product", "CNC",
            ])

    def test_invalid_product_choice_fails(self, parser) -> None:
        with pytest.raises(SystemExit):
            parser.parse_args([
                "place", "--exchange", "NSE",
                "--tradingsymbol", "RELIANCE", "--transaction-type", "BUY",
                "--order-type", "MARKET", "--quantity", "1", "--product", "BADPROD",
            ])

    def test_iceberg_variety_accepts_legs(self, parser) -> None:
        args = parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "1000", "--product", "CNC", "--price", "1340",
            "--variety", "iceberg", "--iceberg-legs", "5",
            "--iceberg-quantity", "200",
        ])
        assert args.variety == "iceberg"
        assert args.iceberg_legs == 5


class TestSafetyGates:
    """Commands requiring --yes must refuse when it's absent."""

    def test_place_without_yes_raises(self, parser) -> None:
        from kite_algo.kite_tool import cmd_place
        args = parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "MARKET",
            "--quantity", "1", "--product", "CNC",
        ])
        with pytest.raises(SystemExit, match="Refusing"):
            cmd_place(args)

    def test_confirm_token_parses_on_write_commands(self, parser) -> None:
        args = parser.parse_args([
            "cancel", "--order-id", "123", "--yes",
            "--confirm-token", "operator-token",
        ])
        assert args.confirm_token == "operator-token"

    def test_live_write_requires_allow_live(
        self, parser, monkeypatch,
    ) -> None:
        from kite_algo import kite_tool as kt
        monkeypatch.setenv("TRADING_ALLOW_LIVE", "false")
        monkeypatch.setattr(
            kt, "_new_client",
            lambda: (_ for _ in ()).throw(AssertionError("must not connect")),
        )
        args = parser.parse_args(["cancel", "--order-id", "123", "--yes"])
        with pytest.raises(SystemExit, match="TRADING_ALLOW_LIVE=false"):
            kt.cmd_cancel(args)

    def test_live_write_requires_matching_confirmation_token(
        self, parser, monkeypatch,
    ) -> None:
        from kite_algo import kite_tool as kt
        monkeypatch.setenv("TRADING_CONFIRM_TOKEN_REQUIRED", "true")
        monkeypatch.setenv("TRADING_ORDER_TOKEN", "EXPECTED")
        monkeypatch.setattr(
            kt, "_new_client",
            lambda: (_ for _ in ()).throw(AssertionError("must not connect")),
        )
        args = parser.parse_args([
            "cancel", "--order-id", "123", "--yes",
            "--confirm-token", "WRONG",
        ])
        with pytest.raises(SystemExit, match="did not match"):
            kt.cmd_cancel(args)

    def test_matching_confirmation_token_reaches_fake_client(
        self, parser, monkeypatch,
    ) -> None:
        from kite_algo import kite_tool as kt
        monkeypatch.setenv("TRADING_CONFIRM_TOKEN_REQUIRED", "true")
        monkeypatch.setenv("TRADING_ORDER_TOKEN", "EXPECTED")

        class FakeClient:
            def __init__(self):
                self.cancelled = []
            def cancel_order(self, **kwargs):
                self.cancelled.append(kwargs)

        client = FakeClient()
        monkeypatch.setattr(kt, "_new_client", lambda: client)
        args = parser.parse_args([
            "cancel", "--order-id", "123", "--yes",
            "--confirm-token", "EXPECTED",
        ])
        assert kt.cmd_cancel(args) == 0
        assert client.cancelled == [{"variety": "regular", "order_id": "123"}]

    def test_environment_dry_run_forces_margin_preview(
        self, parser, monkeypatch,
    ) -> None:
        from kite_algo import kite_tool as kt
        monkeypatch.setenv("TRADING_DRY_RUN", "true")

        class FakeClient:
            def __init__(self):
                self.previewed = []
            def order_margins(self, orders):
                self.previewed.append(orders)
                return [{"total": 123.45}]

        client = FakeClient()
        monkeypatch.setattr(kt, "_new_client", lambda: client)
        monkeypatch.setattr(
            kt, "IdempotentOrderPlacer",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("dry-run must not construct order placer")
            ),
        )
        args = parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "1", "--product", "CNC", "--price", "1340",
            "--yes", "--skip-market-rules",
        ])
        assert kt.cmd_place(args) == 0
        assert len(client.previewed) == 1
        assert args._audit_extra["dry_run"] is True

    def test_cancel_without_yes_raises(self, parser) -> None:
        from kite_algo.kite_tool import cmd_cancel
        args = parser.parse_args(["cancel", "--order-id", "123456"])
        with pytest.raises(SystemExit, match="Refusing"):
            cmd_cancel(args)

    def test_modify_without_yes_raises(self, parser) -> None:
        from kite_algo.kite_tool import cmd_modify
        args = parser.parse_args([
            "modify", "--order-id", "123456", "--quantity", "10",
        ])
        with pytest.raises(SystemExit, match="Refusing"):
            cmd_modify(args)

    def test_cancel_all_without_yes_raises(self, parser) -> None:
        from kite_algo.kite_tool import cmd_cancel_all
        args = parser.parse_args(["cancel-all"])
        with pytest.raises(SystemExit, match="Refusing"):
            cmd_cancel_all(args)

    def test_cancel_all_with_yes_but_no_panic_still_refuses(self, parser) -> None:
        """--yes alone is NOT enough for cancel-all — must have --confirm-panic."""
        from kite_algo.kite_tool import cmd_cancel_all
        args = parser.parse_args(["cancel-all", "--yes"])
        with pytest.raises(SystemExit, match="confirm-panic"):
            cmd_cancel_all(args)

    def test_convert_position_with_yes_but_no_convert_refuses(self, parser) -> None:
        from kite_algo.kite_tool import cmd_convert_position
        args = parser.parse_args([
            "convert-position", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--position-type", "day",
            "--quantity", "10", "--old-product", "MIS", "--new-product", "CNC",
            "--yes",
        ])
        with pytest.raises(SystemExit, match="confirm-convert"):
            cmd_convert_position(args)

    def test_gtt_create_without_yes_raises(self, parser) -> None:
        from kite_algo.kite_tool import cmd_gtt_create
        args = parser.parse_args([
            "gtt-create", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--trigger-values", "1300", "--last-price", "1340",
            "--quantity", "1", "--price", "1295",
        ])
        with pytest.raises(SystemExit, match="Refusing"):
            cmd_gtt_create(args)

    def test_gtt_modify_without_yes_raises(self, parser) -> None:
        from kite_algo.kite_tool import cmd_gtt_modify
        args = parser.parse_args([
            "gtt-modify", "--trigger-id", "123", "--exchange", "NSE",
            "--tradingsymbol", "RELIANCE", "--trigger-values", "1300",
            "--last-price", "1340", "--orders-json", "[]",
        ])
        with pytest.raises(SystemExit, match="Refusing"):
            cmd_gtt_modify(args)

    def test_gtt_delete_without_yes_raises(self, parser) -> None:
        from kite_algo.kite_tool import cmd_gtt_delete
        args = parser.parse_args(["gtt-delete", "--trigger-id", "123"])
        with pytest.raises(SystemExit, match="Refusing"):
            cmd_gtt_delete(args)

    def test_convert_position_without_yes_raises(self, parser) -> None:
        from kite_algo.kite_tool import cmd_convert_position
        args = parser.parse_args([
            "convert-position", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--position-type", "day",
            "--quantity", "10", "--old-product", "MIS", "--new-product", "CNC",
        ])
        with pytest.raises(SystemExit, match="Refusing"):
            cmd_convert_position(args)

    def test_mf_place_without_yes_raises(self, parser) -> None:
        from kite_algo.kite_tool import cmd_mf_place
        args = parser.parse_args([
            "mf-place", "--tradingsymbol", "INF00XX01135",
            "--transaction-type", "BUY", "--amount", "5000",
        ])
        with pytest.raises(SystemExit, match="Refusing"):
            cmd_mf_place(args)

    def test_mf_sip_create_without_yes_raises(self, parser) -> None:
        from kite_algo.kite_tool import cmd_mf_sip_create
        args = parser.parse_args([
            "mf-sip-create", "--tradingsymbol", "INF00XX01135",
            "--amount", "1000", "--frequency", "monthly", "--instalments", "12",
        ])
        with pytest.raises(SystemExit, match="Refusing"):
            cmd_mf_sip_create(args)


class TestCalcCommandParsing:
    def test_calc_iv_parses(self, parser) -> None:
        args = parser.parse_args([
            "calc-iv", "--spot", "100", "--strike", "100",
            "--dte", "30", "--market-price", "5", "--right", "CE",
        ])
        assert args.spot == 100
        assert args.right == "CE"

    def test_calc_price_parses(self, parser) -> None:
        args = parser.parse_args([
            "calc-price", "--spot", "100", "--strike", "100",
            "--dte", "30", "--iv", "25", "--right", "PE",
        ])
        assert args.iv == 25
        assert args.right == "PE"

    def test_calc_iv_invalid_right_fails(self, parser) -> None:
        with pytest.raises(SystemExit):
            parser.parse_args([
                "calc-iv", "--spot", "100", "--strike", "100",
                "--dte", "30", "--market-price", "5", "--right", "XX",
            ])


class TestGTTCreateParsing:
    def test_single_leg_parses(self, parser) -> None:
        args = parser.parse_args([
            "gtt-create", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--trigger-values", "1300", "--last-price", "1340",
            "--quantity", "1", "--price", "1295", "--yes",
        ])
        assert args.trigger_values == "1300"
        assert args.yes is True

    def test_oco_parses(self, parser) -> None:
        args = parser.parse_args([
            "gtt-create", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--trigger-values", "1280,1360", "--last-price", "1340",
            "--quantity", "1", "--price", "1275", "--price2", "1365", "--yes",
        ])
        assert args.trigger_values == "1280,1360"
        assert args.price2 == 1365


class TestStreamParsing:
    def test_symbols_mode(self, parser) -> None:
        args = parser.parse_args([
            "stream", "--symbols", "NSE:RELIANCE,NSE:INFY", "--mode", "quote",
        ])
        assert args.symbols == "NSE:RELIANCE,NSE:INFY"
        assert args.mode == "quote"

    def test_tokens_mode(self, parser) -> None:
        args = parser.parse_args([
            "stream", "--tokens", "738561,408065", "--mode", "ltp",
        ])
        assert args.tokens == "738561,408065"

    def test_invalid_mode_fails(self, parser) -> None:
        with pytest.raises(SystemExit):
            parser.parse_args(["stream", "--mode", "invalid"])

    def test_reconnect_args_exist(self, parser) -> None:
        args = parser.parse_args([
            "stream", "--symbols", "NSE:X", "--reconnect-max-tries", "10",
            "--reconnect-max-delay", "30",
        ])
        assert args.reconnect_max_tries == 10
        assert args.reconnect_max_delay == 30


class TestPlaceExtras:
    def test_dry_run_flag(self, parser) -> None:
        args = parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "MARKET",
            "--quantity", "1", "--product", "CNC", "--dry-run", "--yes",
        ])
        assert args.dry_run is True

    def test_wait_for_fill_flag(self, parser) -> None:
        args = parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "1", "--product", "CNC", "--price", "1300",
            "--wait-for-fill", "15", "--yes",
        ])
        assert args.wait_for_fill == 15

    def test_mtf_product_accepted(self, parser) -> None:
        args = parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "1", "--product", "MTF", "--price", "1300",
        ])
        assert args.product == "MTF"

    def test_auction_variety_accepted(self, parser) -> None:
        args = parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "1", "--product", "CNC", "--price", "1300",
            "--variety", "auction",
        ])
        assert args.variety == "auction"

    def test_bcd_exchange_accepted(self, parser) -> None:
        args = parser.parse_args([
            "place", "--exchange", "BCD", "--tradingsymbol", "USDINR26APRFUT",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "1", "--product", "NRML", "--price", "83",
        ])
        assert args.exchange == "BCD"


class TestLoginFlagRemoved:
    def test_request_token_flag_is_gone(self, parser) -> None:
        """Security: --request-token on CLI would appear in ps output + shell
        history. Must only be read interactively via getpass.
        """
        with pytest.raises(SystemExit):
            parser.parse_args(["login", "--request-token", "ABC123"])


class TestIdempotencyKey:
    """cmd_place wires --idempotency-key through SQLite for crash-safe retries."""

    def _args(self, parser, key: str, **extras):
        base = [
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "1", "--product", "CNC", "--price", "1340",
            "--yes", "--skip-market-rules",
            "--idempotency-key", key,
        ]
        for k, v in extras.items():
            base += [f"--{k.replace('_', '-')}", str(v)]
        return parser.parse_args(base)

    def test_first_call_places(self, parser, monkeypatch, tmp_path) -> None:
        from kite_algo import kite_tool as kt
        from kite_algo.idempotency import IdempotencyStore

        # Point the store at a tmp path.
        monkeypatch.setattr(
            kt, "IdempotencyStore",
            lambda: IdempotencyStore(tmp_path / "idem.sqlite"),
        )

        captured = {}
        class FakePlacer:
            def __init__(self, *a, **kw): pass
            def place(self, **kwargs):
                captured.update(kwargs)
                return "ORD_REAL"

        monkeypatch.setattr(kt, "_new_client", lambda: object())
        monkeypatch.setattr(kt, "IdempotentOrderPlacer", FakePlacer)

        args = self._args(parser, "AGENT_TURN_1")
        rc = kt.cmd_place(args)
        assert rc == 0
        # Tag was derived from key (deterministic); IdempotentOrderPlacer.place
        # received it.
        assert captured["tag"].startswith("KA")

    def test_retry_replays_stored_result(
        self, parser, monkeypatch, tmp_path, capsys
    ) -> None:
        """Second invocation with the same key must NOT call place_order —
        it replays the cached result instead.
        """
        from kite_algo import kite_tool as kt
        from kite_algo.idempotency import IdempotencyStore

        store_path = tmp_path / "idem.sqlite"
        monkeypatch.setattr(
            kt, "IdempotencyStore", lambda: IdempotencyStore(store_path)
        )

        call_count = {"n": 0}
        class FakePlacer:
            def __init__(self, *a, **kw): pass
            def place(self, **kwargs):
                call_count["n"] += 1
                return f"ORD_{call_count['n']}"

        monkeypatch.setattr(kt, "_new_client", lambda: object())
        monkeypatch.setattr(kt, "IdempotentOrderPlacer", FakePlacer)

        args1 = self._args(parser, "AGENT_TURN_X")
        assert kt.cmd_place(args1) == 0

        # Second call — same key.
        args2 = self._args(parser, "AGENT_TURN_X")
        rc2 = kt.cmd_place(args2)
        assert rc2 == 0
        assert call_count["n"] == 1, "place_order must be called exactly once"

        # Envelope marks the second emission as replayed.
        import json
        out = capsys.readouterr().out
        # There are two emissions in `out`; parse the last envelope.
        # Each call emits one envelope JSON blob.
        # Split on the closing brace + newline boundary.
        # Simpler: find the "replayed": true substring.
        assert '"replayed": true' in out

    def test_derived_tag_is_deterministic(self, parser, monkeypatch, tmp_path) -> None:
        """Same key produces same tag — orderbook lookups across process
        boundaries still find the order.
        """
        from kite_algo import kite_tool as kt
        from kite_algo.idempotency import IdempotencyStore, derive_tag_from_key

        monkeypatch.setattr(
            kt, "IdempotencyStore",
            lambda: IdempotencyStore(tmp_path / "idem.sqlite"),
        )

        captured_tags = []
        class FakePlacer:
            def __init__(self, *a, **kw): pass
            def place(self, **kwargs):
                captured_tags.append(kwargs["tag"])
                # A refusal leaves the key free, so the next call sends too.
                raise _kite_error("InputException", "bad price", 400)

        monkeypatch.setattr(kt, "_new_client", lambda: object())
        monkeypatch.setattr(kt, "IdempotentOrderPlacer", FakePlacer)

        kt.cmd_place(self._args(parser, "KEY_SAME"))
        kt.cmd_place(self._args(parser, "KEY_SAME"))

        # Both attempts derived the same tag.
        assert len(captured_tags) == 2
        assert captured_tags[0] == captured_tags[1]
        assert captured_tags[0] == derive_tag_from_key("KEY_SAME")


def _kite_error(name: str, message: str, code: int | None = None) -> Exception:
    """An error as the Kite library raises it. `code` is the HTTP status of the answer."""
    return type(name, (Exception,), {} if code is None else {"code": code})(message)


_LOST = _kite_error("NetworkException", "connection dropped", 503)


class _FakeKite:
    """Takes every order. `error` is what the tool then gets in place of the answer."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.listed: list[dict[str, Any]] = []
        self.error: BaseException | None = None

    def place_order(self, **order: Any) -> str:
        self.sent.append(order)
        if self.error is not None:
            raise self.error
        return f"ORD_{len(self.sent)}"

    def orders(self) -> list[dict[str, Any]]:
        return self.listed

    def list_first_order(self, **changes: Any) -> None:
        """The first order shows up in the order list."""
        now = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
        self.listed = [
            {**self.sent[0], "order_id": "ORD_1", "status": "OPEN", "order_timestamp": now, **changes},
        ]


class TestUnknownOutcome:
    """Nobody knows whether Kite took an order. Only a person may send it again."""

    KEY = ["--idempotency-key", "KEY_1"]
    AGAIN = [*KEY, "--confirm-resend"]

    @pytest.fixture
    def kite(self, monkeypatch) -> _FakeKite:
        kite = _FakeKite()
        monkeypatch.setattr(kite_tool, "_new_client", lambda: kite)
        monkeypatch.setattr(resilience, "_ORDERBOOK_POLL_DELAYS", (0.0,))
        return kite

    @pytest.fixture
    def no_minute(self, monkeypatch) -> None:
        """Allow sending again right away."""
        monkeypatch.setattr(kite_tool, "_RESEND_AFTER_SECONDS", 0)

    def _place(self, *extra: str) -> int:
        return kite_tool.main([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "1", "--product", "CNC", "--price", "1340",
            "--yes", "--skip-market-rules", *extra,
        ])

    @pytest.mark.parametrize("error", [
        _LOST,
        _kite_error("ReadTimeout", "Read timed out. (read timeout=7)"),
        # Zerodha has sent this with code 400 for orders that went through.
        _kite_error("OrderException", "Order request timed out. Please check the order book "
                                      "and confirm before placing again", 400),
    ])
    def test_repeating_the_command_does_not_send_it_again(self, kite, capsys, error) -> None:
        kite.error = error
        first = self._place(*self.KEY)
        kite.error = None
        repeat = self._place(*self.KEY)

        assert len(kite.sent) == 1
        assert first == repeat == ec.OUTCOME_UNKNOWN
        for text in capsys.readouterr().err.split("ERROR")[1:]:
            assert kite.sent[0]["tag"] in text
            assert "--confirm-resend" in text

    def test_repeat_finds_an_order_that_came_late(self, kite, capsys) -> None:
        kite.error = _LOST
        assert self._place(*self.KEY) == ec.OUTCOME_UNKNOWN
        kite.error = None
        kite.list_first_order()
        capsys.readouterr()

        assert self._place(*self.KEY) == ec.OK
        said = capsys.readouterr()
        assert '"order_id": "ORD_1"' in said.out
        assert "Nothing was sent now" in said.err
        assert self._place(*self.KEY) == ec.OK
        assert '"replayed": true' in capsys.readouterr().out
        assert len(kite.sent) == 1

    def test_person_can_send_it_once_more(self, kite, no_minute, capsys) -> None:
        kite.error = _LOST
        self._place(*self.KEY)
        kite.error = None

        assert self._place(*self.AGAIN) == ec.OK
        assert "may have this order twice" in capsys.readouterr().err
        assert self._place(*self.AGAIN) == ec.OK, "shows the result of the second one"
        assert len(kite.sent) == 2
        assert kite.sent[0] == kite.sent[1]

    def test_one_key_never_sends_three_times(self, kite, no_minute, capsys) -> None:
        kite.error = _LOST
        for argv in (self.KEY, self.AGAIN, self.AGAIN, self.KEY):
            capsys.readouterr()
            assert self._place(*argv) == ec.OUTCOME_UNKNOWN
        assert len(kite.sent) == 2
        assert "--confirm-resend" not in capsys.readouterr().err, "it can't be used again"

    def test_found_order_can_be_one_of_two(self, kite, no_minute, capsys) -> None:
        kite.error = _LOST
        self._place(*self.KEY)
        self._place(*self.AGAIN)
        kite.list_first_order()
        capsys.readouterr()

        assert self._place(*self.KEY) == ec.OK
        said = capsys.readouterr().err
        assert "Kite already has this order: ORD_1" in said
        assert "may have this order twice" in said
        assert len(kite.sent) == 2

    def test_late_order_gets_a_minute_to_show_up(self, kite, capsys) -> None:
        kite.error = _LOST
        self._place(*self.KEY)
        kite.error = None
        assert self._place(*self.AGAIN) == ec.OUTCOME_UNKNOWN
        assert len(kite.sent) == 1
        assert "60 seconds" in capsys.readouterr().err

    @pytest.mark.parametrize("listed, rc", [
        ({}, ec.OK),
        ({"quantity": 2}, ec.OUTCOME_UNKNOWN),     # could be the order, changed by hand
        (None, ec.OUTCOME_UNKNOWN),                # the list can't be read
    ])
    def test_resend_looks_in_the_order_list_first(self, kite, no_minute, listed, rc) -> None:
        kite.error = _LOST
        self._place(*self.KEY)
        kite.error = None
        if listed is None:
            kite.orders = Mock(side_effect=_LOST)
        else:
            kite.list_first_order(**listed)
        assert self._place(*self.AGAIN) == rc
        assert len(kite.sent) == 1

    @pytest.mark.parametrize("key", [[], KEY])
    def test_resend_needs_an_earlier_attempt(self, kite, key) -> None:
        assert self._place(*key, "--confirm-resend") == ec.USAGE
        assert kite.sent == []

    def test_without_a_key(self, kite, capsys) -> None:
        kite.error = _LOST
        assert self._place() == ec.OUTCOME_UNKNOWN
        assert len(kite.sent) == 1
        said = capsys.readouterr().err
        assert kite.sent[0]["tag"] in said
        assert "run the command again" in said

    def test_refused_order_leaves_the_key_free(self, kite) -> None:
        kite.error = _kite_error("GeneralException", "Insufficient funds", 400)
        assert self._place(*self.KEY) == ec.GENERIC
        kite.error = None
        assert self._place(*self.KEY) == ec.OK
        assert len(kite.sent) == 2

    def test_error_in_the_tool_does_not_free_the_key(self, kite, monkeypatch) -> None:
        """It says nothing about the order, which can have been sent before."""
        def send_and_fail(placer: resilience.IdempotentOrderPlacer, **order: Any) -> str:
            placer.client.place_order(**order)
            raise ValueError("a bug")

        with monkeypatch.context() as patch:
            patch.setattr(resilience.IdempotentOrderPlacer, "place", send_and_fail)
            assert self._place(*self.KEY) == ec.GENERIC
        assert self._place(*self.KEY) == ec.OUTCOME_UNKNOWN
        assert len(kite.sent) == 1

    @pytest.mark.parametrize("halted, why, sent", [
        (False, "Insufficient funds", 2),
        (True, "Trading is HALTED", 1),
    ])
    def test_failed_resend_leaves_the_first_order_unknown(
        self, kite, no_minute, monkeypatch, capsys, halted: bool, why: str, sent: int,
    ) -> None:
        kite.error = _LOST
        self._place(*self.KEY)
        capsys.readouterr()

        kite.error = _kite_error("GeneralException", "Insufficient funds", 400)
        limiter = Mock()
        if halted:
            limiter.wait_order.side_effect = lambda: write_halt(reason="test", by="pytest")
        monkeypatch.setattr(kite_tool, "_RATE_LIMITER", limiter)
        assert self._place(*self.AGAIN) == ec.OUTCOME_UNKNOWN
        said = capsys.readouterr().err
        assert why in said
        assert "says nothing about the first attempt" in said

        clear_halt()
        kite.error = limiter.wait_order.side_effect = None
        assert self._place(*self.KEY) == ec.OUTCOME_UNKNOWN
        assert len(kite.sent) == sent

    def test_order_stopped_by_a_halt_leaves_the_key_free(self, kite, monkeypatch) -> None:
        """The halt starts while the order waits for the rate limiter."""
        limiter = Mock()
        limiter.wait_order.side_effect = lambda: write_halt(reason="test", by="pytest")
        monkeypatch.setattr(kite_tool, "_RATE_LIMITER", limiter)
        assert self._place(*self.KEY) == ec.HALTED

        clear_halt()
        limiter.wait_order.side_effect = None
        assert self._place(*self.KEY) == ec.OK
        assert len(kite.sent) == 1

    @pytest.mark.parametrize("error", [None, _LOST])
    def test_key_of_another_order_is_refused(self, kite, capsys, error) -> None:
        kite.error = error
        self._place(*self.KEY)
        capsys.readouterr()
        assert self._place(*self.KEY, "--quantity", "2") == ec.USAGE
        said = capsys.readouterr().err
        assert f"another order, tag {kite.sent[0]['tag']}" in said
        assert ("unknown" in said) is (error is not None)
        assert len(kite.sent) == 1

    @pytest.mark.parametrize("argv, sent", [(KEY, 1), (AGAIN, 2)])
    def test_same_command_twice_at_the_same_time(self, kite, no_minute, argv, sent) -> None:
        """The second one runs while the first one waits for Kite's answer."""
        if argv == self.AGAIN:
            kite.error = _LOST
            self._place(*self.KEY)
            kite.error = None
        second: list[int] = []
        place_order = kite.place_order

        def answer_slowly(**order: Any) -> str:
            kite.place_order = place_order
            order_id = place_order(**order)
            second.append(self._place(*argv))
            return order_id

        kite.place_order = answer_slowly
        assert self._place(*argv) == ec.OK
        assert second == [ec.OUTCOME_UNKNOWN]
        assert len(kite.sent) == sent

    def test_interrupted_order_may_have_arrived(self, kite, capsys) -> None:
        kite.error = KeyboardInterrupt()
        assert self._place(*self.KEY) == ec.SIGINT
        assert kite.sent[0]["tag"] in capsys.readouterr().err
        kite.error = None
        assert self._place(*self.KEY) == ec.OUTCOME_UNKNOWN
        assert len(kite.sent) == 1

    def test_audit_log_says_that_it_is_unknown(self, kite) -> None:
        kite.error = _LOST
        self._place()
        entry = list(iter_entries(cmd="place"))[-1]
        assert entry["exit_code"] == ec.OUTCOME_UNKNOWN
        assert entry["outcome_uncertain"] is True
        assert entry["tag"] == kite.sent[0]["tag"]


class TestMarketRulesEnforcement:
    """cmd_place must run the market-rule check before any API call.
    Covers: weekend block, MIS past 15:20 block, freeze-qty overflow block,
    lot-size multiple check.
    """

    def _args(self, parser, product="CNC", quantity=1, **extras):
        base = [
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", str(quantity), "--product", product, "--price", "1340",
            "--yes",
        ]
        for k, v in extras.items():
            base += [f"--{k.replace('_', '-')}", str(v)]
        return parser.parse_args(base)

    @pytest.fixture
    def sent(self, monkeypatch) -> list[int]:
        """The quantities that `place` sends, with the market open."""
        from kite_algo import kite_tool as kt, market_rules as mr

        sent: list[int] = []

        class FakePlacer:
            def __init__(self, *a, **kw): pass
            def place(self, **kwargs):
                sent.append(kwargs["quantity"])
                return "ORD_X"

        monkeypatch.setattr(kt, "_new_client", lambda: object())
        monkeypatch.setattr(kt, "IdempotentOrderPlacer", FakePlacer)
        monkeypatch.setattr(mr, "is_market_open", lambda *a, **kw: True)
        return sent

    def test_lot_size_mismatch_blocks(self, parser, monkeypatch) -> None:
        """Non-multiple of NIFTY lot size (65) is blocked before reaching Kite."""
        from kite_algo import kite_tool as kt

        # Build a quantity that isn't a multiple of 65 on NIFTY NFO.
        args = parser.parse_args([
            "place", "--exchange", "NFO", "--tradingsymbol", "NIFTY26APR24000CE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "100", "--product", "NRML", "--price", "50",
            "--yes",
        ])
        # _new_client should NEVER be called — we reject pre-flight.
        called = {"n": 0}
        def bad_client():
            called["n"] += 1
            raise AssertionError("_new_client must not be reached")
        monkeypatch.setattr(kt, "_new_client", bad_client)

        # Market hours aren't the concern here; disable via monkeypatch.
        import kite_algo.market_rules as mr
        monkeypatch.setattr(mr, "is_market_open", lambda *a, **kw: True)

        rc = kt.cmd_place(args)
        assert rc == 1
        assert called["n"] == 0

    @pytest.mark.parametrize("exchange, symbol, quantity, rc", [
        ("BFO", "SENSEX26DEC85000CE", 20, 0),   # expires on 31 December 2026
        ("BFO", "SENSEX2710785000CE", 25, 0),
        ("BFO", "SENSEX2710785000CE", 20, 1),
        ("NFO", "HDFCBANK26DECFUT", 650, 0),    # these two are in the saved list
        ("NFO", "HDFCBANK27JANFUT", 650, 1),
        ("NFO", "NIFTYFPI27JANFUT", 1100, 0),   # an index of its own, not NIFTY
    ])
    def test_lot_size_of_the_contract_is_used(
        self, parser, sent, exchange: str, symbol: str, quantity: int, rc: int,
    ) -> None:
        from kite_algo import kite_tool as kt

        kt._save_cached_instruments("NFO", [
            {"tradingsymbol": "HDFCBANK26DECFUT", "lot_size": 650},
            {"tradingsymbol": "HDFCBANK27JANFUT", "lot_size": 750},
        ])
        args = parser.parse_args([
            "place", "--exchange", exchange, "--tradingsymbol", symbol,
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", str(quantity), "--product", "NRML", "--price", "50",
            "--yes",
        ])
        assert kt.cmd_place(args) == rc
        assert sent == ([quantity] if rc == 0 else [])

    @pytest.mark.parametrize("symbol, quantity, extra, rc", [
        ("NIFTY27JAN26000CE", 1755, [], 0),    # 27 lots, the limit is 1800
        ("NIFTY27JAN26000CE", 1820, [], 1),
        ("NIFTY27JAN26000CE", 1820, ["--skip-market-rules"], 0),
        ("SENSEX2710785000CE", 525, [], 0),
        ("SENSEX27JANFUT", 525, [], 1),        # BSE allows 500 here and 1000 for options
        # The exchange gets an iceberg order in parts, so the limit counts for one part.
        ("NIFTY27JAN26000CE", 3510,
         ["--variety", "iceberg", "--iceberg-legs", "2", "--iceberg-quantity", "1755"], 0),
        ("NIFTY27JAN26000CE", 3640,
         ["--variety", "iceberg", "--iceberg-legs", "2", "--iceberg-quantity", "1820"], 1),
    ])
    def test_order_above_the_exchange_limit_is_refused(
        self, parser, sent, capsys, symbol: str, quantity: int, extra: list[str], rc: int,
    ) -> None:
        from kite_algo import kite_tool as kt

        args = parser.parse_args([
            "place", "--exchange", "BFO" if symbol.startswith("SENSEX") else "NFO",
            "--tradingsymbol", symbol, "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", str(quantity), "--product", "NRML", "--price", "50",
            "--yes", *extra,
        ])
        assert kt.cmd_place(args) == rc
        assert sent == ([quantity] if rc == 0 else [])
        assert (f"for one {symbol} order" in capsys.readouterr().err) == (rc == 1)

    def test_skip_flag_bypasses_rules(self, parser, monkeypatch) -> None:
        """--skip-market-rules lets obviously bad orders through to the broker
        layer (for intentional testing/AMO scenarios)."""
        from kite_algo import kite_tool as kt

        captured = {}
        class FakePlacer:
            def __init__(self, *a, **kw): pass
            def place(self, **kwargs):
                captured.update(kwargs)
                return "ORD_X"

        monkeypatch.setattr(kt, "_new_client", lambda: object())
        monkeypatch.setattr(kt, "IdempotentOrderPlacer", FakePlacer)

        args = parser.parse_args([
            "place", "--exchange", "NFO", "--tradingsymbol", "NIFTY26APR24000CE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "100", "--product", "NRML", "--price", "50",
            "--yes", "--skip-market-rules",
        ])
        assert kt.cmd_place(args) == 0
        assert captured.get("quantity") == 100


class TestMarketProtectionPlumbing:
    """Verify --market-protection is auto-injected for MARKET orders (SEBI
    Apr 2026 mandatory field). A MARKET order without market_protection is
    server-side rejected — the CLI must NEVER let one through.
    """

    def _place_args(self, parser, *extras):
        """Build a valid cmd_place argparse namespace with --yes.

        `--skip-market-rules` removes hour/MIS-cutoff checks from the unit
        test — we're testing argument plumbing, not market-hour semantics
        (those have their own dedicated tests in test_market_rules.py).
        """
        return parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "MARKET",
            "--quantity", "1", "--product", "MIS", "--yes",
            "--skip-market-rules",
            *extras,
        ])

    def test_market_order_auto_sets_minus_one(self, parser, monkeypatch) -> None:
        """No --market-protection flag → CLI must auto-inject -1 (Kite auto)."""
        from kite_algo import kite_tool as kt

        captured = {}

        class FakePlacer:
            def __init__(self, *a, **kw): pass
            def place(self, **kwargs):
                captured.update(kwargs)
                return "ORD_X"

        monkeypatch.setattr(kt, "_new_client", lambda: object())
        monkeypatch.setattr(kt, "IdempotentOrderPlacer", FakePlacer)

        args = self._place_args(parser)
        rc = kt.cmd_place(args)
        assert rc == 0
        assert captured.get("market_protection") == -1, (
            "MARKET orders must carry market_protection; CLI must inject -1 "
            "as the default."
        )

    def test_user_override_respected(self, parser, monkeypatch) -> None:
        from kite_algo import kite_tool as kt

        captured = {}
        class FakePlacer:
            def __init__(self, *a, **kw): pass
            def place(self, **kwargs):
                captured.update(kwargs)
                return "ORD_X"
        monkeypatch.setattr(kt, "_new_client", lambda: object())
        monkeypatch.setattr(kt, "IdempotentOrderPlacer", FakePlacer)

        args = self._place_args(parser, "--market-protection", "2.5")
        assert kt.cmd_place(args) == 0
        assert captured.get("market_protection") == 2.5

    def test_limit_order_does_not_inject(self, parser, monkeypatch) -> None:
        """LIMIT orders have explicit prices; market_protection should not be
        auto-added for them (would also trigger a validator reject).
        """
        from kite_algo import kite_tool as kt

        captured = {}
        class FakePlacer:
            def __init__(self, *a, **kw): pass
            def place(self, **kwargs):
                captured.update(kwargs)
                return "ORD_X"
        monkeypatch.setattr(kt, "_new_client", lambda: object())
        monkeypatch.setattr(kt, "IdempotentOrderPlacer", FakePlacer)

        args = parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "1", "--product", "CNC", "--price", "1340",
            "--yes", "--skip-market-rules",
        ])
        assert kt.cmd_place(args) == 0
        assert "market_protection" not in captured


class TestAuditOutcomeIntegration:
    def test_main_records_placed_order_id(
        self, monkeypatch, tmp_path,
    ) -> None:
        import json
        from kite_algo import kite_tool as kt

        audit_dir = tmp_path / "audit"
        monkeypatch.setenv("KITE_AUDIT_DIR", str(audit_dir))
        monkeypatch.setenv("KITE_USER_ID", "U123")
        monkeypatch.setattr(kt, "_new_client", lambda: object())

        class FakePlacer:
            def __init__(self, *a, **kw): pass
            def place(self, **kwargs):
                return "ORD_AUDITED"

        monkeypatch.setattr(kt, "IdempotentOrderPlacer", FakePlacer)
        rc = kt.main([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "1", "--product", "CNC", "--price", "1340",
            "--yes", "--skip-market-rules",
        ])
        assert rc == 0

        row = json.loads(next(audit_dir.glob("*.jsonl")).read_text())
        assert row["kite_order_id"] == "ORD_AUDITED"
        assert row["kite_user_id"] == "U123"
        assert row["final_status"] == "SUBMITTED"

    def test_confirmation_secret_is_not_persisted(
        self, monkeypatch, tmp_path,
    ) -> None:
        import json
        from kite_algo import kite_tool as kt

        audit_dir = tmp_path / "audit"
        monkeypatch.setenv("KITE_AUDIT_DIR", str(audit_dir))
        monkeypatch.setenv("TRADING_CONFIRM_TOKEN_REQUIRED", "true")
        monkeypatch.setenv("TRADING_ORDER_TOKEN", "TOP-SECRET-CONFIRM")

        class FakeClient:
            def cancel_order(self, **kwargs): pass

        monkeypatch.setattr(kt, "_new_client", lambda: FakeClient())
        rc = kt.main([
            "cancel", "--order-id", "ORD_CANCEL", "--yes",
            "--confirm-token", "TOP-SECRET-CONFIRM",
        ])
        assert rc == 0

        raw = next(audit_dir.glob("*.jsonl")).read_text()
        assert "TOP-SECRET-CONFIRM" not in raw
        row = json.loads(raw)
        assert row["args"]["confirm_token_present"] is True
        assert row["kite_order_id"] == "ORD_CANCEL"
