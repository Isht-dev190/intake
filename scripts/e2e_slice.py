"""End-to-end slice (roadmap 1.5 and 1.7): CORD v2 dev receipts through the real pipeline, with
a real model call, recorded as `docs/runs/e2e-<ts>-<hex>.json`.

    cd apps/api
    uv run --no-sync python ../../scripts/e2e_slice.py                # Ollama, default mode, 3 docs
    uv run --no-sync python ../../scripts/e2e_slice.py --fake-model   # no model: a fake Ollama

Without `--mode` the extract worker is started with no `INTAKE_EXTRACT_MODE`, so the slice runs the
pipeline's own default for the provider (`intake_api.extract.default_input_mode`; follow-up 984).

What it does (runbook: docs/runbooks/e2e-slice.md):

- Refuses before starting anything (exit 2, no record) when: the Compose `db`, `objects`, `s3`
  or `parser` service is not running and healthy; Gemini is asked for without `--allow-gemini`;
  the Ollama URL is not a Tailscale or loopback address (`intake_evals.adapters.check_ollama_url`)
  or names no pinned model; `/api/tags` gives no full digest for the model (or not the one
  `--expect-digest` names); an image or hybrid run has no passing image-use check for that digest
  (ADR 0014, `intake_evals.image_check.find_pass`); or a sample's bytes are not the committed
  CORD v2 image (`evals/data/cord-v2/images-sha256.json`).
- Builds a scratch database (default `intake_e2e`, never the dev database) and one tenant, starts
  the API (acting for that tenant through `INTAKE_DEV_TENANT_ID`, the dev-tenant path), the
  extract, validate and deliver workers as host processes and a one-off `parse-driver` container,
  with the stack helpers of `scripts/fault_drill.py`. No maintenance worker (and its stage
  environment, like the drill's, sets `INTAKE_ORPHAN_SWEEP=off`): the object store is shared
  with the dev database, and the sweep judges keys by one database's rows.
- Uploads the first N samples of the eval's dev selection sample (`adapters.dev_sample`) with
  `POST /documents` and an `Idempotency-Key`, waits for each to reach `delivered`,
  `needs_review`, `rejected` or `dead`, then reads `GET /documents/{id}` and its `/result`
  through the API and its stage runs, extraction runs, parse producer and deliveries from the
  scratch database.
- Writes the record: commit and dirty flag (`tree_dirty`, the old meaning: any change, untracked
  files included) beside `working_tree` (`intake_evals.tree_state`, follow-up 523: tracked
  changes and untracked paths apart, only untracked records under docs/runs/ and docs/incidents/
  named, a git failure unknown), stack versions, provider, model, digest, per
  document the final state, stage timings, the extraction runs (model requested and served,
  digest, prompt hash, tokens, latency, cost), the validation verdict, the deliveries and the
  webhooks received (signature checked) and a per-field comparison with the CORD label
  (`intake_evals.metrics`, metric-v1). An end-to-end smoke, not an eval result: N documents,
  one repeat, labels unaudited. It passes only if the model was Ollama on the tailnet (never a
  loopback stand-in), every document got a model reply (`valid` or `invalid`, served at the
  pinned digest), at least one was `valid`, none went `dead`, and every `delivered` document
  has a delivered delivery row and a correctly signed webhook.
- Stops every process it started, removes the container, deletes the run tenant's objects from
  the shared object store and drops the scratch database, each step even if an earlier one
  failed; the record is written even if that cleanup fails (`teardown_error`) or Ctrl+C stopped
  the run (`interrupted`). `--keep-db` keeps the objects with the database (and never passes).
  No local path is recorded (the log and home folders are replaced), and any trace of the
  Ollama address is withheld and flagged (and withheld on the console).
- A `--fake-model` record goes to a temp folder by default, never to docs/runs.

The Ollama URL is never printed or recorded: only its class (`tailnet` or `loopback`).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import mimetypes
import re
import secrets
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))  # fault_drill, a sibling script

import fault_drill as fd

from intake_evals import tree_state

RECORD_FORMAT: Final = "e2e-slice-v1"
RUN_PREFIX: Final = "e2e-"
KIND: Final = "end-to-end smoke, not an eval result"
DEFAULT_SCRATCH: Final = "intake_e2e"
DEFAULT_DOCUMENTS: Final = 3
DEFAULT_TIMEOUT_S: Final = 1200.0  # a first value: N photos through OCR and a local 9B model
POLL_S: Final = 2.0
REQUIRED_SERVICES: Final = ("db", "objects", "s3", "parser")
FINAL_POSITIONS: Final = frozenset({"delivered", "needs_review", "rejected"})
# An extraction run in which the model answered (a parsed reply, valid or not); `error` and
# `refused` runs never reached a reply.
REPLY_OUTCOMES: Final = frozenset({"valid", "invalid"})
WITHHELD: Final = "<withheld>"
GEMINI_MODEL: Final = "gemini-3.6-flash"  # as the eval's Gemini configurations pin it
# The fake's digest: 64 hex like a real `/api/tags` one, so the same pinning checks run on it.
FAKE_DIGEST: Final = "e2e0" * 16
_FULL_DIGEST: Final = re.compile(r"(?:sha256:)?[0-9a-f]{64}")
RUNS: Final = fd.REPO / "docs" / "runs"

Mode = Literal["text", "image", "hybrid"]


class Refused(Exception):
    """Nothing was started, nothing is recorded (exit 2). The message never holds the URL."""


# -- checks before anything starts -------------------------------------------------------------


def git_snapshot(repo: Path = fd.REPO) -> tuple[str, bool, dict[str, Any]]:
    """(short commit, old dirty flag, `tree_state` block) from one `git status` call: the flag
    keeps its old meaning (any change, untracked files included; dirty when git fails), the
    block keeps tracked changes and untracked paths apart (follow-up 523)."""
    commit = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    tree = tree_state.working_tree(repo)
    return commit, tree_state.legacy_dirty(tree), tree


def git_state(repo: Path = fd.REPO) -> tuple[str, bool]:
    """(short commit, tree dirty), as the fault drill records them (the old flag)."""
    commit, dirty, _ = git_snapshot(repo)
    return commit, dirty


def tree_clean(record: Mapping[str, Any]) -> bool:
    """The "clean tree" check: a verified `working_tree` with no tracked change and no untracked
    path that is not a record (`tree_state.is_record`; an earlier run's record is not a code
    change); a record without one, or with git unanswered, falls back to the old `tree_dirty`."""
    found = record.get("working_tree")
    if isinstance(found, Mapping) and found.get("verified") is True:
        return tree_state.is_clean(found)
    return not record["tree_dirty"]


def compose_services(lines: str) -> dict[str, dict[str, str]]:
    """`docker compose ps --format json` (one object per line) as service -> state, health,
    image."""
    services: dict[str, dict[str, str]] = {}
    for line in lines.splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        services[str(row.get("Service"))] = {
            "state": str(row.get("State", "")),
            "health": str(row.get("Health", "")),
            "image": str(row.get("Image", "")),
        }
    return services


def check_stack(services: Mapping[str, Mapping[str, str]]) -> None:
    """Every required service running, and healthy where it has a healthcheck."""
    problems = []
    for name in REQUIRED_SERVICES:
        s = services.get(name)
        if s is None:
            problems.append(f"{name}: not running")
        elif s["state"] != "running" or s["health"] not in ("", "healthy"):
            problems.append(f"{name}: {s['state']} {s['health']}".strip())
    if problems:
        raise Refused("the Compose stack is not up: " + "; ".join(problems))


def check_provider(provider: str, allow_gemini: bool) -> None:
    if provider == "gemini" and not allow_gemini:
        raise Refused(
            "Gemini is not used by the e2e slice (its free tier allows human review, ADR 0004,"
            " and its quota is kept for Eval 0); --allow-gemini overrides"
        )
    if provider not in ("ollama", "gemini"):
        raise Refused(f"unknown provider {provider!r}")


@dataclass(frozen=True)
class OllamaPlan:
    """What the extract worker will be given and the record keeps. `url` is never recorded."""

    url: str = field(repr=False)
    model: str
    digest: str  # 64 hex, no `sha256:` prefix (as `/api/tags` gives it)
    url_class: str
    num_ctx: int
    timeout_s: float
    max_output_tokens: int
    image_check_run: str | None

    def worker_env(self) -> dict[str, str]:
        return {
            "INTAKE_OLLAMA_URL": self.url,
            "INTAKE_OLLAMA_MODEL": self.model,
            "INTAKE_OLLAMA_NUM_CTX": str(self.num_ctx),
            "INTAKE_OLLAMA_TIMEOUT_S": str(self.timeout_s),
            "INTAKE_OLLAMA_MAX_OUTPUT_TOKENS": str(self.max_output_tokens),
        }

    def as_json(self) -> dict[str, Any]:
        return {
            "model_requested": self.model,
            "model_digest_pinned": self.digest,
            "url_class": self.url_class,
            "num_ctx": self.num_ctx,
            "timeout_s": self.timeout_s,
            "max_output_tokens": self.max_output_tokens,
            "image_check_run": self.image_check_run,
        }


def plan_ollama(
    settings: Any,
    mode: Mode,
    *,
    fake: bool,
    expect_digest: str | None = None,
    image_checks: Path | None = None,
    digest_of: Callable[[Any], str | None] | None = None,
) -> OllamaPlan:
    """The eval adapters' checks (`ModelExtractor._pinned_digest`), on the settings the extract
    worker would load: a Tailscale or loopback URL, a pinned model, a full digest from
    `/api/tags`, and for image and hybrid a passing image-use check at that digest (not for the
    fake, which reads no image)."""
    from intake_api.providers import OllamaProvider, load_providers
    from intake_evals import image_check
    from intake_evals.adapters import OllamaUrlRefused, check_ollama_url, host_class
    from intake_evals.harness import RUNS_DIR

    try:
        check_ollama_url(settings.ollama_url)
    except OllamaUrlRefused as exc:
        raise Refused(str(exc)) from None
    if not settings.ollama_model:
        raise Refused("INTAKE_OLLAMA_MODEL is not set")
    providers = load_providers(settings.model_copy(update={"gemini_api_key": None}))
    provider = next(p for p in providers if isinstance(p, OllamaProvider))
    found = (digest_of or _tags_digest)(provider)
    if found is None or not _FULL_DIGEST.fullmatch(found):
        raise Refused(
            f"no full digest for {settings.ollama_model} in /api/tags (not pulled, or Ollama"
            " unreachable): the model can't be pinned"
        )
    digest = found.removeprefix("sha256:")
    if expect_digest is not None and expect_digest.removeprefix("sha256:") != digest:
        raise Refused(f"{settings.ollama_model} is served at digest {digest}, not the expected one")
    check_run = None
    if mode in ("image", "hybrid") and not fake:
        check_run = image_check.find_pass(settings.ollama_model, digest, image_checks or RUNS_DIR)
        if check_run is None:
            raise Refused(
                f"no passing image-use check recorded for {settings.ollama_model} at digest"
                f" {digest} (ADR 0014): run `python -m intake_evals.image_check` first"
            )
    return OllamaPlan(
        url=settings.ollama_url,
        model=settings.ollama_model,
        digest=digest,
        url_class=host_class(settings.ollama_url),
        num_ctx=settings.ollama_num_ctx,
        timeout_s=settings.ollama_timeout_s,
        max_output_tokens=settings.ollama_max_output_tokens,
        image_check_run=check_run,
    )


def _tags_digest(provider: Any) -> str | None:
    result: str | None = asyncio.run(provider.model_digest(10.0))
    return result


def pick_samples(n: int) -> tuple[list[Any], dict[str, Any]]:
    """The first `n` of the eval's dev selection sample, each checked against the committed
    sha256 of its CORD v2 image: only the public dataset's own bytes are uploaded."""
    from intake_evals.adapters import dev_sample, load_public_image_hashes

    sample_set = dev_sample()
    if not 1 <= n <= len(sample_set):
        raise Refused(f"--documents must be 1 to {len(sample_set)}")
    known = load_public_image_hashes()
    chosen = list(sample_set.samples[:n])
    for sample in chosen:
        if known.get(sample.id) != hashlib.sha256(sample.image_path.read_bytes()).hexdigest():
            raise Refused(f"{sample.id}: the image is not the committed CORD v2 file")
    return chosen, dict(sample_set.run_fields)


