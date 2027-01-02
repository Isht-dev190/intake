"""Unit tests of the end-to-end slice's helpers (`scripts/e2e_slice.py`, roadmap 1.5): its
refusals, waiting, checks and record. The slice itself runs by hand on the local stack
(docs/runbooks/e2e-slice.md)."""

import importlib.util
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from intake_api.providers import ProviderSettings

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "e2e_slice.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("e2e_slice", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["e2e_slice"] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


e2e = _load()

MODEL = "qwen3.5:9b"
DIGEST = "ab" * 32
TAILNET_URL = "http://100.101.102.103:11434"
PROMPT_HASH = "p" * 16
SCHEMA = "receipt-v2"
CLEANED = {"uploads": {"removed": 2, "left": 0}, "artefacts": {"removed": 4, "left": 0}}


def _settings(url: str = TAILNET_URL, model: str | None = MODEL) -> ProviderSettings:
    return ProviderSettings(ollama_url=url, ollama_model=model, gemini_api_key=None)


def _run(**overrides: Any) -> dict[str, Any]:
    return {
        "provider": "ollama",
        "input_mode": "image",
        "model_served": MODEL,
        "model_digest": DIGEST,
        "outcome": "valid",
        "thinking": False,
        "prompt_hash": PROMPT_HASH,
        "schema_version": SCHEMA,
        **overrides,
    }


SIGNED = [{"webhook_id": "w1", "answered": 200, "signature_ok": True}]
DELIVERED = [{"event_id": "e1", "status": "delivered", "attempts": 1}]


def _record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "tree_dirty": False,
        "commit": "abc1234",
        "setup_error": None,
        "teardown_error": None,
        "store_cleanup": CLEANED,
        "extract_mode": "image",
        "thinking": False,
        "prompt_hash": PROMPT_HASH,
        "schema_version": SCHEMA,
        "provider": {
            "name": "ollama",
            "ollama": {"model_digest_pinned": DIGEST, "url_class": "tailnet"},
        },
        "config": {"tenant_id": "77777777-7777-4777-8777-777777777777"},
        "documents": [
            {
                "sample_id": "s1",
                "final_state": "needs_review",
                "extraction_runs": [_run(outcome="invalid")],
            },
            {
                "sample_id": "s2",
                "final_state": "delivered",
                "extraction_runs": [_run()],
                "deliveries": DELIVERED,
                "webhooks_received": SIGNED,
            },
        ],
    }
    record.update(overrides)
    return record


def _failed(checks: list[dict[str, Any]]) -> list[str]:
    return [c["name"] for c in checks if not c["ok"]]


# -- refusals ------------------------------------------------------------------------------------


def test_gemini_is_refused_without_its_flag_and_nothing_is_started_or_recorded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(e2e.Refused, match="--allow-gemini"):
        e2e.check_provider("gemini", allow_gemini=False)
    e2e.check_provider("gemini", allow_gemini=True)
    e2e.check_provider("ollama", allow_gemini=False)
    with pytest.raises(e2e.Refused, match="unknown provider"):
        e2e.check_provider("openai", allow_gemini=True)

    # Through main: exit 2 before docker, the database or any process; no record.
    assert e2e.main(["--provider", "gemini", "--out-dir", str(tmp_path)]) == 2
    assert "refused" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_refused_worker_settings_are_refused_by_name_never_quoted() -> None:
    """The slice loads the worker's settings: a URL the validator refuses (follow-up 218) is a
    Refused (exit 2, nothing started) naming the setting, never holding the URL."""
    for url in ("http://192.168.1.20:11434", "http://gpu-box.tail1234.ts.net:11434"):
        with pytest.raises(e2e.Refused) as caught:
            e2e.worker_provider_settings(lambda _service, url=url: _settings(url))
        message = str(caught.value)
        assert "INTAKE_OLLAMA_URL" in message and "ADR 0004" in message
        assert "192.168" not in message and "gpu-box" not in message
    # Positive: accepted settings come back as loaded, for the worker's own service.
    asked: list[str] = []
    loaded = e2e.worker_provider_settings(lambda service: asked.append(service) or _settings())
    assert asked == ["extract"] and loaded.ollama_url == TAILNET_URL


def test_a_lan_or_named_ollama_url_is_refused_and_the_message_never_holds_it() -> None:
    for url in ("http://192.168.1.20:11434", "http://gpu-box.tail1234.ts.net:11434"):
        # The extract worker's settings refuse it (follow-up 218), never quoting it ...
        with pytest.raises(ValidationError) as refused:
            _settings(url)
        assert "192.168" not in str(refused.value) and "gpu-box" not in str(refused.value)
        # ... and the slice's own check still does, for settings built around the validator.
        settings = ProviderSettings.model_construct(
            ollama_url=url, ollama_model=MODEL, gemini_api_key=None
        )
        with pytest.raises(e2e.Refused) as caught:
            e2e.plan_ollama(settings, "image", fake=False, digest_of=lambda p: DIGEST)
        assert "192.168" not in str(caught.value) and "gpu-box" not in str(caught.value)


