"""Tests for the halt / resume kill-switch.

Coverage:
- write_halt creates a sentinel; read_halt reflects it.
- clear_halt removes it; subsequent read returns None.
- Expiry auto-clears on the next read.
- Malformed sentinel fails closed (stays halted).
- parse_duration accepts canonical suffix forms and bare seconds.
- CLI integration: placing and changing is refused while halted, cancelling
  works; resume requires --confirm-resume (not --yes).
"""

from __future__ import annotations

import inspect
import json
import time
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from kite_algo import kite_tool as kt
from kite_algo.groups import GroupStore
from kite_algo.halt import (
    DEFAULT_PATH,
    HaltActive,
    HaltState,
    assert_not_halted,
    clear_halt,
    halt_path,
    is_halted,
    parse_duration,
    read_halt,
    write_halt,
)


@pytest.fixture
def halt_file(tmp_path, monkeypatch) -> Path:
    p = tmp_path / "HALTED"
    monkeypatch.setenv("KITE_HALT_PATH", str(p))
    return p


# -----------------------------------------------------------------------------
# write / read / clear
# -----------------------------------------------------------------------------

class TestWriteReadClear:
    def test_write_then_read(self, halt_file) -> None:
        write_halt(reason="test", by="agent-A")
        state = read_halt()
        assert state is not None
        assert state.reason == "test"
        assert state.by == "agent-A"
        assert state.expires_epoch_ms is None

    def test_clear_returns_true_when_existed(self, halt_file) -> None:
        write_halt(reason="x", by="me")
        assert clear_halt() is True
        assert read_halt() is None

    def test_clear_returns_false_when_absent(self, halt_file) -> None:
        assert clear_halt() is False

    def test_is_halted(self, halt_file) -> None:
        assert is_halted() is False
        write_halt(reason="x", by="me")
        assert is_halted() is True

    def test_overwrite(self, halt_file) -> None:
        write_halt(reason="first", by="A")
        write_halt(reason="second", by="B")
        state = read_halt()
        assert state.reason == "second"
        assert state.by == "B"


# -----------------------------------------------------------------------------
# Expiry
# -----------------------------------------------------------------------------

class TestExpiry:
    def test_unexpired_is_halted(self, halt_file) -> None:
        write_halt(reason="x", by="me", expires_in_seconds=60)
        assert read_halt() is not None

    def test_expired_auto_clears(self, halt_file) -> None:
        # Write with already-past expiry.
        state = HaltState(
            reason="x", since_epoch_ms=0, by="me",
            expires_epoch_ms=1,  # long past
        )
        halt_file.parent.mkdir(parents=True, exist_ok=True)
        halt_file.write_text(json.dumps(state.to_dict()))
        assert read_halt() is None
        assert not halt_file.exists(), "expired sentinel must be auto-unlinked"

    def test_expiry_serialises(self, halt_file) -> None:
        write_halt(reason="x", by="me", expires_in_seconds=30)
        raw = json.loads(halt_file.read_text())
        assert "expires_epoch_ms" in raw
        assert raw["expires_epoch_ms"] > 0


# -----------------------------------------------------------------------------
# Corrupt sentinel fails closed
# -----------------------------------------------------------------------------

class TestCorrupt:
    def test_malformed_json_stays_halted(self, halt_file) -> None:
        halt_file.parent.mkdir(parents=True, exist_ok=True)
        halt_file.write_text("not-json")
        state = read_halt()
        assert state is not None
        # Reason says "corrupt" so operators can see why.
        assert "corrupt" in state.reason.lower()

    def test_empty_file_stays_halted(self, halt_file) -> None:
        halt_file.parent.mkdir(parents=True, exist_ok=True)
        halt_file.write_text("")
        assert is_halted() is True


# -----------------------------------------------------------------------------
# parse_duration
# -----------------------------------------------------------------------------

