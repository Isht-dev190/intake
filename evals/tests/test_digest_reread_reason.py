"""The adapter's digest re-read clears the provider's missing-digest reason (row 760).

`Completion.model_digest_missing` is None once a digest is read; the re-read in
`ModelExtractor._check_served_digest` must not keep the old reason next to the new digest.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_model_adapters import DIGEST, FakeClock, Ollama, _ollama, _sample

from intake_api.providers import Completion, Provider
from intake_evals import adapters


def _spy(extractor: adapters.ModelExtractor) -> list[tuple[Completion, Completion]]:
    """Each (completion in, completion out) of the served-digest check."""
    seen: list[tuple[Completion, Completion]] = []
    original = extractor._check_served_digest

    def check(where: str, completion: Completion, provider: Provider) -> Completion:
        out = original(where, completion, provider)
        seen.append((completion, out))
        return out

    extractor._check_served_digest = check  # type: ignore[method-assign]
    return seen


def test_a_digest_read_again_clears_the_missing_reason(tmp_path: Path) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    sample = _sample(tmp_path)
    extractor = _ollama(ollama, clock, adapters.IMAGE_INPUT_MODE, tmp_path)
    extractor.prepare([sample])
    seen = _spy(extractor)

    def tags_fail_once() -> None:
        ollama.tag_errors = 1

    ollama.on_chat = tags_fail_once
    prediction = extractor(sample)
    assert prediction.error is None
    assert len(seen) == 1
    before, after = seen[0]
    # The provider's own read failed (HTTP 500) and said why ...
    assert before.model_digest is None and before.model_digest_missing == "tags_unavailable"
    # ... and the adapter's re-read found the digest: no reason left next to it.
    assert after.model_digest == DIGEST and after.model_digest_missing is None


def test_a_digest_that_still_cannot_be_read_stops_the_run(tmp_path: Path) -> None:
    """The negative: a re-read that fails too keeps nothing and stops the run."""
    clock = FakeClock()
    ollama = Ollama(clock)
    sample = _sample(tmp_path)
    extractor = _ollama(ollama, clock, adapters.IMAGE_INPUT_MODE, tmp_path)
    extractor.prepare([sample])
    seen = _spy(extractor)

    def tags_fail_twice() -> None:
        ollama.tag_errors = 2

    ollama.on_chat = tags_fail_twice
    with pytest.raises(adapters.ModelDigestChanged, match="could not be read"):
        extractor(sample)
    assert seen == []