def test_the_model_must_be_set_and_served_at_a_full_pinned_digest(tmp_path: Path) -> None:
    with pytest.raises(e2e.Refused, match="INTAKE_OLLAMA_MODEL"):
        e2e.plan_ollama(_settings(model=None), "text", fake=False, digest_of=lambda p: DIGEST)
    for served in (None, "sha256:short"):
        with pytest.raises(e2e.Refused, match="no full digest"):
            e2e.plan_ollama(_settings(), "text", fake=False, digest_of=lambda p, d=served: d)
    with pytest.raises(e2e.Refused, match="not the expected one"):
        e2e.plan_ollama(
            _settings(), "text", fake=False, expect_digest="cd" * 32, digest_of=lambda p: DIGEST
        )
    plan = e2e.plan_ollama(
        _settings(),
        "text",
        fake=False,
        expect_digest=f"sha256:{DIGEST}",
        digest_of=lambda p: f"sha256:{DIGEST}",
    )
    assert plan.digest == DIGEST and plan.url_class == "tailnet"
    assert plan.image_check_run is None  # text mode needs none


def test_image_mode_needs_a_passing_image_use_check_unless_the_model_is_the_fake(
    tmp_path: Path,
) -> None:
    with pytest.raises(e2e.Refused, match="image-use check"):
        e2e.plan_ollama(
            _settings(), "image", fake=False, image_checks=tmp_path, digest_of=lambda p: DIGEST
        )
    with pytest.raises(e2e.Refused, match="image-use check"):
        e2e.plan_ollama(
            _settings(), "hybrid", fake=False, image_checks=tmp_path, digest_of=lambda p: DIGEST
        )
    plan = e2e.plan_ollama(
        _settings(), "image", fake=True, image_checks=tmp_path, digest_of=lambda p: DIGEST
    )
    assert plan.image_check_run is None


def test_the_plan_keeps_the_url_out_of_its_repr_and_record_but_gives_it_to_the_worker() -> None:
    plan = e2e.plan_ollama(_settings(), "text", fake=False, digest_of=lambda p: DIGEST)
    assert TAILNET_URL not in repr(plan)
    assert "100.101" not in json.dumps(plan.as_json())
    env = plan.worker_env()
    assert env["INTAKE_OLLAMA_URL"] == TAILNET_URL and env["INTAKE_OLLAMA_MODEL"] == MODEL
    assert env["INTAKE_OLLAMA_NUM_CTX"] == str(plan.num_ctx)

    # The extract worker: the requested mode and provider, Gemini off.
    slice_ = SimpleNamespace(provider="ollama", mode="image", mode_is_default=False, plan=plan)
    worker = e2e.Slice.stage_env(slice_, "extract", 1)
    assert worker["INTAKE_EXTRACT_MODE"] == "image"
    assert worker["INTAKE_EXTRACT_PROVIDER"] == "ollama"
    assert worker["INTAKE_GEMINI_API_KEY"] == ""
    with pytest.raises(RuntimeError, match="no Ollama plan"):
        e2e.Slice.stage_env(
            SimpleNamespace(provider="ollama", mode="image", mode_is_default=False, plan=None),
            "extract",
            1,
        )


def test_the_slice_defaults_to_the_pipelines_own_mode() -> None:
    """Follow-up 984: without `--mode` the worker gets no INTAKE_EXTRACT_MODE and chooses the
    provider's default itself; the record expects that same mode, so the mode check compares
    the two. An explicit mode, the default's own name included, is still passed on."""
    from intake_api.extract import default_input_mode

    plan = e2e.plan_ollama(_settings(), "text", fake=False, digest_of=lambda p: DIGEST)

    def worker_env(*argv: str) -> tuple[str, dict[str, str]]:
        args = e2e._parse_args(list(argv))
        slice_ = SimpleNamespace(
            provider=args.provider, mode=args.mode, mode_is_default=args.mode_is_default, plan=plan
        )
        return args.mode, e2e.Slice.stage_env(slice_, "extract", 1)

    mode, env = worker_env()
    assert mode == default_input_mode("ollama") == "hybrid"
    assert "INTAKE_EXTRACT_MODE" not in env and env["INTAKE_EXTRACT_PROVIDER"] == "ollama"
    assert worker_env("--provider", "gemini")[0] == default_input_mode("gemini") == "text"
    for explicit in ("image", "hybrid"):
        mode, env = worker_env("--mode", explicit)
        assert (mode, env["INTAKE_EXTRACT_MODE"]) == (explicit, explicit)
    with pytest.raises(SystemExit):  # negative: the rules call no model, so no slice
        e2e._parse_args(["--mode", "rules"])


