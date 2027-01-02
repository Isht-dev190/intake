"""The API image's revision label (follow-ups 44, 331): compose.yaml passes the commit to every
service built from apps/api/Dockerfile, and the e2e slice and the fault drill record the
parse-driver image's label beside its image ID, marking (never failing) a mismatch. Files are
read as text and docker is a fake: no image is built or inspected."""

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]
COMPOSE = (REPO / "compose.yaml").read_text(encoding="utf-8")
FULL = "0123456789abcdef0123456789abcdef01234567"


def _load(name: str) -> ModuleType:
    found = sys.modules.get(name)
    if found is not None:
        return found
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up; e2e_slice imports it
    spec.loader.exec_module(module)
    return module


fd = _load("fault_drill")


def _services_built_from(dockerfile: str) -> dict[str, str]:
    blocks = re.finditer(r"^  ([a-z][a-z0-9_-]*):\n((?:    .*\n|\s*\n)+)", COMPOSE, re.MULTILINE)
    return {m.group(1): m.group(2) for m in blocks if f"dockerfile: {dockerfile}\n" in m.group(2)}


# -- the image ------------------------------------------------------------------------------


def test_every_service_built_from_the_api_dockerfile_passes_the_commit() -> None:
    services = _services_built_from("apps/api/Dockerfile")
    assert "parse-driver" in services
    assert len(services) >= 2  # the pollers and the exporter share the image tag
    for name, block in services.items():
        assert "GIT_REVISION: ${INTAKE_GIT_REVISION:-unknown}" in block, name
        assert "image: intake-api:dev" in block, name


def test_the_api_image_is_labelled_with_its_commit() -> None:
    dockerfile = (REPO / "apps" / "api" / "Dockerfile").read_text(encoding="utf-8")
    runtime = dockerfile.split("FROM base AS runtime", 1)[1]
    assert "\nFROM " not in runtime  # the runtime stage is the last one: the label is on it
    assert "ARG GIT_REVISION=unknown" in runtime
    assert "LABEL org.opencontainers.image.revision=$GIT_REVISION" in runtime
    # Last, so a new commit rebuilds no layer above it.
    assert runtime.rstrip().endswith("LABEL org.opencontainers.image.revision=$GIT_REVISION")


DIRTY_BUILD = 'git describe --always --dirty --abbrev=40 --exclude="*"'


@pytest.mark.parametrize(
    "doc", ["README.md", "docs/runbooks/e2e-slice.md", "docs/runbooks/fault-drill.md"]
)
def test_the_documented_build_labels_the_commit_in_powershell_and_marks_a_dirty_tree(
    doc: str,
) -> None:
    # Follow-ups 331, 810: a plain `docker compose build parse-driver` labels "unknown", so no
    # record could ever match; `git rev-parse HEAD` labels a dirty tree as the clean commit.
    text = (REPO / doc).read_text(encoding="utf-8")
    assert f"$env:INTAKE_GIT_REVISION = {DIRTY_BUILD}" in text
    assert "INTAKE_GIT_REVISION=$(git rev-parse HEAD)" not in text
    assert "`docker compose build parse-driver` after" not in text


def test_the_compose_header_names_the_dirty_marking_build() -> None:
    header = COMPOSE.split("\nname: intake", 1)[0]
    assert "--dirty" in header and "git rev-parse HEAD" not in header


# -- reading the label ----------------------------------------------------------------------


class FakeDocker:
    def __init__(self, answer: str | BaseException) -> None:
        self.answer = answer
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str, stderr: bool = False) -> str:
        self.calls.append(args)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def test_the_label_is_read_from_the_container() -> None:
    docker = FakeDocker(FULL + "\n")
    assert fd.image_revision(docker, "intake-drill-parse-1") == FULL
    [call] = docker.calls
    assert call[0] == "inspect" and call[-1] == "intake-drill-parse-1"
    assert call[2] == '{{index .Config.Labels "org.opencontainers.image.revision"}}'


@pytest.mark.parametrize(
    "answer",
    ["", "<no value>\n", subprocess.CalledProcessError(1, "docker"), FileNotFoundError("docker")],
)
def test_no_label_or_no_docker_is_none_and_never_raises(answer: str | BaseException) -> None:
    assert fd.image_revision(FakeDocker(answer), "c") is None


# -- comparing it with the commit -----------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "commit"),
    [(FULL, FULL[:7]), (FULL, FULL[:7] + "\n"), (FULL[:7], FULL), (FULL.upper(), FULL[:9])],
)
def test_a_label_naming_the_commit_matches(label: str, commit: str) -> None:
    found = fd.revision_record(label, commit)
    assert found["matches_commit"] is True
    assert found["note"] is None
    assert found["label"] == label and found["commit"] == commit.strip()


