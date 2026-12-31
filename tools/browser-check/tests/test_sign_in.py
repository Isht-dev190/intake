"""The sign-in mode's pure logic: arguments, the accounts' plan, the operator commands, the record
block, the outcome rules and the redaction of secrets. No database and no app: the operator CLIs
are faked; the main() tests use the fixture server only for the web probe."""

from __future__ import annotations

import json
import re
import struct
import subprocess
import zlib
from pathlib import Path
from typing import Any
from uuid import UUID

import check_screens as cs
import pytest
import sign_in as si

REPO = Path(__file__).resolve().parents[3]
API_SRC = REPO / "apps" / "api" / "src" / "intake_api"
WEB_SRC = REPO / "apps" / "web" / "src"
SECOND_ID = "0d6f7a8e-1c2b-4f3a-9e8d-7c6b5a4f3e2d"
RUN_ID = "browser-check-20261229-153000-ab12"


def _args(*extra: str) -> Any:
    return cs.parse_args(list(extra))


def _web(path: str) -> str:
    return (WEB_SRC / path).read_text(encoding="utf-8")


# --- arguments --------------------------------------------------------------------------------


def test_defaults_keep_todays_behaviour() -> None:
    args = _args()
    assert args.sign_in is False
    assert args.web_requires_sign_in is False
    assert args.first_tenant is None


def test_sign_in_defaults_to_the_local_dev_tenant() -> None:
    args = _args("--sign-in")
    assert args.first_tenant == si.LOCAL_DEV_TENANT_ID


@pytest.mark.parametrize(
    "argv",
    [
        ["--web-requires-sign-in"],
        ["--first-tenant", "00000000-0000-4000-8000-000000000002"],
        ["--sign-in", "--showcase-only", "--showcase-url", "http://127.0.0.1:4000"],
        ["--sign-in", "--first-tenant", "00000000-0000-4000-8000-000000000001"],
        ["--sign-in", "--first-tenant", "not-a-uuid"],
        ["--sign-in", "--max-documents", "0"],
    ],
)
def test_bad_sign_in_arguments_are_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        _args(*argv)
    assert exc.value.code == 2


def test_uuid_type_for_first_tenant() -> None:
    args = _args("--sign-in", "--first-tenant", SECOND_ID)
    assert args.first_tenant == UUID(SECOND_ID)
    w = si.Withheld()
    run = si.SignInRun(RUN_ID, args, si.Admin(w), w)
    assert run.plan.first_tenant == args.first_tenant


# --- app copy and markup the checks read ------------------------------------------------------


def test_the_fixed_ids_and_names_match_the_api_and_the_web_app() -> None:
    tenancy = (API_SRC / "tenancy.py").read_text(encoding="utf-8")
    assert f'LOCAL_DEV_TENANT_ID = UUID("{si.LOCAL_DEV_TENANT_ID}")' in tenancy
    assert f'PUBLIC_SAMPLES_TENANT_ID = UUID("{si.PUBLIC_SAMPLES_TENANT_ID}")' in tenancy
    assert f'"{si.LOCAL_DEV_NAME}"' in (API_SRC / "tenants.py").read_text(encoding="utf-8")
    assert f'SESSION_COOKIE = "{si.SESSION_COOKIE}"' in _web("lib/auth-cookie.ts")
    page = _web("app/sign-in/page.tsx")
    assert si.SIGNED_OUT_TEXT in page and si.SESSION_ENDED_NOTE in page
    assert si.WRONG_SIGN_IN_TEXT in _web("lib/auth.ts")
    review = _web("lib/review.ts")
    assert "case 401:\n    case 403:" in review and 'kind: "signed_out"' in review  # 850
    workbench = _web("app/review/review-workbench.tsx")
    assert f'title = "{si.REVIEW_ENDED_TITLE}";' in workbench
    assert "{showSignIn ? (" in workbench and "<SignInAgain" in workbench
    assert 'aria-hidden="true">✗ </span>' in workbench  # ALERT_HEADING_JS leaves it out
    assert si.NOT_FOUND_TITLE in _web("app/documents/[id]/not-found.tsx")


def test_the_error_titles_are_the_apps_error_pages() -> None:
    pages = ["app/error.tsx", "app/documents/error.tsx", "app/review/error.tsx"]
    pages += ["app/runs/error.tsx", "app/integrations/drive/error.tsx"]
    pages += ["app/integrations/imap/error.tsx"]
    titles = set()
    for path in pages:
        match = re.search(r"<h1[^>]*>([^<]+)</h1>", _web(path))
        assert match is not None, path
        titles.add(match.group(1).strip())
    assert titles == si.ERROR_TITLES


