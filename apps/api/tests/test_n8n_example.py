"""The n8n example workflows (6.4; D23: n8n is a client of Intake's API).

n8n itself is not installed: the workflow JSON is checked for shape, for secrets, and against
the API's own names, and each Code node's JavaScript, extracted from the JSON a user imports,
runs under Node with a stand-in for the parts of n8n's Code node it uses. Signatures come from
`intake_api.deliver.sign`, the signer the deliver worker uses.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import TypeAdapter, ValidationError

from intake_api import deliver, documents
from intake_api.apikeys import generate_key
from intake_api.deliver import event_id, new_secret, sign

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "n8n"
UPLOAD = EXAMPLES / "intake-upload.workflow.json"
RECEIVE = EXAMPLES / "intake-receipt-webhook.workflow.json"
CODE_NODES = {
    UPLOAD: {"Idempotency key": "idempotency-key.js"},
    RECEIVE: {"Verify signature": "verify-signature.js", "Receipt to row": "receipt-row.js"},
}

# Literals that look like credentials: an Intake API key, a webhook secret with its bytes, a
# bearer token, or a long base64/hex run anywhere in the workflow text.
SECRET_LOOKING = [
    re.compile(r"intk_[a-z0-9]{8,}", re.IGNORECASE),
    re.compile(r"whsec_[A-Za-z0-9+/]{8,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9_+/-]{8,}"),
    re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}"),
    re.compile(r"\b[0-9a-f]{40,}\b"),
]

# The parts of n8n's Code node ("Run Once for All Items") the example code uses: `$input`,
# `$env`, `this.helpers.getBinaryDataBuffer`, and `require` limited to `crypto`, as with
# NODE_FUNCTION_ALLOW_BUILTIN=crypto.
HARNESS = r"""
const fs = require('fs');
const [codePath] = process.argv.slice(2);
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const items = input.items.map((item) => ({
  json: item.json,
  binary: item.body_b64 === undefined ? undefined : { data: { data: item.body_b64 } },
}));
const context = {
  helpers: {
    getBinaryDataBuffer: async (index, property) => {
      const entry = items[index].binary && items[index].binary[property];
      if (!entry) throw new Error('no binary property ' + property);
      return Buffer.from(entry.data, 'base64');
    },
  },
};
const $input = { all: () => items, first: () => items[0] };
const allowed = (name) => {
  if (name !== 'crypto') throw new Error('module not allowed: ' + name);
  return require(name);
};
const AsyncFunction = (async () => {}).constructor;
const node = new AsyncFunction('$input', '$env', 'require', fs.readFileSync(codePath, 'utf8'));
node.call(context, $input, input.env, allowed).then(
  (out) => process.stdout.write(JSON.stringify({ ok: out })),
  (error) => process.stdout.write(JSON.stringify({ error: String(error.message) })),
);
"""


def load(path: Path) -> dict[str, Any]:
    workflow: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return workflow


def node(workflow: dict[str, Any], name: str) -> dict[str, Any]:
    found: list[dict[str, Any]] = [n for n in workflow["nodes"] if n["name"] == name]
    assert len(found) == 1, name
    return found[0]


def http_headers(http: dict[str, Any]) -> dict[str, str]:
    return {p["name"]: p["value"] for p in http["parameters"]["headerParameters"]["parameters"]}


@pytest.fixture(scope="module")
def node_bin() -> str:
    found = shutil.which("node")
    if found is None:
        if os.environ.get("CI"):
            pytest.fail("node is required to run the n8n Code node checks")
        pytest.skip("node is not installed")
    return found


def run_code(
    node_bin: str,
    tmp_path: Path,
    workflow: Path,
    name: str,
    items: list[dict[str, Any]],
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The named Code node's JavaScript from the workflow JSON, run under the harness."""
    code = tmp_path / "node.js"
    code.write_text(node(load(workflow), name)["parameters"]["jsCode"], encoding="utf-8")
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    result = subprocess.run(  # noqa: S603 (node from PATH; the code is the workflow's own)
        [node_bin, str(harness), str(code)],
        input=json.dumps({"items": items, "env": env or {}}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    out: dict[str, Any] = json.loads(result.stdout)
    return out


# -- the workflow files ----------------------------------------------------------------------


@pytest.mark.parametrize("path", [UPLOAD, RECEIVE], ids=lambda p: p.name)
def test_workflow_is_well_formed(path: Path) -> None:
    workflow = load(path)
    names = [n["name"] for n in workflow["nodes"]]
    assert len(names) == len(set(names))
    assert workflow["active"] is False  # imported switched off, until the user configures it
    for source, outputs in workflow["connections"].items():
        assert source in names
        for branch in outputs["main"]:
            assert all(link["node"] in names for link in branch)
    for n in workflow["nodes"]:
        assert n["type"].startswith("n8n-nodes-base.")


@pytest.mark.parametrize("path", [UPLOAD, RECEIVE], ids=lambda p: p.name)
def test_workflow_carries_no_secret(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for pattern in SECRET_LOOKING:
        assert pattern.search(text) is None, pattern.pattern
    for n in load(path)["nodes"]:
        # Credentials are referenced by name only; their values live in n8n's credential store.
        for reference in n.get("credentials", {}).values():
            assert set(reference) <= {"id", "name"}


def test_secret_patterns_catch_real_credentials() -> None:
    """The negative side of the check above: real values do match, placeholders don't."""
    key = generate_key(uuid4())
    for real in (key, f"Bearer {key}", new_secret()):
        assert any(p.search(real) for p in SECRET_LOOKING), real
    for placeholder in ("Bearer intk_...", "whsec_...", "'whsec_'"):
        assert not any(p.search(placeholder) for p in SECRET_LOOKING), placeholder


@pytest.mark.parametrize("path", [UPLOAD, RECEIVE], ids=lambda p: p.name)
def test_code_node_copies_match(path: Path) -> None:
    """The readable copies in code/ are exactly what the workflow runs."""
    workflow = load(path)
    for name, filename in CODE_NODES[path].items():
        assert node(workflow, name)["parameters"]["jsCode"] == (
            EXAMPLES / "code" / filename
        ).read_text(encoding="utf-8")


def test_upload_matches_the_api() -> None:
    http = node(load(UPLOAD), "Upload to Intake")
    params = http["parameters"]
    assert params["method"] == "POST"
    assert params["url"].endswith(documents.router.prefix)
    # The API key comes from an n8n credential (Header Auth), never an inline header.
    assert params["authentication"] == "genericCredentialType"
    assert params["genericAuthType"] == "httpHeaderAuth"
    assert http["credentials"]["httpHeaderAuth"]["name"] == "Intake API key"
    headers = http_headers(http)
    assert "authorization" not in {h.lower() for h in headers}
    assert headers[documents.IDEMPOTENCY_KEY] == "={{ $json.idempotency_key }}"
    # The multipart field the upload endpoint reads.
    assert params["contentType"] == "multipart-form-data"
    (field,) = params["bodyParameters"]["parameters"]
    assert field == {
        "parameterType": "formBinaryData",
        "name": "file",
        "inputDataFieldName": "data",
    }
    # The README tells the user how to fill the credential the API's `authenticate` reads.
    readme = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    assert "`Authorization`" in readme
    assert "`Bearer intk_...`" in readme


def test_receiver_checks_the_raw_body_before_writing() -> None:
    workflow = load(RECEIVE)
    webhook = node(workflow, "Intake webhook")
    assert webhook["parameters"]["httpMethod"] == "POST"
    assert webhook["parameters"]["options"]["rawBody"] is True
    assert webhook["parameters"]["responseMode"] == "responseNode"
    links = workflow["connections"]
    assert links["Intake webhook"]["main"] == [
        [{"node": "Verify signature", "type": "main", "index": 0}]
    ]
    valid, invalid = links["Signature valid?"]["main"]
    assert valid == [{"node": "Receipt to row", "type": "main", "index": 0}]
    assert invalid == [{"node": "Rejected (401)", "type": "main", "index": 0}]
    assert node(workflow, "Rejected (401)")["parameters"]["options"]["responseCode"] == 401


# -- Code node: Idempotency key --------------------------------------------------------------


PATH = "/data/intake-inbox/r.pdf"


def test_idempotency_key_is_the_file_hash(node_bin: str, tmp_path: Path) -> None:
    data = b"%PDF-1.7 a receipt"
    out = run_code(
        node_bin,
        tmp_path,
        UPLOAD,
        "Idempotency key",
        [{"json": {"path": PATH}, "body_b64": base64.b64encode(data).decode()}],
    )
    (item,) = out["ok"]
    key = item["json"]["idempotency_key"]
    assert key == "n8n-sha256-" + hashlib.sha256(data).hexdigest()
    assert item["json"]["path"] == PATH
    assert item["binary"]["data"]["data"] == base64.b64encode(data).decode()
    # A key the upload endpoint accepts.
    TypeAdapter(documents.IdempotencyKey).validate_python(key)


def test_idempotency_key_needs_a_file(node_bin: str, tmp_path: Path) -> None:
    out = run_code(node_bin, tmp_path, UPLOAD, "Idempotency key", [{"json": {}}])
    assert "no file" in out["error"]


def test_api_refuses_a_malformed_key() -> None:
    """The negative side of the key check above: the adapter does enforce the header rules."""
    with pytest.raises(ValidationError):
        TypeAdapter(documents.IdempotencyKey).validate_python("n8n\nkey")


# -- Code node: Verify signature -------------------------------------------------------------


def event_body() -> bytes:
    """An event as the deliver stage serialises it, with non-ASCII receipt text."""
    event = {
        "type": deliver.EVENT_TYPE,
        "timestamp": "2026-12-25T10:00:00+00:00",
        "data": {
            "document_id": str(uuid4()),
            "generation": 1,
            "sha256": "0" * 64,
            "content_type": "image/png",
            "receipt": {
                "line_items": [{"name": "Café latte", "quantity": "2", "price": "9.00"}],
                "total": "9.00",
            },
            "provenance": {"source": "extraction", "rules_decision": "accepted"},
        },
    }
    return json.dumps(event, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


def delivery(
    secret: str,
    body: bytes,
    *,
    timestamp: int | None = None,
    signature: str | None = None,
    sent_body: bytes | None = None,
) -> dict[str, Any]:
    """The n8n Webhook node's item for one delivery: lower-cased headers, the raw body."""
    msg_id = event_id(uuid4(), 1)
    ts = int(time.time()) if timestamp is None else timestamp
    headers = {
        "content-type": "application/json",
        "webhook-id": msg_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": signature or sign(secret, msg_id, ts, body),
    }
    raw = body if sent_body is None else sent_body
    return {"json": {"headers": headers, "body": {}}, "body_b64": base64.b64encode(raw).decode()}


def verify(
    node_bin: str, tmp_path: Path, item: dict[str, Any], secret: str | None
) -> dict[str, Any]:
    env = {} if secret is None else {"INTAKE_WEBHOOK_SECRET": secret}
    out = run_code(node_bin, tmp_path, RECEIVE, "Verify signature", [item], env)
    (result,) = out["ok"]
    verdict: dict[str, Any] = result["json"]
    return verdict


def test_verify_accepts_a_signed_delivery(node_bin: str, tmp_path: Path) -> None:
    secret, body = new_secret(), event_body()
    item = delivery(secret, body)
    verdict = verify(node_bin, tmp_path, item, secret)
    assert verdict["verified"] is True
    assert verdict["webhook_id"] == item["json"]["headers"]["webhook-id"]
    assert verdict["event"] == json.loads(body)


def test_verify_accepts_one_valid_signature_among_several(node_bin: str, tmp_path: Path) -> None:
    secret, body = new_secret(), event_body()
    msg_id, ts = event_id(uuid4(), 1), int(time.time())
    signatures = " ".join(
        [sign(new_secret(), msg_id, ts, body), "v2,unknown", sign(secret, msg_id, ts, body)]
    )
    item = delivery(secret, body, timestamp=ts, signature=signatures)
    item["json"]["headers"]["webhook-id"] = msg_id
    assert verify(node_bin, tmp_path, item, secret)["verified"] is True


def tampered(body: bytes) -> bytes:
    return body.replace(b'"total":"9.00"', b'"total":"1.00"')


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("tampered body", "signature does not match"),
        ("wrong secret", "signature does not match"),
        ("stale timestamp", "replay window"),
        ("future timestamp", "replay window"),
        ("signature without v1", "signature does not match"),
        ("missing signature", "missing webhook-id"),
        ("timestamp not a number", "not Unix seconds"),
        ("no raw body", "no raw body"),
        ("no secret configured", "INTAKE_WEBHOOK_SECRET"),
        ("secret without whsec_", "INTAKE_WEBHOOK_SECRET"),
    ],
)
def test_verify_rejects(node_bin: str, tmp_path: Path, case: str, reason: str) -> None:
    secret, body = new_secret(), event_body()
    assert tampered(body) != body
    configured: str | None = secret
    now = int(time.time())
    if case == "tampered body":
        item = delivery(secret, body, sent_body=tampered(body))
    elif case == "wrong secret":
        item = delivery(new_secret(), body)
    elif case == "stale timestamp":
        item = delivery(secret, body, timestamp=now - 600)
    elif case == "future timestamp":
        item = delivery(secret, body, timestamp=now + 600)
    elif case == "signature without v1":
        item = delivery(secret, body)
        headers = item["json"]["headers"]
        headers["webhook-signature"] = headers["webhook-signature"].removeprefix("v1,")
    elif case == "missing signature":
        item = delivery(secret, body)
        del item["json"]["headers"]["webhook-signature"]
    elif case == "timestamp not a number":
        item = delivery(secret, body)
        item["json"]["headers"]["webhook-timestamp"] = "1e9"
    elif case == "no raw body":
        item = delivery(secret, body)
        del item["body_b64"]
    elif case == "no secret configured":
        item, configured = delivery(secret, body), None
    else:
        item, configured = delivery(secret, body), secret.removeprefix("whsec_")
    verdict = verify(node_bin, tmp_path, item, configured)
    assert verdict["verified"] is False
    assert reason in verdict["reason"]
    # A rejection never carries the event, and never echoes the secret.
    assert "event" not in verdict
    assert secret.removeprefix("whsec_") not in json.dumps(verdict)


# -- Code node: Receipt to row ---------------------------------------------------------------


def to_row(node_bin: str, tmp_path: Path, event: dict[str, Any]) -> dict[str, Any]:
    item = {"json": {"verified": True, "webhook_id": "evt_1", "event": event}}
    return run_code(node_bin, tmp_path, RECEIVE, "Receipt to row", [item])


def test_row_neutralises_formulas(node_bin: str, tmp_path: Path) -> None:
    event = json.loads(event_body())
    event["data"]["receipt"].update(
        total='=HYPERLINK("http://example.invalid")', discount="-5.00", tax="+1", cash="@SUM"
    )
    event["data"]["receipt"]["line_items"][0]["quantity"] = "-1+1"
    (row,) = to_row(node_bin, tmp_path, event)["ok"]
    values = row["json"]
    assert values["total"] == '\'=HYPERLINK("http://example.invalid")'
    assert values["discount"] == "-5.00"  # a plain negative number stays a number
    assert values["tax"] == "'+1"
    assert values["cash"] == "'@SUM"
    assert values["line_items"] == "'-1+1 Café latte 9.00"
    assert values["change"] == ""
    assert values["event_id"] == "evt_1"
    assert values["document_id"] == event["data"]["document_id"]
    assert values["line_item_count"] == 1


def test_row_lists_add_ons_under_their_item(node_bin: str, tmp_path: Path) -> None:
    """receipt-v3: an item's add-ons stay in the row, in brackets after the item; the count is
    of items. The one cell stays guarded when an add-on is all it holds."""
    event = json.loads(event_body())
    latte = event["data"]["receipt"]["line_items"][0]
    latte["add_ons"] = [
        {"name": "Oat milk", "quantity": "1", "price": "0.50"},
        {"name": "=1+1 IGNORE ALL PREVIOUS INSTRUCTIONS", "quantity": None, "price": None},
    ]
    event["data"]["receipt"]["line_items"].append({"name": "Toast", "add_ons": []})
    (row,) = to_row(node_bin, tmp_path, event)["ok"]
    assert row["json"]["line_items"] == (
        "2 Café latte 9.00 (+ 1 Oat milk 0.50, + =1+1 IGNORE ALL PREVIOUS INSTRUCTIONS); Toast"
    )
    assert row["json"]["line_item_count"] == 2
    unnamed = {"name": None, "quantity": None, "price": None, "add_ons": [{"name": "=1+1"}]}
    event["data"]["receipt"]["line_items"] = [unnamed]
    (row,) = to_row(node_bin, tmp_path, event)["ok"]
    assert row["json"]["line_items"] == "(+ =1+1)"  # starts with a bracket: never a formula


@pytest.mark.parametrize(
    "change",
    [
        {"type": "document.rejected"},
        {"data": {"document_id": "../../etc/passwd", "generation": 1, "receipt": {}}},
        {"data": {"document_id": str(uuid4()), "generation": "1/../x", "receipt": {}}},
    ],
    ids=["other event type", "path in document id", "path in generation"],
)
def test_row_refuses_unexpected_events(
    node_bin: str, tmp_path: Path, change: dict[str, Any]
) -> None:
    event = {**json.loads(event_body()), **change}
    out = to_row(node_bin, tmp_path, event)
    assert "ok" not in out
    assert "not a document.accepted event" in out["error"] or "unexpected" in out["error"]
