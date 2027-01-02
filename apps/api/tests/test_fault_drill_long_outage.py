"""The fault drill's `long-outage` fault (follow-ups 118, 641; `scripts/fault_drill.py`): an
outage longer than a document's attempts last, once with free probes off (the document goes
dead, as ADR 0015 as accepted decides) and once with `INTAKE_EXTRACT_FREE_PROBES` set in the
drill's extract worker (it survives and is delivered). Pure: a stand-in drill whose documents
and stage runs are scripted; the drill itself runs by hand (docs/runbooks/fault-drill.md)."""

import inspect
from typing import Any

import pytest

from intake_api import containment, queue
from tests.test_fault_drill import drill as fd

ATTEMPTS = queue.retry_policy("extract").max_attempts
TRIP = containment.PAUSE_AFTER_FAILURES
PROBES = ATTEMPTS - TRIP


def _run(outcome: str, error_class: str | None) -> dict[str, Any]:
    return {"stage": "extract", "attempt": 1, "outcome": outcome, "error_class": error_class}


DOWN = "ProviderUnavailableError"
PAUSED = _run("deferred", "ProviderPaused")
FREE = _run("deferred", containment.PROBE_FAILED)
RETRYING = _run("retrying", DOWN)

# Free probes off: the failures before the pause, then each failed probe an attempt.
OFF_RUNS = [RETRYING] * TRIP + [PAUSED, RETRYING, PAUSED, _run("dead", DOWN)]
# Free probes on: the failures before the pause, then each failed probe a deferral.
ON_RUNS = [RETRYING] * TRIP + [PAUSED] + [FREE] * PROBES


def test_the_drill_is_set_for_the_shipped_retry_and_pause_values() -> None:
    # The scripted runs above assume 5 attempts and a pause after 3 failures (ADR 0015).
    assert (ATTEMPTS, TRIP) == (5, 3)
    assert fd.LONG_OUTAGE_FREE_PROBES > PROBES  # none of the outage's failed probes is an attempt
    assert fd.FREE_PROBES_ENV == "INTAKE_EXTRACT_FREE_PROBES"


def test_a_dead_document_of_the_outage_is_read_as_expected() -> None:
    assert fd.dead_of_the_outage(OFF_RUNS, ATTEMPTS)
    assert len(fd.attempts_used(OFF_RUNS)) == ATTEMPTS
    assert fd.failed_free_probes(OFF_RUNS) == []


@pytest.mark.parametrize(
    "runs",
    [
        [],
        OFF_RUNS[:-1],  # not dead yet
        [*OFF_RUNS[:-1], _run("dead", "SchemaValidation")],  # dead of something else
        [RETRYING] * TRIP + [RETRYING, _run("dead", DOWN)],  # never waited on the pause
        [*OFF_RUNS[:3], FREE, *OFF_RUNS[4:]],  # a free probe: not free probes off
        ON_RUNS,
    ],
)
def test_a_document_that_did_not_die_of_the_outage_is_not(runs: list[dict[str, Any]]) -> None:
    assert not fd.dead_of_the_outage(runs, ATTEMPTS)


def test_a_document_that_outlived_its_attempts_is_read_so() -> None:
    assert fd.outlived_the_attempts(ON_RUNS, ATTEMPTS, TRIP)
    assert fd.outlived_the_attempts([*ON_RUNS, FREE], ATTEMPTS, TRIP)
    assert len(fd.failed_free_probes(ON_RUNS)) == PROBES


@pytest.mark.parametrize(
    "runs",
    [
        ON_RUNS[:-1],  # fewer failed calls than a document has attempts
        [*ON_RUNS, RETRYING],  # a failed probe used an attempt
        [*ON_RUNS[: TRIP - 1], _run("dead", DOWN), *ON_RUNS[TRIP:]],
        OFF_RUNS,
    ],
)
def test_a_document_that_did_not_outlive_its_attempts_is_not(runs: list[dict[str, Any]]) -> None:
    assert not fd.outlived_the_attempts(runs, ATTEMPTS, TRIP)


def test_the_wait_bound_covers_every_pause_in_a_row() -> None:
    limit = fd.long_outage_limit_s(PROBES)
    pauses = sum(containment.backoff_s(k) for k in range(1, PROBES + 1))
    jitter = PROBES * (containment.RESUME_JITTER_S + containment.PROBE_JITTER_S)
    assert limit >= pauses + jitter + 120
    assert fd.long_outage_limit_s(PROBES + 1) > limit


def test_the_drill_runs_the_long_outage_after_peer_unreachable() -> None:
    source = inspect.getsource(fd.main)
    assert source.index("peer_unreachable(drill") < source.index("long_outage(drill")
    assert source.index("long_outage(drill") < source.index("quota_429(drill)")


class _Fake:
    def __init__(self) -> None:
        self.running = True

    def stop(self) -> None:
        self.running = False

    def start(self) -> None:
        self.running = True


