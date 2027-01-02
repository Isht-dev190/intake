"""Runbook drill (roadmap 7.4): the local steps of four runbooks, run as written, against a
scratch database, recorded as `docs/runs/runbook-drill-<ts>-<ms>-<hex>.json`.

    cd apps/api
    uv run --no-sync python ../../scripts/runbook_drill.py

What it does (runbook: docs/runbooks/runbook-drill.md):

- Builds a scratch database (default `intake_drill_runbook`; the name must start with
  `intake_drill`, never the dev database) and one tenant, with the stack helpers of
  `scripts/fault_drill.py`: the API (no dev tenant: every call carries an API key), the extract,
  validate and deliver workers as host processes and a one-off `parse-driver` container. No
  maintenance worker, and `INTAKE_ORPHAN_SWEEP=off` in every process: the object store is shared
  with the dev database. Extract calls a fake Ollama on loopback (no model, no money); webhooks
  go to a receiver served here that checks each signature against the secrets it was given.
- Steps, one after another, each a runbook's own commands:
  1. `api-key-rotation` (key-rotation.md, API keys): `intake-keys create`, `list` and `revoke`
     as the runbook writes them; the old and the new key both work during the switch, an upload
     retried with the new key and the same `Idempotency-Key` gets the first document back, the
     revoked key gets the same 401 as an unknown one, and a second revoke exits 1.
  2. `webhook-secret-rotation` (key-rotation.md, webhook signing secrets): a second endpoint on
     the same URL; during the overlap one event goes to both, same `webhook-id`, each signed
     with its own secret; an old-endpoint row still failing when the old endpoint is disabled
     is skipped as `dead` with `EndpointDisabled`; after the disable, only the new secret signs.
  3. `dead-letter-retry` (dead-letters.md, 1, 3a and 4): the receiver answers 410, the deliver
     stage goes `dead` with `PermanentError`, `GET /runs/stages?outcome=dead` lists it, the
     receiver is fixed and `POST /documents/{id}/retry` delivers the same event; a second retry
     is a 409.
  4. `provider-pause-clear` (provider-pause.md, Inspect and Clear): the fake Ollama refuses
     connections until the provider pause starts; readiness reports it; the provider comes back
     and the runbook's `UPDATE provider_pauses` (through `docker compose exec -T db psql`, the
     runbook's command) clears it; a new document extracts at once, and the document that had
     deferred keeps its schedule (the runbook says a clear wakes nothing).
  5. `database-restore` (database-restore.md): with every service stopped, `pg_dump -Fc` of the
     scratch database inside the db container, `createdb -O migrator`, `pg_restore
     --exit-on-error`, the runbook's database-ACL step, then the source and the copy compared
     (RLS, policies, table, column, function and default privileges, owners, the database ACL,
     the Alembic revision, row counts) and a service role's tenant read on the copy; then the
     runbook's clean-up.
  6. `secret-hygiene`: no API key or webhook secret of this run in any process log.
- Writes the record (commit, working-tree state, each step's checks and evidence; no key, prefix or
  secret: each is replaced by a label, and a record that still held one is flagged and fails),
  then stops every process it started, removes the container, removes the dump, drops the
  restored copy, deletes the run tenant's objects (its own fresh prefix only) and drops the
  scratch database, each step even if an earlier one failed.

Needs the Compose `db`, `objects`/`s3` and `parser` services running and the local credentials
(`uv run intake-dev credentials`). Every timing in the record is measured in this run; the
waits are first values set for the drill, not service levels.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer
from importlib import metadata
from pathlib import Path
from typing import Any, Final

sys.path.insert(0, str(Path(__file__).resolve().parent))  # fault_drill, a sibling script

import fault_drill as fd

RUN_PREFIX: Final = "runbook-drill-"
KIND: Final = "runbook drill (roadmap 7.4); not an eval, no real model call"
DEFAULT_SCRATCH: Final = "intake_drill_runbook"
RESTORE_SUFFIX: Final = "_restore"
SCRATCH_NAME: Final = re.compile(r"intake_drill[a-z0-9_]*")
PROVIDER: Final = "ollama"
# Waits, first values for the drill (not service levels).
DOC_WAIT_S: Final = 180.0  # one synthetic receipt, upload to a final state
COMMAND_TIMEOUT_S: Final = 120.0
FINAL_POSITIONS: Final = frozenset({"delivered", "needs_review", "rejected"})

# The drill receipt: what the fake model returns and what the PDF prints. Synthetic. No subtotal
# line: the parser's checked layout gives these lines as one visible line, and under
# receipt-rules-v6 and v7 a line that also named a subtotal labelled no total
# (`rules.label_kinds`), so `near_label` sent the receipt to review. v8 fixed that (follow-up
# 610). The receipt keeps no subtotal so it stays the one the recorded runbook drills used
# (`docs/runs/`); the fault drill's `subtotal-receipt` check covers a subtotal on one line.
# Every value grounds, the sum checks and the total sits on a line labelled only as a total and
# a tax, joined or split (`tests/test_runbook_drill.py`).
RECEIPT_LINES: Final = ("LATTE 4.50", "MUFFIN 3.25", "TAX 0.62", "TOTAL 8.37")
DRILL_RECEIPT: Final[Mapping[str, Any]] = {
    "line_items": [
        {"name": "LATTE", "quantity": None, "unit_price": None, "price": "4.50", "add_ons": []},
        {"name": "MUFFIN", "quantity": None, "unit_price": None, "price": "3.25", "add_ons": []},
    ],
    "subtotal": None,
    "tax": "0.62",
    "service_charge": None,
    "discount": None,
    "total": "8.37",
    "cash": None,
    "change": None,
}


def receipt_lines(n: int) -> list[str]:
    return [f"RUNBOOK CAFE #{n:03d}", *RECEIPT_LINES]


def receipt_pdf(n: int) -> bytes:
    """A one-page PDF with a text layer: the drill receipt under a numbered header (so every
    document has its own hash). The fault drill's builder, with this receipt's lines."""
    ops = ["BT", "/F1 14 Tf", "18 TL", "72 720 Td"]
    ops += [f"({fd._pdf_text(line)}) Tj T*" for line in receipt_lines(n)]
    ops.append("ET")
    stream = "\n".join(ops).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
        b" /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


class DrillOllama(fd.FakeOllama):
    """The fault drill's fake Ollama, answering with this drill's receipt."""

    def reply_body(self) -> bytes:
        content = json.dumps(DRILL_RECEIPT)
        reply = {
            "model": self.model,
            "message": {"role": "assistant", "content": content},
            "done": True,
            "done_reason": "stop",
        }
        return json.dumps(reply).encode()


# -- the runbooks' commands, as written there ------------------------------------------------
# `tests/test_runbook_drill.py` checks that each one, rendered with the runbook's own names,
# is in its runbook, so the drill runs what the runbook says.

COMPOSE_EXEC: Final = ("docker", "compose", "exec", "-T", "db")

# provider-pause.md, Clear: the same reset the code does on a success (`containment._RESET`).
CLEAR_PAUSE_SQL: Final = (
    "UPDATE provider_pauses SET consecutive_failures = 0, pauses = 0, paused_until = NULL,"
    " reason = NULL,\n   last_status = NULL, probe_token = NULL, probe_until = NULL,"
    " updated_at = now() WHERE provider = '{provider}'"
)
PROVIDER_NAME: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")

# database-restore.md: the runbook's checks, as written there.
RLS_CHECK_SQL: Final = (
    "SELECT count(*) FILTER (WHERE relrowsecurity AND relforcerowsecurity), count(*) FROM pg_class"
    " WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace"
)
ALEMBIC_CHECK_SQL: Final = "SELECT version_num FROM alembic_version"


def clear_pause_argv(database: str, provider: str) -> list[str]:
    if not PROVIDER_NAME.fullmatch(provider):
        raise ValueError(f"not a provider name: {provider!r}")
    sql = CLEAR_PAUSE_SQL.format(provider=provider)
    return ["psql", "-U", "intake", "-d", database, "-c", sql]


def dump_argv(database: str, dump: str) -> list[str]:
    return ["pg_dump", "-U", "intake", "-d", database, "-Fc", "-f", dump]


def createdb_argv(restore: str) -> list[str]:
    return ["createdb", "-U", "intake", "-O", "migrator", restore]


def restore_argv(restore: str, dump: str) -> list[str]:
    return ["pg_restore", "-U", "intake", "-d", restore, "--exit-on-error", dump]


def revoke_temporary_argv(restore: str) -> list[str]:
    # The database ACL is not in a pg_restore without --create (Postgres keeps database
    # properties for --create); migration 0002 revoked TEMPORARY from PUBLIC (review 1.3, H1).
    return [
        "psql",
        "-U",
        "intake",
        "-d",
        restore,
        "-c",
        f"REVOKE TEMPORARY ON DATABASE {restore} FROM PUBLIC",
    ]


def check_argv(database: str, sql: str) -> list[str]:
    return ["psql", "-U", "intake", "-d", database, "-Atc", sql]


def rm_dump_argv(dump: str) -> list[str]:
    return ["rm", dump]


def dropdb_argv(restore: str) -> list[str]:
    return ["dropdb", "-U", "intake", restore]


def shell_line(argv: Sequence[str]) -> str:
    """A command as the runbook writes it: arguments with a space in double quotes."""
    return " ".join(f'"{a}"' if (" " in a or "\n" in a) else a for a in argv)


def check_scratch_name(name: str) -> str:
    """The scratch database's name, or ValueError: `intake_drill...`, lower case, digits and
    underscores only (it goes into commands and one SQL statement unquoted), never the dev
    database, and room for the restore suffix within Postgres's 63 bytes."""
    if name in fd.PROTECTED_DATABASES or not SCRATCH_NAME.fullmatch(name):
        raise ValueError(
            "the scratch database must be named intake_drill... (lower case, digits, `_`);"
            " never the dev database"
        )
    if len(name) + len(RESTORE_SUFFIX) > 63:
        raise ValueError("the scratch database name is too long for its restore copy")
    return name