@pytest.mark.parametrize(
    ("label", "commit", "words"),
    [
        (None, FULL[:7], "no revision label"),
        ("unknown", FULL[:7], "without INTAKE_GIT_REVISION"),
        ("fedcba9876543210", FULL[:7], "not the recorded commit"),
        (FULL, None, "no commit recorded"),
        (FULL[:4], FULL[:7], "not the recorded commit"),  # too short to name a commit
        ("0123456zz", "0123456", "not the recorded commit"),  # not hex
        # Built from a tree with uncommitted changes (follow-up 810): the clean commit's own
        # name with `--dirty`'s suffix never matches it.
        (FULL + "-dirty", FULL, "uncommitted changes"),
        (FULL + "-dirty", FULL[:7], "uncommitted changes"),
    ],
)
def test_anything_else_is_marked_not_matching(
    label: str | None, commit: str | None, words: str
) -> None:
    found = fd.revision_record(label, commit)
    assert found["matches_commit"] is False
    assert words in found["note"]


# -- the e2e slice's record -----------------------------------------------------------------


@pytest.fixture
def e2e() -> ModuleType:
    return _load("e2e_slice")


def _stub(e2e: ModuleType, revision: str | None, image: str | None = "sha256:img") -> type:
    """A `Slice` stand-in: no database, process or container; every document dead."""

    class Stub:
        def __init__(self, scratch: str, log_dir: Path, run_id: str, **kwargs: Any) -> None:
            self.log_dir, self.plan = log_dir, kwargs.get("plan")
            self.tenant_id = "77777777-7777-4777-8777-777777777777"
            self.events: list[dict[str, Any]] = []
            self.container_image = image
            self.container_revision = revision
            self.store_cleanup: dict[str, Any] | None = {"uploads": {"removed": 0, "left": 0}}
            self.database_dropped = True
            self.receiver = type("R", (), {"start": staticmethod(lambda: None)})()

        def note(self, message: str, **extra: Any) -> None:
            self.events.append({"event": message, **extra})

        def setup_database(self) -> None:
            if image is None:
                raise RuntimeError("database refused")

        def sql(self, query: str, params: Any = ()) -> list[tuple[Any, ...]]:
            return [("17.0",)]

        def start_api(self) -> None: ...
        def register_webhook(self) -> None: ...
        def start_parse_driver(self) -> None: ...
        def start_worker(self, stage: str) -> None: ...

        def upload_sample(self, sample: Any) -> tuple[str, dict[str, Any]]:
            return "doc-1", {"upload_status": 201}

        def api_doc(self, doc_id: str) -> dict[str, Any]:
            return {"position": "parsed", "stage_status": "dead"}

        def document_record(self, sample: Any, doc_id: str, waited: Any) -> dict[str, Any]:
            return {"extraction_runs": [], "deliveries": [], "webhooks_received": []}

        def teardown(self, keep_db: bool) -> None: ...

    return Stub


def _main(
    e2e: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stub: type
) -> tuple[int, dict[str, Any]]:
    from types import SimpleNamespace

    from intake_schemas.receipt import Receipt

    plan = e2e.OllamaPlan(
        "http://100.101.102.103:11434", "m", "ab" * 32, "tailnet", 8192, 120.0, 2048, "probe-x"
    )
    truth = Receipt.model_validate({"line_items": [], "total": "1.00"})
    samples = [SimpleNamespace(id="cord-v2-dev-0001", truth=truth, image_path=tmp_path / "1.png")]
    services = {
        s: {"state": "running", "health": "healthy", "image": "i"} for s in e2e.REQUIRED_SERVICES
    }
    dataset = {"dataset_revision": "0123456789", "overlay_version": "v0", "labels_audited": False}
    monkeypatch.setattr(e2e, "preflight", lambda args, fake: (services, samples, dataset, plan))
    clean = (FULL[:7], False, e2e.tree_state.tree_state(""))
    monkeypatch.setattr(e2e, "git_snapshot", lambda: clean)
    monkeypatch.setattr(e2e, "Slice", stub)
    out = tmp_path / "out"
    code = e2e.main(["--out-dir", str(out), "--log-dir", str(tmp_path / "logs")])
    [path] = out.iterdir()
    return code, json.loads(path.read_text(encoding="utf-8"))


