"""T527: a second read of the leads whose level the judge could not place.

`seniority_fit = unclear` holds nothing, so an ad that asks for a specialist or an experienced
engineer without naming a number is delivered. Measured 2026-12-25 on a random 60 of the apply
list: a blind audit refused 6 of the 23 leads that read `unclear` and none of the 36 that read
`yes`. Asked the narrower question below, the same model refused those 6 and none of the good 9.
On 233 leads it had not seen it refused 65; of 30 of those read blind, 26 were rightly refused.

It is asked once, in the run that judges the lead, and **only a `no` that quotes the ad changes
anything**: the reading becomes `no`, which the level hold already sends to review. A `yes` leaves
`unclear` in place, because it is the weaker reading of the two. Every failure leaves the first
reading as it was (D-074).

T531 adds a ground the level says nothing about: the work itself is of a kind the user does not want
(`gate.unwanted_work`), under a title that does not show it. With kinds declared, the leads whose
level read `yes` are asked too, and for them ONLY that ground counts: on level and specialty the
second reading was wrong on good `yes` leads (D-821).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace

from boardwatch.eligibility.oracle import UNWANTED_KIND, OracleVerdict

#: The closed catalog of grounds a `no` may name. Anything else is not an answer to this question.
_GROUNDS = frozenset({"seniority", "specialist", "not_an_opening", UNWANTED_KIND})

_POLICY = """You are the SECOND reader of job ads a first reader could not place. For each item
decide whether an early-career candidate should spend time on it. `facts` describes the candidate:
a generalist in their `career_field`, with `total_years_experience` years of professional work.

Answer `fit`:
- "no" when the ad's REQUIRED or minimum qualifications, or its core duties, plainly put it out of
  reach or show it is not an opening. The only grounds:
  - `seniority`: it requires leading projects or people across teams, owning the architecture or
    direction of a system, approving others' work, or a proven record of doing so. "Collaborate",
    "work independently", "ownership of your features" and "strong skills" are NOT enough.
  - `specialist`: it requires hands-on or advanced experience in a specialty that a generalist in
    this field does not have, as the core of the job (in software, for example: compiler
    internals, database administration, low-code platforms, RF or FPGA design, mainframe, cloud
    infrastructure operations in depth). A language, framework, provider or tool that a generalist
    picks up on the job is NOT a specialty.
  - `not_an_opening`: the ad itself says it is not for a specific opening, or only collects
    interest.
- "yes" when nothing above applies and the ad reads as open to someone with this experience.
- "unclear" when the text supports neither. Do not guess: an ad too short to judge is "unclear".
{kind}Preferred, desired or bonus qualifications are never a ground. An ad that states a minimum of
0, 0-N or 1 years, or says new graduates are welcome, is never "no" for `seniority`.
`quote` is REQUIRED for "no": copy the deciding sentence exactly from jd_text."""

_KIND_POLICY = """\
  - `unwanted_kind`: most of the day-to-day work is one of the KINDS listed below, whatever the
    title says. Judge by the responsibilities, not by one bullet, one tool or the employer's
    business: a job that only touches such work, works beside such a team, or builds ordinary
    software for its users is NOT of that kind. This ground does not depend on experience, and it
    comes first: name it whenever it applies, even if another ground applies too.
    KINDS:
{kinds}
"""


def to_ask(verdicts: Sequence[OracleVerdict], unwanted: Sequence[str] = ()) -> frozenset[str]:
    """The labels to ask about: the level read as `unclear`, or `yes` when the user declared kinds
    of work they do not want, and not surely refused already. An `ineligible` below high confidence
    is persisted `uncertain`, so that lead is asked about."""
    levels = {"unclear", "yes"} if unwanted else {"unclear"}
    return frozenset(
        v.label
        for v in verdicts
        if v.seniority_fit in levels
        and (v.decision.strip().lower(), v.confidence.strip().lower()) != ("ineligible", "high")
    )


def prompt(batch: Sequence[Mapping[str, object]], unwanted: Sequence[str] = ()) -> str:
    kinds = "\n".join(f"    - {kind}" for kind in unwanted)
    asked = _KIND_POLICY.replace("{kinds}", kinds) if unwanted else ""
    policy = _POLICY.replace("{kind}", asked)
    grounds = ["seniority", "specialist", "not_an_opening", *([UNWANTED_KIND] if unwanted else [])]
    ground = "|".join(f'"{name}"' for name in grounds)
    slim = [{k: item[k] for k in ("label", "facts", "jd_text")} for item in batch]
    return (
        f"{policy}\n\n"
        "OUTPUT CONTRACT: Judge every item below from its jd_text and facts ONLY. Output ONLY a "
        f"JSON array with exactly {len(slim)} objects, one per item in the same order, each of the "
        'form {"label": <the item\'s label>, "fit": "yes"|"no"|"unclear", "ground": '
        f'{ground}|null, "quote": <verbatim substring of jd_text, '
        'required when "no", else "">}. No prose before or after, no code fences.\n\n'
        f"ITEMS:\n{json.dumps(slim)}"
    )


def refusals(
    answers: object, batch: Sequence[Mapping[str, object]]
) -> dict[str, tuple[str, str]]:
    """label -> (ground, quote) for every `no` that names a ground in the catalog and quotes its
    own ad. Raises `TypeError` or `KeyError` on an answer that is not a list of objects."""
    if not isinstance(answers, list):
        raise TypeError(f"expected a JSON array, got {type(answers).__name__}")
    bodies = {str(item["label"]): str(item["jd_text"]) for item in batch}
    out: dict[str, tuple[str, str]] = {}
    for answer in answers:
        label = str(answer["label"])
        quote = str(answer.get("quote") or "").strip()
        ground = str(answer.get("ground"))
        if answer["fit"] != "no" or ground not in _GROUNDS or not quote:
            continue
        if quote in bodies.get(label, ""):
            out[label] = (ground, quote)
    return out


def apply(
    verdicts: Sequence[OracleVerdict], refused: Mapping[str, tuple[str, str]]
) -> list[OracleVerdict]:
    """`verdicts` with each refused lead's level read as `no`, and what the ad said beside it. A
    lead whose level read `yes` is refused for its kind of work and for nothing else."""
    refused = {
        v.label: refused[v.label]
        for v in verdicts
        if v.label in refused
        and (v.seniority_fit == "unclear" or refused[v.label][0] == UNWANTED_KIND)
    }
    return [
        replace(
            v, seniority_fit="no", second_read_ground=refused[v.label][0],
            second_read_quote=refused[v.label][1],
        )
        if v.label in refused
        else v
        for v in verdicts
    ]


__all__ = ["apply", "prompt", "refusals", "to_ask"]
