from fractions import Fraction as F

import pytest

from intake_evals.winner import ModeResult, beats, choose


def mode(name: str, accs: tuple[F, ...], latency: float) -> ModeResult:
    return ModeResult(name, accs, latency)


def test_outright_winner_beats_every_other_mode() -> None:
    text = mode("text-first", (F(80, 100), F(82, 100), F(81, 100)), 4.0)
    image = mode("image-first", (F(70, 100), F(72, 100), F(71, 100)), 6.0)
    rules = mode("rules", (F(50, 100),) * 3, 0.01)
    d = choose([rules, text, image])
    assert d.winner == "text-first" and d.outright
    assert d.leaders == ("text-first",)


def test_no_outright_winner_goes_to_lower_latency_leader() -> None:
    # Lead 0.01 is inside the larger spread (0.04): neither beats the other.
    a = mode("text-first", (F(80, 100), F(84, 100), F(82, 100)), 4.0)
    b = mode("hybrid", (F(81, 100), F(81, 100), F(81, 100)), 7.0)
    c = mode("image-first", (F(50, 100),) * 3, 1.0)  # beaten by both, so not a leader
    d = choose([a, b, c])
    assert not d.outright
    assert set(d.leaders) == {"text-first", "hybrid"}
    assert d.winner == "text-first"


def test_rules_spread_zero_tie_goes_to_rules() -> None:
    rules = mode("rules", (F(60, 100),) * 3, 0.02)
    llm = mode("text-first", (F(60, 100), F(65, 100), F(62, 100)), 5.0)
    assert llm.spread == F(5, 100) and rules.spread == 0
    assert not beats(llm, rules)  # lead 0.0233 < the LLM's own spread 0.05
    d = choose([rules, llm])
    assert d.winner == "rules" and not d.outright


def test_lead_equal_to_spread_does_not_beat() -> None:
    a = mode("a", (F(1, 2), F(7, 10)), 1.0)  # mean 0.6, spread 0.2
    b = mode("b", (F(2, 5), F(2, 5)), 2.0)  # mean 0.4: lead exactly 0.2
    assert not beats(a, b)
    assert choose([a, b]).winner == "a"  # leaders both, a faster
    c = mode("c", (F(39, 100),) * 2, 0.5)  # lead 0.21 > 0.2: a beats c
    assert beats(a, c)


def test_latency_tie_among_leaders_names_no_winner() -> None:
    a = mode("a", (F(1, 2),) * 3, 1.0)
    b = mode("b", (F(1, 2),) * 3, 1.0)
    d = choose([a, b])
    assert d.winner is None
    assert "tie" in d.reason


def test_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="no modes"):
        choose([])
    with pytest.raises(ValueError, match="no repeats"):
        mode("a", (), 1.0)
    with pytest.raises(ValueError, match="repeat"):
        choose([mode("a", (F(1),), 1.0), mode("a", (F(1),), 1.0)])