# -- waiting ------------------------------------------------------------------------------------


def final_state(doc: Mapping[str, Any]) -> str | None:
    """`dead`, or a final position; None while the document is still in the pipeline."""
    if doc.get("stage_status") == "dead":
        return "dead"
    position = doc.get("position")
    return str(position) if position in FINAL_POSITIONS else None


def wait_final(
    read: Callable[[str], Mapping[str, Any] | None],
    ids: Sequence[str],
    timeout_s: float,
    *,
    poll_s: float = POLL_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, dict[str, Any]]:
    """Polls each document until it is final or `timeout_s` has passed. Per document: its final
    state (None if it timed out), seconds from the first poll to it, whether it timed out, and
    the last position and stage status read."""
    start = clock()
    out: dict[str, dict[str, Any]] = {
        i: {"final_state": None, "final_after_s": None, "timed_out": False, "last": None}
        for i in ids
    }
    pending = set(ids)
    while True:
        for doc_id in sorted(pending):
            doc = read(doc_id)
            if doc is None:
                continue
            out[doc_id]["last"] = {k: doc.get(k) for k in ("position", "stage_status")}
            state = final_state(doc)
            if state is not None:
                out[doc_id].update(final_state=state, final_after_s=round(clock() - start, 1))
                pending.discard(doc_id)
        if not pending:
            return out
        if clock() - start >= timeout_s:
            for doc_id in pending:
                out[doc_id]["timed_out"] = True
            return out
        sleep(poll_s)


