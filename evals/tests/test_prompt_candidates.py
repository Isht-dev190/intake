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
    check_comparable,
    check_run_config,
    load_record,
    rescore,
    summary_lines,
)
from intake_evals.prompt_candidates import CANDIDATES, PromptCandidate, candidate
from intake_evals.prompt_compare import CompareRefused, check_pair, compare_records, sign_test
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


def _doc_id(short: str) -> str:
    return f"cord-v2-dev-{short}"


def _changed(
    receipts: dict[str, dict[str, Any]], repeats: tuple[int, ...] = (0, 1, 2), **config: Any
) -> dict[str, Any]:
    """The 9B hybrid record under another run ID, with some predictions replaced."""
    record = copy.deepcopy(_record(HYBRID_9B))
    record["run_id"] = "eval-synthetic-candidate"
    record["configuration"].update(config)
    for r in repeats:
        for p in record["repeats"][r]["predictions"]:
            p["receipt"].update(receipts.get(p["sample_id"][-4:], {}))
    return _rescored(record)


def _rescored(record: dict[str, Any]) -> dict[str, Any]:
    record["results"], _ = rescore(record)
    return record


def _items(short: str) -> list[dict[str, Any]]:
    predictions = _record(HYBRID_9B)["repeats"][0]["predictions"]
    [found] = [p["receipt"] for p in predictions if p["sample_id"] == _doc_id(short)]
    items: list[dict[str, Any]] = found["line_items"]
    return items


def _moved(changed: dict[str, Any]) -> dict[str, prompt_compare.DocChange]:
    found = compare_records(_record(HYBRID_9B), changed)
    return {d.sample_id[-4:]: d for d in found.docs if not d.identical}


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
    docs = _moved(changed)
    assert set(docs) == {"0057", "0016", "0006"}
    assert docs["0057"].fixed == [
        "tax: wrong -> correct ('14,850' -> '26,235')",
        "service_charge: wrong -> correct ('26,235' -> '14,850')",
    ]
    assert docs["0016"].fixed == ["subtotal: spurious -> absent ('20,000' -> None)"]
    assert docs["0006"].broken == ["total: correct -> missed ('123,000' -> None)"]
    found = compare_records(control, changed)
    assert [found.count(v) for v in ("better", "worse", "mixed", "same")] == [2, 1, 0, 27]
    assert (found.identical, found.p_value) == (27, 1)


def test_an_answer_that_changes_and_stays_wrong_is_listed() -> None:
    """Review, High 1: these changed nothing in the scores and were reported as the same."""
    items = [{**i, "quantity": "7"} for i in _items("0081")]
    docs = _moved(
        _changed(
            {
                "0057": {"tax": "11,111", "service_charge": None},
                "0016": {"subtotal": "33,000"},
                "0081": {"line_items": items},
            }
        )
    )
    assert {d.verdict for d in docs.values()} == {"same"}
    assert docs["0057"].changed == [
        "tax: still wrong ('14,850' -> '11,111')",
        "service_charge: still missed ('26,235' -> None)",
    ]
    assert docs["0016"].changed == ["subtotal: still spurious ('20,000' -> '33,000')"]
    assert docs["0081"].changed == ["line_items: answered differently, matching the same labels"]


def test_an_item_gained_and_one_lost_do_not_cancel() -> None:
    """0030: one of two items matches its label. The other way round keeps every count equal."""
    truth = {s["id"]: s["truth"] for s in _record(HYBRID_9B)["samples"]}[_doc_id("0030")]
    first, second = truth["line_items"]
    swapped = [first, {**second, "name": "FRANKFRUT SAUSAGE ROLL"}]
    [doc] = _moved(_changed({"0030": {"line_items": swapped}})).values()
    assert doc.verdict == "mixed"
    assert doc.fixed[0] == "item matched: redbean bre/d / 9000"
    assert doc.broken[0].startswith("item no longer matched: frankfrut s/usage roll / 12")


def test_compare_shows_a_line_filed_in_the_wrong_place() -> None:
    truth = {s["id"]: s["truth"] for s in _record(HYBRID_9B)["samples"]}[_doc_id("0082")]
    [doc] = _moved(_changed({"0082": {"line_items": truth["line_items"]}})).values()
    assert doc.verdict == "better"
    assert doc.fixed == [
        "item matched: cup 14 oz / 0; tutup seal / 0",
        "item, exact matched: cup 14 oz / 2 / null / 0; tutup seal / 2 / null / 0",
        "add-on: 2 fewer matching no label",
        "add-on, exact: 2 fewer matching no label",
    ]


@pytest.mark.parametrize("value", [None, "99,000", "123.000"])
def test_an_answer_that_differs_between_repeats_is_unstable(value: str | None) -> None:
    """Also when both answers have the same status or value: 123.000 is 123,000 to the metric."""
    docs = _moved(_changed({"0006": {"total": value}}, repeats=(1,)))
    assert (docs["0006"].unstable, docs["0006"].verdict) == (["total"], "same")


