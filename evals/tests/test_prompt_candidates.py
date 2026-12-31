"""Prompt candidates (docs/evals/prompt-candidates.md): the default prompt and its hash are
untouched, a candidate runs only under its own configuration, name, hash and cache entries, and
`compare-prompts` shows what a change did per document. Scripted Ollama transport and committed
records: no network, no stack, no model call."""

from __future__ import annotations

import copy
import json
import string
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from test_gpu_and_test_split import GPU, _Stubs

from intake_api.extract import PROMPT_TEMPLATE, InputMode, build_prompt, prompt_hash
from intake_evals import prompt_compare
from intake_evals.__main__ import main
from intake_evals.gate import GATE_CONFIG, GateConfig
from intake_evals.harness import (
    ENV_GPU,
    RUNS_DIR,
    RunConfig,
    check_run_config,
    load_record,
    rescore,
    summary_lines,
)
from intake_evals.prompt_candidates import CANDIDATES, PromptCandidate, candidate
from intake_evals.prompt_compare import CompareRefused, check_pair, compare_results, sign_test
from intake_evals.publish import PublishRefused, published_row

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
DEV_IMAGE = CONFIGS / "eval0-dev-ollama-image.json"
# The default prompt's hashes in the receipt-v3 dev records of 2026-12-31.
RECORDED: dict[InputMode, str] = {
    "hybrid": "eval-20261231-135027-894-b5b3",
    "image": "eval-20261231-135908-958-0ef3",
    "text": "eval-20261231-140818-219-4446",
}
HYBRID_9B = RECORDED["hybrid"]
BASES = ("dev-ollama-hybrid", "dev-ollama-image", "dev-ollama27b-hybrid")


def _json(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _record(run_id: str) -> dict[str, Any]:
    return load_record(RUNS_DIR / f"{run_id}.json")


@pytest.mark.parametrize("mode", list(RECORDED))
def test_the_default_prompt_keeps_the_hash_of_its_recorded_runs(mode: InputMode) -> None:
    recorded = _record(RECORDED[mode])["configuration"]["prompt_sha256"]
    assert prompt_hash(mode) == recorded == prompt_hash(mode, PROMPT_TEMPLATE)


@pytest.mark.parametrize("name", list(CANDIDATES))
def test_a_candidate_only_adds_its_sentence_to_the_rules(name: str) -> None:
    found = CANDIDATES[name]
    template = found.template()
    added = found.replacement.removeprefix(found.anchor)
    assert found.replacement == found.anchor + added
    assert template.replace(added, "") == PROMPT_TEMPLATE
    assert {f for _, f, _, _ in string.Formatter().parse(template) if f} == {"schema", "inputs"}
    for mode in RECORDED:
        prompt = build_prompt(mode, "TOTAL 4.50", template)
        assert prompt.index(added) < prompt.index("JSON schema:") < prompt.index("<document>\n")
        assert added not in build_prompt(mode, "TOTAL 4.50")


def test_every_candidate_and_mode_has_its_own_hash() -> None:
    hashes = {prompt_hash(m, c.template()) for m in RECORDED for c in CANDIDATES.values()}
    assert len(hashes) == len(RECORDED) * len(CANDIDATES)
    assert not hashes & {prompt_hash(m) for m in RECORDED}


def test_no_candidate_quotes_a_dev_receipt() -> None:
    """The brief's rule: no receipt's own wording in a prompt. No labelled item or add-on name of
    the 30 dev documents is in what a candidate adds."""
    names = set()
    for sample in _record(HYBRID_9B)["samples"]:
        for item in sample["truth"]["line_items"]:
            names |= {x["name"].casefold() for x in [item, *item["add_ons"]] if x["name"]}
    assert len(names) > 50
    for c in CANDIDATES.values():
        added = " ".join(c.replacement.removeprefix(c.anchor).casefold().split())
        assert not [n for n in names if f" {n} " in f" {added} "], c.name


def test_a_candidate_whose_anchor_is_gone_is_refused() -> None:
    lost = PromptCandidate("lost", "x", "no such text in the prompt", "y")
    with pytest.raises(ValueError, match="occurs 0 times"):
        lost.template()
    with pytest.raises(ValueError, match="not one of own-line, two-amounts, level-line"):
        candidate("other")


@pytest.mark.parametrize("base", BASES)
@pytest.mark.parametrize("name", list(CANDIDATES))
def test_a_candidate_config_is_its_base_config_and_the_candidate(base: str, name: str) -> None:
    control, config = (
        _json(CONFIGS / f"eval0-{base}.json"),
        _json(CONFIGS / f"prompt-{base}-{name}.json"),
    )
    own = {"name", "notes", "prompt_sha256", "prompt_candidate"}
    assert {k: v for k, v in config.items() if k not in own} == {
        k: v for k, v in control.items() if k not in own
    }
    assert config["name"] == f"{control['name']}+{name}"
    assert config["prompt_candidate"] == name
    check_run_config(RunConfig.from_json({**config, "gpu": GPU}))


def test_no_candidate_shares_a_name_with_a_gated_configuration() -> None:
    pinned = {_record(b)["configuration"]["name"] for b in GateConfig.load(GATE_CONFIG).baselines}
    own = {_json(CONFIGS / f"prompt-{b}-{n}.json")["name"] for b in BASES for n in CANDIDATES}
    assert pinned and not pinned & own


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"name": "ollama/image-first"}, r"needs a name ending in \+own-line"),
        ({"prompt_sha256": None}, "states prompt_sha256 None"),
        ({"prompt_sha256": "0" * 64}, "states prompt_sha256 '000"),
        ({"prompt_candidate": "other"}, "is not one of"),
        ({"prompt_candidate": None}, "names prompt candidate own-line, but sets none"),
        ({"split": "test"}, "refused on split 'test'"),
        ({"split": "adversarial"}, "refused on split 'adversarial'"),
        ({"input_mode": "rules", "provider": "rules"}, "is for a model run"),
    ],
)
def test_a_config_that_would_misname_a_candidates_run_is_refused(
    change: dict[str, Any], message: str
) -> None:
    config = {**_json(CONFIGS / "prompt-dev-ollama-image-own-line.json"), "gpu": GPU}
    with pytest.raises(ValueError, match=message):
        check_run_config(RunConfig.from_json({**config, **change}))


