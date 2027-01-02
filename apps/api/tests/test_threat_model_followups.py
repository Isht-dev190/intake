"""The threat model's residuals cite open follow-ups only (review of 2026-12-26, Low).

docs/security/threat-model.md says "follow-up N" is a row of docs/review-followups.md, and that
file deletes a row when it is closed. A residual that still cites a deleted row sends readers to
nothing and reads as open when it is fixed (rows 7, 16, 20, 33 and 90 once did), so every cited
number must still be a row.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
THREAT_MODEL = REPO / "docs" / "security" / "threat-model.md"
FOLLOWUPS = REPO / "docs" / "review-followups.md"

# "follow-up 29", "Follow-up 7", "follow-ups 112 and 114", "follow-ups 13, 20 and 44".
_CITATION = re.compile(r"[Ff]ollow-ups? (\d+(?:(?:, | and )\d+)*)")
_ROW = re.compile(r"^\| *(\d+) *\|", re.MULTILINE)


def cited(text: str) -> set[int]:
    return {int(n) for m in _CITATION.finditer(text) for n in re.findall(r"\d+", m.group(1))}


def open_rows(text: str) -> set[int]:
    return {int(n) for n in _ROW.findall(text)}


def test_the_citation_reader_finds_every_form() -> None:
    text = "x (follow-up 29); Follow-up 7 and follow-ups 112 and 114; follow-ups 13, 20 and 44"
    assert cited(text) == {29, 7, 112, 114, 13, 20, 44}
    assert open_rows("| # | x |\n|---|---|\n| 13 | a |\n|14|b|\n") == {13, 14}


def test_every_follow_up_the_threat_model_cites_is_still_open() -> None:
    citations = cited(THREAT_MODEL.read_text(encoding="utf-8"))
    rows = open_rows(FOLLOWUPS.read_text(encoding="utf-8"))
    assert citations, "the threat model cites no follow-up: has the citation form changed?"
    assert sorted(citations - rows) == [], "closed (deleted) follow-ups cited as open residuals"


def test_a_closed_row_cited_as_a_residual_is_caught() -> None:
    """Negative: a citation of a deleted row is found, not passed."""
    rows = open_rows("| 13 | 3.4 | a | b | c |\n")
    assert cited("audit thresholds differ (follow-up 13); drift (follow-up 20)") - rows == {20}
