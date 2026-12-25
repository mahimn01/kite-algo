"""Keeps the tests away from the files the tool really uses."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def private_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test its own halt file, order records, audit log, login, database and contract list.

    A real halt can't fail a test, and no test can lift one or write into the real records.
    """
    for name in ("KITE_HALT_PATH", "KITE_AUDIT_DIR", "KITE_SESSION_PATH", "TRADING_DB_PATH"):
        monkeypatch.delenv(name, raising=False)
    for setting, file in (
        ("kite_algo.halt.DEFAULT_PATH", "HALTED"),
        ("kite_algo.idempotency.DEFAULT_PATH", "idempotency.sqlite"),
        ("kite_algo.groups.DEFAULT_PATH", "idempotency.sqlite"),
        ("kite_algo.audit.DEFAULT_AUDIT_DIR", "audit"),
        ("kite_algo.config.DEFAULT_SESSION_PATH", "session.json"),
        ("kite_algo.persistence.DEFAULT_DB_PATH", "trading.sqlite"),
        ("kite_algo.kite_tool.INSTRUMENTS_CACHE", "instruments"),
    ):
        monkeypatch.setattr(setting, tmp_path / "data" / file)