class TestParseDuration:
    def test_seconds_suffix(self) -> None:
        assert parse_duration("30s") == 30
        assert parse_duration("0s") == 0

    def test_minutes_suffix(self) -> None:
        assert parse_duration("5m") == 300
        assert parse_duration("0.5m") == 30

    def test_hours_suffix(self) -> None:
        assert parse_duration("1h") == 3600
        assert parse_duration("2h") == 7200

    def test_days_suffix(self) -> None:
        assert parse_duration("1d") == 86400

    def test_bare_float(self) -> None:
        assert parse_duration("42") == 42.0
        assert parse_duration("42.5") == 42.5

    def test_malformed(self) -> None:
        with pytest.raises(ValueError):
            parse_duration("five minutes")
        with pytest.raises(ValueError):
            parse_duration("")
        with pytest.raises(ValueError):
            parse_duration("30x")


# -----------------------------------------------------------------------------
# assert_not_halted guard
# -----------------------------------------------------------------------------

class TestAssertNotHalted:
    def test_no_sentinel_ok(self, halt_file) -> None:
        assert_not_halted()  # should not raise

    def test_raises_when_halted(self, halt_file) -> None:
        write_halt(reason="x", by="me")
        with pytest.raises(HaltActive) as exc_info:
            assert_not_halted()
        assert exc_info.value.state.reason == "x"


# -----------------------------------------------------------------------------
# CLI integration
# -----------------------------------------------------------------------------

class TestCliIntegration:
    def test_halt_subcommand_writes_sentinel(self, halt_file) -> None:
        from kite_algo.kite_tool import build_parser, cmd_halt
        parser = build_parser()
        args = parser.parse_args([
            "halt", "--reason", "circuit breaker", "--by", "agent-A",
        ])
        rc = cmd_halt(args)
        assert rc == 0
        assert is_halted()
        assert read_halt().reason == "circuit breaker"

    def test_resume_requires_confirm_resume(self, halt_file, capsys) -> None:
        from kite_algo.kite_tool import build_parser, cmd_halt, cmd_resume
        parser = build_parser()
        # First halt so there's something to resume.
        cmd_halt(parser.parse_args(["halt", "--reason", "x"]))

        # Resume without --confirm-resume fails.
        args = parser.parse_args(["resume"])
        rc = cmd_resume(args)
        assert rc == 2
        assert is_halted()  # still halted

    def test_resume_with_confirm_resume_clears(self, halt_file) -> None:
        from kite_algo.kite_tool import build_parser, cmd_halt, cmd_resume
        parser = build_parser()
        cmd_halt(parser.parse_args(["halt", "--reason", "x"]))
        args = parser.parse_args(["resume", "--confirm-resume"])
        rc = cmd_resume(args)
        assert rc == 0
        assert not is_halted()

    def test_resume_yes_is_not_valid_alias(self, halt_file) -> None:
        """Agents must not be able to use --yes in place of --confirm-resume."""
        from kite_algo.kite_tool import build_parser
        parser = build_parser()
        # argparse accepts --yes on other commands but `resume` doesn't
        # declare it — so it should error.
        with pytest.raises(SystemExit):
            parser.parse_args(["resume", "--yes"])

    def test_place_refuses_when_halted(self, halt_file, monkeypatch) -> None:
        """Every write command must check the halt sentinel at entry."""
        from kite_algo import kite_tool as kt
        parser = kt.build_parser()

        kt.write_halt(reason="emergency", by="me")

        args = parser.parse_args([
            "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--transaction-type", "BUY", "--order-type", "LIMIT",
            "--quantity", "1", "--product", "CNC", "--price", "1340",
            "--yes", "--skip-market-rules",
        ])
        # _require_not_halted raises SystemExit with a Refusing message.
        with pytest.raises(SystemExit) as exc:
            kt.cmd_place(args)
        assert "HALTED" in str(exc.value)

    def test_gtt_create_refuses_when_halted(self, halt_file) -> None:
        from kite_algo import kite_tool as kt
        parser = kt.build_parser()
        kt.write_halt(reason="x", by="me")
        args = parser.parse_args([
            "gtt-create", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
            "--trigger-values", "1300", "--last-price", "1340",
            "--quantity", "1", "--price", "1295", "--yes",
        ])
        with pytest.raises(SystemExit) as exc:
            kt.cmd_gtt_create(args)
        assert "HALTED" in str(exc.value)

    def test_read_only_commands_ignore_halt(self, halt_file, monkeypatch) -> None:
        """Halt only blocks WRITES. Agents still need to query state
        (positions, orders, margins) so they can reconcile + reason about
        whether to resume.
        """
        from kite_algo import kite_tool as kt
        kt.write_halt(reason="x", by="me")
        # We can't test actual commands without a live Kite client; but we
        # can confirm read command handlers don't have _require_not_halted.
        import inspect
        for name in ("cmd_orders", "cmd_positions", "cmd_holdings",
                    "cmd_ltp", "cmd_quote", "cmd_health"):
            src = inspect.getsource(getattr(kt, name))
            assert "_require_not_halted" not in src, (
                f"{name} should not block on halt — it's read-only"
            )