def test_the_header_markers_are_the_apps() -> None:
    """HEADER_JS reads the menu button by these (components/account-menu.tsx) and the signed-out
    state by these (components/account-header.tsx)."""
    menu = _web("components/account-menu.tsx")
    assert '<span className="sr-only">Account: </span>' in menu
    assert '<span className="truncate">{label}</span>' in menu
    assert '<span className="truncate text-muted">' in menu
    assert "aria-expanded={open}" in menu
    assert "Account:" in si.HEADER_JS and "span.truncate" in si.HEADER_JS
    header = _web("components/account-header.tsx")
    assert 'note="Your session ended."' in header
    assert '<Link href="/sign-in">Sign in</Link>' in header
    assert "Your session ended." in si.HEADER_JS
    assert "<header" in _web("app/layout.tsx")


# --- the plan ---------------------------------------------------------------------------------


def _api_email_pattern() -> re.Pattern[str]:
    source = (API_SRC / "sessions.py").read_text(encoding="utf-8")
    match = re.search(r'^EMAIL = re\.compile\(r"(.+)"\)$', source, re.MULTILINE)
    assert match is not None
    return re.compile(match.group(1))


def test_the_plan_makes_names_the_operator_clis_accept() -> None:
    plan = si.plan_accounts(RUN_ID, si.LOCAL_DEV_TENANT_ID)
    email = _api_email_pattern()
    assert email.fullmatch(plan.first_email) and email.fullmatch(plan.second_email)
    assert plan.first_email != plan.second_email
    assert plan.first_email.endswith("@example.test")
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", plan.second_tenant_slug)  # migration 0001
    assert 1 <= len(plan.second_tenant_name) <= 100
    other = si.plan_accounts("browser-check-20261229-153001-ab12", si.LOCAL_DEV_TENANT_ID)
    assert other.second_tenant_name != plan.second_tenant_name  # tenant names are unique


@pytest.mark.parametrize("run_id", ["", "browser-check-", "browser-check-a b", "x" * 80])
def test_the_plan_refuses_a_run_id_this_tool_does_not_make(run_id: str) -> None:
    with pytest.raises(ValueError, match="run id"):
        si.plan_accounts(run_id, si.LOCAL_DEV_TENANT_ID)


def test_passwords_are_new_each_time_and_one_stdin_line() -> None:
    a, b = si.new_password(), si.new_password()
    assert a != b
    assert 12 <= len(a) <= 1024  # sessions.PASSWORD_MIN, PASSWORD_MAX
    assert a.strip() == a and "\n" not in a and "\r" not in a


def test_parse_tenant_id() -> None:
    assert si.parse_tenant_id(f"{SECOND_ID}\n") == SECOND_ID
    for bad in ("", "created tenant x\n", f"{SECOND_ID} extra\n"):
        with pytest.raises(si.AdminError):
            si.parse_tenant_id(bad)


# --- the rows block ---------------------------------------------------------------------------


def test_rows_block_never_claims_a_row_it_only_narrows() -> None:
    unset = si.rows_block(False)
    required = si.rows_block(True)
    assert set(unset["can_close_if_all_pass"]) == {"108", "298", "850"}
    assert set(required["can_close_if_all_pass"]) == {"108", "298", "320", "850"}
    for block in (unset, required):
        close, narrow = block["can_close_if_all_pass"], block["narrows_only"]
        assert not set(close) & set(narrow)
        assert {"112", "114", "132", "334"} <= set(narrow)
        assert all(text.startswith("left:") for text in narrow.values())
    assert "320" in unset["narrows_only"]
    assert "approve, edit and reject" in required["narrows_only"]["114"]
    assert "sign-out-failed" in required["narrows_only"]["132"]
    assert "code changes" in required["narrows_only"]["334"]


# --- the redaction ----------------------------------------------------------------------------


def test_withheld_redacts_every_secret_wherever_it_is() -> None:
    w = si.Withheld()
    secret = w.add("s3cret-value-123")
    token = w.add("ises_" + "a" * 26 + "_" + "b" * 52)
    record = {
        "a": f"before {secret} after",
        "list": [token, {"nested": (secret,)}],
        secret: 1,
        "n": 3,
        "none": None,
    }
    out, found = w.redact(record)
    text = json.dumps(out)
    assert secret not in text and token not in text
    assert found == 4
    assert out["a"] == "before [withheld] after"
    assert out["n"] == 3 and out["none"] is None
    assert w.redact({"clean": "nothing here"}) == ({"clean": "nothing here"}, 0)