def new_run_id(started: datetime) -> str:
    ms = started.microsecond // 1000
    return f"{RUN_PREFIX}{started:%Y%m%d-%H%M%S}-{ms:03d}-{secrets.token_hex(2)}"


def tree_fields() -> dict[str, Any]:
    """The record's working-tree fields (follow-up 523), as the fault drill writes them
    (`fault_drill.tree_fields`): the shared `working_tree` block (tracked changes and untracked
    paths apart, only run records named, unknown when git failed) and `tree_dirty`, the old flag
    with its old meaning (any change, untracked files included; dirty when git failed)."""
    from intake_evals.tree_state import git_status_z

    return fd.tree_fields(git_status_z(fd.REPO))


# -- secrets held in memory only ---------------------------------------------------------------


class Withheld:
    """The run's keys, key prefixes and webhook secrets, each with a label. They live only here
    (never printed, logged or recorded); `redact` replaces each with `<label>`."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}

    def add(self, value: str, label: str) -> str:
        if len(value) < 6:
            raise ValueError("too short to withhold safely")
        self._values[value] = label
        return value

    def values(self) -> list[str]:
        return list(self._values)

    def redact(self, text: str) -> str:
        for value in sorted(self._values, key=len, reverse=True):
            text = text.replace(value, f"<{self._values[value]}>")
        return text

    def found_in(self, text: str) -> list[str]:
        """The labels of the values `text` holds."""
        return sorted({label for value, label in self._values.items() if value in text})


# -- webhook receiver ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Hit:
    at: float
    webhook_id: str | None
    document_id: str | None
    signed_with: tuple[str, ...]  # labels of the secrets whose signature the request carried
    answered: int


class RotationReceiver:
    """A webhook endpoint on loopback that checks every request's Standard Webhooks signature
    against each secret it was given (`secrets`, label to secret), as a receiver configured to
    accept either secret during a rotation does (key-rotation.md, step 2). It answers 200 to a
    request signed with a known secret and 401 to any other, unless `refuse_all` (a status for
    every request) or `refuse` (a status for requests signed with that label) says otherwise."""

    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}
        self.refuse: dict[str, int] = {}
        self.refuse_all: int | None = None
        self.hits: list[Hit] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self.port = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/hook"

    def signed_with(self, headers: Mapping[str, str], body: bytes) -> tuple[str, ...]:
        from intake_api.deliver import sign

        sent = headers.get("webhook-signature", "").split()
        labels: list[str] = []
        for label, secret in sorted(self.secrets.items()):
            try:
                expected = sign(
                    secret,
                    headers.get("webhook-id", ""),
                    int(headers.get("webhook-timestamp", "")),
                    body,
                )
            except ValueError:
                continue
            if expected in sent:
                labels.append(label)
        return tuple(labels)

    def answer(self, signed_with: tuple[str, ...]) -> int:
        if self.refuse_all is not None:
            return self.refuse_all
        for label in signed_with:
            if label in self.refuse:
                return self.refuse[label]
        return 200 if signed_with else 401

    def record(self, headers: Mapping[str, str], body: bytes) -> int:
        labels = self.signed_with(headers, body)
        document_id = None
        with contextlib.suppress(ValueError, KeyError, TypeError):
            document_id = str(json.loads(body)["data"]["document_id"])
        with self._lock:
            answered = self.answer(labels)
            self.hits.append(
                Hit(time.monotonic(), headers.get("webhook-id"), document_id, labels, answered)
            )
        return answered

    def for_document(self, document_id: str) -> list[Hit]:
        with self._lock:
            return [h for h in self.hits if h.document_id == document_id]

    def start(self) -> None:
        receiver = self

        class Handler(fd._QuietHandler):
            def do_POST(self) -> None:
                body = self._drain()
                headers = {k.lower(): v for k, v in self.headers.items()}
                self._send(receiver.record(headers, body), b"")

        self._server = fd._serve(Handler, self.port)
        self.port = self._server.server_address[1]

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def hits_json(hits: Sequence[Hit]) -> list[dict[str, Any]]:
    return [
        {"webhook_id": h.webhook_id, "signed_with": list(h.signed_with), "answered": h.answered}
        for h in hits
    ]


# -- steps ---------------------------------------------------------------------------------------


@dataclass
class Step:
    name: str
    runbook: str
    expectation: str
    commands: list[str] = field(default_factory=list)
    observed: dict[str, Any] = field(default_factory=dict)
    checks: list[fd.Check] = field(default_factory=list)
    error: str | None = None
    duration_s: float | None = None

    @property
    def passed(self) -> bool:
        return self.error is None and bool(self.checks) and all(c.ok for c in self.checks)

    def check(self, name: str, ok: bool, detail: Any = None) -> bool:
        self.checks.append(fd.Check(name, bool(ok), detail))
        return bool(ok)

    def as_json(self) -> dict[str, Any]:
        return {
            "step": self.name,
            "runbook": self.runbook,
            "expectation": self.expectation,
            "passed": self.passed,
            "duration_s": self.duration_s,
            "commands": self.commands,
            "checks": [asdict(c) for c in self.checks],
            "observed": self.observed,
            "error": self.error,
        }


@dataclass(frozen=True)
class Ran:
    """A command's outcome, its output redacted of every withheld value."""

    returncode: int
    stdout: str
    stderr: str


# -- catalog comparison (database-restore.md) --------------------------------------------------