def test_a_default_run_that_fell_back_to_text_fails_its_mode_check() -> None:
    """Negative: a document whose parse stored no page image is extracted from its text
    (follow-up 976), recorded with the text prompt's hash; the slice must show that, not pass
    it as a hybrid run."""
    record = _record(extract_mode="hybrid")
    for doc in record["documents"]:
        for run in doc["extraction_runs"]:
            run["input_mode"] = "hybrid"
    assert _failed(e2e.run_checks(record, fake=False)) == []
    record["documents"][0]["extraction_runs"][0].update(input_mode="text", prompt_hash="t" * 16)
    assert _failed(e2e.run_checks(record, fake=False)) == [
        "every extraction run used the requested provider and mode",
        "every extraction run used the expected thinking, prompt hash and schema version",
    ]


def test_the_stack_must_be_running_and_healthy() -> None:
    def row(service: str, state: str = "running", health: str = "healthy") -> str:
        return json.dumps({"Service": service, "State": state, "Health": health, "Image": "i"})

    good = "\n".join(row(s) for s in ("db", "objects", "s3", "parser", "parse-driver"))
    services = e2e.compose_services(good + "\n\n")
    e2e.check_stack(services)
    assert services["parser"] == {"state": "running", "health": "healthy", "image": "i"}

    no_check = "\n".join([*good.splitlines()[:3], row("parser", health="")])
    e2e.check_stack(e2e.compose_services(no_check))  # no healthcheck is not unhealthy

    bad = "\n".join([*good.splitlines()[:3], row("parser", health="unhealthy")])
    with pytest.raises(e2e.Refused, match="parser: running unhealthy"):
        e2e.check_stack(e2e.compose_services(bad))
    with pytest.raises(e2e.Refused, match="s3: not running"):
        e2e.check_stack(e2e.compose_services("\n".join([row("db"), row("objects")])))


# -- waiting ---------------------------------------------------------------------------------------


def test_final_states() -> None:
    assert e2e.final_state({"position": "parsed", "stage_status": "dead"}) == "dead"
    for position in ("delivered", "needs_review", "rejected"):
        assert e2e.final_state({"position": position, "stage_status": "ok"}) == position
    for position in ("received", "parsed", "extracted", "accepted"):
        assert e2e.final_state({"position": position, "stage_status": "ok"}) is None
    assert e2e.final_state({"position": "parsed", "stage_status": "waiting"}) is None


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_a_document_that_never_finishes_is_recorded_as_timed_out() -> None:
    clock = _Clock()
    received = {"position": "received", "stage_status": "ok"}
    delivered = {"position": "delivered", "stage_status": "ok"}
    states = {"a": iter([received, received] + [delivered] * 99)}

    def read(doc_id: str) -> dict[str, Any] | None:
        if doc_id == "gone":
            return None
        if doc_id in states:
            return next(states[doc_id])
        return {"position": "parsed", "stage_status": "waiting"}

    out = e2e.wait_final(read, ["a", "stuck", "gone"], 30, poll_s=2, clock=clock, sleep=clock.sleep)
    assert out["a"] == {
        "final_state": "delivered",
        "final_after_s": 4.0,
        "timed_out": False,
        "last": {"position": "delivered", "stage_status": "ok"},
    }
    assert out["stuck"]["timed_out"] and out["stuck"]["final_state"] is None
    assert out["stuck"]["last"] == {"position": "parsed", "stage_status": "waiting"}
    assert out["gone"]["timed_out"] and out["gone"]["last"] is None
    assert clock.now == 30

    record = _record(documents=[{"sample_id": "stuck", **out["stuck"], "extraction_runs": []}])
    failed = _failed(e2e.run_checks(record, fake=False))
    assert "no document timed out" in failed
    assert "every document uploaded and reached a final state" in failed


# -- checks and the record -------------------------------------------------------------------------


REAL_MODEL = "a real model on the tailnet, not the fake or a loopback stand-in"


def test_a_real_clean_run_passes_and_a_fake_or_dirty_one_never_does() -> None:
    assert _failed(e2e.run_checks(_record(), fake=False)) == []
    assert _failed(e2e.run_checks(_record(), fake=True)) == [REAL_MODEL]
    assert _failed(e2e.run_checks(_record(tree_dirty=True), fake=False)) == ["clean tree"]
    assert "no setup error" in _failed(e2e.run_checks(_record(setup_error="X: y"), fake=False))


def test_a_run_on_other_weights_or_another_mode_fails_its_checks() -> None:
    other = {"provider": "ollama", "input_mode": "text", "model_served": MODEL, "model_digest": "x"}
    record = _record(
        documents=[{"sample_id": "s", "final_state": "dead", "extraction_runs": [other]}]
    )
    failed = _failed(e2e.run_checks(record, fake=False))
    assert "every model call was served at the pinned digest" in failed
    assert "every extraction run used the requested provider and mode" in failed

    # A document refused before any model call (no extraction run) fails too.
    record = _record(documents=[{"sample_id": "s", "final_state": "dead", "extraction_runs": []}])
    assert "every document has an extraction run" in _failed(e2e.run_checks(record, fake=False))


def test_git_state_records_a_dirty_tree(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        # Fixed arguments, git from PATH, in a temporary folder of its own.
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)  # noqa: S603, S607

    git("init", "-q")
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    git("add", "a.txt")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "a")
    commit, dirty = e2e.git_state(tmp_path)
    assert len(commit) >= 7 and dirty is False
    (tmp_path / "b.txt").write_text("b\n", encoding="utf-8")
    assert e2e.git_state(tmp_path) == (commit, True)


