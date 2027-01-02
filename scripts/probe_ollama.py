"""Ollama exposure probe (ADR 0004 Decision and Consequences; follow-up 88).

Runbook: docs/runbooks/ollama.md.

Run from the development laptop (tag:dev). It checks what can be checked from here, records the
maintainer's answers for what cannot (`--manual`), and writes one recorded run,
`docs/runs/ollama-probe-<ts>-<hex>.json`. Standard library only, so the CI `ci-scripts` job can
test it without installing anything.

    cd apps/api
    uv run --no-sync python ../../scripts/probe_ollama.py --manual

What it checks from the laptop (the path the ACL allows):
- the URL is plain http to a literal IPv4 address inside Tailscale's CGNAT range 100.64.0.0/10, on
  the ACL's port 11434 (a host name is refused: it could resolve anywhere);
- `GET /api/version` and `GET /api/tags` answer, and the pinned model is listed with a digest;
- with `--expect-digest`, that the digest is still the pinned one;
- `GET /api/ps`: whether a loaded copy of the model sits wholly in GPU memory;
- with `--generate` (off by default), one generation of at most 1 token.

What it cannot check from here: that other paths are closed. An allowed path that works says
nothing about a device outside the tailnet, a tailnet device without tag:dev, the bind address
or the firewall. Those are asked with `--manual` and recorded as the maintainer's answers
(`"source": "maintainer"`), never as a measurement.

Never written anywhere, printed or logged: the URL and its address. The record keeps only the facts
checked about it ("in 100.64.0.0/10: yes"); not even a hash, since a hash of one of 2^22 addresses
is reversed by trying them all. Replies are untrusted data: size-capped, deadline-bound, no
redirects, no proxy, and only validated fields are kept.

Where the URL and model come from, first found wins (the extract worker's own order,
`providers.ProviderSettings`): `--url`/`--model`, the `INTAKE_OLLAMA_URL`/`INTAKE_OLLAMA_MODEL`
variables, then the files `intake_ollama_url`/`intake_ollama_model` in the extract service's
credentials folder (`INTAKE_CREDENTIALS_DIR`, else `infra/local/credentials/extract/`).

Exit codes: 0 every check passed, 1 a check failed, 2 refused (nothing sent), 3 incomplete
(a manual check not answered, or `--manual` not given).
"""

from __future__ import annotations

import argparse
import http.client
import importlib.util
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Final

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
RUNS_DIR: Final = REPO_ROOT / "docs" / "runs"
DEFAULT_CREDENTIALS_DIR: Final = REPO_ROOT / "infra" / "local" / "credentials" / "extract"

RECORD_FORMAT: Final = "ollama-probe-v1"
RUN_PREFIX: Final = "ollama-probe-"
TAILNET_V4: Final = ipaddress.IPv4Network("100.64.0.0/10")
# Tailscale's own MagicDNS resolver: inside the range, never a peer.
QUAD100: Final = ipaddress.IPv4Address("100.100.100.100")
ACL_PORT: Final = 11434  # infra/tailscale/policy.hujson
MAX_REPLY_BYTES: Final = 1 << 20
DIGEST_RE: Final = re.compile(r"(?:sha256:)?([0-9a-f]{64})")
VERSION_RE: Final = re.compile(r"[0-9A-Za-z.+\-]{1,64}")
MODEL_RE: Final = re.compile(r"[0-9A-Za-z._\-/:]{1,200}")

PASS, FAIL, ERROR, NOT_CHECKED = "pass", "fail", "error", "not_checked"


class Refused(Exception):
    """A configuration the probe will not send a request for. The message never quotes the URL."""


class ProbeError(Exception):
    """A request that got no usable reply. The message is safe to record: it never quotes the URL
    or the exception's own text (which can name the address)."""


@dataclass(frozen=True)
class Target:
    base_url: str  # rebuilt from the parsed parts; never recorded
    address: str  # never recorded
    port: int
    loopback: bool

    def facts(self) -> dict[str, Any]:
        """What the record says about the target, without the address."""
        return {
            "scheme": "http",
            "address_kind": "ipv4-literal",
            "in_tailscale_cgnat_100_64_0_0_10": not self.loopback,
            "loopback_test_mode": self.loopback,
            "port": self.port,
            "address_recorded": False,
        }


@dataclass(frozen=True)
class ManualCheck:
    id: str
    question: str  # "yes" means the control holds
    how: str