class _OutageDrill:
    """What `long_outage` reads of a drill. The documents are uploaded as `off`, `bridge`, `on`;
    `off_dies` and `on_survives` script how the two outages end."""

    def __init__(self, *, off_dies: bool = True, on_survives: bool = True) -> None:
        self.fake = _Fake()
        self.sampler = type("S", (), {"phase": None, "document_id": None})()
        self._admin = object()
        self.envs: list[Any] = []
        self.ids = iter(["off", "bridge", "on"])
        self.off_dies = off_dies
        self.on_survives = on_survives

    def restart_worker(self, old: Any, stage: str, concurrency: int, env: Any = None) -> str:
        assert stage == "extract"
        self.envs.append(env)
        return f"extract-{len(self.envs)}"

    def upload(self, *_: Any) -> str:
        return next(self.ids)

    def doc(self, doc: str) -> dict[str, Any]:
        if doc == "off":
            if self.off_dies:
                return {"position": "parsed", "stage_status": "dead", "failed_stage": "extract"}
            return {"position": "parsed", "stage_status": "waiting", "failed_stage": None}
        if doc == "bridge" or (doc == "on" and self.fake.running):
            return {"position": "delivered", "stage_status": "ok", "failed_stage": None}
        if not self.on_survives:
            return {"position": "parsed", "stage_status": "dead", "failed_stage": "extract"}
        return {"position": "parsed", "stage_status": "waiting", "failed_stage": None}

    def at(self, doc: str, position: str, stage_status: str = "ok") -> bool:
        d = self.doc(doc)
        return bool(d["position"] == position and d["stage_status"] == stage_status)

    def stage_runs(self, doc: str) -> list[dict[str, Any]]:
        if doc == "off":
            return OFF_RUNS if self.off_dies else ON_RUNS
        if doc == "on":
            runs = ON_RUNS if self.on_survives else OFF_RUNS
            return [*runs, _run("succeeded", None)] if self.fake.running else runs
        return [_run("succeeded", None)]

    def provider_pause(self, _provider: str) -> dict[str, Any]:
        if self.fake.running:
            return {"cleared": True, "paused": False, "consecutive_failures": 0, "left_s": None}
        return {"cleared": False, "paused": True, "consecutive_failures": 1, "left_s": 30.0}

    def reads(self, fault: fd.Fault, phase: str) -> dict[str, Any]:
        fault.check(f"reads in {phase}", True)
        return {"reads": 1}

    def delivered_once(self, fault: fd.Fault, doc: str, prefix: str = "") -> None:
        fault.check(f"{prefix}delivered", self.at(doc, "delivered"))

    def snapshot(self, doc: str) -> dict[str, Any]:
        return {"document": doc}

    def note(self, *_: Any, **__: Any) -> None:
        pass


@pytest.fixture
def instant(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """`wait_for` asks its predicate once (the scripted state is already final), and the pause's
    end is "set to now" without a database."""
    ended: list[Any] = []
    monkeypatch.setattr(fd, "wait_for", lambda predicate, _timeout, *_: predicate())
    monkeypatch.setattr(fd, "end_pause_now", lambda conn, provider: ended.append(provider) or 1)
    return ended


def test_the_long_outage_passes_when_off_dies_and_on_is_delivered(instant: list[Any]) -> None:
    drill = _OutageDrill()
    fault, extract = fd.long_outage(drill, "extract-0")  # type: ignore[arg-type]
    assert fault.name == "long-outage"
    assert fault.error is None and fault.passed, [c for c in fault.checks if not c.ok]
    # Free probes off (explicitly, whatever the shell has), then on, then the drill's default.
    assert drill.envs == [
        {"INTAKE_EXTRACT_FREE_PROBES": "0"},
        {"INTAKE_EXTRACT_FREE_PROBES": str(fd.LONG_OUTAGE_FREE_PROBES)},
        None,
    ]
    assert extract == "extract-3"
    assert instant == ["ollama"]  # a fresh pause for the second half
    assert drill.fake.running  # the provider is back for the next fault
    assert any("expected, ADR 0015 as accepted" in c.name and c.ok for c in fault.checks)


def test_the_long_outage_fails_when_the_document_survives_with_free_probes_off(
    instant: list[Any],
) -> None:
    """Negative: free probes off must send the probing document dead; one that waits means
    the drill's worker did not run with ADR 0015's default."""
    fault, _ = fd.long_outage(_OutageDrill(off_dies=False), "extract-0")  # type: ignore[arg-type]
    assert not fault.passed


def test_the_long_outage_fails_when_free_probes_do_not_save_the_document(
    instant: list[Any],
) -> None:
    """Negative: with free probes on, a document that goes dead fails the fault."""
    drill = _OutageDrill(on_survives=False)
    fault, _ = fd.long_outage(drill, "extract-0")  # type: ignore[arg-type]
    assert not fault.passed
    assert drill.envs[-1] is None  # the worker is still put back to the default


def test_the_long_outage_restores_the_worker_and_provider_after_an_error(
    instant: list[Any],
) -> None:
    drill = _OutageDrill()

    def broken(_doc: str) -> list[dict[str, Any]]:
        raise RuntimeError("scratch database gone")

    drill.stage_runs = broken  # type: ignore[method-assign]
    fault, extract = fd.long_outage(drill, "extract-0")  # type: ignore[arg-type]
    assert fault.error is not None and "scratch database gone" in fault.error
    assert not fault.passed
    assert drill.envs[-1] is None and extract == f"extract-{len(drill.envs)}"
    assert drill.fake.running