def test_the_ollama_address_is_withheld_and_flagged_but_the_record_still_written(
    tmp_path: Path,
) -> None:
    """L1: a record that would hold the address is written with it withheld, a failed check
    and `passed` false, instead of being lost."""
    plan = e2e.plan_ollama(_settings(), "text", fake=False, digest_of=lambda p: DIGEST)
    forbidden = e2e._forbidden(plan)
    assert forbidden == [TAILNET_URL, "100.101.102.103"]
    leaky = {
        "run_id": "e2e-x",
        "passed": True,
        "checks": [],
        "events": [{"event": f"ConnectError to {TAILNET_URL}/api/chat"}, "at 100.101.102.103"],
    }
    path, written = e2e.write_record(leaky, tmp_path, forbidden)
    text = path.read_text(encoding="utf-8")
    assert "100.101" not in text and e2e.WITHHELD in text
    on_disk = json.loads(text)
    assert on_disk == written
    assert on_disk["passed"] is False and on_disk["ollama_address_withheld"] is True
    assert on_disk["checks"][-1] == {
        "name": "the record held no Ollama address",
        "ok": False,
        "detail": e2e.WITHHELD,
    }
    path, _ = e2e.write_record({"run_id": "e2e-y", "ok": True}, tmp_path, forbidden)
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "run_id": "e2e-y",
        "ok": True,
        "ollama_address_withheld": False,
    }
    # A loopback fake's host is not withheld: only its full URL.
    loop = e2e.OllamaPlan("http://127.0.0.1:5", MODEL, DIGEST, "loopback", 8192, 120.0, 2048, None)
    assert e2e._forbidden(loop) == ["http://127.0.0.1:5"]


def test_run_ids_are_distinct_and_named_for_docs_runs() -> None:
    from datetime import UTC, datetime

    at = datetime(2026, 12, 27, 15, 4, 5, 678_000, tzinfo=UTC)
    first, second = e2e.new_run_id(at), e2e.new_run_id(at)
    assert first.startswith("e2e-20261227-150405-678-") and len(first) == len(second) == 28


def test_the_comparison_scores_against_the_cord_label() -> None:
    from intake_schemas.receipt import Receipt

    truth = Receipt.model_validate(
        {
            "line_items": [{"name": "TEA", "quantity": "1", "unit_price": None, "price": "2.00"}],
            "total": "2.00",
        }
    )
    sample = SimpleNamespace(id="cord-v2-dev-0002", truth=truth)
    same = e2e.compare(sample, truth.model_dump(mode="json"))
    assert same["fully_correct"] and not same["failed"]
    wrong = e2e.compare(sample, {**truth.model_dump(mode="json"), "total": "3.00"})
    assert wrong["fields"]["total"] == "wrong" and not wrong["fully_correct"]
    missing = e2e.compare(sample, None)  # dead or timed out: a failed prediction
    assert missing["failed"] and not missing["fully_correct"]


# -- the fake model -------------------------------------------------------------------------------


def test_the_fake_ollama_passes_the_same_pinning_checks_through_the_real_client() -> None:
    fake = e2e.FakeOllama()
    fake.start()
    try:
        settings = ProviderSettings(
            ollama_url=fake.url, ollama_model=e2e.fd.FAKE_MODEL, gemini_api_key=None
        )
        plan = e2e.plan_ollama(settings, "image", fake=True)
    finally:
        fake.stop()
    assert plan.digest == e2e.FAKE_DIGEST and plan.url_class == "loopback"
    assert plan.model == e2e.fd.FAKE_MODEL


# -- review of the e2e slice: H2, M2, M3, the shared store and the Lows ----------------------------


def test_dead_documents_and_failed_calls_never_pass() -> None:
    """H2: dead counted as final, error runs counted as runs, and the digest check passed over
    no served call. Each now fails on its own."""
    error = _run(outcome="error", model_served=None, model_digest=None)
    record = _record(
        documents=[
            {"sample_id": "s1", "final_state": "dead", "extraction_runs": [error]},
            {"sample_id": "s2", "final_state": "dead", "extraction_runs": [error]},
        ]
    )
    assert set(_failed(e2e.run_checks(record, fake=False))) == {
        "no document went dead",
        "every document got a model reply (model served, outcome valid or invalid)",
        "at least one valid extraction",
        "every model call was served at the pinned digest",
    }

    # Replies, but none valid: not a pass either.
    record = _record()
    for doc in record["documents"]:
        doc["extraction_runs"] = [_run(outcome="invalid")]
    assert _failed(e2e.run_checks(record, fake=False)) == ["at least one valid extraction"]

    # One document with a reply and one with only a refused call.
    record = _record()
    record["documents"][0]["extraction_runs"] = [_run(outcome="refused", model_served=None)]
    assert _failed(e2e.run_checks(record, fake=False)) == [
        "every document got a model reply (model served, outcome valid or invalid)"
    ]


