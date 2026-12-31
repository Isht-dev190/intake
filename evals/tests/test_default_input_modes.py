"""The extract worker's per-provider default input mode against the recorded Eval 0 winners (ADR
0014: "each model's winning mode becomes that provider's default"). Reads committed files only."""

from __future__ import annotations

import json
from pathlib import Path

from intake_api.extract import DEFAULT_INPUT_MODES, default_input_mode
from intake_evals.adapters import MODEL_INPUT_MODES
from intake_evals.winners import load_winners

CONFIGS = Path(__file__).resolve().parents[1] / "configs"


def _mode_of(config_name: str) -> str:
    """The extract mode of the committed run configurations of this name."""
    found = [json.loads(p.read_text(encoding="utf-8")) for p in CONFIGS.glob("*.json")]
    [mode] = {c["input_mode"] for c in found if c.get("name") == config_name}
    return MODEL_INPUT_MODES[mode]


def test_each_providers_default_mode_is_its_recorded_winner() -> None:
    won: dict[str, set[str]] = {}
    for w in load_winners().values():
        if w.provider != "rules":  # not a model provider: `extract_mode=rules` chooses it
            won.setdefault(w.provider, set()).add(_mode_of(w.winner))
    assert won == {"ollama": {"hybrid"}}  # a new winner must change the default with it
    for provider, modes in won.items():
        assert modes == {default_input_mode(provider)}


def test_a_provider_with_no_recorded_winner_defaults_to_text() -> None:
    won = {w.provider for w in load_winners().values()}
    unmeasured = set(DEFAULT_INPUT_MODES) - won
    assert unmeasured == {"gemini"}
    assert {default_input_mode(p) for p in unmeasured} == {"text"}