# -- scoring and the record ---------------------------------------------------------------------


def compare(sample: Any, output: Mapping[str, Any] | None) -> dict[str, Any]:
    """metric-v1 per-field statuses of one extraction against the CORD label; no extraction (a
    dead or timed-out document) scores as a failed prediction."""
    from intake_evals.metrics import score_document
    from intake_schemas.receipt import Receipt

    predicted = None if output is None else Receipt.model_validate(output)
    return score_document(sample.id, sample.truth, predicted).to_json()


def run_checks(record: Mapping[str, Any], fake: bool) -> list[dict[str, Any]]:
    """What a passing smoke shows. A fake model or a dirty tree never passes: neither is the
    first real model call 1.5 waits for."""
    docs = record["documents"]
    pinned = (record["provider"].get("ollama") or {}).get("model_digest_pinned")
    runs = [r for d in docs for r in d.get("extraction_runs", [])]
    served = [r for r in runs if r.get("model_served") is not None]
    expected = {k: record.get(k) for k in ("thinking", "prompt_hash", "schema_version")}
    delivered = [d for d in docs if d.get("final_state") == "delivered"]

    def replied(doc: Mapping[str, Any]) -> bool:
        return any(
            r.get("model_served") is not None and r.get("outcome") in REPLY_OUTCOMES
            for r in doc.get("extraction_runs", [])
        )

    def delivered_signed(doc: Mapping[str, Any]) -> bool:
        rows = doc.get("deliveries") or []
        hooks = doc.get("webhooks_received") or []
        return any(r.get("status") == "delivered" for r in rows) and any(
            200 <= int(w.get("answered") or 0) < 300 and w.get("signature_ok") is True
            for w in hooks
        )

    def check(name: str, ok: bool, detail: Any = None) -> dict[str, Any]:
        return {"name": name, "ok": bool(ok), "detail": detail}

    # A real model is Ollama on the tailnet (the GPU machine) or Gemini: a loopback Ollama may be
    # a stand-in (the fake, or any local stub), so it never passes this check (review L3).
    url_class = (record["provider"].get("ollama") or {}).get("url_class")
    provider_name = record["provider"]["name"]
    real_model = not fake and (
        url_class == "tailnet" if provider_name == "ollama" else provider_name == "gemini"
    )
    cleanup = record.get("store_cleanup")
    kept = isinstance(cleanup, Mapping) and cleanup.get("skipped") == "keep-db"

    def teardown_detail() -> Any:
        if record.get("teardown_error"):
            return record["teardown_error"]
        if kept:  # said plainly, never a silent pass (review M1)
            return (
                "--keep-db: the scratch database and the run tenant's objects were kept in the"
                f" store (tenant {(record.get('config') or {}).get('tenant_id')}); remove by hand"
            )
        return cleanup

    return [
        check("clean tree", tree_clean(record), record["commit"]),
        check(
            "a real model on the tailnet, not the fake or a loopback stand-in",
            real_model,
            {"provider": provider_name, "fake": fake, "url_class": url_class},
        ),
        check("no setup error", record["setup_error"] is None, record["setup_error"]),
        check(
            "every document uploaded and reached a final state",
            bool(docs) and all(d.get("final_state") for d in docs),
            {d["sample_id"]: d.get("final_state") or d.get("error") for d in docs},
        ),
        check(
            "no document timed out",
            not any(d.get("timed_out") for d in docs),
            [d["sample_id"] for d in docs if d.get("timed_out")],
        ),
        check(
            "every document has an extraction run",
            bool(docs) and all(d.get("extraction_runs") for d in docs),
        ),
        check(
            "every extraction run used the requested provider and mode",
            bool(runs)
            and all(
                r["provider"] == record["provider"]["name"]
                and r["input_mode"] == record["extract_mode"]
                for r in runs
            ),
            sorted({(r["provider"], r["input_mode"]) for r in runs}),
        ),
        check(
            "no document went dead",
            not any(d.get("final_state") == "dead" for d in docs),
            [d["sample_id"] for d in docs if d.get("final_state") == "dead"],
        ),
        check(
            "every document got a model reply (model served, outcome valid or invalid)",
            bool(docs) and all(replied(d) for d in docs),
            {
                d["sample_id"]: [r.get("outcome") for r in d.get("extraction_runs", [])]
                for d in docs
            },
        ),
        check(
            "at least one valid extraction",
            any(r.get("outcome") == "valid" for r in runs),
            Counter(str(r.get("outcome")) for r in runs),
        ),
        check(
            "every model call was served at the pinned digest",
            pinned is not None
            and bool(served)
            and all(
                (r.get("model_digest") or "").removeprefix("sha256:") == pinned for r in served
            ),
            sorted({str(r.get("model_digest")) for r in served}),
        ),
        check(
            "every extraction run used the expected thinking, prompt hash and schema version",
            bool(runs) and all(all(r.get(k) == v for k, v in expected.items()) for r in runs),
            sorted({tuple(str(r.get(k)) for k in expected) for r in runs}),
        ),
        check(
            "every delivered document has a delivered delivery row and a signed webhook",
            all(delivered_signed(d) for d in delivered),
            {d["sample_id"]: delivered_signed(d) for d in delivered},
        ),
        check(
            "teardown completed and left none of the run's objects in the store",
            record.get("teardown_error") is None
            and not kept
            and isinstance(cleanup, Mapping)
            and bool(cleanup)
            and all(isinstance(b, Mapping) and b.get("left") == 0 for b in cleanup.values()),
            teardown_detail(),
        ),
    ]