def test_the_slice_records_a_matching_label_without_a_mark(
    e2e: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, record = _main(e2e, monkeypatch, tmp_path, _stub(e2e, FULL))
    revision = record["stack"]["parse_driver_image_revision"]
    assert revision == {"label": FULL, "commit": FULL[:7], "matches_commit": True, "note": None}
    assert not any("revision" in e["event"] for e in record["events"])


def test_the_slice_marks_a_stale_image_but_its_checks_ignore_it(
    e2e: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, stale = _main(e2e, monkeypatch, tmp_path / "a", _stub(e2e, "fedcba9876543210"))
    _, fresh = _main(e2e, monkeypatch, tmp_path / "b", _stub(e2e, FULL))
    revision = stale["stack"]["parse_driver_image_revision"]
    assert revision["matches_commit"] is False
    assert "fedcba9876543210" in revision["note"]
    assert any(e["event"].startswith("parse-driver image revision") for e in stale["events"])
    # Recorded, never a failed check: the same checks either way.
    assert [(c["name"], c["ok"]) for c in stale["checks"]] == [
        (c["name"], c["ok"]) for c in fresh["checks"]
    ]


def test_the_slice_records_no_revision_when_the_container_never_started(
    e2e: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, record = _main(e2e, monkeypatch, tmp_path, _stub(e2e, None, image=None))
    assert record["setup_error"] is not None
    assert record["stack"]["parse_driver_image_revision"] is None


# -- the fault drill's summary --------------------------------------------------------------


def _drill_record(revision: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "run_id": "fault-drill-x",
        "started_at": "2026-12-29T00:00:00+00:00",
        "commit": FULL[:7],
        "tree_dirty": False,
        "working_tree": None,
        "passed_count": 0,
        "faults": [],
        "api_reads": {},
        "not_covered": [],
        "parse_driver_image_revision": revision,
    }


def test_the_drill_summary_names_a_stale_image_only() -> None:
    stale = fd.revision_record("unknown", FULL[:7])
    md = fd.render_markdown(_drill_record(stale))
    assert "Parse-driver image: " + stale["note"] in md
    for fine in (fd.revision_record(FULL, FULL[:7]), None):
        assert "Parse-driver image:" not in fd.render_markdown(_drill_record(fine))


# -- the parser service's image (follow-up 366) ---------------------------------------------


class ComposeDocker:
    """`docker compose ps -q <service>` answers `containers`; `inspect` the image or label."""

    def __init__(self, containers: str, image: str = "sha256:parser", label: str = FULL) -> None:
        self.containers, self.image, self.label = containers, image, label
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str, stderr: bool = False) -> str:
        self.calls.append(args)
        if args[:3] == ("compose", "ps", "-q"):
            return self.containers
        if args[:2] == ("inspect", "--format") and args[2] == "{{.Image}}":
            return self.image + "\n"
        return self.label + "\n"


def test_the_parser_service_s_image_and_label_are_read_from_its_container() -> None:
    docker = ComposeDocker("abc123\n")
    assert fd.service_image(docker, "parser") == ("sha256:parser", FULL)
    assert docker.calls[0] == ("compose", "ps", "-q", "parser")
    assert all(call[-1] == "abc123" for call in docker.calls[1:])


@pytest.mark.parametrize(
    "docker",
    [
        pytest.param(ComposeDocker(""), id="not-running"),
        pytest.param(FakeDocker(subprocess.CalledProcessError(1, "docker")), id="docker-fails"),
        pytest.param(FakeDocker(FileNotFoundError("docker")), id="no-docker"),
    ],
)
def test_no_parser_container_or_no_docker_is_none_and_never_raises(docker: Any) -> None:
    assert fd.service_image(docker, "parser") == (None, None)


def test_a_stale_parser_image_is_named_as_the_parser() -> None:
    found = fd.revision_record("fedcba9876543210", FULL[:7], image="parser")
    assert found["matches_commit"] is False
    assert found["note"].startswith("the parser image was built from fedcba9876543210")
    assert "parse-driver" not in found["note"]


def _stub_with_parser(e2e: ModuleType, parser: str | None) -> type:
    base = _stub(e2e, FULL)

    class WithParser(base):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.parser_image = None if parser is None else "sha256:parser"
            self.parser_revision = parser

    return WithParser


def test_the_slice_records_the_parser_image_and_marks_a_stale_one(
    e2e: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, fresh = _main(e2e, monkeypatch, tmp_path / "a", _stub_with_parser(e2e, FULL))
    assert fresh["stack"]["parser_image"] == "sha256:parser"
    assert fresh["stack"]["parser_image_revision"]["matches_commit"] is True
    assert not any(e["event"].startswith("parser image") for e in fresh["events"])

    _, stale = _main(e2e, monkeypatch, tmp_path / "b", _stub_with_parser(e2e, "unknown"))
    revision = stale["stack"]["parser_image_revision"]
    assert revision["matches_commit"] is False and "parser image" in revision["note"]
    assert any(e["event"].startswith("parser image revision") for e in stale["events"])
    assert [(c["name"], c["ok"]) for c in stale["checks"]] == [
        (c["name"], c["ok"]) for c in fresh["checks"]
    ]


def test_the_slice_records_no_parser_revision_without_a_parser_container(
    e2e: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, record = _main(e2e, monkeypatch, tmp_path, _stub_with_parser(e2e, None))
    assert record["stack"]["parser_image"] is None
    assert record["stack"]["parser_image_revision"] is None


def test_the_drill_summary_names_a_stale_parser_image_only() -> None:
    stale = fd.revision_record("unknown", FULL[:7], image="parser")
    md = fd.render_markdown({**_drill_record(None), "parser_image_revision": stale})
    assert "Parser image: " + stale["note"] in md
    for fine in (fd.revision_record(FULL, FULL[:7], image="parser"), None):
        record = {**_drill_record(None), "parser_image_revision": fine}
        assert "Parser image:" not in fd.render_markdown(record)