CATALOG_QUERIES: Final[Mapping[str, str]] = {
    "alembic_revision": ALEMBIC_CHECK_SQL,
    "tables_rls_forced_of_all": (
        "SELECT count(*) FILTER (WHERE relrowsecurity AND relforcerowsecurity) || '/' || count(*)"
        " FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace"
    ),
    "policies": (
        "SELECT count(*) || ' ' || md5(coalesce(string_agg(tablename || '.' || policyname || '.'"
        " || cmd || '.' || array_to_string(roles, ',') || '.' || coalesce(qual, '') || '.'"
        " || coalesce(with_check, ''), '|' ORDER BY tablename, policyname), ''))"
        " FROM pg_policies WHERE schemaname = 'public'"
    ),
    "relations_owner_acl": (
        "SELECT count(*) || ' ' || md5(coalesce(string_agg(relname || '.' || relkind::text || '.'"
        " || pg_get_userbyid(relowner) || '.' || coalesce(relacl::text, '-'), '|'"
        " ORDER BY relname), '')) FROM pg_class"
        " WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p', 'v', 'm', 'S')"
    ),
    "table_owners": (
        "SELECT string_agg(DISTINCT pg_get_userbyid(relowner), ',') FROM pg_class"
        " WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
    ),
    "column_acls": (
        "SELECT count(*) || ' ' || md5(coalesce(string_agg(c.relname || '.' || a.attname || '.'"
        " || a.attacl::text, '|' ORDER BY c.relname, a.attname), '')) FROM pg_attribute a"
        " JOIN pg_class c ON c.oid = a.attrelid"
        " WHERE c.relnamespace = 'public'::regnamespace AND a.attacl IS NOT NULL"
    ),
    "functions_owner_acl": (
        "SELECT count(*) || ' ' || md5(coalesce(string_agg(oid::regprocedure::text || '.'"
        " || pg_get_userbyid(proowner) || '.' || coalesce(proacl::text, '-'), '|'"
        " ORDER BY oid::regprocedure::text), '')) FROM pg_proc"
        " WHERE pronamespace = 'public'::regnamespace"
    ),
    "default_acls": (
        "SELECT count(*) || ' ' || md5(coalesce(string_agg(pg_get_userbyid(defaclrole) || '.'"
        " || defaclnamespace::regnamespace::text || '.' || defaclobjtype::text || '.'"
        " || defaclacl::text, '|' ORDER BY 1), '')) FROM pg_default_acl"
    ),
    "database_owner_acl": (
        "SELECT pg_get_userbyid(datdba) || ' ' || coalesce(datacl::text, '(default)')"
        " FROM pg_database WHERE datname = current_database()"
    ),
    "api_may_create_temporary_tables": (
        "SELECT has_database_privilege('api', current_database(), 'TEMPORARY')::text"
    ),
}
COUNTED_TABLES: Final = (
    "tenants",
    "documents",
    "stage_runs",
    "extraction_runs",
    "deliveries",
    "webhook_endpoints",
    "webhook_secrets",
    "api_keys",
    "provider_pauses",
    "procrastinate_jobs",
)


def compare_catalogs(source: Mapping[str, Any], copy: Mapping[str, Any]) -> dict[str, Any]:
    """Every key of either side, with both values and whether they match."""
    keys = sorted(set(source) | set(copy))
    return {
        k: {"source": source.get(k), "copy": copy.get(k), "same": source.get(k) == copy.get(k)}
        for k in keys
    }


# -- the drill -------------------------------------------------------------------------------