def test_each_run_must_match_the_expected_thinking_prompt_hash_and_schema() -> None:
    """L2."""
    for change in ({"thinking": True}, {"prompt_hash": "other"}, {"schema_version": "receipt-v1"}):
        record = _record()
        record["documents"][1]["extraction_runs"] = [_run(**change)]
        assert _failed(e2e.run_checks(record, fake=False)) == [
            "every extraction run used the expected thinking, prompt hash and schema version"
        ]


def test_a_delivered_document_needs_a_delivered_row_and_a_correctly_signed_webhook() -> None:
    """M2."""
    name = "every delivered document has a delivered delivery row and a signed webhook"
    bad = [
        {"deliveries": [], "webhooks_received": SIGNED},
        {"deliveries": [{"status": "failed"}], "webhooks_received": SIGNED},
        {"deliveries": DELIVERED, "webhooks_received": []},
        {"deliveries": DELIVERED, "webhooks_received": [{**SIGNED[0], "signature_ok": False}]},
        {"deliveries": DELIVERED, "webhooks_received": [{**SIGNED[0], "signature_ok": None}]},
        {"deliveries": DELIVERED, "webhooks_received": [{**SIGNED[0], "answered": 500}]},
    ]
    for change in bad:
        record = _record()
        record["documents"][1].update(change)
        assert _failed(e2e.run_checks(record, fake=False)) == [name], change
    # A needs_review document has no delivery to check.
    record = _record()
    record["documents"][1]["final_state"] = "needs_review"
    assert name not in _failed(e2e.run_checks(record, fake=False))


def test_a_teardown_that_failed_or_left_objects_fails_its_check() -> None:
    name = "teardown completed and left none of the run's objects in the store"
    left = {**CLEANED, "artefacts": {"removed": 3, "left": 1}}
    change: dict[str, Any]
    for change in (
        {"teardown_error": "OSError: x"},
        {"store_cleanup": None},
        {"store_cleanup": {"error": "BlobUnavailableError: 503"}},
        {"store_cleanup": left},
        {"store_cleanup": {}},
    ):
        assert _failed(e2e.run_checks(_record(**change), fake=False)) == [name], change


def test_a_loopback_ollama_is_never_the_real_model_even_without_the_fake_flag() -> None:
    """L3: a stub on loopback (the fake, or any other) can't pass as the first real model call;
    only an Ollama on the tailnet can."""
    record = _record()
    record["provider"]["ollama"]["url_class"] = "loopback"
    [check] = [c for c in e2e.run_checks(record, fake=False) if not c["ok"]]
    assert check["name"] == REAL_MODEL
    assert check["detail"] == {"provider": "ollama", "fake": False, "url_class": "loopback"}
    record["provider"]["ollama"] = None
    assert REAL_MODEL in _failed(e2e.run_checks(record, fake=False))


def test_a_kept_database_says_plainly_that_the_objects_were_kept() -> None:
    """M1: --keep-db keeps the objects with the database; the teardown check fails and says
    so (with the tenant to clean up), never a silent pass."""
    name = "teardown completed and left none of the run's objects in the store"
    [check] = [
        c
        for c in e2e.run_checks(_record(store_cleanup={"skipped": "keep-db"}), fake=False)
        if not c["ok"]
    ]
    assert check["name"] == name
    assert "--keep-db" in check["detail"] and "kept" in check["detail"]
    assert "77777777-7777-4777-8777-777777777777" in check["detail"]


def test_local_paths_are_replaced_in_anything_recorded(tmp_path: Path) -> None:
    """M3: the log folder and the home folder, in either slash and a repr's spelling."""
    home = tmp_path / "Users" / "someone"
    log_dir = home / "AppData" / "Local" / "Temp" / "e2e-x-abc"
    fix = e2e.fd.path_redactor(log_dir, home)
    message = (
        f"RuntimeError: worker extract exited; see {log_dir / 'extract-3.log'}"
        f" or {log_dir.as_posix()}/api-1.log, cache {str(home / 'cache')!r}"
    )
    out = fix(message)
    assert str(home) not in out and home.as_posix() not in out and "someone" not in out
    assert "<log-dir>" in out and "extract-3.log" in out and "~" in out
    record = {"events": [{"error": message}], "paths": [log_dir], "n": 3}
    clean = e2e.fd.scrub(record, fix)
    assert "someone" not in json.dumps(clean) and clean["n"] == 3


class _Store:
    """An in-memory inventory of both buckets, listing in key order as S3 does."""

    def __init__(self, keys: dict[str, list[str]]) -> None:
        self.objects = {b: sorted(k) for b, k in keys.items()}
        self.deleted: list[tuple[str, str]] = []

    async def list_objects(
        self, bucket: str, *, start_after: str | None, limit: int
    ) -> list[SimpleNamespace]:
        keys = [k for k in self.objects[bucket] if start_after is None or k > start_after]
        return [SimpleNamespace(key=k) for k in keys[:limit]]

    async def delete(self, bucket: str, key: str) -> None:
        self.objects[bucket].remove(key)
        self.deleted.append((bucket, key))


