"""Unit tests of the fault drill's helpers (`scripts/fault_drill.py`, ADR 0015 2.4): its
synthetic receipt, its fake Ollama (through the real provider client), its webhook receiver and
its latency summary. The drill itself runs by hand (docs/runbooks/fault-drill.md)."""

import importlib.util
import secrets
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest

from intake_api import observability, rules
from intake_api.deliver import new_secret, sign
from intake_api.providers import (
    ModelRequest,
    OllamaProvider,
    ProviderConfig,
    ProviderUnavailableError,
)
from intake_api.uploads import sniff_content_type
from intake_schemas.receipt import Receipt, receipt_json_schema

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "fault_drill.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fault_drill", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["fault_drill"] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


drill = _load()


def _provider(url: str, timeout_s: float = 5.0) -> OllamaProvider:
    config = ProviderConfig(
        name="ollama",
        kind="ollama",
        model=drill.FAKE_MODEL,
        base_url=url,
        allows_human_review=False,
        timeout_s=timeout_s,
        max_output_tokens=512,
    )
    return OllamaProvider(config)


def _request() -> ModelRequest:
    return ModelRequest(prompt="drill", schema=receipt_json_schema())


def test_the_drill_receipt_is_a_pdf_with_every_line_and_a_correct_xref() -> None:
    pdf = drill.receipt_pdf(7)
    assert sniff_content_type(pdf) == "application/pdf"
    assert b"(DRILL CAFE #007) Tj" in pdf
    for line in drill.RECEIPT_LINES:
        assert f"({line}) Tj".encode() in pdf
    # Every xref entry points at its object's header.
    xref = pdf.rindex(b"\nxref\n") + 1
    entries = pdf[xref:].split(b"\n")[3:8]
    for number, entry in enumerate(entries, start=1):
        offset = int(entry.split()[0])
        assert pdf[offset:].startswith(b"%d 0 obj" % number)
    assert drill.receipt_pdf(8) != pdf  # each document has its own hash


async def test_the_fake_ollama_reply_passes_the_provider_client_and_the_rules() -> None:
    """The drill's documents must reach `accepted`, or the deliver faults never run: the fixed
    reply is a valid receipt, grounded in the printed lines, whose sums check."""
    fake = drill.FakeOllama()
    fake.start()
    try:
        completion = await _provider(fake.url).complete(_request())
    finally:
        fake.stop()
    assert completion.model_served == drill.FAKE_MODEL
    assert completion.model_digest == drill.FAKE_DIGEST
    assert completion.input_tokens is None  # the fake invents no token counts
    receipt = Receipt.model_validate(completion.data)
    text = "\n".join(["DRILL CAFE #001", *drill.RECEIPT_LINES])
    assert rules.check(receipt, text).decision == "accepted"
    assert fake.chats == 1 and fake.in_flight == 0


async def test_a_stopped_fake_ollama_refuses_and_a_held_one_counts_its_calls() -> None:
    fake = drill.FakeOllama()
    fake.start()
    fake.stop()
    with pytest.raises(ProviderUnavailableError):
        await _provider(fake.url).complete(_request())

    fake.start()  # back on the same port
    try:
        fake.hold(30)
        with pytest.raises(ProviderUnavailableError, match="no reply within"):
            await _provider(fake.url, timeout_s=0.5).complete(_request())
        assert fake.max_in_flight == 1
    finally:
        fake.release()
        fake.stop()


def test_the_webhook_receiver_answers_its_status_and_checks_signatures() -> None:
    receiver = drill.WebhookReceiver(status=500)
    receiver.secret = new_secret()
    receiver.start()
    try:
        body = b'{"data":{"document_id":"d1"}}'
        good = sign(receiver.secret, "evt_1", 1700000000, body)
        headers = {"webhook-id": "evt_1", "webhook-timestamp": "1700000000"}
        r = httpx.post(receiver.url, content=body, headers={**headers, "webhook-signature": good})
        assert r.status_code == 500
        receiver.status = 200
        r = httpx.post(receiver.url, content=body, headers={**headers, "webhook-signature": "v1,x"})
        assert r.status_code == 200
    finally:
        receiver.stop()
    got = receiver.for_document("d1")
    assert [(g.answered, g.signature_ok, g.webhook_id) for g in got] == [
        (500, True, "evt_1"),
        (200, False, "evt_1"),
    ]


def test_latency_summary_counts_slow_and_failed_reads_as_not_answered() -> None:
    sample = drill.Sample
    samples = [
        sample("p", "ready", 200, 10.0),
        sample("p", "ready", 200, 30.0),
        sample("p", "list", 503, 5.0),
        sample("p", "list", 200, drill.READ_OK_MS + 1),
        sample("p", "list", None, 10_000.0, "ReadTimeout"),
    ]
    summary = drill.latency_summary(samples)
    assert summary["reads"] == 5
    assert summary["not_answered"] == 3
    assert summary["p50_ms"] == 10.0
    assert summary["max_ms"] == drill.READ_OK_MS + 1
    assert drill.latency_summary([])["p95_ms"] is None
    assert drill.percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.0
    assert drill.percentile([1.0, 2.0, 3.0, 4.0], 95) == 4.0


def test_the_drills_processes_run_with_sentry_off_whatever_the_dsn_file_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up 150: a drill's deliberate dead stages must not become Sentry issues."""
    dsn = f"https://{secrets.token_hex(16)}@127.0.0.1:9/1"  # never dialled
    file = tmp_path / "sentry.env"
    file.write_text(f"INTAKE_SENTRY_DSN_API={dsn}\nINTAKE_SENTRY_DSN_WORKER={dsn}\n", "utf-8")
    for name in ("INTAKE_SENTRY_DSN_API", "INTAKE_SENTRY_DSN_WORKER"):
        monkeypatch.delenv(name, raising=False)
    # Negative: without the drill's environment the file turns Sentry on.
    assert observability.load_settings(file).dsn("worker") == dsn

    env = drill.Drill._env(SimpleNamespace(scratch="drill_scratch"), "extract")
    for name in ("INTAKE_SENTRY_DSN_API", "INTAKE_SENTRY_DSN_WORKER"):
        assert env[name] == ""
        monkeypatch.setenv(name, env[name])
    settings = observability.load_settings(file)
    assert (settings.dsn("api"), settings.dsn("worker")) == (None, None)
