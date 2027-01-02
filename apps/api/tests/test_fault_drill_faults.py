"""The fault drill's pieces for the faults of follow-up 84 (`scripts/fault_drill.py`): the
tarpit, the fake Ollama's 429 replies through the real provider client and the real provider
pause, the queue-age injection against the shipped threshold, the drill's own SQL readings, and
the tree state of its record (follow-up 523). Against the test database where the piece is SQL;
the drill itself runs by hand (docs/runbooks/fault-drill.md)."""

import logging
import random
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest

from intake_api import containment, maintenance, rules
from intake_api.containment import ProviderPauses
from intake_api.extract import deferral_for
from intake_api.providers import (
    ModelRequest,
    OllamaProvider,
    ProviderConfig,
    ProviderUnavailableError,
)
from intake_api.queue import Deferred
from intake_schemas.receipt import Receipt, receipt_json_schema
from tests.conftest import SessionsFor
from tests.test_fault_drill import drill as fd
from tests.test_queue import new_doc  # noqa: F401 (fixture)


def _provider(url: str, name: str = "ollama", timeout_s: float = 5.0) -> OllamaProvider:
    config = ProviderConfig(
        name=name,
        kind="ollama",
        model=fd.FAKE_MODEL,
        base_url=url,
        allows_human_review=False,
        timeout_s=timeout_s,
        max_output_tokens=512,
    )
    return OllamaProvider(config)


def _request() -> ModelRequest:
    return ModelRequest(prompt="drill", schema=receipt_json_schema())


def _admin_drill(admin: psycopg.Connection) -> Any:
    """A `Drill` with only its admin connection: enough for its SQL readings."""
    stand_in = object.__new__(fd.Drill)
    stand_in._admin = admin
    return stand_in


# -- the tarpit (peer-unreachable) ------------------------------------------------------------


async def test_the_tarpit_holds_a_call_until_the_client_timeout_then_its_port_serves_again() -> (
    None
):
    tarpit = fd.Tarpit()
    tarpit.start()
    try:
        t0 = time.monotonic()
        with pytest.raises(ProviderUnavailableError):
            await _provider(tarpit.url, timeout_s=0.5).complete(_request())
        waited = time.monotonic() - t0
    finally:
        tarpit.stop()
    # A hang until the timeout, not a refusal: the connection was taken and never answered.
    assert waited >= 0.45
    assert tarpit.accepted == 1 and tarpit.first_at is not None

    # Negative: with the tarpit gone the same port refuses at once.
    t0 = time.monotonic()
    with pytest.raises(ProviderUnavailableError, match="unreachable"):
        await _provider(tarpit.url, timeout_s=5).complete(_request())
    assert time.monotonic() - t0 < 4

    # The working fake takes the port over, as the fault's recovery does.
    fake = fd.FakeOllama(port=tarpit.port)
    fake.start()
    try:
        completion = await _provider(fake.url).complete(_request())
    finally:
        fake.stop()
    assert completion.model_served == fd.FAKE_MODEL


# -- the fake's 429s (quota-429) --------------------------------------------------------------