class RunbookDrill(fd.Drill):
    def __init__(self, scratch: str, log_dir: Path, run_id: str) -> None:
        super().__init__(scratch, log_dir, run_id)
        self.tenant_name = "Runbook drill"
        self.tenant_slug = f"runbook-drill-{self.tenant_id.hex[:8]}"
        self.container = f"intake-runbook-drill-parse-{uuid.uuid4().hex[:8]}"
        self.receiver: RotationReceiver = RotationReceiver()  # type: ignore[assignment]
        self.fake = DrillOllama()
        self.restore_db = check_scratch_name(scratch) + RESTORE_SUFFIX
        # Inside the db container (the runbook's path), never on this machine.
        self.dump_path = f"/tmp/{run_id}.dump"  # noqa: S108
        self.withheld = Withheld()
        self.key: str | None = None
        self.quiesced = False
        self.restore_dropped: bool | None = None
        self.dump_removed: bool | None = None

    # -- processes ------------------------------------------------------------------------

    def _env(self, role: str, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        env = super()._env(role, extra)
        env["INTAKE_PIPELINE_VERSION"] = "runbook-drill"
        # Never a delete pass from a scratch database over the shared store: no maintenance
        # worker runs, and every process gets the switch off anyway.
        env["INTAKE_ORPHAN_SWEEP"] = "off"
        return env

    def start_api(self) -> fd.Proc:
        """The API with no dev tenant: a request with no credential is a 401, so every call
        below goes through an API key, as a real client's would."""
        import httpx

        # Empty switches the dev tenant off (`settings._empty_means_off`): unset, it defaults to
        # the local-dev tenant.
        env = self._env(
            "api",
            {
                "INTAKE_PORT": str(self.api_port),
                "INTAKE_DEV_TENANT_ID": "",
                **self._loopback_webhooks(),
            },
        )
        proc = self._spawn("api", ["-m", "intake_api"], env)

        def ready() -> bool:
            if not proc.alive():
                raise RuntimeError(
                    f"the API exited ({proc.popen.returncode}); see {proc.log_path.name}"
                    " in the log folder"
                )
            try:
                return httpx.get(f"{self.api_url}/healthz/ready", timeout=2).status_code == 200
            except httpx.HTTPError:
                return False

        if not fd.wait_for(ready, 60):
            raise RuntimeError("the API did not become ready")
        self._http = httpx.Client(base_url=self.api_url, timeout=30)
        self.note("API ready", port=self.api_port)
        return proc

    def quiesce(self) -> None:
        """Stop the API, the workers and the parse driver (its log saved first), so the database
        holds still for a dump and a comparison, and every log is complete."""
        self.save_parse_driver_log()
        self.remove_container()
        for proc in self.procs.values():
            proc.kill()
        self.quiesced = True
        self.note("services stopped")

    # -- the API, with a key -------------------------------------------------------------------

    def call(self, method: str, path: str, key: str | None = None, **kw: Any) -> Any:
        headers = dict(kw.pop("headers", {}) or {})
        if key is not None:
            headers["Authorization"] = f"Bearer {key}"
        return self._http.request(method, path, headers=headers, **kw)

    def upload(self, key: str | None = None, idempotency_key: str | None = None) -> str:
        return str(self.upload_response(key, idempotency_key).json()["id"])

    def upload_response(
        self,
        key: str | None = None,
        idempotency_key: str | None = None,
        n: int | None = None,
    ) -> Any:
        if n is None:
            self.uploaded += 1
            n = self.uploaded
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        r = self.call(
            "POST",
            "/documents",
            key or self.key,
            headers=headers,
            files={"file": (f"runbook-{n:03d}.pdf", receipt_pdf(n), "application/pdf")},
        )
        r.raise_for_status()
        return r

    # -- commands ------------------------------------------------------------------------------

    def run(self, step: Step, argv: Sequence[str], env: Mapping[str, str] | None = None) -> Ran:
        """Run a command, note it in the step and return its output, both with every withheld
        value redacted."""
        step.commands.append(self.withheld.redact(shell_line(argv)))
        result = subprocess.run(
            list(argv),
            cwd=fd.API_DIR if env is not None else fd.REPO,
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=COMMAND_TIMEOUT_S,
            check=False,
        )
        return Ran(
            result.returncode,
            self.withheld.redact(result.stdout),
            self.withheld.redact(result.stderr),
        )

    def compose_db(self, step: Step, argv: Sequence[str]) -> Ran:
        return self.run(step, [*COMPOSE_EXEC, *argv])

    def keys(self, step: Step, *args: str) -> Ran:
        """`intake-keys` against the scratch database (as `migrator`, as the runbook says). The
        output is returned raw (it holds a new key once); the step notes the command only."""
        env = self._env(
            "migrator",
            {
                "INTAKE_MIGRATOR_DATABASE_URL": (
                    f"postgresql+psycopg://migrator@127.0.0.1:5432/{self.scratch}"
                )
            },
        )
        step.commands.append(self.withheld.redact(shell_line(["intake-keys", *args])))
        result = subprocess.run(
            [sys.executable, "-m", "intake_api.apikeys", *args],
            cwd=fd.API_DIR,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=COMMAND_TIMEOUT_S,
            check=False,
        )
        return Ran(result.returncode, result.stdout, result.stderr)

    # -- reads --------------------------------------------------------------------------------

    def delivery_rows(self, document_id: str) -> list[dict[str, Any]]:
        rows = self.sql(
            "SELECT endpoint_id, event_id, status, attempts, last_status_code, last_error_class"
            " FROM deliveries WHERE document_id = %s ORDER BY created_at, id",
            (document_id,),
        )
        return [
            {
                "endpoint_id": str(e),
                "event_id": ev,
                "status": s,
                "attempts": a,
                "last_status_code": c,
                "last_error_class": x,
            }
            for e, ev, s, a, c, x in rows
        ]

    def extract_job(self, document_id: str) -> dict[str, Any] | None:
        rows = self.sql(
            "SELECT status::text, scheduled_at FROM procrastinate_jobs"
            " WHERE args->>'document_id' = %s AND queue_name = 'extract' ORDER BY id DESC LIMIT 1",
            (document_id,),
        )
        return {"status": rows[0][0], "scheduled_at": rows[0][1]} if rows else None

    def extract_runs(self, document_id: str) -> list[dict[str, Any]]:
        rows = self.sql(
            "SELECT attempt, outcome, error_class, started_at FROM stage_runs"
            " WHERE document_id = %s AND stage = 'extract' ORDER BY started_at, attempt",
            (document_id,),
        )
        return [
            {"attempt": a, "outcome": o, "error_class": e, "started_at": s} for a, o, e, s in rows
        ]

    def db_now(self) -> datetime:
        return self.sql("SELECT now()")[0][0]  # type: ignore[no-any-return]

    def pause_row(self) -> dict[str, Any] | None:
        rows = self.sql(
            "SELECT consecutive_failures, pauses, paused_until, reason, probe_token IS NOT NULL,"
            " pause_epoch FROM provider_pauses WHERE provider = %s",
            (PROVIDER,),
        )
        if not rows:
            return None
        failures, pauses, until, reason, probing, epoch = rows[0]
        return {
            "consecutive_failures": failures,
            "pauses": pauses,
            "paused_until": until,
            "reason": reason,
            "probing": probing,
            "pause_epoch": epoch,
        }

    def catalog(self, database: str) -> dict[str, Any]:
        """The catalog facts and row counts `database-restore.md` compares, as the superuser
        (which RLS does not apply to)."""
        import psycopg
        from psycopg import sql

        from intake_api.dbadmin import libpq_dsn, with_database

        out: dict[str, Any] = {}
        dsn = libpq_dsn(with_database(self.admin_url, database=database))
        with psycopg.connect(dsn, autocommit=True) as conn:
            for name, query in CATALOG_QUERIES.items():
                row = conn.execute(query).fetchone()
                out[name] = None if row is None else row[0]
            for table in COUNTED_TABLES:
                q = sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
                row = conn.execute(q).fetchone()
                out[f"rows.{table}"] = None if row is None else int(row[0])
        return out

    def tenant_read(self, database: str, role: str = "api") -> dict[str, int]:
        """What a service role sees in `database`: its tenant's documents with the tenant set,
        and with none (RLS: nothing)."""
        import psycopg
        from pydantic import SecretStr

        from intake_api.dbadmin import libpq_dsn, with_database
        from intake_api.devsetup import database_password
        from intake_api.settings import with_password

        password = database_password(role)
        url = with_database(self.admin_url, user=role, database=database)
        dsn = libpq_dsn(with_password(url, SecretStr(password) if password else None))
        with psycopg.connect(dsn) as conn:
            with conn.transaction():
                conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(self.tenant_id),))
                row = conn.execute("SELECT count(*) FROM documents").fetchone()
                with_tenant = int(row[0]) if row else -1
            with conn.transaction():
                row = conn.execute("SELECT count(*) FROM documents").fetchone()
                without = int(row[0]) if row else -1
        return {"with_tenant": with_tenant, "without_tenant": without}

    # -- teardown --------------------------------------------------------------------------------

    def cleanup_restore(self) -> None:
        """The dump out of the db container and the restored copy dropped, whatever the restore
        step reached (both hold the run's webhook secrets in plaintext)."""
        import psycopg
        from psycopg import sql

        from intake_api.dbadmin import libpq_dsn

        removed = subprocess.run(
            [*COMPOSE_EXEC, "rm", "-f", self.dump_path],
            cwd=fd.REPO,
            capture_output=True,
            check=False,
            timeout=COMMAND_TIMEOUT_S,
        )
        left = subprocess.run(
            [*COMPOSE_EXEC, "test", "-e", self.dump_path],
            cwd=fd.REPO,
            capture_output=True,
            check=False,
            timeout=COMMAND_TIMEOUT_S,
        )
        self.dump_removed = removed.returncode == 0 and left.returncode == 1
        check_scratch_name(self.restore_db.removesuffix(RESTORE_SUFFIX))
        with psycopg.connect(libpq_dsn(self.admin_url), autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(self.restore_db)
                )
            )
            gone = not conn.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (self.restore_db,)
            ).fetchone()
        self.restore_dropped = gone
        self.note("restore copy and dump removed", dump_removed=self.dump_removed, dropped=gone)
        if not self.dump_removed:
            raise RuntimeError("the dump is still in the db container")

    def teardown(self, keep_db: bool) -> None:
        failed: list[str] = []
        try:
            self.cleanup_restore()
        except Exception as exc:
            failed.append(f"restore cleanup: {type(exc).__name__}: {exc}")
            self.note("teardown step failed", step="restore cleanup", error=type(exc).__name__)
        try:
            super().teardown(keep_db)
        except fd.TeardownError as exc:
            failed.append(str(exc))
        if failed:
            raise fd.TeardownError("; ".join(failed))


@contextlib.contextmanager
def step_phase(drill: RunbookDrill, step: Step) -> Iterator[None]:
    drill.note("step starts", step=step.name)
    t0 = time.monotonic()
    try:
        yield
    except Exception as exc:  # recorded; the next step still runs
        step.error = drill.withheld.redact(f"{type(exc).__name__}: {exc}")
        drill.note("step errored", step=step.name, error=step.error)
    finally:
        step.duration_s = round(time.monotonic() - t0, 1)
        drill.note("step ends", step=step.name, passed=step.passed)


def wait_final(drill: RunbookDrill, doc: str, timeout_s: float = DOC_WAIT_S) -> dict[str, Any]:
    """Wait until the document is delivered, held (`needs_review`, `rejected`) or dead; its
    state either way."""

    def final() -> bool:
        d = drill.doc(doc)
        return bool(d["position"] in FINAL_POSITIONS or d["stage_status"] == "dead")

    fd.wait_for(final, timeout_s, 1)
    return drill.doc(doc)


# -- 1. API keys ----------------------------------------------------------------------------------