def test_withheld_refuses_a_short_secret() -> None:
    with pytest.raises(ValueError, match="short"):
        si.Withheld().add("abc")


def test_say_redacts_console_text() -> None:
    w = si.Withheld()
    secret = w.add(si.new_password())
    assert cs._say(w, f"- check x: {secret}") == "- check x: [withheld]"
    assert cs._say(None, f"plain {secret}") == f"plain {secret}"  # no sign-in mode, no secrets


def test_results_are_scrubbed_before_they_are_clipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A secret near the clip boundary would be cut into a piece no redaction matches (L2)."""
    w = si.Withheld()
    secret = w.add(si.new_password())
    monkeypatch.setattr(cs, "SCRUBBERS", [w.scrub])
    screen = cs.Screen("/x", "", si.BUILD)
    screen.add("a check", False, "x" * (cs.MAX_TEXT * 2 - 10) + secret)
    clipped = cs._clip("y" * (cs.MAX_TEXT - 10) + secret)
    assert secret[:8] not in screen.checks[0].detail and secret[:8] not in clipped
    assert w.hits == 2
    assert si.leak_screen(w, [screen]) is not None  # a scrubbed secret still fails the run


def test_a_secret_in_the_results_fails_the_run() -> None:
    w = si.Withheld()
    secret = w.add(si.new_password())
    clean = cs.Screen("/sign-in (first account)", "http://127.0.0.1:3010/sign-in", si.BUILD)
    clean.add("a wrong password shows the error", True, "Wrong workspace, email or password.")
    assert si.leak_screen(w, [clean]) is None
    leaky = cs.Screen("/sign-in (wrong password)", "", si.BUILD)
    leaky.add("a wrong password shows the error", False, f"page said {secret}")
    leak = si.leak_screen(w, [clean, leaky])
    assert leak is not None and not leak.ok
    assert secret not in json.dumps(leak.as_dict())


def test_a_secret_withheld_from_the_record_fails_the_exit_code() -> None:
    record: dict[str, Any] = {
        "error": None,
        "summary": {"failed": 0, "not_checked": 0},
        "sign_in": {"secrets_withheld_from_record": 1},
    }
    assert cs.exit_code(record) == 1
    record["sign_in"]["secrets_withheld_from_record"] = 0
    assert cs.exit_code(record) == 0


# --- the operator commands --------------------------------------------------------------------


class FakeCli:
    """Stands in for `uv run --no-sync --directory apps/api <tool> ...`."""

    def __init__(self, fail_on: str | None = None, stderr: str = "") -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_on = fail_on
        self.stderr = stderr

    def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append({"argv": argv, "input": kw.get("input")})
        tool_args = " ".join(argv[argv.index("--directory") + 2 :])
        if self.fail_on and self.fail_on in tool_args:
            return subprocess.CompletedProcess(argv, 1, "", self.stderr)
        out = f"{SECOND_ID}\n" if "intake-tenants" in argv else "ok\n"
        return subprocess.CompletedProcess(argv, 0, out, "")


def _run(cli: FakeCli, *extra: str) -> si.SignInRun:
    w = si.Withheld()
    admin = si.Admin(w, Path("/nowhere/apps/api"), cli)
    return si.SignInRun(RUN_ID, _args("--sign-in", *extra), admin, w)


def _tools(cli: FakeCli) -> list[list[str]]:
    return [
        c["argv"][c["argv"].index("--directory") + 2 : c["argv"].index("--directory") + 4]
        for c in cli.calls
    ]


def test_prepare_and_cleanup_run_the_operator_clis_with_passwords_on_stdin_only() -> None:
    cli = FakeCli()
    run = _run(cli)
    run.prepare()
    run.cleanup()
    run.cleanup()  # once only
    assert _tools(cli) == [
        ["intake-tenants", "create"],
        ["intake-users", "create"],
        ["intake-users", "create"],
        ["intake-users", "disable"],
        ["intake-users", "disable"],
    ]
    assert all(c["argv"][:3] == ["uv", "run", "--no-sync"] for c in cli.calls)
    passwords = [a.password for a in run.accounts.values()]
    assert [c["input"] for c in cli.calls[1:3]] == [p + "\n" for p in passwords]
    assert all(p not in " ".join(c["argv"]) for c in cli.calls for p in passwords)
    first, second = run.accounts["first"], run.accounts["second"]
    assert first.tenant_id == str(si.LOCAL_DEV_TENANT_ID)
    assert first.tenant_name == "Local development"
    assert second.tenant_id == SECOND_ID
    assert first.at_end == "disabled" and second.at_end == "disabled"
    block = run.block()
    text = json.dumps(block)
    assert all(p not in text for p in passwords)
    assert "password" not in json.dumps(block["accounts"])
    assert block["accounts"][0]["role"] == "first" and block["accounts"][1]["role"] == "second"
    assert block["second_tenant"]["id"] == second.tenant_id
    assert "two accounts" in block["writes"] and "tenant stays" in block["writes"]
    assert "idle timeout" in block["ended_session"]
    assert block["rows"] == si.rows_block(False)
    assert any("stays" in n for n in block["notes"])  # no tenant delete: said, not hidden
    assert block["admin_commands"][0]["command"].startswith("intake-tenants create --name")
    assert all(c["exit_code"] == 0 for c in block["admin_commands"])
    assert "/nowhere" not in text  # no local path in the record


def test_a_failing_cli_is_an_admin_error_with_its_last_line_only() -> None:
    w = si.Withheld()
    secret = w.add(si.new_password())
    stderr = (
        "Traceback (most recent call last):\n"
        '  File "C:\\Users\\someone\\intake\\apps\\api\\x.py", line 3\n'
        f"intake-users: boom {secret} at /home/someone/intake/apps/api\n"
    )
    cli = FakeCli(fail_on="intake-users create", stderr=stderr)
    admin = si.Admin(w, Path("apps/api"), cli)
    with pytest.raises(si.AdminError) as exc:
        admin.run("intake-users", ["create", "--tenant", "t", "--email", "e"], stdin=secret)
    message = str(exc.value)
    assert "exited 1" in message and "intake-users: boom [withheld] at <path>" in message
    assert secret not in message and "someone" not in message and "Traceback" not in message
    assert admin.commands == [
        {"command": "intake-users create --tenant t --email e", "exit_code": 1}
    ]


def test_stderr_summary() -> None:
    assert si.stderr_summary("") == "no message"
    assert si.stderr_summary("a\nD:\\x\\y.py failed\n\n") == "<path> failed"


def test_a_cli_that_cannot_start_is_an_admin_error() -> None:
    def missing(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("uv")

    admin = si.Admin(si.Withheld(), Path("apps/api"), missing)
    with pytest.raises(si.AdminError, match="FileNotFoundError"):
        admin.run("intake-tenants", ["list"])


def test_an_account_whose_create_failed_is_still_disabled_and_absent_is_fine() -> None:
    cli = FakeCli(fail_on=f"intake-users create --tenant {SECOND_ID}")
    run = _run(cli)
    with pytest.raises(si.AdminError):
        run.prepare()
    # The create may have landed before it failed: disable it too; "no such account" is fine.
    cli.fail_on = f"intake-users disable --tenant {SECOND_ID}"
    cli.stderr = "intake-users: no such account in that tenant\n"
    run.cleanup()
    assert run.accounts["first"].created and not run.accounts["second"].created
    assert len([c for c in cli.calls if "disable" in c["argv"]]) == 2
    assert run.accounts["first"].at_end == "disabled"
    assert run.accounts["second"].at_end == "absent"
    assert not any("was not disabled" in n for n in run.notes)


def test_a_failed_disable_is_noted() -> None:
    cli = FakeCli()
    run = _run(cli)
    run.prepare()
    cli.fail_on, cli.stderr = "intake-users disable", "intake-users: database unreachable\n"
    run.cleanup()
    assert run.accounts["first"].at_end == "not disabled"
    assert sum("was not disabled" in n for n in run.notes) == 2


# --- outcomes and helpers ---------------------------------------------------------------------


def test_ended_outcome() -> None:
    ended = {"ended": True, "sign_in_link": True}
    assert si.ended_outcome("/sign-in", {}, 0)[0] is True
    assert si.ended_outcome("/documents", ended, 0)[0] is True
    # Negative: data shown, or no word that the session ended.
    assert si.ended_outcome("/documents", ended, 3)[0] is False
    assert si.ended_outcome("/documents", {"ended": False, "sign_in_link": True}, 0)[0] is False
    assert si.ended_outcome("/runs", {"ended": True, "sign_in_link": False}, 0)[0] is False


def test_document_outcome() -> None:
    ended = {"ended": True}
    assert si.document_outcome("/sign-in", "", {})[0] is True
    assert si.document_outcome("/documents/x", "Document not found", {})[0] is True
    assert si.document_outcome("/documents/x", "Can\u2019t reach the Intake API", ended)[0]
    # Negative: the result view (its h1 is the file name), or an error page with no ended note.
    assert si.document_outcome("/documents/x", "cord-v2-dev-0001.png", ended)[0] is False
    assert si.document_outcome("/documents/x", "Something went wrong", {})[0] is False


def test_image_outcome() -> None:
    assert si.image_outcome(502, "text/plain", "", need_redirect=False)[0] is True
    assert si.image_outcome(200, "image/png", "", need_redirect=False)[0] is False
    assert si.image_outcome(307, "", "/sign-in", need_redirect=True)[0] is True
    assert si.image_outcome(307, "", "http://h/sign-in", need_redirect=True)[0] is True
    # Negative: with sign-in required, a refusal that is not the redirect.
    assert si.image_outcome(502, "text/plain", "", need_redirect=True)[0] is False
    assert si.image_outcome(307, "", "/documents", need_redirect=True)[0] is False


def test_review_outcome() -> None:
    ended = si.REVIEW_ENDED_TITLE
    assert si.review_outcome("/review", ended, True, 0, need_redirect=False)[0] is True
    assert si.review_outcome("/sign-in", "", False, 0, need_redirect=False)[0] is True
    assert si.review_outcome("/sign-in", "", False, 0, need_redirect=True)[0] is True
    # Negative: no Sign in, or another alert (unreachable, 503, a timeout); with a junk cookie
    # only the redirect; a task image shown.
    assert si.review_outcome("/review", ended, False, 0, need_redirect=False)[0] is False
    for other in (
        "Can\u2019t reach the Intake API",
        "The Intake API didn\u2019t answer in time",
        "The Intake API answered with an error",
    ):
        assert si.review_outcome("/review", other, True, 0, need_redirect=False)[0] is False
    assert si.review_outcome("/review", ended, True, 0, need_redirect=True)[0] is False
    assert si.review_outcome("/review", ended, True, 1, need_redirect=False)[0] is False
    assert si.review_outcome("/review", "", False, 0, need_redirect=False)[0] is False


def test_localhost_url() -> None:
    assert si.localhost_url("http://127.0.0.1:3010/") == "http://localhost:3010/"
    assert si.localhost_url("http://localhost:3010/") == "http://localhost:3010/"  # not skipped
    assert si.localhost_url("http://192.168.1.20:3010/") is None


def test_image_path_and_document_id() -> None:
    path = f"/documents/{SECOND_ID}"
    assert si.document_id(path) == SECOND_ID
    assert si.image_path(path) == f"/review/page-image/{SECOND_ID}/1"
    assert (WEB_SRC / "app" / "review" / "page-image" / "[document]" / "[n]" / "route.ts").is_file()


def test_tiny_png_is_a_valid_png() -> None:
    data = si.tiny_png()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    at, kinds = 8, []
    while at < len(data):
        (length,) = struct.unpack(">I", data[at : at + 4])
        kind, body = data[at + 4 : at + 8], data[at + 8 : at + 8 + length]
        (crc,) = struct.unpack(">I", data[at + 8 + length : at + 12 + length])
        assert crc == zlib.crc32(kind + body) & 0xFFFFFFFF
        kinds.append(kind)
        at += 12 + length
    assert kinds == [b"IHDR", b"IDAT", b"IEND"]
    assert struct.unpack(">II", data[16:24]) == (1, 1)


# --- the record and main() --------------------------------------------------------------------


def test_the_record_carries_the_sign_in_block_and_labels_its_screens() -> None:
    args = _args("--sign-in")
    screen = cs.Screen("/sign-in (first account)", "", si.BUILD)
    screen.add("signs in and lands on /documents (first account)", True, "/documents")
    app = cs.Screen("/documents", "", "app")
    app.add("one h1", True)
    started = cs.datetime.now(cs.UTC)
    block = {"mode": "accounts", "accounts": []}
    record = cs.build_record(
        args, "browser-check-x", started, None, [screen, app], {}, None, None, block
    )
    assert record["record_version"] == 10
    assert record["sign_in"] == block
    assert record["screens_checked"] == ["sign-in:/sign-in (first account)", "/documents"]
    plain = cs.build_record(_args(), "browser-check-x", started, None, [app], {}, None, None)
    assert plain["sign_in"] is None


def _main(tmp_path: Path, web: str) -> int:
    return cs.main(
        ["--sign-in", "--web-url", web, "--record-dir", str(tmp_path / "runs"), "--no-screenshots"]
    )


def test_an_unreachable_web_app_makes_no_account(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    made: list[bool] = []
    monkeypatch.setattr(si.SignInRun, "prepare", lambda self: made.append(True))
    assert _main(tmp_path, "http://127.0.0.1:9/") == 2
    assert made == []
    assert not (tmp_path / "runs").exists()
    assert cs.SCRUBBERS == []  # the run's scrubber is removed


def test_a_failed_account_setup_is_a_setup_error_without_a_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str
) -> None:
    def refuse(self: si.SignInRun) -> None:
        raise si.AdminError("intake-tenants create exited 1: no database")

    cleaned: list[bool] = []
    monkeypatch.setattr(si.SignInRun, "prepare", refuse)
    monkeypatch.setattr(si.SignInRun, "cleanup", lambda self: cleaned.append(True))
    assert _main(tmp_path, base_url) == 2
    assert cleaned == [True]
    assert not (tmp_path / "runs").exists()


def test_an_interrupt_during_setup_still_disables_what_was_tried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str
) -> None:
    def interrupt(self: si.SignInRun) -> None:
        raise KeyboardInterrupt

    cleaned: list[bool] = []
    monkeypatch.setattr(si.SignInRun, "prepare", interrupt)
    monkeypatch.setattr(si.SignInRun, "cleanup", lambda self: cleaned.append(True))
    with pytest.raises(KeyboardInterrupt):
        _main(tmp_path, base_url)
    assert cleaned == [True]


def test_a_break_after_the_accounts_are_made_still_disables_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str
) -> None:
    cleaned: list[bool] = []
    monkeypatch.setattr(si.SignInRun, "prepare", lambda self: None)

    def explode(self: si.SignInRun, *args: Any) -> Any:
        raise RuntimeError("the browser phase broke")

    monkeypatch.setattr(si.SignInRun, "first_sign_in", explode)
    monkeypatch.setattr(si.SignInRun, "cleanup", lambda self: cleaned.append(True))
    assert _main(tmp_path, base_url) == 2  # a partial record
    assert cleaned == [True]
    record = json.loads(
        next((tmp_path / "runs").glob("browser-check-*.json")).read_text(encoding="utf-8")
    )
    assert record["error"].startswith("RuntimeError") and record["sign_in"]["mode"] == "accounts"
    assert record["sign_in"]["secrets_withheld_from_record"] == 0


@pytest.mark.parametrize("required", [False, True])
def test_unreachable_cases_never_make_a_screen_not_checked(
    monkeypatch: pytest.MonkeyPatch, required: bool
) -> None:
    """A case the run can't reach is a skip inside a checked screen, so it alone never exits 3."""

    def checked(name: str) -> cs.Screen:
        screen = cs.Screen(name, "", si.BUILD)
        screen.add("a real check", True)
        return screen

    argv = ["--sign-in", *(["--web-requires-sign-in"] if required else [])]
    w = si.Withheld()
    run = si.SignInRun(RUN_ID, _args(*argv), si.Admin(w), w)

    def second(*a: Any) -> list[cs.Screen]:
        if not required:
            a[-1].add("a refused upload offers Sign in", None, "run only with ...")
        return [checked("/documents (second)")]

    monkeypatch.setattr(run, "wrong_password", lambda *a: checked("/sign-in (wrong password)"))
    monkeypatch.setattr(run, "second_tenant_cases", second)
    monkeypatch.setattr(run, "ended_first_session", lambda *a: checked("every page (ended)"))
    monkeypatch.setattr(run, "required_mode", lambda b, u, screen: screen.add("set", True))
    monkeypatch.setattr(run, "junk_review_action", lambda *a: checked("/review (junk cookie)"))
    monkeypatch.setattr(run, "localhost_host", lambda b, u, screen: screen.add("lh", True))
    screens = run.run(None, "http://127.0.0.1:3010/", None)  # type: ignore[arg-type]
    assert screens and not any(s.not_checked for s in screens)
    skipped = {c.name for s in screens for c in s.checks if c.status == "skip"}
    assert "sign-in with the API down" in skipped
    assert ("/review (junk cookie)" in [s.path for s in screens]) is required
    assert ("a refused upload offers Sign in" in skipped) is not required
