"""The scrypt timing script (`scripts/time_scrypt.py`, follow-up 111): its record carries a run
ID, the git state, generic host facts, the parameters and a spread of at least 5 repeats, and
it never overwrites a record. Run here with a tiny cost so the test stays fast; the real run uses
`sessions.SCRYPT`. No database is needed."""

import importlib.util
import json
import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from types import ModuleType

import pytest

from intake_api import sessions
from intake_api.sessions import Scrypt

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "time_scrypt.py"
TINY = Scrypt(n=2**4, r=1, p=1)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("time_scrypt", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["time_scrypt"] = module
    spec.loader.exec_module(module)
    return module


timing = _load()


def _ticks() -> Callable[[], float]:
    ticker = count()
    return lambda: float(next(ticker)) / 1000  # each reading 1 ms after the last


def test_the_record_has_a_spread_of_every_repeat_and_names_its_run() -> None:
    timings = timing.measure(TINY, 5, 2, clock=_ticks())
    started = datetime(2026, 12, 27, 10, 0, 0, 123000, tzinfo=UTC)
    record = timing.build_record(
        run_id=timing.new_run_id(started),
        started=started,
        git=("abc1234", True),
        params=TINY,
        repeats=5,
        timings=timings,
    )
    assert re.fullmatch(r"scrypt-timing-20261227-100000-123-[0-9a-f]{4}", record["run_id"])
    assert (record["git_sha"], record["working_tree_dirty"]) == ("abc1234", True)
    assert record["params"] == {"n": 16, "r": 1, "p": 1}
    assert record["is_configured_cost"] is False
    assert record["memory_bytes_per_hash"] == 128 * 1 * 16
    single, batch = record["verify_single"], record["verify_batch"]
    assert len(single["samples_ms"]) == 5 and len(batch["samples_ms"]) == 5
    assert single["min_ms"] <= single["median_ms"] <= single["max_ms"]
    assert batch["threads"] == 2
    # The host is described generically: no host name.
    assert set(record["host"]) == {
        "os",
        "os_release",
        "machine",
        "processor",
        "logical_cpus",
        "python",
        "openssl",
    }
    assert any("OWASP" in line and "not checked" in line for line in record["limits"])


def test_the_configured_cost_is_marked_as_such() -> None:
    record = timing.build_record(
        run_id="scrypt-timing-x",
        started=datetime.now(UTC),
        git=("abc1234", False),
        params=sessions.SCRYPT,
        repeats=5,
        timings={},
    )
    assert record["is_configured_cost"] is True
    assert record["memory_bytes_per_hash"] == 32 * 2**20  # N=2^15, r=8: 32 MiB


def test_fewer_than_five_repeats_are_refused() -> None:
    with pytest.raises(timing.RefusedError, match="at least 5"):
        timing.measure(TINY, 4, 2)


def test_a_record_is_written_once_and_never_overwritten(tmp_path: Path) -> None:
    record = {"run_id": "scrypt-timing-test", "repeats": 5}
    path = timing.write_record(record, tmp_path)
    assert json.loads(path.read_text(encoding="utf-8")) == record
    with pytest.raises(timing.RefusedError, match="never overwritten"):
        timing.write_record({**record, "repeats": 6}, tmp_path)
    assert json.loads(path.read_text(encoding="utf-8"))["repeats"] == 5


def test_the_cli_refuses_too_few_repeats_and_writes_nothing(tmp_path: Path) -> None:
    assert timing.main(["--repeats", "3", "--out-dir", str(tmp_path)]) == 2
    assert list(tmp_path.iterdir()) == []
