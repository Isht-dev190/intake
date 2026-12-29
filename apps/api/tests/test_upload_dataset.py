"""`scripts/upload_dataset.py` (follow-up 571) against a fake API transport: exactly a recorded
eval run's samples, one Idempotency-Key per file, nothing new on a re-run, and every refusal
(no key, a fixed tenant's key, a plain-http remote API, the API answering for another tenant,
bytes that are not the committed CORD image, a record of another split or a stopped run) sends
nothing. The key never reaches the output."""

import hashlib
import importlib.util
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from intake_api.apikeys import generate_key
from intake_api.tenancy import LOCAL_DEV_TENANT_ID, PUBLIC_SAMPLES_TENANT_ID
from intake_evals.cord import DATASET, REVISION

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "upload_dataset.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("upload_dataset", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["upload_dataset"] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


up = _load()

TENANT = UUID("0000005a-0000-4000-8000-00000000057a")
KEY = generate_key(TENANT)
IDS = [f"cord-v2-dev-{i:04d}" for i in range(6)]
RUN_ID = "eval-20261227-161641-598-2228"


class FakeApi:
    """The routes the script calls, as the API answers them."""

    def __init__(self, tenant: UUID = TENANT, credential: str | None = "api_key") -> None:
        self.tenant = tenant
        self.credential = credential
        self.requests: list[httpx.Request] = []
        self.docs: dict[str, dict[str, Any]] = {}  # Idempotency-Key -> document
        self.list_docs = True
        self.upload_answers: list[httpx.Response] = []  # answered first, before storing

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("authorization") != f"Bearer {KEY}":
            return httpx.Response(401)
        if request.method == "GET" and request.url.path == "/whoami":
            body: dict[str, Any] = {"tenant_id": str(self.tenant), "tenant_name": "Demo"}
            if self.credential:
                body["credential"] = self.credential
            return httpx.Response(200, json=body)
        if request.method == "GET" and request.url.path == "/documents":
            items = list(self.docs.values()) if self.list_docs else []
            return httpx.Response(200, json={"items": items, "next_before": None})
        if request.method == "POST" and request.url.path == "/documents":
            if self.upload_answers:
                return self.upload_answers.pop(0)
            key = request.headers["idempotency-key"]
            data = request.read()
            if key in self.docs:
                return httpx.Response(200, json=self.docs[key])
            sha = _png_sha(data)
            self.docs[key] = {"id": str(uuid4()), "sha256": sha}
            return httpx.Response(201, json=self.docs[key])
        return httpx.Response(404)

    @property
    def posts(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST"]


def _png_sha(multipart: bytes) -> str:
    start = multipart.index(b"\x89PNG")
    end = multipart.index(b"\r\n--", start)
    return hashlib.sha256(multipart[start:end]).hexdigest()


@pytest.fixture
def dataset(tmp_path: Path) -> Iterator[tuple[Path, Path]]:
    """A dataset root of 6 dev PNGs and the hash list for them."""
    root = tmp_path / REVISION
    images = root / "dev" / "images"
    images.mkdir(parents=True)
    hashes = {}
    for sid in IDS:
        data = b"\x89PNG\r\n\x1a\n" + sid.encode() + uuid4().bytes
        (images / f"{sid}.png").write_bytes(data)
        hashes[sid] = hashlib.sha256(data).hexdigest()
    (images / "notes.txt").write_text("not a sample", encoding="utf-8")
    hash_file = tmp_path / "images-sha256.json"
    hash_file.write_text(
        json.dumps({"dataset": DATASET, "revision": REVISION, "images": hashes}), encoding="utf-8"
    )
    yield root, hash_file


def _record(tmp_path: Path, ids: list[str], **overrides: Any) -> Path:
    record: dict[str, Any] = {
        "record_format": "eval-run-v1",
        "run_id": RUN_ID,
        "configuration": {"dataset": "cord-v2", "dataset_revision": REVISION, "split": "dev"},
        "samples": [{"id": i} for i in ids],
    }
    config = overrides.pop("configuration", {})
    record["configuration"].update(config)
    record.update(overrides)
    path = tmp_path / f"record-{uuid4().hex[:6]}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _run(
    api: FakeApi,
    dataset: tuple[Path, Path],
    *args: str,
    env: dict[str, str] | None = None,
    sleeps: list[float] | None = None,
) -> int:
    root, hash_file = dataset
    result: int = up.main(
        ["--split", "dev", "--dataset-root", str(root), *args],
        environ={up.ENV_KEY: KEY} if env is None else env,
        transport=httpx.MockTransport(api.handle),
        sleep=(sleeps.append if sleeps is not None else lambda _s: None),
        image_hashes=hash_file,
    )
    return result


