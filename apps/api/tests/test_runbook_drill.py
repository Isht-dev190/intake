"""Tests of the runbook drill (`scripts/runbook_drill.py`, roadmap 7.4): the commands it runs are
the ones its runbooks write, its guards refuse what they must, its receiver checks signatures as
a rotating receiver does, its record never holds a withheld value, and, against real Postgres,
the provider-pause runbook's UPDATE clears a pause the code started and the restore comparison's
catalog queries run. The drill itself runs by hand (docs/runbooks/runbook-drill.md)."""

import importlib.util
import json
import re
import sys
import time
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api.containment import ProviderPauses, Ticket, provider_states
from intake_api.deliver import new_secret, sign
from intake_api.providers import ProviderUnavailableError
from intake_api.queue import Deferred
from tests.conftest import SessionsFor

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "runbook_drill.py"
RUNBOOKS = Path(__file__).resolve().parents[3] / "docs" / "runbooks"
# The dump path the runbook writes, inside the db container.
RUNBOOK_DUMP = "/tmp/intake.dump"  # noqa: S108


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("runbook_drill", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["runbook_drill"] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


drill = _load()


def _flat(text: str) -> str:
    """Shell text with line continuations joined and whitespace collapsed."""
    return re.sub(r"\s+", " ", text.replace("\\\n", " ")).strip()


def _in_runbook(name: str, argv: list[str]) -> bool:
    line = drill.shell_line([*drill.COMPOSE_EXEC, *argv])
    return _flat(line) in _flat((RUNBOOKS / name).read_text(encoding="utf-8"))


# -- the commands are the runbooks' own ----------------------------------------------------------


def test_the_pause_clear_is_the_runbooks_command() -> None:
    assert _in_runbook("provider-pause.md", drill.clear_pause_argv("intake", "gemini"))


@pytest.mark.parametrize(
    "argv",
    [
        drill.dump_argv("intake", RUNBOOK_DUMP),
        drill.createdb_argv("intake_restore"),
        drill.restore_argv("intake_restore", RUNBOOK_DUMP),
        drill.revoke_temporary_argv("intake_restore"),
        drill.check_argv("intake_restore", drill.RLS_CHECK_SQL),
        drill.check_argv("intake_restore", drill.ALEMBIC_CHECK_SQL),
        drill.rm_dump_argv(RUNBOOK_DUMP),
        drill.dropdb_argv("intake_restore"),
    ],
    ids=lambda argv: argv[0],
)
def test_each_restore_command_is_the_runbooks(argv: list[str]) -> None:
    assert _in_runbook("database-restore.md", argv)


def test_a_changed_command_is_not_found_in_its_runbook() -> None:
    # Negative: the check above would catch a drift between the drill and the runbook.
    changed = drill.clear_pause_argv("intake", "gemini")
    changed[-1] = changed[-1].replace("pauses = 0", "pauses = 1")
    assert not _in_runbook("provider-pause.md", changed)


def test_the_runbook_index_lists_the_drill() -> None:
    assert "runbook-drill.md" in (RUNBOOKS / "README.md").read_text(encoding="utf-8")
    assert (RUNBOOKS / "runbook-drill.md").is_file()


# -- the drill receipt ---------------------------------------------------------------------------


@pytest.mark.parametrize("joiner", ["\n\n", " "], ids=["split", "one-visible-line"])
def test_the_drill_receipt_is_accepted_however_the_parser_groups_its_lines(joiner: str) -> None:
    from intake_api import rules
    from intake_schemas.receipt import Receipt

    receipt = Receipt.model_validate(drill.DRILL_RECEIPT)
    verdict = rules.check(receipt, joiner.join(drill.receipt_lines(1)))
    assert verdict.decision == "accepted"
    assert "untrusted" not in verdict.fields.values()


def test_a_subtotal_on_the_same_visible_line_is_accepted_since_v8() -> None:
    # Under receipt-rules-v6 and v7 this went to review, which is why the drill's receipt has no
    # subtotal; v8 places the total by its own label (follow-up 610). The receipt keeps no
    # subtotal so it stays the one the recorded runbook drills used.
    from intake_api import rules
    from intake_schemas.receipt import Receipt

    receipt = Receipt.model_validate({**drill.DRILL_RECEIPT, "subtotal": "7.75"})
    lines = ["RUNBOOK CAFE #001", "LATTE 4.50", "MUFFIN 3.25", "SUBTOTAL 7.75", "TAX 0.62"]
    verdict = rules.check(receipt, " ".join([*lines, "TOTAL 8.37"]))
    assert verdict.decision == "accepted", verdict.rules
    assert verdict.fields["total"] == "trusted"
    # Negative: the subtotal read as the total, the tax left out, still goes to review.
    wrong = Receipt.model_validate(
        {**drill.DRILL_RECEIPT, "subtotal": "7.75", "tax": None, "total": "7.75"}
    )
    verdict = rules.check(wrong, " ".join([*lines, "TOTAL 8.37"]))
    assert verdict.decision == "needs_review"
    assert verdict.fields["total"] == "untrusted"


def test_the_drill_pdf_prints_every_receipt_line_and_differs_per_document() -> None:
    from intake_api.uploads import sniff_content_type

    pdf = drill.receipt_pdf(7)
    assert sniff_content_type(pdf) == "application/pdf"
    for line in drill.receipt_lines(7):
        assert f"({line}) Tj".encode() in pdf
    assert drill.receipt_pdf(8) != pdf


def test_the_fake_model_answers_with_the_drill_receipt() -> None:
    fake = drill.DrillOllama()
    reply = json.loads(fake.reply_body())
    assert json.loads(reply["message"]["content"]) == dict(drill.DRILL_RECEIPT)


# -- guards --------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["intake_drill", "intake_drill_w15c", "intake_drill_runbook"])
def test_scratch_names_starting_intake_drill_are_accepted(name: str) -> None:
    assert drill.check_scratch_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "intake",
        "postgres",
        "intake_test",
        "Intake_drill",
        "intake_drill; DROP DATABASE intake",
        "intake_drill-x",
        "intake_drill_" + "x" * 60,
    ],
)
def test_other_scratch_names_are_refused(name: str) -> None:
    with pytest.raises(ValueError):
        drill.check_scratch_name(name)