async def test_teardown_deletes_only_the_run_tenants_objects() -> None:
    """The run's objects leave the shared store; a neighbour tenant's keys (sorting right after
    the prefix) and the fixed tenants' are never touched, and paging stops at the prefix's end."""
    from uuid import UUID, uuid4

    from intake_api.tenancy import LOCAL_DEV_TENANT_ID, PUBLIC_SAMPLES_TENANT_ID

    tenant = UUID("7" * 8 + "-7777-4777-8777-" + "7" * 12)
    after = UUID("7" * 8 + "-7777-4777-8777-" + "7" * 11 + "8")
    mine = [f"{tenant}/{i:064x}" for i in range(5)]
    others = [f"{after}/{0:064x}", f"{PUBLIC_SAMPLES_TENANT_ID}/{1:064x}", "notes/readme.txt"]
    store = _Store({"uploads": mine[:3] + others, "artefacts": mine[3:] + others})
    out = await e2e.fd.delete_tenant_objects(store, tenant, page=2)
    assert out == {"uploads": {"removed": 3, "left": 0}, "artefacts": {"removed": 2, "left": 0}}
    assert {k for _, k in store.deleted} == set(mine)
    assert all(set(others) <= set(keys) for keys in store.objects.values())
    # Nothing of its own: nothing deleted.
    assert (await e2e.fd.delete_tenant_objects(store, uuid4()))["uploads"]["removed"] == 0
    for fixed in (PUBLIC_SAMPLES_TENANT_ID, LOCAL_DEV_TENANT_ID):
        with pytest.raises(ValueError, match="fixed tenants"):
            await e2e.fd.delete_tenant_objects(store, fixed)


def test_the_maintenance_worker_of_the_drill_and_the_slice_runs_with_the_sweep_off() -> None:
    """H1 (b): neither script's maintenance worker may sweep the shared store."""
    drill = SimpleNamespace(receiver=SimpleNamespace(port=1), fake=SimpleNamespace(url="u"))
    assert e2e.fd.Drill.stage_env(drill, "maintenance", 1) == {"INTAKE_ORPHAN_SWEEP": "off"}
    slice_ = SimpleNamespace(provider="ollama", mode="image", plan=None, **vars(drill))
    assert e2e.Slice.stage_env(slice_, "maintenance", 1) == {"INTAKE_ORPHAN_SWEEP": "off"}
    assert e2e.Slice.stage_env(slice_, "validate", 1) == {}


def test_the_upload_type_comes_from_the_bytes_then_the_extension(tmp_path: Path) -> None:
    """L4."""
    assert e2e.content_type(tmp_path / "a.png", b"\xff\xd8\xff\xe0rest") == "image/jpeg"
    assert e2e.content_type(tmp_path / "a.jpg", b"\x89PNG\r\n\x1a\nrest") == "image/png"
    assert e2e.content_type(tmp_path / "a.jpg", b"??") == "image/jpeg"
    assert e2e.content_type(tmp_path / "a", b"??") == "application/octet-stream"


# -- main, with the stack stood in for ---------------------------------------------------------


class _StubSlice:
    """Stands in for `Slice` in `main`: no database, process or container. Every model call
    fails (no reply), so each document goes dead, as when the provider is down."""

    teardown_raises: BaseException | None = None
    leak: str | None = None

    def __init__(self, scratch: str, log_dir: Path, run_id: str, **kwargs: Any) -> None:
        self.log_dir, self.plan = log_dir, kwargs.get("plan")
        self.tenant_id = "77777777-7777-4777-8777-777777777777"
        self.events: list[dict[str, Any]] = []
        self.container_image = "sha256:img"
        self.store_cleanup: dict[str, Any] | None = None
        self.database_dropped = False
        self.receiver = SimpleNamespace(start=lambda: None)
        self.n = 0

    def note(self, message: str, **extra: Any) -> None:
        self.events.append({"event": message, **extra})

    def setup_database(self) -> None: ...

    def sql(self, query: str, params: Any = ()) -> list[tuple[Any, ...]]:
        return [("17.0",)]

    def start_api(self) -> None: ...

    def register_webhook(self) -> None: ...

    def start_parse_driver(self) -> None: ...

    def start_worker(self, stage: str) -> None:
        if self.leak:
            self.note("worker started", detail=self.leak)

    def upload_sample(self, sample: Any) -> tuple[str, dict[str, Any]]:
        self.n += 1
        return f"doc-{self.n}", {"upload_status": 201}

    def api_doc(self, doc_id: str) -> dict[str, Any]:
        return {"position": "parsed", "stage_status": "dead"}

    def document_record(self, sample: Any, doc_id: str, waited: Any) -> dict[str, Any]:
        if doc_id == "doc-2":
            raise RuntimeError(f"result unreadable; see {self.log_dir / 'api-0.log'}")
        from intake_api.extract import prompt_hash
        from intake_schemas.receipt import SCHEMA_VERSION

        failed = _run(
            outcome="error",
            model_served=None,
            model_digest=None,
            input_mode="image",
            prompt_hash=prompt_hash("image"),
            schema_version=SCHEMA_VERSION,
            error_class="ProviderUnavailableError",
        )
        return {"extraction_runs": [failed], "deliveries": [], "webhooks_received": []}

    def teardown(self, keep_db: bool) -> None:
        self.store_cleanup = CLEANED
        self.database_dropped = True
        if self.teardown_raises is not None:
            raise self.teardown_raises