MANUAL_CHECKS: Final = (
    ManualCheck(
        "listener_tailscale_ip_only",
        "On the GPU machine, does Ollama listen on port 11434 at the Tailscale IPv4 address only "
        "(not 0.0.0.0, ::, a loopback or a LAN address)?",
        "GPU machine, PowerShell: Get-NetTCPConnection -LocalPort 11434 -State Listen | "
        "Select-Object LocalAddress (runbook ollama.md, step 5)",
    ),
    ManualCheck(
        "firewall_tailscale_interface_only",
        "On the GPU machine, is the 'Intake Ollama (Tailscale only)' inbound rule enabled, and is "
        "there no other inbound rule, allow or block, for ollama.exe or TCP 11434?",
        "GPU machine, PowerShell: the Get-NetFirewallRule commands of runbook ollama.md, step 6",
    ),
    ManualCheck(
        "outside_tailnet_refused",
        "From a device outside the tailnet (Tailscale off), on the GPU machine's LAN, did a TCP "
        "connection to the GPU machine's LAN address on port 11434 fail?",
        "Second device, Tailscale disconnected: Test-NetConnection <LAN address> -Port 11434 "
        "shows TcpTestSucceeded False, or nc -vz -w 5 <LAN address> 11434 fails "
        "(runbook ollama.md, step 9)",
    ),
    ManualCheck(
        "untagged_tailnet_device_refused",
        "From a tailnet device without tag:dev, did a TCP connection to the GPU machine's "
        "Tailscale address on port 11434 fail?",
        "A tailnet device that is not tag:dev: Test-NetConnection <Tailscale address> -Port 11434 "
        "shows TcpTestSucceeded False (runbook ollama.md, step 9)",
    ),
    ManualCheck(
        "console_policy_matches_repo",
        "Does the policy in the Tailscale admin console match infra/tailscale/policy.hujson at "
        "this commit, and did its tests pass when it was saved?",
        "Admin console > Access controls: compare with the committed file (runbook ollama.md, "
        "step 7)",
    ),
    ManualCheck(
        "devices_tagged",
        "Is the GPU machine tagged tag:gpu, the laptop tag:dev, and does no other device carry "
        "either tag?",
        "Admin console > Machines: the tag column (runbook ollama.md, step 8)",
    ),
)


# --- Target -----------------------------------------------------------------------------------


def parse_target(url: str, *, allow_loopback: bool = False) -> Target:
    """The URL as a target the probe may call, or Refused. Messages never quote the URL."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
        port = parts.port
    except ValueError as exc:
        raise Refused("the URL does not parse (or its port is not a number)") from exc
    if parts.scheme != "http":
        raise Refused("the URL must be plain http:// (Ollama serves no TLS; ADR 0004)")
    if parts.username is not None or parts.password is not None:
        raise Refused("the URL must not carry a user name or password")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise Refused("the URL must be the server root: no path, query or fragment")
    if port is None:
        raise Refused(f"the URL must name its port explicitly (the ACL allows {ACL_PORT})")
    try:
        address = ipaddress.ip_address(parts.hostname or "")
    except ValueError as exc:
        raise Refused(
            "the URL must use the GPU machine's Tailscale IPv4 address, not a host name "
            "(a name can resolve outside the tailnet)"
        ) from exc
    if not isinstance(address, ipaddress.IPv4Address):
        raise Refused("the URL must use an IPv4 address (OLLAMA_HOST is bound to the IPv4 one)")
    if allow_loopback and address == ipaddress.IPv4Address("127.0.0.1"):
        return Target(f"http://{address}:{port}", str(address), port, loopback=True)
    if address not in TAILNET_V4:
        raise Refused("the URL's address is not in Tailscale's range 100.64.0.0/10")
    if address == QUAD100:
        raise Refused("that is Tailscale's own resolver address (quad100), not the GPU machine")
    return Target(f"http://{address}:{port}", str(address), port, loopback=False)


def _setting(flag: str | None, env: str, credentials_dir: Path) -> str | None:
    """Flag, then environment variable, then the credentials file of the same name (lowercase)."""
    if flag:
        return flag
    value = os.environ.get(env)
    if value:
        return value
    path = credentials_dir / env.lower()
    if path.is_file():
        return path.read_text(encoding="utf-8").strip() or None
    return None


# --- Requests ---------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # urllib then raises HTTPError for the 3xx: a redirect is never followed


def _opener() -> urllib.request.OpenerDirector:
    # ProxyHandler({}): never send the request through an HTTP(S)_PROXY from the environment.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _safe_reason(exc: BaseException) -> str:
    """A short description of a network failure that can't contain the address."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        return _safe_reason(reason) if isinstance(reason, BaseException) else "unreachable"
    if isinstance(exc, TimeoutError):  # socket.timeout is TimeoutError since 3.10
        return "timed out"
    if isinstance(exc, ConnectionRefusedError):
        return "connection refused"
    if isinstance(exc, ConnectionResetError):
        return "connection reset"
    if isinstance(exc, http.client.HTTPException):
        return f"bad HTTP reply ({type(exc).__name__})"
    return f"network error ({type(exc).__name__})"