def api_key_rotation(drill: RunbookDrill) -> Step:
    from intake_api.apikeys import PREFIX_CHARS, generate_key

    step = Step(
        "api-key-rotation",
        "docs/runbooks/key-rotation.md#api-keys",
        "Steps 1 to 5 of the runbook: a new key is created and shown once, both keys work while "
        "the client switches, an upload retried with the new key and the same Idempotency-Key "
        "gets the first document back, the new key's `last used` is set, the revoked key gets "
        "the same 401 as an unknown one on the next request, and revoking it again exits 1.",
    )
    tenant = str(drill.tenant_id)

    def prefix_of(key: str) -> str:
        return key.rsplit("_", 1)[1][:PREFIX_CHARS]

    def create(label: str) -> str | None:
        ran = drill.keys(step, "create", "--tenant", tenant, "--name", f"drill-{label}")
        lines = ran.stdout.splitlines()
        if ran.returncode != 0 or len(lines) != 1:
            step.check(f"create {label}: exit 0, one line on stdout", False, ran.returncode)
            return None
        key = drill.withheld.add(lines[0].strip(), f"{label}-key")
        prefix = drill.withheld.add(prefix_of(key), f"{label}-prefix")
        step.check(
            f"create {label}: exit 0, the key once on stdout, its prefix in the stderr line",
            f"created key {prefix} for tenant {tenant}" in ran.stderr,
            drill.withheld.redact(ran.stderr.strip()),
        )
        return key

    def listing() -> list[str]:
        ran = drill.keys(step, "list", "--tenant", tenant)
        return [drill.withheld.redact(line) for line in ran.stdout.splitlines()]

    def whoami(key: str | None) -> Any:
        return drill.call("GET", "/whoami", key)

    with step_phase(drill, step):
        old = create("old")
        if old is None:
            return step
        anonymous = whoami(None)
        step.check(
            "no credential: 401 (the API has no dev tenant)",
            anonymous.status_code == 401,
            anonymous.status_code,
        )
        w = whoami(old)
        step.check(
            "the old key acts for the drill tenant",
            w.status_code == 200 and w.json().get("tenant_id") == tenant,
            w.status_code,
        )
        idem = f"runbook-drill-{uuid.uuid4().hex}"
        n = drill.uploaded + 1
        first = drill.upload_response(old, idem, n)
        drill.uploaded = n
        doc = str(first.json()["id"])
        new = create("new")
        if new is None:
            return step
        lines = listing()
        step.observed["list_during_switch"] = lines
        step.check(
            "list: two active keys, prefixes only",
            len(lines) == 2 and all(" active " in line for line in lines),
            lines,
        )
        w = whoami(new)
        step.check(
            "the new key acts for the same tenant while the old one is still active",
            w.status_code == 200 and w.json().get("tenant_id") == tenant,
            w.status_code,
        )
        again = drill.upload_response(new, idem, n)
        step.check(
            "the upload retried with the new key and the same Idempotency-Key gets the first "
            "document back (200, same id)",
            first.status_code == 201
            and again.status_code == 200
            and str(again.json()["id"]) == doc,
            {"first": first.status_code, "again": again.status_code},
        )
        lines = listing()
        new_line = [line for line in lines if line.startswith("<new-prefix>")]
        step.observed["list_after_switch"] = lines
        step.check(
            "list: the new key's `last used` is set",
            len(new_line) == 1 and "last used -" not in new_line[0],
            new_line,
        )
        ran = drill.keys(step, "revoke", "--tenant", tenant, prefix_of(old))
        step.check(
            "revoke: exit 0, prints `revoked <prefix>`",
            ran.returncode == 0 and ran.stdout.strip() == f"revoked {prefix_of(old)}",
            drill.withheld.redact(ran.stdout.strip()),
        )
        refused = whoami(old)
        unknown_key = generate_key(drill.tenant_id)  # well formed, never stored
        drill.withheld.add(unknown_key, "unknown-key")
        unknown = whoami(unknown_key)
        step.check(
            "the revoked key is refused on the next request: 401",
            refused.status_code == 401,
            refused.status_code,
        )
        step.check(
            "the same 401 as an unknown key (body and WWW-Authenticate)",
            unknown.status_code == 401
            and refused.json() == unknown.json()
            and refused.headers.get("www-authenticate") == unknown.headers.get("www-authenticate"),
            {"revoked": refused.json(), "unknown": unknown.json()},
        )
        w = whoami(new)
        step.check("the new key still works", w.status_code == 200, w.status_code)
        ran = drill.keys(step, "revoke", "--tenant", tenant, prefix_of(old))
        step.check(
            "revoking it again: exit 1, `no active key`",
            ran.returncode == 1 and "no active key" in ran.stderr,
            drill.withheld.redact(ran.stderr.strip()),
        )
        lines = listing()
        step.observed["list_after_revoke"] = lines
        step.check(
            "list: the old key revoked, the new one active",
            any(line.startswith("<old-prefix>") and " revoked " in line for line in lines)
            and any(line.startswith("<new-prefix>") and " active " in line for line in lines),
            lines,
        )
        drill.key = new
        state = wait_final(drill, doc)
        step.observed["upload_document"] = {"id": doc, **state}
        step.check(
            "the document uploaded during the switch was delivered",
            state["position"] == "delivered",
            state,
        )
    return step


# -- 2. webhook secrets --------------------------------------------------------------------------