def _main(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stub: type[_StubSlice],
    extra: Sequence[str] = (),
) -> tuple[int, dict[str, Any]]:
    from intake_schemas.receipt import Receipt

    plan = e2e.OllamaPlan(TAILNET_URL, MODEL, DIGEST, "tailnet", 8192, 120.0, 2048, "probe-x")
    truth = Receipt.model_validate({"line_items": [], "total": "1.00"})
    samples = [
        SimpleNamespace(id=f"cord-v2-dev-000{i}", truth=truth, image_path=tmp_path / f"{i}.png")
        for i in (1, 2)
    ]
    services = {
        s: {"state": "running", "health": "healthy", "image": "i"} for s in e2e.REQUIRED_SERVICES
    }
    dataset = {"dataset_revision": "0123456789", "overlay_version": "v0", "labels_audited": False}
    monkeypatch.setattr(e2e, "preflight", lambda args, fake: (services, samples, dataset, plan))
    clean = ("abc1234", False, e2e.tree_state.tree_state(""))
    monkeypatch.setattr(e2e, "git_snapshot", lambda: clean)
    monkeypatch.setattr(e2e, "Slice", stub)
    out = tmp_path / "out"
    code = e2e.main(["--out-dir", str(out), "--log-dir", str(tmp_path / "logs"), *extra])
    [path] = out.iterdir()
    return code, json.loads(path.read_text(encoding="utf-8"))


def test_a_run_whose_every_model_call_failed_is_recorded_and_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """H2, through main: preflight passes, every chat fails, every document goes dead. The
    record is written (exit 1) and does not pass; one document's record failing (L3) leaves the
    other's, and its error names the log file without the folder (M3)."""
    code, record = _main(monkeypatch, tmp_path, _StubSlice)
    assert code == 1 and record["passed"] is False
    failed = set(_failed(record["checks"]))
    assert {
        "no document went dead",
        "every document got a model reply (model served, outcome valid or invalid)",
        "at least one valid extraction",
        "every model call was served at the pinned digest",
    } <= failed
    assert "clean tree" not in failed and REAL_MODEL not in failed
    assert record["delivery_exercised"] is False and e2e.NOT_DELIVERED in record["not_covered"]
    first, second = record["documents"]
    assert first["final_state"] == "dead" and first["extraction_runs"][0]["outcome"] == "error"
    assert second["final_state"] == "dead" and "api-0.log" in second["error"]
    assert str(tmp_path) not in json.dumps(record) and "<log-dir>" in second["error"]
    assert record["store_cleanup"] == CLEANED and record["teardown_error"] is None


def test_a_teardown_that_raises_still_writes_the_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """L6, and L1 through main: the address in an event is withheld and flagged."""

    class Stub(_StubSlice):
        teardown_raises = OSError("docker gone")
        leak = TAILNET_URL

    code, record = _main(monkeypatch, tmp_path, Stub)
    assert code == 1 and record["teardown_error"] == "OSError: docker gone"
    assert "teardown completed and left none of the run's objects in the store" in _failed(
        record["checks"]
    )
    assert record["ollama_address_withheld"] is True
    assert "100.101" not in json.dumps(record)


def test_an_unexpected_preflight_error_stops_the_fake_and_exits_2_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """L5."""
    stopped: list[bool] = []

    class Fake:
        def stop(self) -> None:
            stopped.append(True)

    def boom(args: Any, fake: Any) -> Any:
        raise KeyError(f"{tmp_path} {TAILNET_URL}")

    monkeypatch.setattr(e2e, "FakeOllama", Fake)
    monkeypatch.setattr(e2e, "preflight", boom)
    assert e2e.main(["--fake-model", "--out-dir", str(tmp_path / "out")]) == 2
    err = capsys.readouterr().err
    assert "preflight failed (KeyError)" in err and "Traceback" not in err
    assert "100.101" not in err and str(tmp_path) not in err
    assert stopped == [True] and not (tmp_path / "out").exists()


def test_ctrl_c_during_the_run_still_cleans_up_and_writes_a_failed_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """L4: a KeyboardInterrupt while waiting runs the teardown and writes the record, marked
    interrupted, which does not pass."""
    torn_down: list[bool] = []

    class Stub(_StubSlice):
        def api_doc(self, doc_id: str) -> dict[str, Any]:
            raise KeyboardInterrupt

        def teardown(self, keep_db: bool) -> None:
            torn_down.append(keep_db)
            super().teardown(keep_db)

    code, record = _main(monkeypatch, tmp_path, Stub)
    assert code == 1 and record["passed"] is False and record["interrupted"] is True
    assert record["setup_error"] == "interrupted (KeyboardInterrupt)"
    assert torn_down == [False] and record["config"]["database_dropped"] is True
    assert "no setup error" in _failed(record["checks"])


