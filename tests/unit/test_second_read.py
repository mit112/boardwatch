"""T527: the second read of a lead whose level the judge could not place."""

from __future__ import annotations

import json
from pathlib import Path
from subprocess import TimeoutExpired

import pytest

from boardwatch.core.settings import GateTier, Settings
from boardwatch.eligibility.oracle import OracleVerdict
from boardwatch.llm import gate_judge

SPECIALIST = "Advanced proficiency with SQL Server administration is required."


def _verdict(
    label: str, fit: str = "unclear", decision: str = "eligible", confidence: str = "medium"
) -> OracleVerdict:
    return OracleVerdict(
        label=label, decision=decision, reason=None, evidence="", confidence=confidence,
        seniority_fit=fit,
    )


def _item(label: str, body: str = f"We hire. {SPECIALIST}") -> dict[str, object]:
    return {"label": label, "facts": {"total_years_experience": 1}, "jd_text": body}


def _run(
    monkeypatch: pytest.MonkeyPatch, verdicts: list[OracleVerdict], answers: object,
    unwanted: tuple[str, ...] = (), prompts: list[str] | None = None,
) -> tuple[list[OracleVerdict], str | None, list[list[str]]]:
    asked: list[list[str]] = []

    def call(prompt: str, **_: object) -> str:
        if prompts is not None:
            prompts.append(prompt)
        asked.append([i["label"] for i in json.loads(prompt.split("ITEMS:\n")[1])])
        if isinstance(answers, Exception):
            raise answers
        return json.dumps({"is_error": False, "result": json.dumps(answers)})

    monkeypatch.setattr(gate_judge, "_call_claude", call)
    gate = GateTier(second_read=True, unwanted_work=list(unwanted))
    settings = Settings(data_dir=Path("d"), config_dir=Path("c"), gate=gate)
    out, note = gate_judge._second_read(verdicts, [_item(v.label) for v in verdicts], settings)
    return out, note, asked


def _no(label: str, ground: str = "specialist", quote: str = SPECIALIST) -> dict[str, str]:
    return {"label": label, "fit": "no", "ground": ground, "quote": quote}


def test_only_the_unclear_and_unrefused_leads_are_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    verdicts = [
        _verdict("1"), _verdict("2", "yes"), _verdict("3", "no"),
        _verdict("4", decision="ineligible", confidence="high"),
        _verdict("5", decision="uncertain"), _verdict("6", decision="ineligible"),
    ]
    _, _, asked = _run(monkeypatch, verdicts, [])
    assert asked == [["1", "5", "6"]]


def test_nothing_unclear_makes_no_call(monkeypatch: pytest.MonkeyPatch) -> None:
    verdicts = [_verdict("1", "yes")]
    out, note, asked = _run(monkeypatch, verdicts, [])
    assert (out, note, asked) == (verdicts, None, [])


def test_a_quoted_no_becomes_the_level_and_keeps_its_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out, note, _ = _run(monkeypatch, [_verdict("1"), _verdict("2")], [_no("1")])
    assert note is None
    assert (out[0].seniority_fit, out[0].second_read_ground) == ("no", "specialist")
    assert out[0].second_read_quote == SPECIALIST
    assert out[0].decision == "eligible"  # a level reading never moves the verdict
    assert out[1] == _verdict("2")


@pytest.mark.parametrize("answer", [
    _no("1", quote="This sentence is not in the ad."),
    _no("1", quote=""),
    _no("1", ground="salary"),
    {"label": "1", "fit": "yes", "ground": None, "quote": ""},
    {"label": "1", "fit": "unclear", "ground": None, "quote": ""},
    _no("99"),
])
def test_anything_but_a_quoted_no_leaves_the_reading_unclear(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, object]
) -> None:
    out, _, _ = _run(monkeypatch, [_verdict("1")], [answer])
    assert out == [_verdict("1")]


@pytest.mark.parametrize("answers", [
    TimeoutExpired("claude", 1), FileNotFoundError(), "prose", {"label": "1"}, ["x"], [{"fit": "no"}],
])
def test_a_failed_second_read_costs_nothing_but_a_note(
    monkeypatch: pytest.MonkeyPatch, answers: object
) -> None:
    out, note, _ = _run(monkeypatch, [_verdict("1")], answers)
    assert out == [_verdict("1")]
    assert note


KINDS = ("security work: penetration testing", "low-code work: SharePoint")


def test_with_unwanted_kinds_the_leads_that_fit_the_level_are_asked_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verdicts = [
        _verdict("1"), _verdict("2", "yes"), _verdict("3", "no"),
        _verdict("4", "yes", decision="ineligible", confidence="high"),
    ]
    prompts: list[str] = []
    _, _, asked = _run(monkeypatch, verdicts, [], KINDS, prompts)
    assert asked == [["1", "2"]]
    assert all(kind in prompts[0] for kind in KINDS)
    assert '"unwanted_kind"' in prompts[0]


def test_without_kinds_the_question_does_not_name_them(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts: list[str] = []
    _run(monkeypatch, [_verdict("1")], [], (), prompts)
    assert "unwanted_kind" not in prompts[0]
    assert "{" not in prompts[0].split("OUTPUT CONTRACT")[0]


@pytest.mark.parametrize(("fit", "ground", "held"), [
    ("yes", "unwanted_kind", True),
    ("unclear", "unwanted_kind", True),
    ("unclear", "specialist", True),
    ("yes", "specialist", False),
    ("yes", "seniority", False),
    ("yes", "not_an_opening", False),
])
def test_a_lead_that_fits_the_level_is_refused_for_its_kind_only(
    monkeypatch: pytest.MonkeyPatch, fit: str, ground: str, held: bool
) -> None:
    """D-821: on level and specialty the second reading was wrong on good `yes` leads."""
    out, _, _ = _run(monkeypatch, [_verdict("1", fit)], [_no("1", ground)], KINDS)
    assert out[0].seniority_fit == ("no" if held else fit)
    assert out[0].second_read_ground == (ground if held else None)