def webhook_secret_rotation(drill: RunbookDrill) -> Step:
    step = Step(
        "webhook-secret-rotation",
        "docs/runbooks/key-rotation.md#webhook-signing-secrets",
        "Steps 1 to 6 of the runbook: a second endpoint on the same URL gets its own secret; "
        "while both are enabled an event goes to both with one webhook-id, each request signed "
        "with its own endpoint's secret; disabling the old endpoint skips its undelivered rows "
        "as `dead` with `EndpointDisabled` (not moved to the new endpoint) and the document is "
        "still delivered; after the disable only the new secret signs.",
    )
    receiver = drill.receiver

    def endpoint() -> tuple[str, str]:
        r = drill.call("POST", "/webhooks", drill.key, json={"url": receiver.url})
        step.commands.append("POST /webhooks")
        r.raise_for_status()
        body = r.json()
        return str(body["id"]), str(body["secret"])

    with step_phase(drill, step):
        old_id, old_secret = endpoint()
        receiver.secrets["old"] = drill.withheld.add(old_secret, "old-secret")
        d1 = drill.upload()
        s1 = wait_final(drill, d1)
        h1 = receiver.for_document(d1)
        step.observed["before_rotation"] = {"document": s1, "hits": hits_json(h1)}
        step.check(
            "before: one request, signed with the old secret",
            s1["position"] == "delivered" and [h.signed_with for h in h1] == [("old",)],
            hits_json(h1),
        )
        new_id, new_secret = endpoint()
        receiver.secrets["new"] = drill.withheld.add(new_secret, "new-secret")
        listed = drill.call("GET", "/webhooks", drill.key).json()
        step.commands.append("GET /webhooks")
        enabled = [e for e in listed if e["enabled"]]
        step.check(
            "step 1: two enabled endpoints on the same URL, each with its own secret",
            len(enabled) == 2
            and len({e["url"] for e in enabled}) == 1
            and old_secret != new_secret,
            [{"id": e["id"], "enabled": e["enabled"]} for e in listed],
        )
        d2 = drill.upload()
        s2 = wait_final(drill, d2)
        h2 = receiver.for_document(d2)
        step.observed["overlap"] = {"document": s2, "hits": hits_json(h2)}
        step.check(
            "step 3: during the overlap one event goes to both, one webhook-id, one request per "
            "secret",
            s2["position"] == "delivered"
            and len(h2) == 2
            and len({h.webhook_id for h in h2}) == 1
            and sorted(h.signed_with for h in h2) == [("new",), ("old",)],
            hits_json(h2),
        )
        rows = drill.call("GET", f"/documents/{d2}/deliveries", drill.key).json()
        step.commands.append("GET /documents/{id}/deliveries")
        step.check(
            "step 4: the deliveries log shows one delivered row per endpoint",
            sorted((r["endpoint_id"], r["status"]) for r in rows)
            == sorted([(old_id, "delivered"), (new_id, "delivered")]),
            [{"endpoint_id": r["endpoint_id"], "status": r["status"]} for r in rows],
        )
        # An old-endpoint row still failing when it is disabled (step 5): the receiver refuses
        # the old secret's requests for this document with a 503 (transient), so its row waits.
        receiver.refuse["old"] = 503
        d3 = drill.upload()

        def old_row_failing() -> bool:
            rows = {r["endpoint_id"]: r for r in drill.delivery_rows(d3)}
            o, n = rows.get(old_id), rows.get(new_id)
            return bool(o and n and o["status"] == "failed" and n["status"] == "delivered")

        failing = fd.wait_for(old_row_failing, DOC_WAIT_S, 0.5)
        step.check(
            "a delivery to the old endpoint is still failing (503) while the new one delivered",
            failing,
            drill.delivery_rows(d3),
        )
        r = drill.call("POST", f"/webhooks/{old_id}/disable", drill.key)
        step.commands.append("POST /webhooks/{old id}/disable")
        disabled_at = time.monotonic()
        again = drill.call("POST", f"/webhooks/{old_id}/disable", drill.key)
        step.commands.append("POST /webhooks/{old id}/disable")
        step.check(
            "step 5: disable answers 200 with enabled false, and again (idempotent)",
            r.status_code == 200
            and r.json()["enabled"] is False
            and again.status_code == 200
            and again.json()["enabled"] is False,
            [r.status_code, again.status_code],
        )
        s3 = wait_final(drill, d3, 300)
        rows3 = {r["endpoint_id"]: r for r in drill.delivery_rows(d3)}
        h3 = receiver.for_document(d3)
        receiver.refuse.pop("old", None)
        step.observed["pending_at_disable"] = {
            "document": s3,
            "deliveries": list(rows3.values()),
            "hits": hits_json(h3),
            "old_secret_requests_after_disable": sum(
                1 for h in h3 if h.at > disabled_at and "old" in h.signed_with
            ),
        }
        o3, n3 = rows3.get(old_id, {}), rows3.get(new_id, {})
        step.check(
            "step 5: the old endpoint's row is skipped as dead (EndpointDisabled), not moved; "
            "the document is delivered through the new endpoint",
            s3["position"] == "delivered"
            and o3.get("status") == "dead"
            and o3.get("last_error_class") == "EndpointDisabled"
            and n3.get("status") == "delivered"
            and len(rows3) == 2,
            {"document": s3, "old": o3.get("status"), "new": n3.get("status")},
        )
        d4 = drill.upload()
        s4 = wait_final(drill, d4)
        h4 = receiver.for_document(d4)
        rows4 = drill.delivery_rows(d4)
        step.observed["after_disable"] = {"document": s4, "hits": hits_json(h4)}
        step.check(
            "after the disable: one request, signed with the new secret only, one delivery row",
            s4["position"] == "delivered"
            and [h.signed_with for h in h4] == [("new",)]
            and [r["endpoint_id"] for r in rows4] == [new_id],
            hits_json(h4),
        )
        step.check(
            "step 6: with the old secret removed from the receiver, the new one verifies",
            all(h.signed_with == ("new",) for h in h4),
        )
        receiver.secrets.pop("old", None)
        step.observed["endpoints"] = {"old": old_id, "new": new_id}
    return step


# -- 3. dead letters ------------------------------------------------------------------------------


def dead_letter_retry(drill: RunbookDrill) -> Step:
    step = Step(
        "dead-letter-retry",
        "docs/runbooks/dead-letters.md",
        "Sections 1, 2, 3a and 4: a receiver answering 410 sends the deliver stage `dead` with "
        "`PermanentError` at `accepted`; `GET /runs/stages?outcome=dead` lists it and the "
        "deliveries log shows the 410; once the receiver is fixed, `POST /documents/{id}/retry` "
        "with the current generation delivers the same event (same webhook-id); a second retry "
        "is a 409.",
    )
    receiver = drill.receiver
    with step_phase(drill, step):
        receiver.refuse_all = 410
        doc = drill.upload()
        state = wait_final(drill, doc)
        got = drill.call("GET", f"/documents/{doc}", drill.key).json()
        step.commands.append("GET /documents/{id}")
        step.check(
            "the deliver stage went dead at `accepted`",
            got.get("position") == "accepted"
            and got.get("stage_status") == "dead"
            and got.get("failed_stage") == "deliver",
            {k: got.get(k) for k in ("position", "stage_status", "failed_stage", "generation")},
        )
        page = drill.call(
            "GET", "/runs/stages", drill.key, params={"outcome": "dead", "limit": 200}
        ).json()
        step.commands.append("GET /runs/stages?outcome=dead&limit=200")
        mine = [i for i in page.get("items", []) if i["document_id"] == doc]
        step.check(
            "section 1: `/runs/stages?outcome=dead` lists it: deliver, PermanentError",
            len(mine) == 1
            and mine[0]["stage"] == "deliver"
            and mine[0]["error_class"] == "PermanentError",
            [{k: i[k] for k in ("stage", "attempt", "error_class")} for i in mine],
        )
        rows = drill.call("GET", f"/documents/{doc}/deliveries", drill.key).json()
        step.commands.append("GET /documents/{id}/deliveries")
        step.check(
            "section 1: the deliveries log shows the row dead with the receiver's 410",
            len(rows) == 1 and rows[0]["status"] == "dead" and rows[0]["last_status_code"] == 410,
            [{k: r[k] for k in ("status", "attempts", "last_status_code")} for r in rows],
        )
        receiver.refuse_all = None  # section 2: the cause fixed first
        generation = got.get("generation")
        retry = drill.call(
            "POST", f"/documents/{doc}/retry", drill.key, json={"generation": generation}
        )
        step.commands.append('POST /documents/{id}/retry {"generation": <current>}')
        step.check("section 3a: the retry is accepted", retry.status_code == 200, retry.status_code)
        after = wait_final(drill, doc)
        hits = receiver.for_document(doc)
        rows = drill.delivery_rows(doc)
        step.observed["document"] = {"before_retry": state, "after_retry": after}
        step.observed["hits"] = hits_json(hits)
        step.observed["deliveries"] = rows
        step.check(
            "section 4: delivered, the same webhook-id as the refused attempt, row delivered",
            after["position"] == "delivered"
            and len({h.webhook_id for h in hits}) == 1
            and [h.answered for h in hits][-1:] == [200]
            and len(rows) == 1
            and rows[0]["status"] == "delivered",
            {"hits": len(hits), "rows": [r["status"] for r in rows]},
        )
        second = drill.call(
            "POST", f"/documents/{doc}/retry", drill.key, json={"generation": generation}
        )
        step.commands.append('POST /documents/{id}/retry {"generation": <current>}')
        step.check(
            "a second retry is a 409 (no failed stage at that generation)",
            second.status_code == 409,
            second.status_code,
        )
    receiver.refuse_all = None
    return step


# -- 4. provider pause ----------------------------------------------------------------------------