def request_json(
    target: Target, path: str, timeout_s: float, body: dict[str, Any] | None = None
) -> Any:
    """One request, its reply as parsed JSON. Bounded by `timeout_s` per socket operation and as
    an overall deadline checked between reads (so at most about twice `timeout_s`)."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 (scheme checked: http only, parse_target)
        target.base_url + path,
        data=data,
        method="GET" if body is None else "POST",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    deadline = time.monotonic() + timeout_s
    chunks: list[bytes] = []
    size = 0
    try:
        with _opener().open(req, timeout=timeout_s) as reply:
            while chunk := reply.read(65536):
                size += len(chunk)
                if size > MAX_REPLY_BYTES:
                    raise ProbeError(f"reply over {MAX_REPLY_BYTES} bytes")
                if time.monotonic() > deadline:
                    raise ProbeError("timed out")
                chunks.append(chunk)
    except ProbeError:
        raise
    except (OSError, http.client.HTTPException) as exc:  # URLError and HTTPError are OSErrors
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
        raise ProbeError(_safe_reason(exc)) from None
    try:
        return json.loads(b"".join(chunks))
    except ValueError:
        raise ProbeError("reply is not JSON") from None


# --- Checks -----------------------------------------------------------------------------------


def _check(id_: str, result: str, detail: str, **extra: Any) -> dict[str, Any]:
    return {"id": id_, "source": "laptop", "result": result, "detail": detail, **extra}


def _digest(value: object) -> str | None:
    """The digest as 64 lowercase hex, without a `sha256:` prefix: the form `/api/tags` gives,
    which the eval records (`model_digest_requested`) and the extract worker stores
    (`extraction_runs.model_digest`), so the three compare as strings."""
    if isinstance(value, str) and (m := DIGEST_RE.fullmatch(value.strip().lower())):
        return m.group(1)
    return None


def _entry(models: object, model: str) -> dict[str, Any] | None:
    """The listing entry for `model` (by `name` or `model`, as `OllamaProvider._digest` does)."""
    if not isinstance(models, list):
        return None
    for item in models:
        if isinstance(item, dict) and model in (item.get("name"), item.get("model")):
            return item
    return None


def laptop_checks(
    target: Target,
    model: str,
    *,
    expect_digest: str | None,
    timeout_s: float,
    generate: bool,
    generate_timeout_s: float,
) -> list[dict[str, Any]]:
    checks = [
        _check(
            "url_tailnet_address",
            PASS,
            "loopback (test mode)"
            if target.loopback
            else "literal IPv4 in 100.64.0.0/10, plain http, server root",
        )
    ]
    if target.loopback:
        checks.append(_check("url_acl_port", NOT_CHECKED, "test mode"))
    elif target.port == ACL_PORT:
        checks.append(_check("url_acl_port", PASS, f"port {ACL_PORT}, the ACL's"))
    else:
        checks.append(_check("url_acl_port", FAIL, f"not {ACL_PORT}: the ACL allows only that"))

    try:
        reply = request_json(target, "/api/version", timeout_s)
        version = reply.get("version") if isinstance(reply, dict) else None
        if isinstance(version, str) and VERSION_RE.fullmatch(version):
            checks.append(_check("api_version", PASS, "answered", ollama_version=version))
        else:
            checks.append(_check("api_version", FAIL, "answered without a recognisable version"))
    except ProbeError as exc:
        checks.append(_check("api_version", ERROR, str(exc)))

    digest: str | None = None
    try:
        reply = request_json(target, "/api/tags", timeout_s)
        models = reply.get("models") if isinstance(reply, dict) else None
        if not isinstance(models, list):
            checks.append(_check("api_tags", FAIL, "answered without a models list"))
            checks.append(_check("model_present", NOT_CHECKED, "no models list"))
        else:
            checks.append(_check("api_tags", PASS, "answered", models_listed=len(models)))
            entry = _entry(models, model)
            digest = _digest(entry.get("digest")) if entry else None
            if entry is None:
                checks.append(_check("model_present", FAIL, "the pinned model is not listed"))
            elif digest is None:
                checks.append(_check("model_present", FAIL, "listed without a sha256 digest"))
            else:
                checks.append(_check("model_present", PASS, "listed", model_digest=digest))
    except ProbeError as exc:
        checks.append(_check("api_tags", ERROR, str(exc)))
        checks.append(_check("model_present", NOT_CHECKED, "no listing"))

    if expect_digest is None:
        checks.append(_check("digest_pinned", NOT_CHECKED, "no --expect-digest given"))
    elif digest is None:
        checks.append(_check("digest_pinned", NOT_CHECKED, "no digest to compare"))
    elif digest == expect_digest:
        checks.append(_check("digest_pinned", PASS, "the listed digest is the pinned one"))
    else:
        checks.append(_check("digest_pinned", FAIL, "the listed digest is not the pinned one"))

    if generate:
        body = {
            "model": model,
            "prompt": "Reply with one word.",
            "stream": False,
            "options": {"num_predict": 1, "temperature": 0},
        }
        started = time.monotonic()
        try:
            reply = request_json(target, "/api/generate", generate_timeout_s, body)
            elapsed_ms = round((time.monotonic() - started) * 1000)
            if isinstance(reply, dict) and reply.get("done") is True:
                checks.append(
                    _check(
                        "generate_one_token",
                        PASS,
                        "one generation of at most 1 token finished",
                        elapsed_ms_including_load=elapsed_ms,
                    )
                )
            else:
                checks.append(_check("generate_one_token", FAIL, "reply did not say done"))
        except ProbeError as exc:
            checks.append(_check("generate_one_token", ERROR, str(exc)))
    else:
        checks.append(_check("generate_one_token", NOT_CHECKED, "off (--generate not given)"))

    try:
        reply = request_json(target, "/api/ps", timeout_s)
        entry = _entry(reply.get("models") if isinstance(reply, dict) else None, model)
        size = entry.get("size") if entry else None
        vram = entry.get("size_vram") if entry else None
        if entry is None:
            checks.append(
                _check("gpu_offload", NOT_CHECKED, "the model is not loaded (--generate loads it)")
            )
        elif not (isinstance(size, int) and isinstance(vram, int) and size > 0 and vram >= 0):
            checks.append(_check("gpu_offload", FAIL, "loaded, without usable size fields"))
        else:
            percent = min(100, vram * 100 // size)
            result = PASS if vram >= size else FAIL
            checks.append(_check("gpu_offload", result, f"{percent}% in GPU memory"))
    except ProbeError as exc:
        checks.append(_check("gpu_offload", ERROR, str(exc)))
    return checks


def manual_checks(ask: Callable[[str], str]) -> list[dict[str, Any]]:
    """The maintainer's answers: yes, no, or skip (recorded as not answered)."""
    out = []
    for check in MANUAL_CHECKS:
        answer = ""
        while answer not in ("yes", "no", "skip"):
            try:
                answer = ask(f"{check.question}\n  How: {check.how}\n  [yes/no/skip] ")
            except EOFError:  # no terminal: the rest stay unanswered
                answer = "skip"
            answer = answer.strip().lower()
            answer = {"y": "yes", "n": "no", "s": "skip", "": "skip"}.get(answer, answer)
        result = {"yes": PASS, "no": FAIL}.get(answer, NOT_CHECKED)
        out.append(
            {
                "id": check.id,
                "source": "maintainer",
                "question": check.question,
                "how": check.how,
                "answer": answer if answer != "skip" else None,
                "result": result,
            }
        )
    return out