def test_cli_sends_the_candidate_and_keeps_its_calls_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stubs = _Stubs(tmp_path, monkeypatch, "stub_prompt_candidate_adapters")
    monkeypatch.setenv(ENV_GPU, GPU)
    config = CONFIGS / "prompt-dev-ollama-image-own-line.json"
    assert main(stubs.args(DEV_IMAGE, tmp_path / "control")) == 0
    assert main(stubs.args(config, tmp_path / "candidate")) == 0
    assert len(stubs.ollama.chats) == 12  # nothing replayed across the two prompts
    sent = [json.dumps(c, ensure_ascii=False) for c in stubs.ollama.chats]
    assert ["use one printed line for one field only" in s for s in sent] == [False] * 6 + [
        True
    ] * 6
    assert main(stubs.args(config, tmp_path / "again")) == 0
    assert len(stubs.ollama.chats) == 12  # its own calls are replayed

    [path] = (tmp_path / "candidate").glob("eval-*.json")
    record = load_record(path)
    stated = record["configuration"]
    assert stated["prompt_candidate"] == "own-line"
    assert stated["prompt_sha256"] == _json(config)["prompt_sha256"]
    assert "prompt candidate own-line, not the extract stage's prompt" in stated["notes"]
    assert "prompt candidate: own-line (not the extract stage's prompt)" in summary_lines(record)
    [path] = (tmp_path / "control").glob("eval-*.json")
    default = load_record(path)
    assert default["configuration"]["prompt_candidate"] is None
    assert default["configuration"]["prompt_sha256"] == prompt_hash("image")
    assert not [x for x in summary_lines(default) if x.startswith("prompt candidate")]
    with pytest.raises(PublishRefused, match="sent a prompt candidate"):
        published_row(record, "0" * 64, historical=False)


def test_cli_refuses_a_candidate_the_extractor_cannot_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stubs = _Stubs(tmp_path, monkeypatch, "stub_no_candidate_adapters")
    stubs.module.ollama = lambda: lambda sample: pytest.fail("called")  # type: ignore[attr-defined]
    monkeypatch.setenv(ENV_GPU, GPU)
    config = CONFIGS / "prompt-dev-ollama-image-own-line.json"
    with pytest.raises(SystemExit, match="sends no prompt"):
        main(stubs.args(config, tmp_path / "out"))
    assert not (tmp_path / "out").exists()


# --- compare-prompts ------------------------------------------------------------------------


def _changed(receipts: dict[str, dict[str, Any]], repeats: tuple[int, ...] = (0, 1, 2)) -> Any:
    """The 9B hybrid record under another run ID and prompt, with some predictions replaced."""
    record = copy.deepcopy(_record(HYBRID_9B))
    record["run_id"] = "eval-synthetic-candidate"
    for r in repeats:
        for p in record["repeats"][r]["predictions"]:
            p["receipt"].update(receipts.get(p["sample_id"].removeprefix("cord-v2-dev-"), {}))
    record["results"], _ = rescore(record)
    return record


