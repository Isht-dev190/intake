"""The Eval 0 winner rule, exactly as fixed in ADR 0014 before any run.

Applied per model to the dev screening runs of its input modes:

- A mode's accuracy per repeat is its micro-averaged scalar field accuracy (line items and
  tokens do not decide).
- spread = best repeat - worst repeat.
- A beats B if mean(A) - mean(B) > max(spread(A), spread(B)). Strictly greater: a lead equal
  to the larger spread does not beat.
- The winner is the mode that beats every other mode. Otherwise the leaders are the modes no
  other mode beats, and the leader with the lower median latency per document wins.

Arithmetic is exact (`Fraction`), so a lead that equals a spread is never decided by float
rounding. If two leaders have exactly the same median latency the rule names no winner; that
is reported rather than broken by an invented tiebreak.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True)
class ModeResult:
    """One configuration's screening result: per-repeat accuracy and median latency per doc."""

    name: str
    accuracies: tuple[Fraction, ...]
    median_latency_s: float

    def __post_init__(self) -> None:
        if not self.accuracies:
            raise ValueError(f"mode {self.name!r} has no repeats")

    @property
    def mean(self) -> Fraction:
        return sum(self.accuracies, Fraction(0)) / len(self.accuracies)

    @property
    def spread(self) -> Fraction:
        return max(self.accuracies) - min(self.accuracies)


def beats(a: ModeResult, b: ModeResult) -> bool:
    return a.mean - b.mean > max(a.spread, b.spread)


@dataclass(frozen=True)
class Decision:
    winner: str | None
    outright: bool
    leaders: tuple[str, ...]
    reason: str


def choose(modes: Sequence[ModeResult]) -> Decision:
    if not modes:
        raise ValueError("no modes to choose from")
    names = [m.name for m in modes]
    if len(set(names)) != len(names):
        raise ValueError(f"mode names repeat: {names}")
    for m in modes:
        others = [o for o in modes if o is not m]
        if all(beats(m, o) for o in others):
            return Decision(m.name, True, (m.name,), "beats every other mode")
    leaders = [m for m in modes if not any(beats(o, m) for o in modes if o is not m)]
    fastest = min(m.median_latency_s for m in leaders)
    at_fastest = [m for m in leaders if m.median_latency_s == fastest]
    leader_names = tuple(m.name for m in leaders)
    if len(at_fastest) > 1:
        tied = ", ".join(m.name for m in at_fastest)
        return Decision(None, False, leader_names, f"no winner: leaders tie on latency ({tied})")
    return Decision(
        at_fastest[0].name, False, leader_names, "no outright winner; lowest median latency"
    )
