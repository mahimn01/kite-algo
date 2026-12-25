"""The tool's own files are the same ones from whichever folder it is started.

The commands run in a copy of the package. So they use the real default paths
without touching the real halt, login or order records.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

import pytest

import kite_algo

Run = Callable[..., subprocess.CompletedProcess[str]]

PRINT_PATHS = """
import json
from kite_algo import audit, config, groups, halt, idempotency, kite_tool, persistence
print(json.dumps({
    "halt": str(halt.halt_path()),
    "audit": str(audit.audit_dir()),
    "session": str(config.session_path()),
    "database": str(persistence.default_db_path()),
    "idempotency": str(idempotency.DEFAULT_PATH),
    "groups": str(groups.DEFAULT_PATH),
    "instruments": str(kite_tool.INSTRUMENTS_CACHE),
}))
"""

RECORD_ATTEMPT = """
from kite_algo.idempotency import IdempotencyStore
print(IdempotencyStore().record_attempt(key="KEY", cmd="place", request={}))
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    folder = tmp_path / "repo"
    shutil.copytree(
        Path(kite_algo.__file__).parent, folder / "kite_algo",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    return folder


@pytest.fixture
def run(repo: Path, tmp_path: Path) -> Run:
    """Run Python with the copied package, started from the folder with this name."""
    def _run(start: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        folder = tmp_path / start
        folder.mkdir(exist_ok=True)
        return subprocess.run(
            [sys.executable, *args], cwd=folder, env={"PYTHONPATH": str(repo), **env},
            capture_output=True, text=True, timeout=60,
        )
    return _run


def test_files_are_in_the_repository(repo: Path, run: Run) -> None:
    data = repo / "data"
    assert json.loads(run("elsewhere", "-c", PRINT_PATHS).stdout) == {
        "halt": str(data / "HALTED"),
        "audit": str(data / "audit"),
        "session": str(data / "session.json"),
        "database": str(data / "trading.sqlite"),
        "idempotency": str(data / "idempotency.sqlite"),
        "groups": str(data / "idempotency.sqlite"),
        "instruments": str(data / "instruments"),
    }


def test_environment_variables_are_used_as_given(run: Run) -> None:
    paths = json.loads(run(
        "elsewhere", "-c", PRINT_PATHS, KITE_HALT_PATH="my/HALTED", KITE_AUDIT_DIR="my/audit",
        KITE_SESSION_PATH="my/session.json", TRADING_DB_PATH="my/trading.sqlite",
    ).stdout)
    assert [paths[name] for name in ("halt", "audit", "session", "database")] == [
        "my/HALTED", "my/audit", "my/session.json", "my/trading.sqlite",
    ]


def test_halt_stops_an_order_from_another_folder(run: Run, tmp_path: Path) -> None:
    tool = ("-m", "kite_algo.kite_tool")
    assert run("one", *tool, "halt", "--reason", "stop everything").returncode == 0

    order = run(
        "two", *tool, "place", "--exchange", "NSE", "--tradingsymbol", "RELIANCE",
        "--transaction-type", "BUY", "--order-type", "LIMIT", "--quantity", "1",
        "--product", "CNC", "--price", "1340", "--skip-market-rules", "--yes",
    )
    assert order.returncode == 2
    assert "stop everything" in order.stderr
    assert not [*(tmp_path / "one").iterdir(), *(tmp_path / "two").iterdir()]


def test_key_works_once_across_folders(run: Run) -> None:
    assert run("one", "-c", RECORD_ATTEMPT).stdout == "True\n"
    assert run("two", "-c", RECORD_ATTEMPT).stdout == "False\n"