def test_a_failed_call_is_not_a_break() -> None:
    control = _record(HYBRID_9B)
    changed = _changed({})
    changed["repeats"][2]["predictions"][1].update(receipt=None, error="ProviderUnavailableError")
    _rescored(changed)
    [doc] = _moved(changed).values()
    assert (doc.verdict, doc.broken) == ("failed", [])
    assert doc.failed == ["1 of 3 calls failed in the candidate"]
    found = compare_records(control, changed)
    assert (found.count("worse"), found.count("failed"), found.p_value) == (0, 1, 1)
    printed = "\n".join(prompt_compare.lines(control, changed))
    assert "! cord-v2-dev-0006 1 of 3 calls failed" in printed and "failed calls 1" in printed


def test_a_mixed_document_counts_as_worse() -> None:
    fix = {"0057": {"tax": "26,235", "service_charge": "14,850"}}
    changed = _changed({**fix, "0016": {"subtotal": None, "total": None}})
    found = compare_records(_record(HYBRID_9B), changed)
    assert (found.count("better"), found.count("mixed")) == (1, 1)
    assert found.p_value == sign_test(1, 1)


@pytest.mark.parametrize(
    ("better", "worse", "p"),
    [(0, 0, Fraction(1)), (3, 0, Fraction(1, 4)), (5, 0, Fraction(1, 16)), (6, 0, Fraction(1, 32))],
)
def test_sign_test(better: int, worse: int, p: Fraction) -> None:
    assert sign_test(better, worse) == sign_test(worse, better) == p


def test_compare_refuses_records_that_differ_in_more_than_the_prompt() -> None:
    control = _record(HYBRID_9B)
    other = _changed({})
    check_pair(control, other)
    with pytest.raises(CompareRefused, match="the same run"):
        check_pair(control, control)
    with pytest.raises(CompareRefused, match="model_requested, model_digest_requested"):
        check_pair(control, _record("eval-20261231-141407-634-ae58"))
    with pytest.raises(CompareRefused, match="the record under the default prompt comes first"):
        check_pair(_changed({}, prompt_candidate="own-line"), control)
    test_split = [
        {**r, "configuration": {**r["configuration"], "split": "test"}} for r in (control, other)
    ]
    with pytest.raises(CompareRefused, match="on dev only"):
        check_pair(*test_split)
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
            check_pair(control, _changed({}, notes=changed))


def test_the_winner_rule_refuses_a_candidate() -> None:
    candidate_run = _changed({}, prompt_candidate="own-line", name="ollama/hybrid+own-line")
    with pytest.raises(ValueError, match="sent prompt candidate own-line"):
        check_comparable([_record(HYBRID_9B), candidate_run])


def _saved(tmp_path: Path, record: dict[str, Any]) -> str:
    path = tmp_path / "eval-synthetic-candidate.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return str(path)


def test_compare_cli_prints_the_changes_and_refuses_an_edited_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    control = str(RUNS_DIR / f"{HYBRID_9B}.json")
    changed = _changed({"0016": {"subtotal": None}})
    assert main(["compare-prompts", control, _saved(tmp_path, changed)]) == 0
    out = capsys.readouterr().out
    assert "+ cord-v2-dev-0016 subtotal: spurious -> absent" in out
    assert "answers identical: 29 of 30 documents" in out
    assert "documents: 1 better, 0 worse, 0 mixed, 29 same, 0 failed; sign test p = 1.0000" in out
    assert out.count("commit 0dbeef6") == 2 and out.count("model calls: 90 made in this run") == 2
    changed["results"]["summary"]["field_accuracy"]["mean"]["value"] = 1.0
    assert main(["compare-prompts", control, _saved(tmp_path, changed)]) == 2
    assert "do not re-score" in capsys.readouterr().err


def test_the_control_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    control = str(RUNS_DIR / f"{HYBRID_9B}.json")

    def check(record: dict[str, Any]) -> int:
        return main(["compare-prompts", "--expect-identical", control, _saved(tmp_path, record)])

    assert check(_changed({})) == 0
    assert "control check: ok" in capsys.readouterr().out
    assert check(_changed({"0057": {"tax": "11,111"}})) == 1  # wrong before and after
    assert "control check: FAIL" in capsys.readouterr().out
    # Negative: another prompt, or answers replayed from the cache, check nothing.
    assert check(_changed({}, prompt_sha256="0" * 64)) == 2
    assert "did not send the same prompt" in capsys.readouterr().err
    replayed = _changed({})
    for repeat in replayed["repeats"]:
        for p in repeat["predictions"]:
            p["cached"] = True
            p["calls"] = [{**c, "cached": True} for c in p["calls"]]
    assert check(_rescored(replayed)) == 2
    assert "use --no-cache" in capsys.readouterr().err