def test_main_refuses_the_dev_database_before_anything_starts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        drill.main(["--database", "intake"])
    assert exit_info.value.code == 2
    assert "never the dev database" in capsys.readouterr().err


@pytest.mark.parametrize("provider", ["", "Gemini", "x'; DROP TABLE provider_pauses; --", "a b"])
def test_the_pause_clear_refuses_a_provider_name_that_is_not_one(provider: str) -> None:
    with pytest.raises(ValueError):
        drill.clear_pause_argv("intake_drill", provider)


def test_run_ids_follow_the_record_convention() -> None:
    from datetime import UTC, datetime

    run_id = drill.new_run_id(datetime(2026, 12, 28, 9, 8, 7, 654000, tzinfo=UTC))
    assert re.fullmatch(r"runbook-drill-20261228-090807-654-[0-9a-f]{4}", run_id)


# -- withheld values and the record --------------------------------------------------------------


def test_withheld_values_are_redacted_and_found() -> None:
    w = drill.Withheld()
    key = w.add("intk_AAAA_secretsecretsecret", "old-key")
    w.add("secretse", "old-prefix")
    text = f"used {key} then secretse"
    assert w.redact(text) == "used <old-key> then <old-prefix>"
    assert w.found_in(text) == ["old-key", "old-prefix"]
    assert w.found_in(w.redact(text)) == []
    with pytest.raises(ValueError):
        w.add("abc", "too-short")


def test_the_record_is_redacted_and_a_held_value_is_flagged(tmp_path: Path) -> None:
    w = drill.Withheld()
    secret = w.add(new_secret(), "old-secret")
    record = {
        "run_id": "runbook-drill-test",
        "passed": True,
        "steps": [{"detail": f"leaked {secret}"}],
    }
    path, clean = drill.write_record(record, tmp_path, w, lambda s: s)
    text = path.read_text(encoding="utf-8")
    assert secret not in text
    assert "<old-secret>" in text
    assert clean["withheld_values_redacted"] == ["old-secret"]
    assert clean["passed"] is False