def withhold(record: Mapping[str, Any], forbidden: Sequence[str]) -> tuple[dict[str, Any], bool]:
    """The record with every forbidden text (the Ollama URL and host) replaced by `WITHHELD`
    in every string, and whether any was found."""
    items = sorted({f for f in forbidden if f}, key=len, reverse=True)
    found = False

    def fix(text: str) -> str:
        nonlocal found
        for item in items:
            if item in text:
                found = True
                text = text.replace(item, WITHHELD)
        return text

    clean: dict[str, Any] = fd.scrub(record, fix)
    return clean, found


def write_record(
    record: Mapping[str, Any], out_dir: Path, forbidden: Sequence[str] = ()
) -> tuple[Path, dict[str, Any]]:
    """Writes `<run_id>.json` and returns it with the record as written. Any forbidden text
    (the Ollama URL and host) is withheld first, and such a record is flagged: a failed check,
    `ollama_address_withheld` true, `passed` false (review of the e2e slice, L1)."""
    clean, found = withhold(record, forbidden)
    clean["ollama_address_withheld"] = found
    if found:
        clean["checks"] = [
            *clean.get("checks", []),
            {"name": "the record held no Ollama address", "ok": False, "detail": WITHHELD},
        ]
        clean["passed"] = False
    text = json.dumps(clean, indent=2, default=str, ensure_ascii=False) + "\n"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{clean['run_id']}.json"
    path.write_text(text, encoding="utf-8", newline="\n")
    return path, clean