async def test_the_fakes_429s_read_as_a_rate_limit_and_a_daily_quota_then_it_answers() -> None:
    fake = fd.FakeOllama()
    fake.fail_next(
        1, 429, {"Retry-After": str(fd.MINUTE_RETRY_AFTER_S)}, fd.quota_body(fd.PER_MINUTE_QUOTA_ID)
    )
    fake.fail_next(
        1,
        429,
        {"Retry-After": str(fd.QUOTA_RETRY_AFTER_S)},
        fd.quota_body(fd.PER_DAY_QUOTA_ID, fd.QUOTA_RETRY_DELAY_S),
    )
    fake.start()
    try:
        with pytest.raises(ProviderUnavailableError) as minute:
            await _provider(fake.url).complete(_request())
        with pytest.raises(ProviderUnavailableError) as day:
            await _provider(fake.url).complete(_request())
        completion = await _provider(fake.url).complete(_request())
    finally:
        fake.stop()
    assert completion.data is not None
    assert (fake.chats, fake.errors_sent, fake.errors_pending) == (3, 2, 0)

    # A per-minute rate limit: not a daily quota, so no pause at once.
    assert minute.value.status == 429
    assert minute.value.retry_after_s == fd.MINUTE_RETRY_AFTER_S
    assert not containment.is_daily_quota(minute.value)

    assert day.value.status == 429
    assert day.value.retry_after_s == fd.QUOTA_RETRY_AFTER_S
    assert day.value.retry_delay_s == fd.QUOTA_RETRY_DELAY_S
    assert containment.is_daily_quota(day.value)
    # The pause the fault expects: the 15 min floor over the 50 s RetryInfo.
    assert containment.quota_pause_s(day.value) == containment.QUOTA_WAIT_DEFAULT_S

    # The document's own deferral waits the Retry-After, not the pause.
    now = datetime.now(UTC)
    deferred = deferral_for(day.value, now, random.Random(0))
    assert isinstance(deferred, Deferred)
    assert deferred.until == now + timedelta(seconds=fd.QUOTA_RETRY_AFTER_S)


async def test_a_daily_quota_from_the_fake_pauses_at_once_and_ending_it_lets_a_probe_clear_it(
    sessions_for: SessionsFor, admin_sql: psycopg.Connection
) -> None:
    """The quota-429 fault's path through the real provider pause on Postgres: one per-day 429
    pauses for the quota wait; `end_pause_now` (the fault's stand-in for the wait) lets the next
    caller probe; its success clears the pause. The drill's `provider_pause` reads each step."""
    pauses = ProviderPauses(sessions_for("extract"), pause_on_quota=True)
    reader = _admin_drill(admin_sql)
    minute_name, day_name = f"drill-{uuid4().hex[:10]}", f"drill-{uuid4().hex[:10]}"
    fake = fd.FakeOllama()
    fake.fail_next(
        1, 429, {"Retry-After": str(fd.MINUTE_RETRY_AFTER_S)}, fd.quota_body(fd.PER_MINUTE_QUOTA_ID)
    )
    fake.fail_next(
        1,
        429,
        {"Retry-After": str(fd.QUOTA_RETRY_AFTER_S)},
        fd.quota_body(fd.PER_DAY_QUOTA_ID, fd.QUOTA_RETRY_DELAY_S),
    )
    fake.start()
    try:
        # Negative: a per-minute 429 is one failure, no pause.
        ticket = await pauses.admit(minute_name)
        with pytest.raises(ProviderUnavailableError) as minute:
            await _provider(fake.url, minute_name).complete(_request())
        await pauses.failed(ticket, minute.value)
        state = reader.provider_pause(minute_name)
        assert state["consecutive_failures"] == 1
        assert not state["paused"] and state["cleared"]

        ticket = await pauses.admit(day_name)
        with pytest.raises(ProviderUnavailableError) as day:
            await _provider(fake.url, day_name).complete(_request())
        await pauses.failed(ticket, day.value)
        state = reader.provider_pause(day_name)
        assert state["paused"] and not state["cleared"]
        assert state["consecutive_failures"] == 1
        assert state["pause_s"] == containment.QUOTA_WAIT_DEFAULT_S
        assert state["reason"] == "ProviderUnavailableError 429"
        with pytest.raises(Deferred) as waiting:
            await pauses.admit(day_name)
        assert waiting.value.reason == "ProviderPaused"

        assert fd.end_pause_now(admin_sql, day_name) == 1
        assert fd.end_pause_now(admin_sql, day_name) == 0  # no live pause left to end
        probe = await pauses.admit(day_name)
        assert probe.probe is not None
        await _provider(fake.url, day_name).complete(_request())
        await pauses.answered(probe)
        state = reader.provider_pause(day_name)
        assert state["cleared"] and state["consecutive_failures"] == 0
    finally:
        fake.stop()
    assert reader.provider_pause(f"drill-{uuid4().hex[:10]}") is None


# -- the queue-age injection (queue-age) ------------------------------------------------------