def test_uploads_exactly_the_records_sample_with_one_key_each(
    tmp_path: Path, dataset: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    api = FakeApi()
    record = _record(tmp_path, [IDS[4], IDS[1], IDS[2]])
    assert _run(api, dataset, "--sample-ids-from", str(record)) == 0
    assert api.requests[0].url.path == "/whoami"  # before anything else
    names = [r.read().split(b'filename="')[1].split(b'"')[0].decode() for r in api.posts]
    assert names == [f"{IDS[1]}.png", f"{IDS[2]}.png", f"{IDS[4]}.png"]
    keys = [r.headers["idempotency-key"] for r in api.posts]
    assert len(set(keys)) == 3
    assert all(str(UUID(k)) == k for k in keys)
    out = capsys.readouterr()
    assert "uploaded 3, already there 0, failed 0" in out.out
    assert RUN_ID in out.err
    assert KEY not in out.out + out.err


def test_a_rerun_uploads_nothing_new(
    dataset: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    api = FakeApi()
    assert _run(api, dataset, "--limit", "2") == 0
    first_keys = [r.headers["idempotency-key"] for r in api.posts]
    api.requests.clear()
    # Listed: nothing is posted at all.
    assert _run(api, dataset, "--limit", "2") == 0
    assert api.posts == []
    assert "uploaded 0, already there 2" in capsys.readouterr().out
    # Not listed (another page of the tenant, a key still live): the same keys replay.
    api.list_docs = False
    api.requests.clear()
    assert _run(api, dataset, "--limit", "2") == 0
    assert [r.headers["idempotency-key"] for r in api.posts] == first_keys
    assert len(api.docs) == 2
    assert "uploaded 0, already there 2" in capsys.readouterr().out


def test_limit_takes_the_first_ids(dataset: tuple[Path, Path]) -> None:
    api = FakeApi()
    assert _run(api, dataset, "--limit", "4") == 0
    assert len(api.posts) == 4
    assert b"cord-v2-dev-0003.png" in api.posts[-1].read()


def test_list_prints_paths_and_sends_nothing(
    tmp_path: Path, dataset: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    api = FakeApi()
    record = _record(tmp_path, [IDS[0], IDS[3]])
    assert _run(api, dataset, "--sample-ids-from", str(record), "--list", env={}) == 0
    assert api.requests == []
    lines = capsys.readouterr().out.split()
    assert [Path(line).name for line in lines] == [f"{IDS[0]}.png", f"{IDS[3]}.png"]


@pytest.mark.parametrize(
    ("env", "api_url", "message"),
    [
        ({}, None, "set INTAKE_UPLOAD_API_KEY"),
        ({"INTAKE_UPLOAD_API_KEY": "intk_not-a-key"}, None, "is not an Intake API key"),
        (
            {"INTAKE_UPLOAD_API_KEY": generate_key(PUBLIC_SAMPLES_TENANT_ID)},
            None,
            "public-samples",
        ),
        ({"INTAKE_UPLOAD_API_KEY": generate_key(LOCAL_DEV_TENANT_ID)}, None, "local-dev"),
        (None, "http://192.168.1.20:8000", "only over https or to a loopback"),
        (None, "http://intake.example:8000", "only over https or to a loopback"),
        (None, "https://user:pw@intake.example", "credentials"),
        (None, "ftp://127.0.0.1", "http(s) URL"),
    ],
)
def test_bad_keys_and_urls_send_nothing(
    dataset: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    env: dict[str, str] | None,
    api_url: str | None,
    message: str,
) -> None:
    api = FakeApi()
    args = ["--api-url", api_url] if api_url else []
    assert _run(api, dataset, *args, env=env) == 2
    assert api.requests == []
    err = capsys.readouterr().err
    assert message in err
    for value in (env or {}).values():
        assert value not in err


@pytest.mark.parametrize(
    ("api", "message"),
    [
        (FakeApi(tenant=uuid4()), "another tenant"),
        (FakeApi(credential=None), "did not act on the key"),  # the dev tenant answered
        (FakeApi(credential="session"), "did not act on the key"),
        (FakeApi(tenant=LOCAL_DEV_TENANT_ID), "fixed tenant"),
    ],
)
def test_the_api_must_answer_for_the_keys_tenant(
    dataset: tuple[Path, Path], capsys: pytest.CaptureFixture[str], api: FakeApi, message: str
) -> None:
    assert _run(api, dataset) == 2
    assert [r.url.path for r in api.requests] == ["/whoami"]
    assert message in capsys.readouterr().err


def test_a_file_that_is_not_the_committed_image_refuses_the_run(
    dataset: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    root, _ = dataset
    path = root / "dev" / "images" / f"{IDS[2]}.png"
    path.write_bytes(path.read_bytes() + b"x")
    api = FakeApi()
    assert _run(api, dataset) == 2
    assert api.requests == []
    err = capsys.readouterr().err
    assert IDS[2] in err
    assert "not the committed CORD v2 image" in err


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"configuration": {"split": "test"}}, "ran on 'test'"),
        ({"configuration": {"dataset_revision": "0" * 40}}, "not a run on CORD v2"),
        ({"configuration": {"dataset": "adversarial-v1"}}, "not a run on CORD v2"),
        ({"record_format": "eval-run-stopped-v1"}, "not a scored eval record"),
        ({"run_id": "eval-adversarial-20261228-145706-328-47e3"}, "adversarial"),
        ({"samples": []}, "lists no samples"),
        ({"samples": [{"id": "cord-v2-test-0001"}]}, "not a dev id"),
        ({"samples": [{"id": IDS[0]}, {"id": IDS[0]}]}, "twice"),
        ({"samples": [{"id": "cord-v2-dev-0099"}]}, "not in the dataset root"),
    ],
)
def test_bad_records_send_nothing(
    tmp_path: Path,
    dataset: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    overrides: dict[str, Any],
    message: str,
) -> None:
    api = FakeApi()
    record = _record(tmp_path, [IDS[0]], **overrides)
    assert _run(api, dataset, "--sample-ids-from", str(record)) == 2
    assert api.requests == []
    assert message in capsys.readouterr().err