def new_run_id(started: datetime) -> str:
    ms = started.microsecond // 1000
    return f"{RUN_PREFIX}{started:%Y%m%d-%H%M%S}-{ms:03d}-{secrets.token_hex(2)}"


NOT_COVERED: Final = (
    "Not an eval: N documents, one repeat, no spread; labels unaudited (CORD v2 overlay v0). "
    "The per-field comparison says how this run went, not how accurate the pipeline is.",
    "Image and hybrid modes here send the parser's page image (the parse stage's `page_image` "
    "artefact), not the CORD PNG as stored, which is what the eval's file-mode adapters send.",
    "No maintenance worker: no stalled-job recovery or sweeper during the run, and no orphan "
    "sweep (it would judge the shared object store by this scratch database's rows).",
    "No review action: a `needs_review` document is final here; the review queue is not used.",
    "The webhook receiver is this script's, on loopback; no third-party delivery.",
    "The parse-driver and parser images' revision labels are recorded beside their image IDs and "
    "compared with the commit (`stack.parse_driver_image_revision`, "
    "`stack.parser_image_revision`); a mismatch is marked, never a failed check. Only the label "
    "is compared: an image built with a wrong INTAKE_GIT_REVISION is not detected.",
)
NOT_DELIVERED: Final = (
    "No document reached `delivered`: deliver and the signed webhook were not exercised in this "
    "run (`delivery_exercised` false)."
)


# -- the run --------------------------------------------------------------------------------------


class FakeOllama(fd.FakeOllama):
    """The fault drill's fake, with a 64-hex digest so the pinning checks run on it too. Its
    fixed reply is the drill receipt: not grounded in a CORD photo, so validate flags it."""

    def tags_body(self) -> bytes:
        tag = {"name": self.model, "model": self.model, "digest": FAKE_DIGEST}
        return json.dumps({"models": [tag]}).encode()


# The extraction run columns the record keeps (no `output`: the result's copy is recorded once).
EXTRACTION_COLUMNS: Final = (
    "provider",
    "model_requested",
    "model_served",
    "model_digest",
    "input_mode",
    "thinking",
    "prompt_hash",
    "schema_version",
    "pipeline_version",
    "context_tokens",
    "max_output_tokens",
    "finish_reason",
    "input_truncated",
    "outcome",
    "repair_attempts",
    "error_class",
    "input_tokens",
    "output_tokens",
    "latency_ms",
    "cost_usd",
    "created_at",
)
_EXTRACTION_RUNS: Final = (
    "SELECT provider, model_requested, model_served, model_digest, input_mode, thinking,"
    " prompt_hash, schema_version, pipeline_version, context_tokens, max_output_tokens,"
    " finish_reason, input_truncated, outcome, repair_attempts, error_class, input_tokens,"
    " output_tokens, latency_ms, cost_usd::text, created_at"
    " FROM extraction_runs WHERE document_id = %s ORDER BY created_at"
)