def test_compare_lists_fixes_and_breaks_per_document() -> None:
    control = _record(HYBRID_9B)
    changed = _changed(
        {
            "0057": {"tax": "26,235", "service_charge": "14,850"},  # both wrong in the control
            "0016": {"subtotal": None},  # a spurious value removed
            "0006": {"total": None},  # a correct value lost
        }
    )
    check_pair(control, changed)
    found = compare_results(control["results"], changed["results"])
    by_doc = {d.sample_id[-4:]: d for d in found.docs if d.verdict != "same"}
    assert by_doc["0057"].fixed == ["tax (wrong -> correct)", "service_charge (wrong -> correct)"]
    assert by_doc["0016"].fixed == ["subtotal (spurious -> absent)"]
    assert by_doc["0006"].broken == ["total (correct -> missed)"]
    assert set(by_doc) == {"0057", "0016", "0006"}
    assert (found.count("better"), found.count("worse"), found.count("same")) == (2, 1, 27)
    assert found.p_value == 1


def test_compare_counts_a_field_that_differs_between_repeats_as_neither() -> None:
    control = _record(HYBRID_9B)
    changed = _changed({"0006": {"total": None}}, repeats=(1,))
    found = compare_results(control["results"], changed["results"])
    [doc] = [d for d in found.docs if d.unstable]
    assert (doc.sample_id, doc.unstable, doc.verdict) == ("cord-v2-dev-0006", ["total"], "same")


def test_compare_shows_a_line_filed_in_the_wrong_place() -> None:
    control = _record(HYBRID_9B)
    truth = {s["id"]: s["truth"] for s in control["samples"]}["cord-v2-dev-0082"]
    found = compare_results(
        control["results"], _changed({"0082": {"line_items": truth["line_items"]}})["results"]
    )
    [doc] = [d for d in found.docs if d.verdict != "same"]
    assert doc.fixed == [
        "items (matched 2 -> 4, extra 0 -> 0)",
        "add-ons (matched 0 -> 0, extra 2 -> 0)",
        "items exact (matched 2 -> 4, extra 0 -> 0)",
    ]


@pytest.mark.parametrize(
    ("better", "worse", "p"),
    [(0, 0, Fraction(1)), (3, 0, Fraction(1, 4)), (5, 0, Fraction(1, 16)), (6, 0, Fraction(1, 32))],
)
def test_sign_test(better: int, worse: int, p: Fraction) -> None:
    assert sign_test(better, worse) == sign_test(worse, better) == p


def _with(record: dict[str, Any], **config: Any) -> dict[str, Any]:
    return {**record, "configuration": {**record["configuration"], **config}}


def test_compare_refuses_records_that_differ_in_more_than_the_prompt() -> None:
    control = _record(HYBRID_9B)
    other = _changed({})
    check_pair(control, other)
    with pytest.raises(CompareRefused, match="the same run"):
        check_pair(control, control)
    with pytest.raises(CompareRefused, match="model_requested, model_digest_requested"):
        check_pair(control, _record("eval-20261231-141407-634-ae58"))
    notes = other["configuration"]["notes"]
    first = prompt_compare._stated(control, prompt_compare._TEXTS)
    assert first is not None
    sha = next(iter(json.loads(first).values()))
    for changed, message in (
        (notes.replace(sha, "0" * 64), "the same parsed text"),
        (notes.replace("parsed_text sha256 by sample", "x"), "the same parsed text"),
        (notes.replace("num_ctx 8192", "num_ctx 16384"), "num_ctx"),
    ):
        with pytest.raises(CompareRefused, match=message):
            check_pair(control, _with(other, notes=changed))


def test_compare_cli_prints_the_changes_and_refuses_an_edited_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    control = RUNS_DIR / f"{HYBRID_9B}.json"
    changed = _changed({"0016": {"subtotal": None}})
    path = tmp_path / "eval-synthetic-candidate.json"
    path.write_text(json.dumps(changed), encoding="utf-8")
    assert main(["compare-prompts", str(control), str(path)]) == 0
    out = capsys.readouterr().out
    assert "+ cord-v2-dev-0016 subtotal (spurious -> absent)" in out
    assert "documents: 1 better, 0 worse, 0 mixed, 29 the same; sign test p = 1.0000" in out
    changed["results"]["summary"]["field_accuracy"]["mean"]["value"] = 1.0
    path.write_text(json.dumps(changed), encoding="utf-8")
    assert main(["compare-prompts", str(control), str(path)]) == 2
    assert "do not re-score" in capsys.readouterr().err