def test_no_dataset_or_a_wrong_hash_list_sends_nothing(
    tmp_path: Path, dataset: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    api = FakeApi()
    assert _run(api, (tmp_path / "missing", dataset[1])) == 2
    assert "fetch CORD v2 first" in capsys.readouterr().err
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"dataset": DATASET, "revision": "x", "images": {}}), "utf-8")
    assert _run(api, (dataset[0], other)) == 2
    assert "not the image list" in capsys.readouterr().err
    assert api.requests == []


def test_a_busy_api_is_retried_after_retry_after(dataset: tuple[Path, Path]) -> None:
    api = FakeApi()
    api.upload_answers = [
        httpx.Response(429, headers={"retry-after": "7"}),
        httpx.Response(503, headers={"retry-after": "600"}),
    ]
    sleeps: list[float] = []
    assert _run(api, dataset, "--limit", "1", sleeps=sleeps) == 0
    assert sleeps == [7.0, 60.0]  # capped
    assert len({r.headers["idempotency-key"] for r in api.posts}) == 1  # one key, three tries
    assert len(api.docs) == 1


def test_a_failed_upload_is_counted_and_a_refused_key_stops_the_run(
    dataset: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    api = FakeApi()
    api.upload_answers = [httpx.Response(415, json={"detail": "echo"})]
    assert _run(api, dataset, "--limit", "2") == 1
    out = capsys.readouterr().out
    assert "failed    cord-v2-dev-0000.png  HTTP 415" in out
    assert "echo" not in out
    assert "uploaded 1, already there 0, failed 1" in out

    api = FakeApi()
    api.upload_answers = [httpx.Response(401)]
    assert _run(api, dataset, "--limit", "3") == 1
    assert len(api.posts) == 1  # stopped at the first refusal
    assert "stopped: the API answered 401" in capsys.readouterr().err


def test_other_bytes_in_the_answer_fail_the_file(dataset: tuple[Path, Path]) -> None:
    api = FakeApi()
    api.upload_answers = [httpx.Response(201, json={"id": str(uuid4()), "sha256": "0" * 64})]
    assert _run(api, dataset, "--limit", "1") == 1


def test_a_later_non_transport_error_fails_that_file_not_the_run(
    dataset: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Wave 16 review: an `httpx.HTTPError` that is not a transport error, raised partway
    through, is that file's failure (exit 1, the others still sent), never exit 2, which means
    nothing was sent."""
    api = FakeApi()
    posts = 0

    def flaky(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.method == "POST":
            posts += 1
            if posts == 2:
                raise httpx.DecodingError("bad gzip", request=request)
        return api.handle(request)

    root, hash_file = dataset
    code = up.main(
        ["--split", "dev", "--dataset-root", str(root), "--limit", "3"],
        environ={up.ENV_KEY: KEY},
        transport=httpx.MockTransport(flaky),
        sleep=lambda _s: None,
        image_hashes=hash_file,
    )
    assert code == 1
    captured = capsys.readouterr()
    assert "failed    cord-v2-dev-0001.png  DecodingError" in captured.out
    assert "uploaded 2, already there 0, failed 1" in captured.out
    assert "could not be reached" not in captured.err
    assert KEY not in captured.out + captured.err
    assert len(api.docs) == 2 and posts == 3  # one try only for a non-transport error


def test_an_unreachable_api_is_refused_without_the_key(
    dataset: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    root, hash_file = dataset
    code = up.main(
        ["--split", "dev", "--dataset-root", str(root)],
        environ={up.ENV_KEY: KEY},
        transport=httpx.MockTransport(down),
        image_hashes=hash_file,
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "ConnectError" in err
    assert KEY not in err


def test_the_recorded_hybrid_runs_sample_matches_the_fetched_dataset(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The real record and the committed hash list: what the showcase procedure lists."""
    record = REPO / "docs" / "runs" / f"{RUN_ID}.json"
    root = up.dataset_root(None, {})
    if not (root / "dev" / "images").is_dir():
        pytest.skip("CORD v2 dev is not fetched here")
    assert up.main(["--split", "dev", "--sample-ids-from", str(record), "--list"], environ={}) == 0
    lines = capsys.readouterr().out.split()
    assert len(lines) == 30
    assert all(Path(line).name.startswith("cord-v2-dev-") for line in lines)