class Slice(fd.Drill):
    def __init__(
        self,
        scratch: str,
        log_dir: Path,
        run_id: str,
        *,
        mode: Mode,
        mode_is_default: bool = False,
        provider: str,
        pipeline_version: str,
        plan: OllamaPlan | None = None,
        fake: FakeOllama | None = None,
    ) -> None:
        super().__init__(scratch, log_dir, run_id)
        self.fake = fake or FakeOllama()  # an unstarted one is only stopped at teardown
        self.tenant_name = "End-to-end slice"
        self.tenant_slug = f"e2e-{self.tenant_id.hex[:8]}"
        self.mode = mode
        self.mode_is_default = mode_is_default
        self.provider = provider
        self.pipeline_version = pipeline_version
        self.plan = plan

    def note(self, message: str, **extra: Any) -> None:
        """Kept as given in `events` (withheld and flagged when the record is written); the
        console line has the Ollama address withheld already (review L4)."""
        self.events.append({"at": datetime.now(UTC).isoformat(), "event": message, **extra})
        line = f"[e2e] {message}" + (f" {extra}" if extra else "")
        print(withhold({"line": line}, _forbidden(self.plan))[0]["line"], flush=True)

    def _env(self, role: str, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        env = super()._env(role, extra)
        env["INTAKE_PIPELINE_VERSION"] = self.pipeline_version
        return env

    def stage_env(self, stage: str, concurrency: int) -> dict[str, str]:
        if stage != "extract":
            # The drill's, by name (callable on a stand-in): maintenance gets the sweep off.
            return fd.Drill.stage_env(self, stage, concurrency)
        env = {"INTAKE_EXTRACT_PROVIDER": self.provider}
        if not self.mode_is_default:
            # Left out for the default: the worker resolves it itself (`_env` lets nothing from
            # the caller's shell through), and the record's mode check compares the two.
            env["INTAKE_EXTRACT_MODE"] = self.mode
        if self.provider == "ollama":
            if self.plan is None:
                raise RuntimeError("no Ollama plan: plan_ollama runs before the workers start")
            # Empty switches Gemini off even if its key file exists: no remote call.
            env.update(self.plan.worker_env(), INTAKE_GEMINI_API_KEY="")
        else:
            env.update(INTAKE_OLLAMA_URL="", INTAKE_GEMINI_MODEL=GEMINI_MODEL)
        return env

    def upload_sample(self, sample: Any) -> tuple[str | None, dict[str, Any]]:
        data = sample.image_path.read_bytes()
        key = f"{self.run_id}:{sample.id}"
        r = self._http.post(
            "/documents",
            files={"file": (sample.image_path.name, data, content_type(sample.image_path, data))},
            headers={"Idempotency-Key": key},
        )
        info: dict[str, Any] = {"upload_status": r.status_code, "idempotency_key": key}
        if r.status_code not in (200, 201):
            info["error"] = f"upload answered {r.status_code}"
            return None, info
        return str(r.json()["id"]), info

    def api_doc(self, document_id: str) -> dict[str, Any] | None:
        r = self._http.get(f"/documents/{document_id}")
        return dict(r.json()) if r.status_code == 200 else None

    def api_result(self, document_id: str) -> dict[str, Any] | None:
        r = self._http.get(f"/documents/{document_id}/result")
        return dict(r.json()) if r.status_code == 200 else None

    def extraction_rows(self, document_id: str) -> list[dict[str, Any]]:
        rows = self.sql(_EXTRACTION_RUNS, (document_id,))
        return [dict(zip(EXTRACTION_COLUMNS, row, strict=True)) for row in rows]

    def producers(self, document_id: str) -> list[str]:
        rows = self.sql(
            "SELECT DISTINCT producer FROM artefacts WHERE document_id = %s ORDER BY 1",
            (document_id,),
        )
        return [r[0] for r in rows]

    def document_record(
        self, sample: Any, doc_id: str, waited: Mapping[str, Any]
    ) -> dict[str, Any]:
        result = self.api_result(doc_id) or {}
        extraction = result.get("extraction")
        validation = result.get("validation")
        verdict = (validation or {}).get("verdict") or {}
        return {
            "document_id": doc_id,
            **waited,
            "document": self.api_doc(doc_id),
            "stage_runs": self.stage_runs(doc_id),
            "parse_producers": self.producers(doc_id),
            "extraction_runs": self.extraction_rows(doc_id),
            "validation": None
            if validation is None
            else {
                "decision": validation.get("decision"),
                "rules_version": validation.get("rules_version"),
                "rules_not_passed": [
                    {"rule": r.get("rule"), "status": r.get("status"), "fields": r.get("fields")}
                    for r in verdict.get("rules", [])
                    if r.get("status") != "pass"
                ],
                "verdict": verdict,
            },
            "deliveries": self.deliveries(doc_id),
            "webhooks_received": [
                {"webhook_id": w.webhook_id, "answered": w.answered, "signature_ok": w.signature_ok}
                for w in self.receiver.for_document(doc_id)
            ],
            "output": None if extraction is None else extraction.get("output"),
            "comparison": compare(sample, None if extraction is None else extraction.get("output")),
        }


def content_type(path: Path, data: bytes) -> str:
    """The upload's declared type: from the bytes (as the API sniffs them), else the extension."""
    from intake_api.uploads import sniff_content_type

    return (
        sniff_content_type(data) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--documents", type=int, default=DEFAULT_DOCUMENTS)
    parser.add_argument(
        "--mode",
        choices=("text", "image", "hybrid"),
        default=None,
        help="default: the pipeline's own default for the provider (INTAKE_EXTRACT_MODE unset)",
    )
    parser.add_argument("--provider", default="ollama", help="ollama (default) or gemini")
    parser.add_argument("--allow-gemini", action="store_true", help="let --provider gemini run")
    parser.add_argument("--fake-model", action="store_true", help="a fake Ollama on loopback")
    parser.add_argument("--expect-digest", default=None, help="refuse unless served at this one")
    parser.add_argument("--timeout-s", type=float, default=DEFAULT_TIMEOUT_S)
    parser.add_argument("--database", default=DEFAULT_SCRATCH, help="scratch database name")
    parser.add_argument(
        "--out-dir", type=Path, default=None, help="default docs/runs; a temp folder with the fake"
    )
    parser.add_argument("--log-dir", type=Path, default=None, help="worker logs (not committed)")
    parser.add_argument("--keep-db", action="store_true", help="leave the scratch database")
    args = parser.parse_args(argv)
    if args.database in fd.PROTECTED_DATABASES or not args.database.startswith(DEFAULT_SCRATCH):
        parser.error(f"the scratch database must be named {DEFAULT_SCRATCH}...; never the dev one")
    from intake_api.extract import default_input_mode

    args.mode_is_default = args.mode is None
    if args.mode is None:
        args.mode = default_input_mode(args.provider)  # its name is its kind (`load_providers`)
    if args.fake_model and args.provider != "ollama":
        parser.error("--fake-model stands in for Ollama only")
    if args.out_dir is None:
        args.out_dir = Path(tempfile.mkdtemp(prefix="e2e-fake-")) if args.fake_model else RUNS
    elif args.fake_model and args.out_dir.resolve().is_relative_to(RUNS.resolve()):
        # A fake model's record is no evidence: it never goes where recorded runs are (L4).
        parser.error("--fake-model records never go to docs/runs; pass another --out-dir")
    return args


def _docker_ps() -> str:
    return subprocess.run(
        ["docker", "compose", "ps", "--format", "json"],
        cwd=fd.REPO,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


def _forbidden(plan: OllamaPlan | None) -> list[str]:
    if plan is None:
        return []
    host = urlsplit(plan.url).hostname or ""
    # A loopback host is no secret (and "127.0.0.1" may appear in the record for other reasons).
    return [plan.url] + ([] if host in ("localhost", "::1") or host.startswith("127.") else [host])


def worker_provider_settings(load: Callable[[str], Any]) -> Any:
    """What the extract worker would load (its environment and credential files), or Refused
    with the settings' own messages: they never hold the values (`hide_input_in_errors`), so
    a refused Ollama URL is named, not quoted (follow-up 218)."""
    from pydantic import ValidationError

    try:
        return load("extract")
    except ValidationError as exc:
        problems = "; ".join(
            str(e["msg"]) for e in exc.errors(include_url=False, include_input=False)
        )
        raise Refused(f"the extract worker's provider settings are refused: {problems}") from None


def preflight(args: argparse.Namespace, fake: FakeOllama | None) -> tuple[Any, ...]:
    """Every refusal, before any process, container or database is touched: the provider, the
    stack, the samples and (for Ollama) the URL, model, digest and image-use check."""
    check_provider(args.provider, args.allow_gemini)
    try:
        services = compose_services(_docker_ps())
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise Refused(f"docker compose ps failed ({type(exc).__name__})") from None
    check_stack(services)
    try:
        samples, dataset = pick_samples(args.documents)
    except (OSError, ValueError) as exc:  # no snapshot, or not the pinned revision
        raise Refused(f"CORD v2 dev samples unavailable: {exc}") from None
    plan = None
    if args.provider == "ollama":
        from intake_api.providers import ProviderSettings, load_provider_settings

        if fake is not None:
            fake.start()
            settings: Any = ProviderSettings(
                ollama_url=fake.url, ollama_model=fd.FAKE_MODEL, gemini_api_key=None
            )
        else:
            settings = worker_provider_settings(load_provider_settings)
        plan = plan_ollama(
            settings, args.mode, fake=fake is not None, expect_digest=args.expect_digest
        )
    return services, samples, dataset, plan


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    fake = FakeOllama() if args.fake_model else None
    try:
        services, samples, dataset, plan = preflight(args, fake)
    except (Exception, KeyboardInterrupt) as exc:  # nothing started but (maybe) the fake
        if fake is not None:
            fake.stop()
        if isinstance(exc, Refused):
            print(f"e2e slice: refused: {exc}", file=sys.stderr)
        elif isinstance(exc, KeyboardInterrupt):
            print("e2e slice: interrupted before anything started; no record", file=sys.stderr)
        else:  # no traceback: it could print the URL or local paths (L5)
            print(f"e2e slice: preflight failed ({type(exc).__name__})", file=sys.stderr)
        return 2

    started = datetime.now(UTC)
    run_id = new_run_id(started)
    commit, dirty, tree = git_snapshot()
    clean = tree_state.is_clean(tree)  # untracked run records alone leave the code as committed
    pipeline_version = commit + ("" if clean else "+dirty")
    log_dir = args.log_dir or Path(tempfile.mkdtemp(prefix=f"{run_id}-"))
    log_dir.mkdir(parents=True, exist_ok=True)
    run = Slice(
        args.database,
        log_dir,
        run_id,
        mode=args.mode,
        mode_is_default=args.mode_is_default,
        provider=args.provider,
        pipeline_version=pipeline_version,
        plan=plan,
        fake=fake,
    )
    if not clean:
        run.note("the tree is dirty: the record says so and cannot pass")

    from intake_api.extract import prompt_hash
    from intake_evals.harness import CORD_ATTRIBUTION
    from intake_evals.metrics import METRIC_VERSION
    from intake_evals.normalise import NORMALISATION_VERSION
    from intake_schemas.receipt import SCHEMA_VERSION

    docs: list[dict[str, Any]] = []
    setup_error: str | None = None
    interrupted = False
    postgres: str | None = None
    try:
        run.setup_database()
        postgres = str(run.sql("SHOW server_version")[0][0])
        run.receiver.start()
        run.start_api()
        run.register_webhook()
        run.start_parse_driver()
        for stage in ("extract", "validate", "deliver"):
            run.start_worker(stage)
        uploaded: dict[str, Any] = {}
        for sample in samples:
            doc_id, info = run.upload_sample(sample)
            docs.append({"sample_id": sample.id, **info})
            if doc_id is not None:
                uploaded[doc_id] = (sample, docs[-1])
        run.note("uploaded", documents=len(uploaded))
        waited = wait_final(run.api_doc, list(uploaded), args.timeout_s)
        for doc_id, (sample, entry) in uploaded.items():
            entry.update(waited[doc_id], document_id=doc_id)
            try:  # one document's record failing never loses the others' (L3)
                entry.update(run.document_record(sample, doc_id, waited[doc_id]))
            except Exception as exc:
                entry["error"] = f"record failed: {type(exc).__name__}: {exc}"
            run.note("document", sample=sample.id, final_state=entry.get("final_state"))
    except Exception as exc:  # recorded; teardown still runs
        setup_error = f"{type(exc).__name__}: {exc}"
        run.note("run stopped", error=setup_error)
    except KeyboardInterrupt:  # Ctrl+C: cleaned up and recorded as a failed run (review L4)
        interrupted = True
        setup_error = "interrupted (KeyboardInterrupt)"
        run.note("run interrupted; cleaning up")
    finally:
        teardown_error: str | None = None
        try:
            run.teardown(args.keep_db)
        except Exception as exc:  # the record is still written (L6)
            teardown_error = f"{type(exc).__name__}: {exc}"
            run.note("teardown failed", error=teardown_error)
        except KeyboardInterrupt:  # a second Ctrl+C: the teardown stopped part way
            interrupted = True
            teardown_error = "interrupted (KeyboardInterrupt) during teardown"
            run.note("teardown interrupted")

    ollama = None if run.plan is None else run.plan.as_json()
    delivery_exercised = any(d.get("final_state") == "delivered" for d in docs)
    revision = (
        None
        if run.container_image is None
        # `fd.Drill` sets `container_revision`; a stand-in without it counts as no label.
        else fd.revision_record(getattr(run, "container_revision", None), commit)
    )
    if revision is not None and not revision["matches_commit"]:
        run.note("parse-driver image revision differs from the commit", note=revision["note"])
    # The Compose `parser` service's image, which every parse went through (follow-up 366).
    parser_image = getattr(run, "parser_image", None)
    parser_revision = (
        None
        if parser_image is None
        else fd.revision_record(getattr(run, "parser_revision", None), commit, image="parser")
    )
    if parser_revision is not None and not parser_revision["matches_commit"]:
        run.note("parser image revision differs from the commit", note=parser_revision["note"])
    record: dict[str, Any] = {
        "record_format": RECORD_FORMAT,
        "run_id": run_id,
        "kind": KIND,
        "started_at": started.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "commit": commit,
        "tree_dirty": dirty,
        "working_tree": tree,
        "pipeline_version": pipeline_version,
        "stack": {
            "python": sys.version.split()[0],
            "procrastinate": metadata.version("procrastinate"),
            "postgres": postgres,
            "services": {k: services[k] for k in REQUIRED_SERVICES},
            "parse_driver_image": run.container_image,
            # Its revision label beside the commit (follow-up 331): marked, never failed.
            "parse_driver_image_revision": revision,
            "parser_image": parser_image,
            "parser_image_revision": parser_revision,
        },
        "provider": {"name": args.provider, "fake": args.fake_model, "ollama": ollama},
        "extract_mode": args.mode,
        # True: the worker had no INTAKE_EXTRACT_MODE and chose the mode itself (follow-up 984).
        "extract_mode_is_default": args.mode_is_default,
        "thinking": False,
        "prompt_hash": prompt_hash(args.mode),
        "schema_version": SCHEMA_VERSION,
        "metric_version": METRIC_VERSION,
        "normalisation_version": NORMALISATION_VERSION,
        "dataset": {**dataset, "split": "dev", "sample_ids": [s.id for s in samples]},
        "attribution": CORD_ATTRIBUTION.format(
            revision=str(dataset["dataset_revision"])[:7], overlay=dataset["overlay_version"]
        ),
        "config": {
            "documents": args.documents,
            "timeout_s": args.timeout_s,
            "scratch_database": args.database,
            "database_dropped": run.database_dropped,
            # The run's own tenant: its prefix is what the teardown removed from the store.
            "tenant_id": str(run.tenant_id),
            "workers": ["extract", "validate", "deliver", "parse-driver (container)"],
        },
        "setup_error": setup_error,
        "interrupted": interrupted,
        "teardown_error": teardown_error,
        "store_cleanup": run.store_cleanup,
        "delivery_exercised": delivery_exercised,
        "documents": docs,
        "final_states": dict(Counter(d.get("final_state") or "none" for d in docs)),
        "not_covered": [*NOT_COVERED, *([] if delivery_exercised else [NOT_DELIVERED])],
        "events": run.events,
        "log_dir": "(local, not recorded)",
    }
    # No local paths in a committed record: the log folder and the home folder (M3).
    record = fd.scrub(record, fd.path_redactor(log_dir))
    record["checks"] = run_checks(record, args.fake_model)
    record["passed"] = all(c["ok"] for c in record["checks"])
    path, record = write_record(record, args.out_dir, _forbidden(run.plan))
    for c in record["checks"]:
        print(f"  {'ok  ' if c['ok'] else 'FAIL'} {c['name']}")
    print(f"e2e slice {run_id}: {'pass' if record['passed'] else 'fail'}; record {path}")
    print(f"logs: {log_dir}")
    if args.keep_db:
        print(
            f"kept: database {args.database} and the store objects of tenant {run.tenant_id}"
            " (remove both by hand; runbook e2e-slice.md)"
        )
    return 0 if record["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