def provider_pause_clear(drill: RunbookDrill) -> Step:
    from intake_api import containment

    step = Step(
        "provider-pause-clear",
        "docs/runbooks/provider-pause.md#clear",
        "Inspect and Clear: a provider refusing connections is paused after "
        f"{containment.PAUSE_AFTER_FAILURES} failures, `/healthz/ready` reports it (`degraded`, "
        "state `paused`) and the document waits; with the provider back, the runbook's UPDATE "
        "clears the row, readiness is `ok` again, a new document extracts at once with no "
        "deferral, and the document that deferred keeps its schedule (no wake) and finishes on "
        "its own.",
    )
    with step_phase(drill, step):
        drill.fake.stop()
        p1 = drill.upload()

        def paused() -> bool:
            row = drill.pause_row()
            return bool(row and row["paused_until"] and row["paused_until"] > drill.db_now())

        started = fd.wait_for(paused, 240, 0.5)
        row = drill.pause_row()
        step.observed["pause_when_started"] = row
        step.check("the provider pause started", started, row)
        ready = drill.call("GET", "/healthz/ready")
        body = ready.json()
        states = [p for p in body.get("providers") or [] if p.get("provider") == PROVIDER]
        step.observed["ready_while_paused"] = {"status_code": ready.status_code, "body": body}
        step.check(
            "Inspect: `/healthz/ready` is degraded (HTTP 200) with the provider `paused`",
            ready.status_code == 200
            and body.get("status") == "degraded"
            and [p.get("state") for p in states] == ["paused"],
            {"status": body.get("status"), "providers": states},
        )
        waiting = fd.wait_for(lambda: drill.at(p1, "parsed", "waiting"), 60, 0.5)
        step.check("the document waits at `parsed`", waiting, drill.doc(p1))
        job = drill.extract_job(p1)
        step.observed["deferred_job"] = job
        drill.fake.start()  # "only when the provider is known to be back"
        ran = drill.compose_db(step, clear_pause_argv(drill.scratch, PROVIDER))
        step.check(
            "Clear: the runbook's UPDATE ran (exit 0, `UPDATE 1`)",
            ran.returncode == 0 and ran.stdout.strip() == "UPDATE 1",
            {"exit": ran.returncode, "stdout": ran.stdout.strip(), "stderr": ran.stderr.strip()},
        )
        row = drill.pause_row()
        step.observed["pause_after_clear"] = row
        step.check(
            "the row is reset (no failures, no pause, no probe); pause_epoch kept",
            row is not None
            and row["consecutive_failures"] == 0
            and row["pauses"] == 0
            and row["paused_until"] is None
            and not row["probing"]
            and row["pause_epoch"] >= 1,
            row,
        )
        ready = drill.call("GET", "/healthz/ready").json()
        step.check(
            "readiness is `ok` with no provider listed",
            ready.get("status") == "ok" and not ready.get("providers"),
            {"status": ready.get("status"), "providers": ready.get("providers")},
        )
        p2 = drill.upload()
        s2 = wait_final(drill, p2)
        runs2 = drill.extract_runs(p2)
        step.observed["new_document"] = {"state": s2, "extract_runs": runs2}
        step.check(
            "a new document extracts at once: delivered, one extract run, no deferral",
            s2["position"] == "delivered" and [r["outcome"] for r in runs2] == ["succeeded"],
            [(r["outcome"], r["error_class"]) for r in runs2],
        )
        scheduled = job["scheduled_at"] if job else None
        now_job = drill.extract_job(p1)
        runs1 = drill.extract_runs(p1)
        resumed = [r for r in runs1 if r["outcome"] == "succeeded"]
        if now_job and now_job["status"] == "todo":
            not_woken = scheduled is not None and now_job["scheduled_at"] == scheduled
            how = "still scheduled at its deferred time after the new document's success"
        else:
            not_woken = (
                scheduled is not None
                and bool(resumed)
                and resumed[0]["started_at"] >= scheduled - timedelta(seconds=1)
            )
            how = "its next run started no earlier than its deferred time"
        step.check(
            "the deferred document was not woken by the clear or the next success (" + how + ")",
            not_woken,
            {"scheduled_at": scheduled, "job_now": now_job},
        )
        limit = 0.0
        if scheduled is not None:
            limit = max(0.0, (scheduled - drill.db_now()).total_seconds()) + DOC_WAIT_S
        s1 = wait_final(drill, p1, limit or DOC_WAIT_S)
        runs1 = drill.extract_runs(p1)
        step.observed["deferred_document"] = {"state": s1, "extract_runs": runs1}
        step.check(
            "the deferred document finished on its own at its schedule, never dead",
            s1["position"] == "delivered" and s1["failed_stage"] is None,
            s1,
        )
    if not drill.fake.running:
        drill.fake.start()
    return step


# -- 5. restore ----------------------------------------------------------------------------------


def database_restore(drill: RunbookDrill) -> Step:
    step = Step(
        "database-restore",
        "docs/runbooks/database-restore.md",
        "Back up, restore into a new database and clean up, as written: `pg_dump -Fc` in the "
        "db container, `createdb -O migrator`, `pg_restore --exit-on-error`, the database-ACL "
        "step, the runbook's two checks, then the source and the copy compared on RLS, "
        "policies, privileges, owners, the database ACL, the Alembic revision and row counts, "
        "and a service role's tenant read on the copy; then the dump removed and the copy "
        "dropped.",
    )
    scratch, restore, dump = drill.scratch, drill.restore_db, drill.dump_path
    with step_phase(drill, step):
        drill.quiesce()
        source = drill.catalog(scratch)
        ran = drill.compose_db(step, dump_argv(scratch, dump))
        step.check("pg_dump exit 0", ran.returncode == 0, ran.stderr.strip()[:500])
        ran = drill.compose_db(step, createdb_argv(restore))
        step.check("createdb exit 0", ran.returncode == 0, ran.stderr.strip()[:500])
        ran = drill.compose_db(step, restore_argv(restore, dump))
        step.check(
            "pg_restore --exit-on-error exit 0", ran.returncode == 0, ran.stderr.strip()[:500]
        )
        before_fix = drill.catalog(restore)
        step.observed["database_acl_right_after_pg_restore"] = {
            k: before_fix.get(k) for k in ("database_owner_acl", "api_may_create_temporary_tables")
        }
        ran = drill.compose_db(step, revoke_temporary_argv(restore))
        step.check(
            "the database-ACL step: exit 0, `REVOKE`",
            ran.returncode == 0 and ran.stdout.strip() == "REVOKE",
            ran.stdout.strip(),
        )
        for name, sql in (("RLS", RLS_CHECK_SQL), ("Alembic", ALEMBIC_CHECK_SQL)):
            src = drill.compose_db(step, check_argv(scratch, sql))
            cpy = drill.compose_db(step, check_argv(restore, sql))
            step.check(
                f"the runbook's {name} check gives the same answer on both",
                src.returncode == 0 and cpy.returncode == 0 and src.stdout == cpy.stdout,
                {"source": src.stdout.strip(), "copy": cpy.stdout.strip()},
            )
        copy = drill.catalog(restore)
        compared = compare_catalogs(source, copy)
        step.observed["compared"] = compared
        differ = [k for k, v in compared.items() if not v["same"]]
        step.check("source and copy match on every compared item", not differ, differ)
        step.check(
            "TEMPORARY stays revoked from PUBLIC on the copy (migration 0002)",
            copy.get("api_may_create_temporary_tables") == "false",
            copy.get("api_may_create_temporary_tables"),
        )
        src_read = drill.tenant_read(scratch)
        cpy_read = drill.tenant_read(restore)
        step.observed["api_role_reads"] = {"source": src_read, "copy": cpy_read}
        step.check(
            "the `api` role reads the tenant's documents on the copy, and nothing without a "
            "tenant (RLS)",
            cpy_read == src_read
            and cpy_read["with_tenant"] >= 1
            and cpy_read["without_tenant"] == 0,
            {"source": src_read, "copy": cpy_read},
        )
        ran = drill.compose_db(step, rm_dump_argv(dump))
        step.check("clean up: the dump removed (exit 0)", ran.returncode == 0, ran.stderr.strip())
        ran = drill.compose_db(step, dropdb_argv(restore))
        step.check("clean up: the copy dropped (exit 0)", ran.returncode == 0, ran.stderr.strip())
    return step