def test_a_clean_record_keeps_its_result(tmp_path: Path) -> None:
    w = drill.Withheld()
    w.add(new_secret(), "new-secret")
    _, clean = drill.write_record(
        {"run_id": "runbook-drill-ok", "passed": True}, tmp_path, w, lambda s: s
    )
    assert clean["passed"] is True
    assert clean["withheld_values_redacted"] == []


def test_a_commands_output_comes_back_redacted() -> None:
    """`RunbookDrill.run` redacts stdout and stderr itself, not only the command line, so no
    caller can put a withheld value into a step's `observed` by trusting its docstring."""
    d = drill.RunbookDrill.__new__(drill.RunbookDrill)  # no stack: only `withheld` is used
    d.withheld = drill.Withheld()
    secret = d.withheld.add(new_secret(), "old-secret")
    step = drill.Step("s", "r", "e")
    code = f"import sys; print({secret!r}); print({secret!r}, file=sys.stderr)"
    ran = d.run(step, [sys.executable, "-I", "-c", code])
    assert ran.returncode == 0
    assert secret not in ran.stdout and secret not in ran.stderr
    assert "<old-secret>" in ran.stdout and "<old-secret>" in ran.stderr
    assert all(secret not in c for c in step.commands)


def test_compare_catalogs_names_every_difference() -> None:
    out = drill.compare_catalogs({"a": 1, "b": "x"}, {"a": 1, "b": "y", "c": 2})
    assert {k for k, v in out.items() if not v["same"]} == {"b", "c"}
    assert out["a"] == {"source": 1, "copy": 1, "same": True}


# -- the receiver ----------------------------------------------------------------------------------


def _post(url: str, secret: str | None, document_id: str = "d1") -> httpx.Response:
    body = json.dumps({"data": {"document_id": document_id}}).encode()
    msg_id, ts = f"msg_{uuid4().hex}", int(time.time())
    headers = {"webhook-id": msg_id, "webhook-timestamp": str(ts)}
    if secret is not None:
        headers["webhook-signature"] = sign(secret, msg_id, ts, body)
    return httpx.post(url, content=body, headers=headers, timeout=5)


def test_the_receiver_accepts_either_secret_and_labels_which_signed() -> None:
    receiver = drill.RotationReceiver()
    old, new = new_secret(), new_secret()
    receiver.secrets.update({"old": old, "new": new})
    receiver.start()
    try:
        assert _post(receiver.url, old).status_code == 200
        assert _post(receiver.url, new).status_code == 200
        # Negative: unsigned, or signed with a secret it was not given, is refused.
        assert _post(receiver.url, None).status_code == 401
        assert _post(receiver.url, new_secret()).status_code == 401
        receiver.refuse["old"] = 503
        assert _post(receiver.url, old).status_code == 503
        assert _post(receiver.url, new).status_code == 200
        receiver.refuse_all = 410
        assert _post(receiver.url, new).status_code == 410
    finally:
        receiver.stop()
    labels = [h.signed_with for h in receiver.for_document("d1")]
    assert labels == [("old",), ("new",), (), (), ("old",), ("new",), ("new",)]


# -- against Postgres ------------------------------------------------------------------------------

pg = pytest.mark.anyio


def _down(provider: str) -> ProviderUnavailableError:
    return ProviderUnavailableError(provider, "scripted", status=503)


async def _pause(pauses: ProviderPauses, provider: str) -> None:
    for _ in range(3):
        await pauses.failed(Ticket(provider), _down(provider))


def _clear_sql(provider: str) -> str:
    # The SQL the drill sends through `docker compose exec ... psql -c`, from its argv.
    return str(drill.clear_pause_argv("intake_test", provider)[-1])


@pg
async def test_the_runbooks_update_clears_a_pause_the_code_started(
    sessions_for: SessionsFor, admin_sql: psycopg.Connection
) -> None:
    sessions: async_sessionmaker[AsyncSession] = sessions_for("extract")
    pauses = ProviderPauses(sessions)
    provider = f"fake-{uuid4().hex[:10]}"
    await _pause(pauses, provider)
    with pytest.raises(Deferred):
        await pauses.admit(provider)
    epoch = admin_sql.execute(
        "SELECT pause_epoch FROM provider_pauses WHERE provider = %s", (provider,)
    ).fetchone()
    cur = admin_sql.execute(_clear_sql(provider))
    assert cur.rowcount == 1
    ticket = await pauses.admit(provider)
    assert ticket.probe is None  # no pause left to probe
    row = admin_sql.execute(
        "SELECT consecutive_failures, pauses, paused_until, probe_token, pause_epoch"
        " FROM provider_pauses WHERE provider = %s",
        (provider,),
    ).fetchone()
    assert row is not None and epoch is not None
    assert row[:4] == (0, 0, None, None)
    assert row[4] == epoch[0]  # pause_epoch kept, as the runbook says
    async with sessions() as session:
        assert provider not in {s.provider for s in await provider_states(session)}