REQUIRED_PASS: Final = ("url_tailnet_address", "api_version", "api_tags", "model_present")
# Not checked (no `--generate`, or the model not loaded): the record is incomplete, never a
# pass that could be cited for the GPU path.
COMPLETE_REQUIRES: Final = ("generate_one_token", "gpu_offload")


def overall(checks: Sequence[dict[str, Any]], manual: Sequence[dict[str, Any]] | None) -> str:
    """fail if any check failed, errored or a required one did not pass; incomplete if the
    generation or the GPU offload was not checked, or a manual check is unanswered (or none were
    asked); pass otherwise."""
    by_id = {c["id"]: c["result"] for c in checks}
    if any(r in (FAIL, ERROR) for r in by_id.values()):
        return "fail"
    if any(by_id.get(i) != PASS for i in REQUIRED_PASS):
        return "fail"
    if manual is not None and any(m["result"] == FAIL for m in manual):
        return "fail"
    if any(by_id.get(i) != PASS for i in COMPLETE_REQUIRES):
        return "incomplete"
    if manual is None or any(m["result"] != PASS for m in manual):
        return "incomplete"
    return "pass"


# --- Record -----------------------------------------------------------------------------------


TREE_STATE: Final = REPO_ROOT / "evals" / "src" / "intake_evals" / "tree_state.py"