# -- 6. no secret in the logs ---------------------------------------------------------------------


def secret_hygiene(drill: RunbookDrill) -> Step:
    step = Step(
        "secret-hygiene",
        "docs/runbooks/key-rotation.md (never paste a key or secret into a log)",
        "No API key (old, new, the unknown one) or webhook secret of this run appears in any "
        "log of the API, the workers or the parse driver.",
    )
    with step_phase(drill, step):
        if not drill.quiesced:
            drill.quiesce()
        found: dict[str, list[str]] = {}
        files = sorted(p for p in drill.log_dir.iterdir() if p.is_file())
        for path in files:
            text = path.read_text(encoding="utf-8", errors="replace")
            labels = [lab for lab in drill.withheld.found_in(text) if not lab.endswith("-prefix")]
            if labels:
                found[path.name] = labels
        step.observed["logs_scanned"] = len(files)
        step.observed["values_checked"] = len(drill.withheld.values())
        step.check("logs were scanned", len(files) >= 1, len(files))
        step.check("no key or secret in any log", not found, found)
    return step


# -- record ---------------------------------------------------------------------------------------


NOT_COVERED: Final = (
    "Object-store key rotation (`intake-dev credentials --rotate`), database password "
    "rotation (local-db-auth.md) and people's passwords (sign-in-accounts.md): they restart "
    "the shared Compose services, which the drill never touches.",
    "Replacing the live database (database-restore.md, maintainer only) and a backup of the "
    "object store: not run; the restore goes into a new database only.",
    "Reprocess (dead-letters.md 3b) and the other dead-letter causes in its table: only a "
    "receiver's 4xx at deliver is drilled.",
    "A real Ollama or Gemini: a fake Ollama on loopback with its listener closed stands in; no "
    "429 or quota pause, and no pause long enough to use up a document's attempts.",
    "The web UI: every step goes through the API, the CLI and psql.",
)


def write_record(
    record: Mapping[str, Any], out_dir: Path, withheld: Withheld, fix: Callable[[str], str]
) -> tuple[Path, dict[str, Any]]:
    """The record with local paths replaced and every withheld value redacted. A record that
    held a withheld value before redaction is flagged: a failed check, `passed` false."""
    raw = json.dumps(record, default=str, ensure_ascii=False)
    leaked = [lab for lab in withheld.found_in(raw)]
    clean = fd.scrub(json.loads(raw), lambda s: withheld.redact(fix(s)))
    clean["withheld_values_redacted"] = leaked
    if leaked:
        clean["passed"] = False
    text = json.dumps(clean, indent=2, default=str, ensure_ascii=False) + "\n"
    if withheld.found_in(text):  # never written with one, whatever happened above
        raise RuntimeError("the record still holds a withheld value")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{clean['run_id']}.json"
    path.write_text(text, encoding="utf-8", newline="\n")
    return path, clean


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--database", default=DEFAULT_SCRATCH, help="scratch database name")
    parser.add_argument("--out-dir", type=Path, default=fd.REPO / "docs" / "runs")
    parser.add_argument("--log-dir", type=Path, default=None, help="process logs (not committed)")
    parser.add_argument("--keep-db", action="store_true", help="leave the scratch database")
    args = parser.parse_args(argv)
    try:
        check_scratch_name(args.database)
    except ValueError as exc:
        parser.error(str(exc))

    from intake_api import containment, queue

    started = datetime.now(UTC)
    run_id = new_run_id(started)
    log_dir = args.log_dir or Path(tempfile.mkdtemp(prefix=f"{run_id}-"))
    log_dir.mkdir(parents=True, exist_ok=True)
    drill = RunbookDrill(args.database, log_dir, run_id)
    steps: list[Step] = []
    setup_error: str | None = None
    interrupted = False
    try:
        drill.setup_database()
        drill.fake.start()
        drill.receiver.start()
        drill.start_api()
        drill.start_parse_driver()
        drill.start_worker("extract", concurrency=2)
        for stage in ("validate", "deliver"):
            drill.start_worker(stage)
        for run_step in (
            api_key_rotation,
            webhook_secret_rotation,
            dead_letter_retry,
            provider_pause_clear,
            database_restore,
            secret_hygiene,
        ):
            steps.append(run_step(drill))
    except KeyboardInterrupt:
        interrupted = True
        setup_error = "interrupted (KeyboardInterrupt)"
        drill.note("drill interrupted; cleaning up")
    except Exception as exc:
        setup_error = drill.withheld.redact(f"{type(exc).__name__}: {exc}")
        drill.note("drill stopped", error=setup_error)
    finally:
        teardown_error: str | None = None
        try:
            drill.teardown(args.keep_db)
        except Exception as exc:  # every step was attempted; the record is still written
            teardown_error = drill.withheld.redact(f"{type(exc).__name__}: {exc}")

    deliver = queue.retry_policy("deliver")
    record: dict[str, Any] = {
        "run_id": run_id,
        "kind": KIND,
        "started_at": started.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "commit": fd._git("rev-parse", "--short", "HEAD"),
        **tree_fields(),
        "python": sys.version.split()[0],
        "procrastinate": metadata.version("procrastinate"),
        "parse_driver_image": drill.container_image,
        "scratch_database": args.database,
        "restore_database": drill.restore_db,
        "database_dropped": drill.database_dropped,
        "restore_dropped": drill.restore_dropped,
        "dump_removed": drill.dump_removed,
        "tenant_id": str(drill.tenant_id),
        "config": {
            "orphan_sweep": "off (INTAKE_ORPHAN_SWEEP=off in every process; no maintenance worker)",
            "dev_tenant": "none: every API call carries an API key",
            "fake_model": fd.FAKE_MODEL,
            "provider": PROVIDER,
            "pause_after_failures": containment.PAUSE_AFTER_FAILURES,
            "pause_base_s": containment.PAUSE_BASE_S,
            "resume_jitter_s": containment.RESUME_JITTER_S,
            "deliver_retry": {
                "max_attempts": deliver.max_attempts,
                "base_s": deliver.base_s,
                "cap_s": deliver.cap_s,
                "jitter": "full",
            },
            "doc_wait_s": DOC_WAIT_S,
            "documents_uploaded": drill.uploaded,
        },
        "setup_error": setup_error,
        "teardown_error": teardown_error,
        "interrupted": interrupted,
        "store_cleanup": drill.store_cleanup,
        "passed_count": sum(1 for s in steps if s.passed),
        "steps": [s.as_json() for s in steps],
        "not_covered": list(NOT_COVERED),
        "events": drill.events,
        "log_dir": "(local, not recorded)",
    }
    record["passed"] = (
        setup_error is None
        and teardown_error is None
        and len(steps) == 6
        and all(s.passed for s in steps)
    )
    path, clean = write_record(record, args.out_dir, drill.withheld, fd.path_redactor(log_dir))
    for s in clean["steps"]:
        failed = [c["name"] for c in s["checks"] if not c["ok"]]
        status = "pass" if s["passed"] else "FAIL"
        print(f"{status}  {s['step']}" + (f"  (failed: {'; '.join(failed)})" if failed else ""))
        if s["error"]:
            print(f"      error: {s['error']}")
    print(f"record: {path}\nlogs: {log_dir}")
    if args.keep_db:
        print(
            f"kept: database {args.database} and the store objects of tenant {drill.tenant_id}"
            " (remove both by hand)"
        )
    return 0 if clean["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