@pg
async def test_the_update_for_another_provider_leaves_the_pause(
    sessions_for: SessionsFor, admin_sql: psycopg.Connection
) -> None:
    pauses = ProviderPauses(sessions_for("extract"))
    provider = f"fake-{uuid4().hex[:10]}"
    await _pause(pauses, provider)
    cur = admin_sql.execute(_clear_sql(f"other-{uuid4().hex[:8]}"))
    assert cur.rowcount == 0
    with pytest.raises(Deferred):
        await pauses.admit(provider)


def test_the_catalog_queries_run_and_match_themselves(admin_sql: psycopg.Connection) -> None:
    facts: dict[str, object] = {}
    for name, query in drill.CATALOG_QUERIES.items():
        row = admin_sql.execute(query).fetchone()
        assert row is not None and row[0] is not None, name
        facts[name] = row[0]
    assert facts["table_owners"] == "migrator"
    assert facts["api_may_create_temporary_tables"] == "false"  # migration 0002
    forced, total = str(facts["tables_rls_forced_of_all"]).split("/")
    assert int(total) > 0 and int(forced) > 0
    for table in drill.COUNTED_TABLES:
        admin_sql.execute(f"SELECT count(*) FROM {table}")  # noqa: S608 (module constants)
    same = drill.compare_catalogs(facts, dict(facts))
    assert all(v["same"] for v in same.values())


def test_the_catalog_sees_a_database_acl_difference(admin_sql: psycopg.Connection) -> None:
    # Negative: a copy whose PUBLIC may create temporary tables again differs on both items.
    query = drill.CATALOG_QUERIES["api_may_create_temporary_tables"]
    source = {"api_may_create_temporary_tables": admin_sql.execute(query).fetchone()[0]}  # type: ignore[index]
    copy = {"api_may_create_temporary_tables": "true"}
    assert not drill.compare_catalogs(source, copy)["api_may_create_temporary_tables"]["same"]


# -- the record's working-tree state (follow-up 523) ---------------------------------------------


@pytest.mark.parametrize(
    ("porcelain", "dirty", "tree_dirty", "verified"),
    [
        ("", False, False, True),
        # Only an earlier run's record untracked: not dirty in the block; the old flag keeps its
        # old meaning (any untracked file).
        ("?? docs/runs/runbook-drill-20261229-090000-000-abcd.json\0", False, True, True),
        (" M scripts/runbook_drill.py\0", True, True, True),
        ("?? notes/other.txt\0", True, True, True),
    ],
)
def test_the_record_keeps_tracked_changes_and_untracked_paths_apart(
    monkeypatch: pytest.MonkeyPatch, porcelain: str, dirty: bool, tree_dirty: bool, verified: bool
) -> None:
    import intake_evals.tree_state as tree_state

    monkeypatch.setattr(tree_state, "git_status_z", lambda root: porcelain)
    fields = drill.tree_fields()
    assert fields["tree_dirty"] is tree_dirty
    assert fields["working_tree"]["verified"] is verified
    assert fields["working_tree"]["dirty"] is dirty


def test_a_git_failure_is_unknown_never_a_clean_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    import intake_evals.tree_state as tree_state

    monkeypatch.setattr(tree_state, "git_status_z", lambda root: None)
    fields = drill.tree_fields()
    assert fields["working_tree"]["verified"] is False
    assert fields["working_tree"]["dirty"] is None
    assert fields["tree_dirty"] is True


def test_the_record_uses_the_shared_tree_fields_not_a_bare_porcelain_flag() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert "**tree_fields()," in source
    assert '_git("status"' not in source