def _parse_job(admin: psycopg.Connection, doc: UUID) -> int:
    row = admin.execute(
        "SELECT id FROM procrastinate_jobs WHERE args->>'document_id' = %s AND queue_name ="
        " 'parse' AND status = 'todo'",
        (str(doc),),
    ).fetchone()
    assert row is not None
    return int(row[0])


async def test_backdating_a_queued_job_trips_the_shipped_queue_age_alert(
    new_doc: Callable[..., Any],  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sessions = sessions_for("maintenance")
    doc = await new_doc()
    job = _parse_job(admin_sql, doc)
    reader = _admin_drill(admin_sql)
    assert reader.todo_job(str(doc), "parse") == {"id": job, "ahead_s": None, "scheduled_at": None}
    threshold = containment.QUEUE_AGE_ALERT.total_seconds()
    alert = fd.QUEUE_AGE_ALERT_TEXT.format(stage="parse")
    try:
        # Negative: just under the threshold, no alert.
        age = fd.backdate_queued(admin_sql, job, threshold - 60)
        assert age is not None and threshold - 61 <= age < threshold
        with caplog.at_level(logging.WARNING, logger="intake_api.containment"):
            await maintenance.queue_age(sessions)
        assert alert not in caplog.text

        age = fd.backdate_queued(admin_sql, job, fd.QUEUE_AGE_BACKDATE_S)
        assert age is not None and age > threshold
        with caplog.at_level(logging.WARNING, logger="intake_api.containment"):
            await maintenance.queue_age(sessions)
        lines = [r for r in caplog.records if alert in r.getMessage()]
        assert lines and all(r.levelno == logging.WARNING for r in lines)

        # A scheduled job is set back by its schedule, which the alert reads first.
        admin_sql.execute(
            "UPDATE procrastinate_jobs SET scheduled_at = now() + interval '1 hour' WHERE id = %s",
            (job,),
        )
        assert (reader.todo_job(str(doc), "parse") or {}).get("ahead_s", 0) > 3500
        age = fd.backdate_queued(admin_sql, job, fd.QUEUE_AGE_BACKDATE_S)
        assert age is not None and age > threshold
    finally:
        admin_sql.execute(
            "UPDATE procrastinate_jobs SET status = 'succeeded' WHERE id = %s", (job,)
        )
    assert fd.backdate_queued(admin_sql, job, 60) is None  # no longer todo
    assert reader.todo_job(str(doc), "parse") is None


def test_ticks_since_counts_a_maintenance_task_started_after_the_mark(
    admin_sql: psycopg.Connection,
) -> None:
    reader = _admin_drill(admin_sql)
    task = f"intake.maintenance.drill_test_{uuid4().hex[:8]}"
    mark = reader.db_now()
    assert reader.ticks_since(task, mark) == 0
    row = admin_sql.execute(
        "INSERT INTO procrastinate_jobs (queue_name, task_name, args) VALUES"
        " ('maintenance', %s, '{}') RETURNING id",
        (task,),
    ).fetchone()
    assert row is not None
    admin_sql.execute("UPDATE procrastinate_jobs SET status = 'doing' WHERE id = %s", (row[0],))
    # Negative: started, not yet succeeded.
    assert reader.ticks_since(task, mark) == 0
    admin_sql.execute("UPDATE procrastinate_jobs SET status = 'succeeded' WHERE id = %s", (row[0],))
    assert reader.ticks_since(task, mark) == 1
    assert reader.ticks_since(task, reader.db_now()) == 0


# -- small pieces ---------------------------------------------------------------------------


@pytest.mark.parametrize("joiner", ["\n\n", " "], ids=["split", "one-visible-line"])
def test_the_drill_receipt_is_accepted_however_the_parser_groups_its_lines(joiner: str) -> None:
    """Follow-up 580: every fault needs the receipt `accepted`, or nothing is delivered."""
    receipt = Receipt.model_validate(fd.DRILL_RECEIPT)
    verdict = rules.check(receipt, joiner.join(["DRILL CAFE #001", *fd.RECEIPT_LINES]))
    assert verdict.decision == "accepted"
    assert "untrusted" not in verdict.fields.values()


def test_the_drill_receipt_with_a_subtotal_is_accepted_on_one_visible_line() -> None:
    # The receipt before follow-up 580, as the parser's layout groups it. Under v6 and v7 it went
    # to review (follow-up 610); under `receipt-rules-v8` the total is placed by its own label,
    # so the drill's `subtotal-receipt` check expects it accepted and delivered.
    receipt = Receipt.model_validate(fd.SUBTOTAL_RECEIPT)
    lines = ["DRILL CAFE #001", *fd.SUBTOTAL_RECEIPT_LINES]
    assert lines[-1] == "TOTAL 8.37" and "SUBTOTAL 7.75" in lines
    for joiner in (" ", "\n\n"):
        verdict = rules.check(receipt, joiner.join(lines))
        assert verdict.decision == "accepted", verdict.rules
        assert verdict.fields["total"] == "trusted"


def test_the_drill_receipt_with_the_subtotal_read_as_its_total_goes_to_review() -> None:
    # Negative: the model leaves the tax out and reads 7.75 as the total, on one visible line.
    wrong = Receipt.model_validate({**fd.SUBTOTAL_RECEIPT, "tax": None, "total": "7.75"})
    lines = ["DRILL CAFE #001", *fd.SUBTOTAL_RECEIPT_LINES]
    verdict = rules.check(wrong, " ".join(lines))
    assert verdict.decision == "needs_review"
    assert verdict.fields["total"] == "untrusted"


async def test_the_fake_answers_one_queued_receipt_then_the_drill_receipt_again() -> None:
    """The `subtotal-receipt` check's reply: the next chat answers the receipt with its subtotal,
    through the real provider client; the chat after it the drill receipt (negative)."""
    fake = fd.FakeOllama()
    fake.start()
    try:
        fake.reply_next(fd.SUBTOTAL_RECEIPT)
        first = await _provider(fake.url).complete(_request())
        second = await _provider(fake.url).complete(_request())
    finally:
        fake.stop()
    assert Receipt.model_validate(first.data).subtotal == "7.75"
    assert Receipt.model_validate(second.data).subtotal is None
    assert fake.chats == 2


def test_the_subtotal_receipt_pdf_prints_its_subtotal_and_the_default_does_not() -> None:
    pdf = fd.receipt_pdf(3, fd.SUBTOTAL_RECEIPT_LINES)
    assert b"(SUBTOTAL 7.75) Tj" in pdf and b"(TOTAL 8.37) Tj" in pdf
    assert b"SUBTOTAL" not in fd.receipt_pdf(3)


def test_the_drill_runs_the_subtotal_receipt_check_after_the_baseline() -> None:
    import inspect

    source = inspect.getsource(fd.main)
    assert source.index("baseline(drill)") < source.index("subtotal_receipt(drill)")
    assert source.index("subtotal_receipt(drill)") < source.index("worker_killed(drill")


class _SubtotalDrill:
    """Just what `subtotal_receipt` reads of a drill: the document ends at `position` with the
    one verdict given, and `delivered_once` passes only when it is delivered."""

    def __init__(self, position: str, decision: str, total: str) -> None:
        self.position = position
        self.verdict = {"rules_version": rules.RULES_VERSION, "decision": decision, "total": total}
        self.replies: list[Any] = []
        self.uploaded: list[Any] = []
        self.fake = SimpleNamespace(reply_next=self.replies.append)
        self.sampler = SimpleNamespace(phase=None, document_id=None)

    def note(self, *_: Any, **__: Any) -> None:
        pass

    def upload(self, lines: Any = None) -> str:
        self.uploaded.append(lines)
        return "doc-1"

    def at(self, _doc: str, position: str) -> bool:
        return position == self.position

    def doc(self, _doc: str) -> dict[str, str]:
        return {"position": self.position}

    def verdicts(self, _doc: str) -> list[dict[str, Any]]:
        return [self.verdict]

    def delivered_once(self, fault: fd.Fault, doc: str, prefix: str = "") -> None:
        fault.check(f"{prefix}delivered", self.at(doc, "delivered"))

    def snapshot(self, _doc: str) -> dict[str, str]:
        return {}


def test_the_subtotal_receipt_check_expects_it_accepted_and_delivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Follow-up 610 under `receipt-rules-v8`: the honest receipt with a subtotal is delivered."""
    monkeypatch.setattr(fd, "wait_for", lambda predicate, _timeout, *_: predicate())
    drill = _SubtotalDrill("delivered", "accepted", "trusted")
    fault = fd.subtotal_receipt(drill)  # type: ignore[arg-type]
    assert fault.name == "subtotal-receipt"
    assert fault.error is None and fault.passed, fault.checks
    assert drill.replies == [fd.SUBTOTAL_RECEIPT]
    assert drill.uploaded == [fd.SUBTOTAL_RECEIPT_LINES]


@pytest.mark.parametrize(
    ("position", "decision", "total"),
    [
        ("needs_review", "needs_review", "untrusted"),  # the v6 and v7 behaviour
        ("delivered", "accepted", "untrusted"),
        ("delivered", "needs_review", "trusted"),
    ],
)
def test_the_subtotal_receipt_check_fails_on_a_review_or_an_untrusted_total(
    monkeypatch: pytest.MonkeyPatch, position: str, decision: str, total: str
) -> None:
    monkeypatch.setattr(fd, "wait_for", lambda predicate, _timeout, *_: predicate())
    fault = fd.subtotal_receipt(_SubtotalDrill(position, decision, total))  # type: ignore[arg-type]
    assert not fault.passed


def test_worker_env_replaces_and_removes_variables() -> None:
    base = {"INTAKE_OLLAMA_MAX_CONCURRENCY": "5", "INTAKE_EXTRACT_MODE": "text"}
    changed = fd.worker_env(
        base, {"INTAKE_OLLAMA_MAX_CONCURRENCY": None, "INTAKE_OLLAMA_TIMEOUT_S": "15"}
    )
    assert changed == {"INTAKE_EXTRACT_MODE": "text", "INTAKE_OLLAMA_TIMEOUT_S": "15"}
    assert base["INTAKE_OLLAMA_MAX_CONCURRENCY"] == "5"  # the caller's mapping is untouched
    assert fd.worker_env(base, None) == base


def test_alert_summary_keeps_the_level_and_message_only() -> None:
    line = (
        '{"time": "t", "level": "WARNING", "logger": "intake_api.containment", "message":'
        ' "queue age alert: oldest due validate job has waited 0:16:00 (1 due)", "stage":'
        ' "validate"}'
    )
    assert fd.alert_summary(line) == {
        "level": "WARNING",
        "message": "queue age alert: oldest due validate job has waited 0:16:00 (1 due)",
    }
    text = "2026-12-28 10:00:00,000 WARNING intake_api.containment queue age alert: x"
    assert fd.alert_summary(text)["level"] == "WARNING"
    assert fd.alert_summary("no level here")["level"] is None


def test_the_drills_extract_worker_sets_the_quota_pause_on() -> None:
    stand_in = object.__new__(fd.Drill)
    stand_in.fake = fd.FakeOllama()
    env = fd.Drill.stage_env(stand_in, "extract", 1)
    assert env["INTAKE_EXTRACT_PAUSE_ON_QUOTA"] == "true"
    assert env["INTAKE_GEMINI_API_KEY"] == ""


def test_provider_down_accepts_every_reason_that_waits_on_the_pause() -> None:
    # Follow-up 671: with INTAKE_EXTRACT_FREE_PROBES above 0 a failed free probe defers as
    # ProviderProbeFailed; the drill must read that as waiting on the pause too.
    assert containment.PROBE_FAILED in containment.WAITING_ON_PAUSE
    runs = [{"error_class": reason} for reason in sorted(containment.WAITING_ON_PAUSE)]
    assert fd.waits_on_pause(runs)
    assert fd.waits_on_pause([{"error_class": "ProviderPaused"}])
    assert fd.waits_on_pause([{"error_class": "ProviderProbeFailed"}])


def test_provider_down_refuses_no_deferral_or_one_not_on_the_pause() -> None:
    assert not fd.waits_on_pause([])
    assert not fd.waits_on_pause(
        [{"error_class": "ProviderPaused"}, {"error_class": "ProviderBusy"}]
    )
    assert not fd.waits_on_pause([{"error_class": None}])


# -- tree state (follow-up 523) ----------------------------------------------------------------


def _z(*entries: str) -> str:
    return "".join(f"{e}\0" for e in entries)


def test_the_record_keeps_tracked_changes_and_untracked_paths_apart() -> None:
    clean = fd.tree_fields("")
    assert clean["tree_dirty"] is False
    assert clean["working_tree"]["verified"] and clean["working_tree"]["dirty"] is False

    # Only earlier run records untracked: not dirty in the block, and they are named; the old
    # flag keeps its old meaning (any untracked file), as the other recorders keep theirs.
    records = fd.tree_fields(
        _z(
            "?? docs/incidents/fault-drill-20261228-090000.json",
            "?? docs/runs/e2e-20261228-090000-000-abcd.json",
        )
    )
    block = records["working_tree"]
    assert block["dirty"] is False and block["dirty_tracked"] is False
    assert block["untracked_count"] == 2 and block["untracked_other_count"] == 0
    assert block["untracked_records"] == [
        "docs/incidents/fault-drill-20261228-090000.json",
        "docs/runs/e2e-20261228-090000-000-abcd.json",
    ]
    assert records["tree_dirty"] is True

    # Another untracked path: dirty, counted, never named.
    other = fd.tree_fields(
        _z("?? notes/private thing.txt", "?? docs/runs/eval-20261228-090000-000-abcd.json")
    )
    assert other["working_tree"]["dirty"] is True
    assert other["working_tree"]["dirty_tracked"] is False
    assert other["working_tree"]["untracked_other_count"] == 1
    assert "private" not in repr(other)

    # Tracked changes; a rename's source path is its own entry and is skipped.
    tracked = fd.tree_fields(_z(" M scripts/fault_drill.py"))
    assert tracked["working_tree"]["dirty_tracked"] is True and tracked["tree_dirty"] is True
    renamed = fd.tree_fields(_z("R  docs/new.md", "?? looks-untracked-but-is-a-source"))
    assert renamed["working_tree"]["dirty_tracked"] is True
    assert renamed["working_tree"]["untracked_count"] == 0

    # Git failed: unknown in the block, never clean.
    unknown = fd.tree_fields(None)
    assert unknown["working_tree"]["verified"] is False
    assert unknown["working_tree"]["dirty"] is None
    assert unknown["tree_dirty"] is True


def _summary(tree: dict[str, Any]) -> str:
    record: dict[str, Any] = {
        "run_id": "fault-drill-x",
        "started_at": "2026-12-28T00:00:00+00:00",
        "commit": None,
        **tree,
        "passed_count": 0,
        "faults": [],
        "api_reads": {},
        "not_covered": [],
    }
    return fd.render_markdown(record)


def test_the_summary_reads_the_working_tree_block() -> None:
    assert "tree state unknown" in _summary(fd.tree_fields(None))
    assert "(clean tree)" in _summary(fd.tree_fields(""))
    only_records = _summary(fd.tree_fields(_z("?? docs/incidents/fault-drill-20261228-090000.md")))
    assert "(clean tree; untracked run records only)" in only_records
    assert "(tree dirty)" in _summary(fd.tree_fields(_z("?? stray.txt")))
    # A record from before follow-up 523 has only the old flag.
    assert "(tree dirty)" in _summary({"tree_dirty": True})


def test_the_drills_verdict_reading_runs_on_postgres(admin_sql: psycopg.Connection) -> None:
    # Negative: a document with no validation result reads no verdict.
    assert _admin_drill(admin_sql).verdicts(str(uuid4())) == []