def test_the_console_never_shows_the_ollama_address(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """L4: an event holding the address is withheld on the console too (the record flags it)."""
    plan = e2e.OllamaPlan(TAILNET_URL, MODEL, DIGEST, "tailnet", 8192, 120.0, 2048, "probe-x")
    run = e2e.Slice.__new__(e2e.Slice)
    run.events, run.plan = [], plan
    run.note("chat failed", error=f"ConnectError: {TAILNET_URL}/api/chat refused")
    out = capsys.readouterr().out
    assert "100.101" not in out and e2e.WITHHELD in out
    assert TAILNET_URL in json.dumps(run.events)  # kept for write_record to withhold and flag


def test_a_fake_model_record_never_goes_to_docs_runs(tmp_path: Path) -> None:
    """L4: the fake's record defaults to a temp folder, and docs/runs is refused for it."""
    with pytest.raises(SystemExit):
        e2e._parse_args(["--fake-model", "--out-dir", str(e2e.RUNS)])
    with pytest.raises(SystemExit):
        e2e._parse_args(["--fake-model", "--out-dir", str(e2e.RUNS / "sub")])
    fake = e2e._parse_args(["--fake-model"])
    assert not fake.out_dir.resolve().is_relative_to(e2e.RUNS.resolve())
    fake.out_dir.rmdir()  # the empty temp folder it made
    assert e2e._parse_args([]).out_dir == e2e.RUNS
    assert e2e._parse_args(["--out-dir", str(tmp_path)]).out_dir == tmp_path


def test_keep_db_prints_the_tenant_to_clean_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """M1: the kept tenant's ID is printed for a cleanup by hand."""

    class Stub(_StubSlice):
        def teardown(self, keep_db: bool) -> None:
            assert keep_db
            self.store_cleanup = {"skipped": "keep-db"}

    code, record = _main(monkeypatch, tmp_path, Stub, ["--keep-db"])
    assert code == 1 and record["store_cleanup"] == {"skipped": "keep-db"}
    assert record["config"]["database_dropped"] is False
    out = capsys.readouterr().out
    assert "kept: database intake_e2e and the store objects of tenant 7777" in out


# -- the drill's teardown (shared by the slice) ---------------------------------------------------


def _teardown_drill(calls: list[str], fail: set[str]) -> Any:
    """A `fault_drill.Drill` with every teardown step stood in for, recording its calls."""
    from uuid import UUID

    drill = e2e.fd.Drill.__new__(e2e.fd.Drill)

    def act(name: str) -> Any:
        def run() -> None:
            calls.append(name)
            if name in fail:
                raise OSError(f"{name} broke")

        return run

    drill.events, drill.procs, drill._http, drill._admin = [], {}, None, None
    drill.tenant_id = UUID("77777777-7777-4777-8777-777777777777")
    drill.store_cleanup, drill.database_dropped = None, False
    drill.sampler = SimpleNamespace(stop=act("sampler"))
    drill.procs = {"extract": SimpleNamespace(kill=act("extract"))}
    drill.fake = SimpleNamespace(release=act("release"), stop=act("fake"))
    drill.receiver = SimpleNamespace(stop=act("receiver"))
    drill.save_parse_driver_log = act("log")
    drill.remove_container = act("container")
    drill.remove_store_objects = act("store")
    drill.drop_database = act("drop")
    return drill


def test_one_failing_teardown_step_never_skips_the_store_cleanup_or_the_drop() -> None:
    """L2: every step runs; the failures are named together at the end."""
    calls: list[str] = []
    drill = _teardown_drill(calls, fail={"extract", "container"})
    with pytest.raises(e2e.fd.TeardownError, match=r"stop extract: OSError.*remove container"):
        drill.teardown(keep_db=False)
    assert calls == [
        "sampler", "extract", "log", "container", "release", "fake", "receiver", "store", "drop"
    ]  # fmt: skip
    assert drill.database_dropped is True


def test_a_failed_drop_is_recorded_as_not_dropped() -> None:
    calls: list[str] = []
    drill = _teardown_drill(calls, fail={"drop"})
    with pytest.raises(e2e.fd.TeardownError, match="drop database"):
        drill.teardown(keep_db=False)
    assert drill.database_dropped is False and "store" in calls


def test_keep_db_keeps_the_store_objects_with_the_database(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """M1: the kept database's rows point at the run's objects, so they are kept too, said so in
    `store_cleanup`, and the tenant is printed."""
    calls: list[str] = []
    drill = _teardown_drill(calls, fail=set())
    drill.teardown(keep_db=True)
    assert "store" not in calls and "drop" not in calls
    assert drill.store_cleanup == {"skipped": "keep-db"} and drill.database_dropped is False
    assert "77777777-7777-4777-8777-777777777777" in capsys.readouterr().out