# -----------------------------------------------------------------------------
# Every command that changes something at Kite, with a complete call of it
# -----------------------------------------------------------------------------

# These only take something away, so they work during a halt.
CANCEL_COMMANDS = {
    "cancel": (["--order-id", "O1"], call.cancel_order(variety="regular", order_id="O1")),
    "cancel-all": (["--confirm-panic"], call.cancel_order(variety="regular", order_id="O1")),
    "group-cancel": (["--group-id", "GROUP"], call.cancel_order(variety="regular", order_id="O1")),
    "gtt-delete": (["--trigger-id", "7"], call.delete_gtt(trigger_id=7)),
    "alerts-delete": (["--uuid", "A1"], call.delete("A1")),
    "mf-cancel": (["--order-id", "O1"], call.cancel_mf_order(order_id="O1")),
    "mf-sip-cancel": (["--sip-id", "S1"], call.cancel_mf_sip(sip_id="S1")),
}

# These can create an order or change one, so a halt refuses them.
PLACE_AND_CHANGE_COMMANDS = {
    "place": ["--exchange", "NSE", "--tradingsymbol", "RELIANCE", "--transaction-type", "SELL",
              "--order-type", "LIMIT", "--quantity", "1", "--product", "CNC", "--price", "1340",
              "--skip-market-rules"],
    "modify": ["--order-id", "O1", "--price", "1350"],
    "convert-position": ["--exchange", "NSE", "--tradingsymbol", "RELIANCE", "--transaction-type",
                         "BUY", "--position-type", "day", "--quantity", "1", "--old-product", "MIS",
                         "--new-product", "CNC", "--confirm-convert"],
    "gtt-create": ["--exchange", "NSE", "--tradingsymbol", "RELIANCE", "--trigger-values", "1300",
                   "--last-price", "1340", "--quantity", "1", "--price", "1295"],
    "gtt-modify": ["--trigger-id", "7", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
                   "--trigger-values", "1300", "--last-price", "1340", "--orders-json",
                   '[{"transaction_type": "SELL", "quantity": 1, "order_type": "LIMIT",'
                   ' "product": "CNC", "price": 1295}]'],
    "alerts-create": ["--name", "A", "--type", "simple", "--lhs-exchange", "NSE",
                      "--lhs-tradingsymbol", "RELIANCE", "--operator", ">", "--rhs-type", "constant",
                      "--rhs-constant", "1400"],
    "alerts-modify": ["--uuid", "A1", "--name", "B"],
    "mf-place": ["--tradingsymbol", "INF1", "--transaction-type", "BUY", "--amount", "1000"],
    "mf-sip-create": ["--tradingsymbol", "INF1", "--amount", "1000", "--frequency", "monthly",
                      "--instalments", "12"],
    "mf-sip-modify": ["--sip-id", "S1", "--amount", "2000"],
}