def _tree_state() -> ModuleType:
    """The recorders' shared `intake_evals.tree_state` (standard library only), loaded by path so
    this script still needs no installed package (the CI `ci-scripts` job)."""
    module = sys.modules.get("intake_evals.tree_state")
    if module is None:
        spec = importlib.util.spec_from_file_location("intake_evals_tree_state", TREE_STATE)
        if spec is None or spec.loader is None:  # pragma: no cover - the file is in the repo
            raise ImportError(f"cannot load {TREE_STATE.name}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


tree_state = _tree_state()


def git_snapshot() -> tuple[str, bool, dict[str, Any]]:
    """(short SHA, old dirty flag, `tree_state` block): the flag keeps its old meaning (any
    change, untracked files included; dirty when git fails), the block keeps tracked changes and
    untracked paths apart (follow-up 523). 'unknown', dirty and an unverified block if git cannot
    answer."""
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown", True, tree_state.unknown()
    tree = tree_state.working_tree(REPO_ROOT)
    return sha or "unknown", tree_state.legacy_dirty(tree), tree


def git_state() -> tuple[str, bool]:
    """(short SHA, working tree dirty), the old pair; 'unknown' and dirty if git cannot answer."""
    sha, dirty, _ = git_snapshot()
    return sha, dirty


def _tree_of(git: Sequence[Any]) -> dict[str, Any]:
    """The block of a `git_snapshot` triple; a pair (no block) claims nothing (follow-up 523)."""
    if len(git) > 2 and isinstance(git[2], Mapping):
        return dict(git[2])
    found: dict[str, Any] = tree_state.unknown()
    return found


def new_run_id(started: datetime) -> str:
    stamp = f"{started:%Y%m%d-%H%M%S}-{started.microsecond // 1000:03d}"
    return f"{RUN_PREFIX}{stamp}-{secrets.token_hex(2)}"


LIMITS: Final = (
    "Laptop checks show the allowed path (tag:dev to tag:gpu, TCP 11434) works; they cannot "
    "show any other path is closed.",
    "Manual checks are the maintainer's answers, not measurements.",
    "The address is not recorded, nor a hash of it (reversible over 100.64.0.0/10).",
)


def build_record(
    *,
    run_id: str,
    started: datetime,
    git: tuple[str, bool] | tuple[str, bool, Mapping[str, Any]],
    target: Target,
    model: str,
    expect_digest: str | None,
    timeouts: dict[str, float],
    generate: bool,
    checks: list[dict[str, Any]],
    manual: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    return {
        "record_format": RECORD_FORMAT,
        "run_id": run_id,
        "date": started.isoformat(),
        "git_sha": git[0],
        "working_tree_dirty": git[1],
        "working_tree": _tree_of(git),
        "test_mode": target.loopback,
        "target": target.facts(),
        "model_requested": model,
        "expected_digest": expect_digest,
        "timeouts_s": timeouts,
        "generate_requested": generate,
        "checks": checks,
        "manual_checks": manual if manual is not None else "not recorded (--manual not given)",
        "overall": overall(checks, manual),
        "limits": list(LIMITS),
    }


def write_record(record: dict[str, Any], out_dir: Path, address: str) -> Path:
    text = json.dumps(record, indent=2, ensure_ascii=True) + "\n"
    if address in text:  # belt and braces: no field may carry the address
        raise Refused("the record would contain the address; not written")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{record['run_id']}.json"
    with path.open("x", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    return path


# --- CLI --------------------------------------------------------------------------------------


def _bounded(low: float, high: float) -> Callable[[str], float]:
    def parse(value: str) -> float:
        number = float(value)
        if not low < number <= high:
            raise argparse.ArgumentTypeError(f"must be in ({low}, {high}]")
        return number

    return parse


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Probe the Ollama GPU machine over Tailscale (docs/runbooks/ollama.md)."
    )
    p.add_argument("--url", help="default: INTAKE_OLLAMA_URL, then the extract credentials file")
    p.add_argument("--model", help="default: INTAKE_OLLAMA_MODEL, then the credentials file")
    p.add_argument("--credentials-dir", type=Path, help="default: the extract service's folder")
    p.add_argument(
        "--expect-digest", help="the 64-hex digest (sha256: optional) the model must still have"
    )
    p.add_argument("--timeout", type=_bounded(0, 30), default=5.0, help="per request, seconds")
    p.add_argument("--generate", action="store_true", help="one 1-token generation (off)")
    p.add_argument("--generate-timeout", type=_bounded(0, 300), default=120.0)
    p.add_argument("--manual", action="store_true", help="ask and record the manual checks")
    p.add_argument("--out-dir", type=Path, default=RUNS_DIR)
    p.add_argument("--allow-loopback", action="store_true", help=argparse.SUPPRESS)  # tests only
    return p


def main(
    argv: Sequence[str] | None = None,
    *,
    ask: Callable[[str], str] = input,
    git: Callable[[], tuple[str, bool] | tuple[str, bool, Mapping[str, Any]]] = git_snapshot,
) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.allow_loopback and args.out_dir.resolve() == RUNS_DIR.resolve():
            raise Refused("a loopback (test mode) probe is never written to docs/runs/")
        credentials = args.credentials_dir or Path(
            os.environ.get("INTAKE_CREDENTIALS_DIR") or DEFAULT_CREDENTIALS_DIR
        )
        url = _setting(args.url, "INTAKE_OLLAMA_URL", credentials)
        model = _setting(args.model, "INTAKE_OLLAMA_MODEL", credentials)
        if url is None:
            raise Refused("no Ollama URL: --url, INTAKE_OLLAMA_URL or the credentials file")
        if model is None or not MODEL_RE.fullmatch(model) or ":" not in model.rsplit("/", 1)[-1]:
            raise Refused("the model must be set and carry an explicit tag, such as name:9b")
        if "latest" in model.lower():
            raise Refused("the model must be pinned, not a 'latest' alias")
        expect = None
        if args.expect_digest is not None:
            expect = _digest(args.expect_digest.strip().lower())
            if expect is None:
                raise Refused("--expect-digest must be 64 hex, with or without sha256:")
        target = parse_target(url, allow_loopback=args.allow_loopback)
        found = git()
        sha, dirty = found[0], found[1]
        if sha == "unknown" and not target.loopback:
            raise Refused("git could not name the commit: a recorded run must carry its SHA")
    except Refused as exc:
        print(f"ollama probe: refused: {exc}", file=sys.stderr)
        return 2

    started = datetime.now(UTC)
    run_id = new_run_id(started)
    checks = laptop_checks(
        target,
        model,
        expect_digest=expect,
        timeout_s=args.timeout,
        generate=args.generate,
        generate_timeout_s=args.generate_timeout,
    )
    manual = manual_checks(ask) if args.manual else None
    record = build_record(
        run_id=run_id,
        started=started,
        git=found,
        target=target,
        model=model,
        expect_digest=expect,
        timeouts={"request": args.timeout, "generate": args.generate_timeout},
        generate=args.generate,
        checks=checks,
        manual=manual,
    )
    try:
        path = write_record(record, args.out_dir, target.address)
    except (Refused, OSError) as exc:
        print(f"ollama probe: record not written: {exc}", file=sys.stderr)
        return 2
    for check in [*checks, *(manual or [])]:
        note = check.get("detail") or check.get("answer") or "not answered"
        print(f"  {check['result']:<12} {check['id']}: {note}")
    unchecked = [c["id"] for c in [*checks, *(manual or [])] if c["result"] == NOT_CHECKED]
    summary = f"; not checked: {', '.join(unchecked)}" if unchecked else ""
    print(f"ollama probe {run_id}: {record['overall']}{summary}; record {path.name}")
    tree = record["working_tree"]
    # Untracked records under docs/runs/ or docs/incidents/ alone don't count (follow-up 523);
    # with no verified block, the old flag decides.
    if not tree_state.is_clean(tree) if tree.get("verified") is True else dirty:
        print("  note: the working tree is dirty; re-run on a clean commit before citing it")
    return {"pass": 0, "fail": 1}.get(record["overall"], 3)


if __name__ == "__main__":
    sys.exit(main())