class TestWriteCommandsWhileHalted:
    @pytest.fixture
    def kite(self, monkeypatch, halt_file) -> Mock:
        """A pretend broker with one open order, live trading allowed and a halt in place."""
        for name, value in (
            ("TRADING_DRY_RUN", "false"),
            ("TRADING_ALLOW_LIVE", "true"),
            ("TRADING_LIVE_ENABLED", "true"),
            ("TRADING_CONFIRM_TOKEN_REQUIRED", "false"),
        ):
            monkeypatch.setenv(name, value)
        kite = Mock()
        kite.orders.return_value = [{"order_id": "O1", "status": "OPEN", "variety": "regular"}]
        kite.profile.return_value = {"exchanges": ["MF"]}
        kite.delete.return_value = {}
        monkeypatch.setattr(kt, "_new_client", lambda: kite)
        monkeypatch.setattr(kt, "_new_alerts_client", lambda: kite)
        write_halt(reason="emergency", by="me")
        return kite

    @pytest.mark.parametrize("cmd", CANCEL_COMMANDS)
    def test_cancelling_works(self, kite, cmd) -> None:
        group = GroupStore().start(name="SPREAD")
        GroupStore().add_member(group_id=group.id, order_id="O1")
        argv, sent = CANCEL_COMMANDS[cmd]
        argv = [group.id if arg == "GROUP" else arg for arg in argv]

        assert kt.main([cmd, *argv, "--yes"]) == 0
        assert sent in kite.mock_calls
        assert is_halted(), "cancelling must not lift the halt"

    @pytest.mark.parametrize("status", ["AMO REQ RECEIVED", "OPEN PENDING"])
    @pytest.mark.parametrize("cmd", ["cancel-all", "group-cancel"])
    def test_orders_that_are_not_open_yet_are_cancelled(self, kite, cmd, status) -> None:
        kite.orders.return_value = [{"order_id": "O1", "status": status, "variety": "amo"}]
        group = GroupStore().start(name="SPREAD")
        GroupStore().add_member(group_id=group.id, order_id="O1")
        argv = ["--confirm-panic"] if cmd == "cancel-all" else ["--group-id", group.id]

        assert kt.main([cmd, *argv, "--yes"]) == 0
        kite.cancel_order.assert_called_once_with(variety="amo", order_id="O1")

    def test_finished_orders_are_left_alone(self, kite) -> None:
        kite.orders.return_value = [
            {"order_id": status, "status": status, "variety": "regular"}
            for status in ("COMPLETE", "REJECTED", "CANCELLED", "CANCEL PENDING")
        ]
        assert kt.main(["cancel-all", "--confirm-panic", "--yes"]) == 0
        kite.cancel_order.assert_not_called()

    @pytest.mark.parametrize("cmd", PLACE_AND_CHANGE_COMMANDS)
    def test_placing_and_changing_is_refused(self, kite, cmd, capsys) -> None:
        assert kt.main([cmd, *PLACE_AND_CHANGE_COMMANDS[cmd], "--yes"]) != 0
        assert "HALTED" in capsys.readouterr().err
        assert kite.mock_calls == []

    def test_no_write_command_is_missing_here(self) -> None:
        """A new one has to be sorted into one of the two lists."""
        commands = next(a for a in kt.build_parser()._actions if a.dest == "cmd").choices
        writes = {
            name for name, p in commands.items()
            if "_require_write_authorized(" in inspect.getsource(p.get_default("func"))
        }
        assert writes == {*CANCEL_COMMANDS, *PLACE_AND_CHANGE_COMMANDS}

    @pytest.mark.parametrize("cmd", ["alerts-create", "convert-position", "gtt-create", "mf-place", "mf-sip-create"])
    @pytest.mark.parametrize("code, unclear", [(None, True), (502, True), (400, False)])
    def test_a_lost_answer_may_mean_that_kite_did_it(self, kite, cmd, code, unclear, capsys) -> None:
        clear_halt()
        error = Exception("no luck")
        error.code = code
        for method in ("create", "convert_position", "place_gtt", "place_mf_order", "place_mf_sip"):
            getattr(kite, method).side_effect = error
        assert kt.main([cmd, *PLACE_AND_CHANGE_COMMANDS[cmd], "--yes"]) == 1
        assert ("Kite may have done it anyway" in capsys.readouterr().err) is unclear

    def test_cancelling_still_needs_live_mode(self, kite, monkeypatch, capsys) -> None:
        monkeypatch.setenv("TRADING_DRY_RUN", "true")
        assert kt.main(["cancel", "--order-id", "O1", "--yes"]) != 0
        assert "dry-run" in capsys.readouterr().err
        assert kite.mock_calls == []
