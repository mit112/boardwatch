"""Delivery-time apply/review lane classifier (`delivery/review_gate.lane`).

Fixture strings are calibrated against the live `classify_location` / `role_verdict`
classifiers (2026-08-27): US cities classify `us`; "Kaunas Office" is `unknown`
(city without a country); "Kaunas, Lithuania"/"Zhubei, Taiwan" are `non_us`;
"Product Engineer"/"Field Auto Appraiser" have no role signal → `uncertain`;
"Registered Nurse Practitioner" matches a deny pattern → `out_of_field`. The two role
answers are asserted out loud where they are load-bearing rather than assumed, so a
gate that moves under the fixture fails here instead of passing vacuously.
"""

from __future__ import annotations

import pytest

from boardwatch.delivery.review_gate import (
    CLOSED_DIR,
    REVIEW_DIR,
    LaneDecision,
)
from boardwatch.delivery.review_gate import classify as _classify
from boardwatch.delivery.review_gate import lane as _lane
from boardwatch.rank.leveling import load_leveling
from boardwatch.rank.role_gate import role_verdict
from boardwatch.rank.seniority_gate import seniority_verdict

#: The inert value of every input `classify` REQUIRES since T109 — the value that leaves a lead
#: exactly where the gates above it put it.
#:
#: The production signature has no defaults on purpose: four standing call sites silently took a
#: `False` for the title band and routed standing leads the wrong way for weeks, and a required
#: argument is what makes that a `mypy --strict` failure instead. A TEST wants the opposite —
#: every assertion here is a claim about ONE input, and spelling seven inert values at 84 call
#: sites would bury the claim in noise — so the defaulting lives here, in the two wrappers below,
#: and nowhere in `src/`. `mypy --strict` over `src/` and the `TypeError` the `_INERT` merge below
#: raises on a stale key are what hold that boundary (T158: no test holds it, and none needs to);
#: `form_question_hit` is absent because it keeps a real default in production.
_INERT: dict[str, object] = {
    "experience_unconfirmed": False,
    "eligibility_unconfirmed": False,
    "no_requirement_rows": False,
    "posting_closed": False,
    "seniority_above_band": False,
    "judge_verdict": None,
    "judge_seniority_above_band": False,
    "revised_since_build": False,
    "application_limit_reached": False,
    "dormant_board": False,
    "shared_ad": False,
    # NOT an inert value: undeclared targets hold nothing on location (DESIGN-T183 Q2). Every
    # location fixture in this file is calibrated against the US reading, so the tenant is a US
    # one; `test_location_target.py` owns the other targets.
    "target_countries": ("USA",),
}


def _software_user(kwargs: dict[str, object]) -> dict[str, object]:
    """A `title=` becomes the `role` a `bundled: true` software user's taxonomy gives it.

    T184b: `classify` takes the caller's taxonomy verdict instead of deriving one from the title.
    For the bundled software taxonomy that verdict IS `role_verdict(title)`
    (`taxonomy_role_verdict`'s bundled branch returns it verbatim), so every test below keeps
    stating a title and routes exactly as it did when `classify` called `role_verdict` itself.
    """
    if "title" in kwargs:
        kwargs = {**kwargs, "role": role_verdict(str(kwargs["title"]))[0]}
        del kwargs["title"]
    return kwargs


def classify(**kwargs: object) -> LaneDecision:
    """`review_gate.classify` with every unstated input at its inert value.

    A key `_INERT` no longer names, or one it names that the signature has dropped, is a loud
    `TypeError` on the next run rather than a silent pass — which is the drift a hand-copied
    default list would otherwise reintroduce here.
    """
    return _classify(**{**_INERT, **_software_user(kwargs)})  # type: ignore[arg-type]


def lane(**kwargs: object) -> str:
    """`review_gate.lane`, defaulted exactly as `classify` above is."""
    return _lane(**{**_INERT, **_software_user(kwargs)})  # type: ignore[arg-type]


def test_eligible_still_faces_the_location_and_role_gates() -> None:
    """R1, and it REVERSES `test_eligible_always_applies_regardless_of_location_or_role`.

    `eligible` used to short-circuit above both gates, so an eligible posting was
    blindly-appliable however foreign or however far from software it was. The 2026-08-30
    audit found a "Field Auto Adjuster" marked eligible sitting in the apply queue, and an
    independent blind judge scored 5 role-family mismatches in 80 apply-lane items against a
    comparison system's 0 in 80. Eligibility answers the six blocker families; it says nothing
    about whether the role is software or the office is in the US.
    """
    assert lane(verdict="eligible", locations=["Kaunas, Lithuania"], title="Janitor") == REVIEW_DIR
    assert classify(
        verdict="eligible", locations=["Kaunas, Lithuania"], title="Software Engineer"
    ) == LaneDecision(REVIEW_DIR, "non_us_location")
    # `role_unconfirmed`, not `role_vetoed`: the title carries no software signal rather than a
    # positive veto. That is the reason ALL FIVE items this gate moves on the live queue read
    # `role=uncertain` — R1's population is the unconfirmed, not the vetoed.
    assert classify(
        verdict="eligible", locations=["Austin, TX"], title="Product Engineer"
    ) == LaneDecision(REVIEW_DIR, "role_unconfirmed")
    # ...and a confirmed US software role is still promoted, so the gate narrows rather than vetoes.
    assert lane(verdict="eligible", locations=["Austin, TX"], title="Software Engineer") == ""


def test_eligible_short_circuits_above_the_requirement_flag_gates() -> None:
    """The SCOPE of R1, and the reason it does not open D-380's known R2 gap.

    `eligible` falls through location and role, and stops there. Those flags ignore family
    SEVERITY — which is policy-level and not stored per row — so a `preference`-family row that
    could never block would hold an eligible lead for review. D-380 records that gap as reachable
    only once this short-circuit moves BELOW the flags; this asserts it has not.
    """
    assert lane(
        verdict="eligible",
        locations=["Austin, TX"],
        title="Software Engineer",
        experience_unconfirmed=True,
        eligibility_unconfirmed=True,
    ) == ""


def test_verified_uncertain_us_swe_is_promoted_to_apply() -> None:
    assert (
        lane(
            verdict="uncertain",
            locations=["San Jose, CA, United States"],
            title="Software Engineer",
        )
        == ""
    )


def test_unknown_location_fails_open_to_apply() -> None:
    # A bare "Remote" (and any location the classifier cannot place) reads `unknown`; the location
    # check fails OPEN exactly as the hard US gate does, so it stays in the apply queue. A foreign
    # city the catalog does not list also reads `unknown` and slips through here — that is a
    # classifier-coverage gap (D-294 pattern), not a reason to demote every remote lead.
    #
    # The example is "Dublin" rather than a city that is merely missing, and that is the durable
    # choice: `location_data` excludes it ON PURPOSE, because Dublin OH is Cardinal Health's
    # headquarters and the gate must never silently delete a US role. So this case cannot be
    # closed by a later data edit the way "Kaunas Office" was — it stood here until the
    # 2026-08-30 audit added Kaunas to NON_US_CITIES and quietly broke this assertion.
    assert lane(verdict="uncertain", locations=["Remote"], title="Software Engineer") == ""
    assert (
        lane(
            verdict="uncertain",
            locations=["Dublin"],
            title="Associate JAVA Software Engineer",
        )
        == ""
    )


def test_uncertain_foreign_location_routes_to_review() -> None:
    assert (
        lane(verdict="uncertain", locations=["Kaunas, Lithuania"], title="Software Engineer")
        == REVIEW_DIR
    )


def test_uncertain_non_swe_role_routes_to_review() -> None:
    assert (
        lane(
            verdict="uncertain",
            locations=["Chicago, Illinois, United States"],
            title="Product Engineer",
        )
        == REVIEW_DIR
    )
    assert (
        lane(
            verdict="uncertain",
            locations=["USA - NY (Remote)"],
            title="Field Auto Appraiser",
        )
        == REVIEW_DIR
    )


def test_an_unevaluated_lead_is_held_for_review() -> None:
    """A3, and it REVERSES `test_unevaluated_none_verdict_is_treated_like_uncertain`.

    A `None` verdict used to be treated like `uncertain` — location and title decided, and a US
    software lead nothing had evaluated went into the blind-apply queue. That is the same
    clear-by-silence the zero-row gate below closes, one step earlier: with no evaluation there is
    no requirement row, so no rule cleared anything. 34 of the 646 apply-lane leads measured on
    2026-09-03 were in it for exactly that reason.

    The location and role gates still outrank it, because each of those is a DECIDED fact about
    the lead and "nothing has been evaluated" is the absence of one.
    """
    assert classify(verdict=None, locations=["Austin, TX"], title="Software Engineer") == (
        REVIEW_DIR,
        "unevaluated",
    )
    assert classify(
        verdict=None, locations=["Kaunas, Lithuania"], title="Software Engineer"
    ) == (REVIEW_DIR, "non_us_location")
    assert classify(verdict=None, locations=["Austin, TX"], title="Product Engineer") == (
        REVIEW_DIR,
        "role_unconfirmed",
    )


def test_ineligible_is_held_for_review_not_blind_applied() -> None:
    # Excluded upstream in practice; defensive here.
    assert lane(verdict="ineligible", locations=["Austin, TX"], title="Software Engineer") == REVIEW_DIR


def test_empty_locations_fail_open_to_apply() -> None:
    # No location named -> unknown -> fail open (never blind-drop / blind-demote an unplaced lead).
    assert lane(verdict="uncertain", locations=[], title="Software Engineer") == ""


# --------------------------------------------------------------- the reason, one case per branch


def test_ineligible_verdict_names_itself_as_the_reason() -> None:
    assert classify(
        verdict="ineligible", locations=["Austin, TX"], title="Software Engineer"
    ) == (REVIEW_DIR, "ineligible_verdict")


def test_a_confirmed_foreign_location_names_the_location_as_the_reason() -> None:
    # The title is software and the verdict is not ineligible, so location is the ONLY thing that
    # can be holding it. Before this reason existed the row rendered bare.
    assert classify(
        verdict="uncertain", locations=["Kaunas, Lithuania"], title="Software Engineer"
    ) == (REVIEW_DIR, "non_us_location")


def test_a_vetoed_title_and_an_unconfirmed_one_are_DIFFERENT_reasons() -> None:
    """The role gate's veto and its abstain must not share one reason string.

    `Registered Nurse Practitioner` matches a deny pattern (`out_of_field`) and `Front Office Agent`
    carries no role signal at all (`uncertain`). Both are held, but only the first is a decision
    the gate made: reporting the second as "not software" would assert a claim it declined to
    make, which is folding an abstain into its neighbour. They therefore differ HERE, at the
    classifier, and not merely in how the page words them.
    """
    assert role_verdict("Registered Nurse Practitioner")[0] == "out_of_field"
    assert role_verdict("Product Engineer")[0] == "uncertain"

    vetoed = classify(
        verdict="uncertain", locations=["Chicago, Illinois, United States"],
        title="Registered Nurse Practitioner",
    )
    unconfirmed = classify(
        verdict="uncertain", locations=["Chicago, Illinois, United States"],
        title="Product Engineer",
    )
    assert vetoed == (REVIEW_DIR, "role_vetoed")
    assert unconfirmed == (REVIEW_DIR, "role_unconfirmed")
    assert vetoed.reason != unconfirmed.reason


def test_the_apply_lane_carries_no_reason() -> None:
    # Was `eligible` + Kaunas + Janitor, which R1 now holds for review. An eligible lead reaches
    # the apply lane only when it is also confirmed US and confirmed software.
    assert classify(
        verdict="eligible", locations=["Austin, TX"], title="Software Engineer"
    ) == ("", None)
    assert classify(
        verdict="uncertain", locations=["San Jose, CA, United States"], title="Software Engineer"
    ) == ("", None)
    assert classify(verdict="uncertain", locations=["Remote"], title="Software Engineer") == (
        "",
        None,
    )


# --------------------------------------------------------------------------------- they AGREE


#: Every case above and below, as one table. `lane` is a projection of `classify`, so the point of
#: the table is that the projection is not a second opinion: a reason without the lane to match it
#: is exactly how the page and the `_review` folder start disagreeing about one lead (D-332).
_CASES: list[tuple[str | None, list[str], str]] = [
    ("eligible", ["Kaunas, Lithuania"], "Janitor"),
    ("eligible", ["Austin, TX"], "Software Engineer"),
    ("ineligible", ["Austin, TX"], "Software Engineer"),
    ("ineligible", ["Kaunas, Lithuania"], "Product Engineer"),
    ("uncertain", ["Kaunas, Lithuania"], "Software Engineer"),
    ("uncertain", ["Zhubei, Taiwan"], "Product Engineer"),
    ("uncertain", ["Chicago, Illinois, United States"], "Product Engineer"),
    ("uncertain", ["Chicago, Illinois, United States"], "Registered Nurse Practitioner"),
    ("uncertain", ["San Jose, CA, United States"], "Software Engineer"),
    ("uncertain", ["Remote"], "Software Engineer"),
    ("uncertain", [], "Software Engineer"),
    (None, ["Austin, TX"], "Software Engineer"),
    (None, ["Kaunas, Lithuania"], "Software Engineer"),
    (None, ["Austin, TX"], "Product Engineer"),
]


def test_lane_is_exactly_the_classifiers_lane_and_a_reason_appears_iff_it_is_review() -> None:
    for verdict, locations, title in _CASES:
        decision = classify(verdict=verdict, locations=locations, title=title)
        assert decision.lane == lane(verdict=verdict, locations=locations, title=title)
        assert (decision.reason is not None) == (decision.lane == REVIEW_DIR), (
            verdict,
            locations,
            title,
        )
        # The same lead with a dead requisition: the lane moves and the reason must NOT survive
        # into it. A closed posting held under a review reason would be a lane carrying a reason
        # drawn from a catalog that does not describe it.
        closed_decision = classify(
            verdict=verdict, locations=locations, title=title, posting_closed=True
        )
        assert closed_decision == LaneDecision(CLOSED_DIR, None), (verdict, locations, title)


def test_a_closed_posting_outranks_every_other_branch() -> None:
    """`posting_closed` is read FIRST, so no verdict, location or role below can override it.

    Asserted against the strongest competitor in each direction: an `eligible` US software lead
    (which short-circuits to the apply queue) and an `ineligible` one (which is the very first
    review branch). Both go to `_closed`, because neither answer is reachable any more.
    """
    for verdict in ("eligible", "ineligible", "uncertain", None):
        assert classify(
            verdict=verdict,
            locations=("Boston, MA",),
            title="Software Engineer",
            posting_closed=True,
        ) == LaneDecision(CLOSED_DIR, None), verdict


def test_the_closed_gate_is_inert_when_the_posting_is_open() -> None:
    """The default is False, so every pre-existing caller keeps its exact behaviour.

    This is the arm that fails if the branch is ever written as `if not posting_open:` — a lead
    whose openness nobody stated would then drain as dead.
    """
    for verdict in ("eligible", "ineligible", "uncertain", None):
        assert classify(
            verdict=verdict, locations=("Boston, MA",), title="Software Engineer"
        ) == classify(
            verdict=verdict,
            locations=("Boston, MA",),
            title="Software Engineer",
            posting_closed=False,
        )
        assert classify(
            verdict=verdict, locations=("Boston, MA",), title="Software Engineer"
        ).lane != CLOSED_DIR


# ------------------------------------------------- the two requirement gates (R2, D-380)


def test_a_hard_family_abstain_holds_an_otherwise_appliable_lead() -> None:
    """US, software, and past every older gate — held only because a BLOCKING rule abstained.

    This is the lead the fail-open was spending: `uncertain` says the verdict could not be
    settled, but not WHICH requirement was unsettled, so a work_auth or clearance abstain was
    indistinguishable from a clean lead and rode into the blindly-appliable queue.
    """
    assert classify(
        verdict="uncertain",
        locations=["San Jose, CA, United States"],
        title="Software Engineer",
        eligibility_unconfirmed=True,
    ) == (REVIEW_DIR, "eligibility_unconfirmed")


def test_an_unconfirmed_experience_bar_holds_an_otherwise_appliable_lead() -> None:
    assert classify(
        verdict="uncertain",
        locations=["San Jose, CA, United States"],
        title="Software Engineer",
        experience_unconfirmed=True,
    ) == (REVIEW_DIR, "experience_requirement")


def test_the_two_new_holds_are_DIFFERENT_reasons_and_the_abstain_OUTRANKS_the_bar() -> None:
    """Both hold the lead, and when both apply the abstain is the one reported.

    Same principle as `role_vetoed` vs `role_unconfirmed`: the reader acts on them
    differently. A blocking rule that could not be decided has to be resolved before anything
    is spent; a stated experience bar is a lead that may still be worth applying to. Reporting
    the weaker one when both hold would understate the hold.
    """
    both = classify(
        verdict="uncertain",
        locations=["San Jose, CA, United States"],
        title="Software Engineer",
        experience_unconfirmed=True,
        eligibility_unconfirmed=True,
    )
    assert both == (REVIEW_DIR, "eligibility_unconfirmed")
    experience_only = classify(
        verdict="uncertain",
        locations=["San Jose, CA, United States"],
        title="Software Engineer",
        experience_unconfirmed=True,
    )
    assert both.reason != experience_only.reason


def test_an_earlier_gate_still_wins_over_the_new_flags() -> None:
    """Precedence is unchanged where it already existed: the flags are the LAST gates.

    A foreign lead carrying an unconfirmed bar is still reported as foreign — the location is
    the stronger, already-decided fact, and relabelling it would lose the reason the reader
    needs. Without this the two new branches could silently capture leads the older gates own.
    """
    assert classify(
        verdict="uncertain",
        locations=["Kaunas, Lithuania"],
        title="Software Engineer",
        experience_unconfirmed=True,
        eligibility_unconfirmed=True,
    ) == (REVIEW_DIR, "non_us_location")
    assert classify(
        verdict="uncertain",
        locations=["Chicago, Illinois, United States"],
        title="Registered Nurse Practitioner",
        eligibility_unconfirmed=True,
    ) == (REVIEW_DIR, "role_vetoed")


def test_both_flags_false_is_byte_for_byte_the_old_behaviour() -> None:
    """The defaults are the old contract, so every un-updated call site is unaffected."""
    for verdict, locations, title in _CASES:
        assert classify(verdict=verdict, locations=locations, title=title) == classify(
            verdict=verdict,
            locations=locations,
            title=title,
            experience_unconfirmed=False,
            eligibility_unconfirmed=False,
        )


def test_lane_projects_the_new_gates_too() -> None:
    """`lane` must not become a second opinion now that `classify` takes more inputs."""
    for experience, eligibility in ((False, False), (True, False), (False, True), (True, True)):
        decision = classify(
            verdict="uncertain",
            locations=["San Jose, CA, United States"],
            title="Software Engineer",
            experience_unconfirmed=experience,
            eligibility_unconfirmed=eligibility,
        )
        assert decision.lane == lane(
            verdict="uncertain",
            locations=["San Jose, CA, United States"],
            title="Software Engineer",
            experience_unconfirmed=experience,
            eligibility_unconfirmed=eligibility,
        )
        assert (decision.reason is not None) == (decision.lane == REVIEW_DIR)


# ------------------------------------------------------- the zero-row gate (A3) and its ranking


def test_a_zero_row_evaluation_is_held_for_review_not_blind_applied() -> None:
    """A3. US, software, `uncertain`, and neither older flag set — held because the eligibility
    catalog produced NO requirement row for this JD at all.

    Not a bug fix: it is what the apply lane MEANS. Such a lead reached the blind-apply queue
    because nothing was found in the body, never because a rule cleared anything — a clear by
    silence with an empty evidence chain, which is the one thing "No flags != cleared" forbids.
    MEASURED on the live store on 2026-09-03 through `delivered_unapplied` + `lane`, before and
    after on one snapshot: 521 of the 646 apply-lane leads (81%) were there for this reason and
    no other, and the apply lane went 646 -> 91.
    """
    assert classify(
        verdict="uncertain",
        locations=["San Jose, CA, United States"],
        title="Software Engineer",
        no_requirement_rows=True,
    ) == (REVIEW_DIR, "no_requirements_found")


def test_a_lead_carrying_at_least_one_requirement_row_still_reaches_apply() -> None:
    """The other side of the predicate, so it narrows rather than closes the lane.

    91 of the 646 measured apply-lane leads carry >=1 requirement row, and those are exactly the
    ones the change keeps: a row means the catalog read the JD and reached a disposition, which is
    the evidence the apply lane is supposed to rest on.
    """
    assert classify(
        verdict="uncertain",
        locations=["San Jose, CA, United States"],
        title="Software Engineer",
        no_requirement_rows=False,
    ) == ("", None)


def test_eligible_short_circuits_ABOVE_the_zero_row_gate_too() -> None:
    """The `eligible` short-circuit is not moved, and MEASUREMENT is why it costs nothing.

    Live store, 2026-09-03, through the production path: of the 646 apply-lane leads, 521 carry
    zero requirement rows and ALL 521 are `uncertain` — ZERO are `eligible`. Every one of the 55
    `eligible` apply-lane leads carries >=1 row. So the population this placement holds back is
    empty, measured.

    It is also empty by construction for a default policy: `engine.evaluate`'s zero-row branch
    already returns `uncertain` whenever no family — enabled or user-EXCLUDED — could have found a
    requirement (`_no_evaluable_requirement`), which is precisely the clear-by-silence A3 targets.
    `eligible` with zero rows is reachable only when an excluded family WOULD have detected one:
    the JD stated a requirement and the user's own policy opted out of it. That is a decision, not
    silence, and holding it here would re-open a settled question — the same reason the two older
    flags sit below the short-circuit (D-380).
    """
    assert classify(
        verdict="eligible",
        locations=["Austin, TX"],
        title="Software Engineer",
        no_requirement_rows=True,
    ) == ("", None)


def test_the_absence_holds_are_ranked_ABOVE_the_two_unconfirmed_row_flags() -> None:
    """Ordering, and it is observable. `unevaluated` > `no_requirements_found` > the two flags.

    Each earlier reason EXPLAINS the later ones' silence: with no evaluation there are no rows, and
    with no rows there is no unconfirmed row either. So reporting a row-derived reason for a lead
    that has no rows would name evidence that does not exist — the same error, in reverse, as
    reporting the experience bar when a hard-family rule abstained.

    Both combinations below are incoherent inputs (a zero-row evaluation cannot also carry an
    `unmet`/`unknown` row — `current_requirement_flags` derives all three from one query, and
    `test_the_zero_row_flag_excludes_the_two_unconfirmed_flags` pins that). They are asserted
    anyway: the ranking is the only thing that decides what a caller who passes both is told.
    """
    assert classify(
        verdict=None,
        locations=["San Jose, CA, United States"],
        title="Software Engineer",
        no_requirement_rows=True,
        experience_unconfirmed=True,
        eligibility_unconfirmed=True,
    ) == (REVIEW_DIR, "unevaluated")
    assert classify(
        verdict="uncertain",
        locations=["San Jose, CA, United States"],
        title="Software Engineer",
        no_requirement_rows=True,
        experience_unconfirmed=True,
        eligibility_unconfirmed=True,
    ) == (REVIEW_DIR, "no_requirements_found")
    # ...and the pre-existing ranking between the two flags is untouched.
    assert classify(
        verdict="uncertain",
        locations=["San Jose, CA, United States"],
        title="Software Engineer",
        experience_unconfirmed=True,
        eligibility_unconfirmed=True,
    ) == (REVIEW_DIR, "eligibility_unconfirmed")


def test_an_earlier_gate_still_wins_over_the_zero_row_gate() -> None:
    """A decided fact outranks an absence, exactly as it does for the two older flags.

    Without this the new branch could silently capture leads the location and role gates own, and
    the reader would lose the reason they act on.
    """
    assert classify(
        verdict="uncertain",
        locations=["Kaunas, Lithuania"],
        title="Software Engineer",
        no_requirement_rows=True,
    ) == (REVIEW_DIR, "non_us_location")
    assert classify(
        verdict="uncertain",
        locations=["Chicago, Illinois, United States"],
        title="Registered Nurse Practitioner",
        no_requirement_rows=True,
    ) == (REVIEW_DIR, "role_vetoed")
    assert classify(
        verdict="ineligible",
        locations=["Austin, TX"],
        title="Software Engineer",
        no_requirement_rows=True,
    ) == (REVIEW_DIR, "ineligible_verdict")
    # A dead requisition still outranks everything, and carries NO reason into `_closed`.
    assert classify(
        verdict="uncertain",
        locations=["Austin, TX"],
        title="Software Engineer",
        no_requirement_rows=True,
        posting_closed=True,
    ) == LaneDecision(CLOSED_DIR, None)


def test_the_zero_row_gate_is_inert_when_the_caller_states_rows_exist() -> None:
    """The default is False, so a caller that says nothing keeps its exact old behaviour.

    This is the arm that fails if the branch is ever written inverted (`if not no_requirement_rows`)
    — every lead in the queue would then be held for a reason that describes almost none of them.
    """
    for verdict, locations, title in _CASES:
        assert classify(verdict=verdict, locations=locations, title=title) == classify(
            verdict=verdict, locations=locations, title=title, no_requirement_rows=False
        )
    assert classify(
        verdict="uncertain", locations=["Austin, TX"], title="Software Engineer"
    ) == ("", None)


def test_lane_projects_the_zero_row_gate_too() -> None:
    """`lane` must not become a second opinion now that `classify` takes one more input (D-332)."""
    for verdict in ("uncertain", "eligible", None):
        for no_rows in (False, True):
            decision = classify(
                verdict=verdict,
                locations=["San Jose, CA, United States"],
                title="Software Engineer",
                no_requirement_rows=no_rows,
            )
            assert decision.lane == lane(
                verdict=verdict,
                locations=["San Jose, CA, United States"],
                title="Software Engineer",
                no_requirement_rows=no_rows,
            )
            assert (decision.reason is not None) == (decision.lane == REVIEW_DIR)


# ------------------------------------------------------------------- seniority (T44, title-only)


@pytest.fixture
def cat(tmp_path):
    """The bundled default leveling catalog, loaded against an empty dir (no override present).

    Never touches the real config dir: `load_leveling` reads `<config_dir>/leveling.yaml` only
    when that file exists and falls back to the packaged default otherwise (`rank/leveling.py`),
    so a fresh `tmp_path` is the bundled catalog, not a live user's override.
    """
    return load_leveling(tmp_path)


@pytest.fixture
def tier(cat):
    return cat.fields["software"]


def test_seniority_verdict_actually_calls_the_titles_above_and_in_band(cat, tier) -> None:
    """The fixture the rest of this section relies on, asserted directly first.

    Same discipline `role_verdict` gets above: a routing test is only as good as the classifier
    result it is built on, so that result is checked out loud rather than assumed. Both titles are
    the HANDOFF's own controls.
    """
    assert seniority_verdict("Senior Software Engineer", None, "entry", tier, cat)[0] == (
        "above_band"
    )
    assert seniority_verdict("Software Engineer, New Grad", None, "entry", tier, cat)[0] == (
        "in_band"
    )


def test_an_above_band_title_holds_an_otherwise_appliable_lead() -> None:
    """T44's red case. "Senior Software Engineer" is US, confirmed `in_field`, `uncertain`, and
    carries every requirement row — every OLDER gate in `classify` clears it, so unchanged code
    promotes it straight to the blind-apply queue. `seniority_above_band` is TITLE-only: the
    caller derives it from `rank.seniority_gate.seniority_verdict` and passes the boolean
    alongside the verdict, exactly as the two requirement flags already do (D-477 rejected a
    deterministic body-seniority family — this reads no JD body at all).
    """
    assert classify(
        verdict="uncertain",
        locations=["San Jose, CA, United States"],
        title="Senior Software Engineer",
        seniority_above_band=True,
    ) == (REVIEW_DIR, "seniority_above_band")


def test_an_in_band_title_control_stays_apply() -> None:
    """Control: the same shape, `seniority_above_band=False`, is unaffected."""
    assert classify(
        verdict="uncertain",
        locations=["San Jose, CA, United States"],
        title="Software Engineer, New Grad",
        seniority_above_band=False,
    ) == ("", None)


def test_seniority_above_band_outranks_the_eligible_short_circuit() -> None:
    """Placement is the whole of T44's scope: BEFORE `eligible`, not after.

    Mirrors R1's reasoning for location and role: eligibility answers the six blocker families
    and says nothing about seniority, so an `eligible` verdict must not let a senior title ride
    straight into the blind-apply queue.
    """
    assert classify(
        verdict="eligible",
        locations=["Austin, TX"],
        title="Senior Software Engineer",
        seniority_above_band=True,
    ) == (REVIEW_DIR, "seniority_above_band")


def test_an_earlier_gate_still_wins_over_the_seniority_gate() -> None:
    """A decided fact outranks the new gate, exactly as it does for the two requirement flags."""
    assert classify(
        verdict="uncertain",
        locations=["Kaunas, Lithuania"],
        title="Senior Software Engineer",
        seniority_above_band=True,
    ) == (REVIEW_DIR, "non_us_location")
    assert classify(
        verdict="uncertain",
        locations=["Chicago, Illinois, United States"],
        title="Registered Nurse Practitioner",
        seniority_above_band=True,
    ) == (REVIEW_DIR, "role_vetoed")


def test_the_seniority_gate_is_inert_when_the_caller_states_in_band() -> None:
    """The default is False, so every un-updated call site keeps its exact old behaviour."""
    for verdict, locations, title in _CASES:
        assert classify(verdict=verdict, locations=locations, title=title) == classify(
            verdict=verdict, locations=locations, title=title, seniority_above_band=False
        )


def test_lane_projects_the_seniority_gate_too() -> None:
    """`lane` must not become a second opinion now that `classify` takes one more input (D-332)."""
    for verdict in ("uncertain", "eligible", None):
        for above_band in (False, True):
            decision = classify(
                verdict=verdict,
                locations=["San Jose, CA, United States"],
                title="Senior Software Engineer",
                seniority_above_band=above_band,
            )
            assert decision.lane == lane(
                verdict=verdict,
                locations=["San Jose, CA, United States"],
                title="Senior Software Engineer",
                seniority_above_band=above_band,
            )
            assert (decision.reason is not None) == (decision.lane == REVIEW_DIR)


# ------------------------------------------------------------------------------------------
# 0-B (D-489): a FINAL GATE `eligible` releases the two requirement holds, and nothing else.
# ------------------------------------------------------------------------------------------

_US_SWE = {"locations": ["Austin, TX"], "title": "Software Engineer"}


def test_a_judge_eligible_releases_the_two_requirement_holds() -> None:
    """The promotion itself, on the two populations the 2026-09-13 blind audit measured.

    Blind two-judge audit, three arms of 56 shuffled into one pool, judges sonnet and opus (never
    haiku, the production judge under test), 96.4% inter-rater agreement: the apply lane as it
    stands reads 21.4% unapplyable, `experience_requirement` + judge 1.8%, `no_requirements_found`
    + judge 16.1%. Both released classes are BETTER than the lane they join.
    """
    for flag in ("no_requirement_rows", "experience_unconfirmed"):
        assert classify(verdict="uncertain", **_US_SWE, **{flag: True}).lane == REVIEW_DIR
        assert classify(
            verdict="uncertain", **_US_SWE, judge_verdict="eligible", **{flag: True}
        ) == LaneDecision("", None)


def test_a_judge_eligible_does_NOT_release_the_hard_family_abstain() -> None:
    """The sharp edge, and the keystone is why.

    `eligibility_unconfirmed` says a BLOCKING family (work_auth, clearance) ABSTAINED. An abstain
    must never be spent as though it were evidence, and a judge `eligible` carries no quoted span
    — so this hold stands and only a rule that reads the JD can clear it. It was also NOT one of
    the arms the audit measured, so releasing it would be a ruling made on no evidence.
    """
    assert classify(
        verdict="uncertain", **_US_SWE, eligibility_unconfirmed=True, judge_verdict="eligible"
    ) == LaneDecision(REVIEW_DIR, "eligibility_unconfirmed")


@pytest.mark.parametrize(
    "kwargs,expected",
    [
        ({"verdict": "uncertain", "posting_closed": True}, CLOSED_DIR),
        ({"verdict": "ineligible"}, REVIEW_DIR),
        ({"verdict": None}, REVIEW_DIR),
        ({"verdict": "uncertain", "seniority_above_band": True}, REVIEW_DIR),
    ],
)
def test_a_judge_eligible_is_powerless_against_every_gate_above_the_requirement_holds(
    kwargs: dict[str, object], expected: str
) -> None:
    """None of these is a question about requirements, and the judge was never asked them.

    A closed posting cannot be applied to; an `ineligible` verdict carries a quoted span the
    judge's does not; an unevaluated verdict is the same silence the zero-row gate refuses, one
    step earlier; an above-band title is a seniority reading the six families say nothing about.
    """
    assert classify(**_US_SWE, judge_verdict="eligible", **kwargs).lane == expected  # type: ignore[arg-type]


def test_a_judge_eligible_is_powerless_against_the_location_and_role_gates() -> None:
    """The R1 line, held from the other side: promotion must not re-open what R1 closed."""
    assert classify(
        verdict="uncertain", locations=["Kaunas, Lithuania"], title="Software Engineer",
        no_requirement_rows=True, judge_verdict="eligible",
    ) == LaneDecision(REVIEW_DIR, "non_us_location")
    assert classify(
        verdict="uncertain", locations=["Austin, TX"], title="Product Engineer",
        no_requirement_rows=True, judge_verdict="eligible",
    ) == LaneDecision(REVIEW_DIR, "role_unconfirmed")


def test_the_promotion_is_inert_when_the_caller_states_no_judge_verdict() -> None:
    """The default is False, so a disarmed gate and every un-updated call site are unchanged."""
    for verdict, locations, title in _CASES:
        for flags in ({}, {"no_requirement_rows": True}, {"experience_unconfirmed": True}):
            assert classify(
                verdict=verdict, locations=locations, title=title, **flags
            ) == classify(
                verdict=verdict, locations=locations, title=title,
                judge_verdict=None, **flags,
            )


def test_lane_projects_the_promotion_too() -> None:
    """`lane` must not become a second opinion now that `classify` takes one more input (D-332)."""
    for verdict in ("uncertain", "eligible", None):
        for judged in (None, "eligible"):
            kwargs = {
                "verdict": verdict, **_US_SWE,
                "no_requirement_rows": True, "judge_verdict": judged,
            }
            decision = classify(**kwargs)  # type: ignore[arg-type]
            assert decision.lane == lane(**kwargs)  # type: ignore[arg-type]
            assert (decision.reason is not None) == (decision.lane == REVIEW_DIR)


def test_the_lane_classifier_has_exactly_two_call_sites_in_the_tree() -> None:
    """The lane and the folder tree must not disagree about a lead (D-332), enforced structurally.

    This REPLACES the guard that required each call site to pass `judge_eligible`,
    `judge_seniority_above_band` and `form_question_hit`. Since T109 every production-relevant
    input to `classify` is a REQUIRED keyword argument, so `mypy --strict` rejects a call site
    that drops one before any test runs — the old guard pinned nothing that the type checker did
    not already pin harder.

    What the type checker CANNOT state is how many call sites there are. That is the failure T109
    actually found: five sites each spelled their own argument list, four of them re-derived the
    title band as `False` by omission, one also dropped `posting_closed`, and all four reduced the
    gate's verdict to a single boolean — so `mypy` was satisfied and standing leads still routed
    two different ways. The fix is that there is now ONE standing argument list
    (`delivery_queries.lane_decision`, which takes the whole `QueueRow`), and this is what stops a
    sixth site being hand-written beside it.

    Two sites, and each is named rather than counted, because "two" alone would stay green if one
    moved and a new one appeared:

    * `store/delivery_queries.py` — `lane_decision`, the single call every STANDING reader makes:
      `sync_queue`'s folder placement, the web API's two lists and its detail pane,
      `review_job_ids` and `apply_lane_placements`.
    * `pipeline/runner.py` — `_lead_lanes`, the RUN's pre-tailor split. It is separate because it
      classifies a `RankedPosting` before any `QueueRow` exists, and it shares the one title-band
      derivation (`rank/title_band.py`) with the read above so the two cannot disagree.

    Enumerated by AST rather than by grep so a call split over lines is still seen. It matches on
    the called NAME, so an import alias evades it — the same accepted bypass the guard it replaces
    had, and the reason this is the backstop rather than the mechanism: the mechanism is that
    `lane_decision` takes the whole row, so a hand-written site has nothing to gain.
    """
    import ast  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    import boardwatch  # noqa: PLC0415

    root = Path(boardwatch.__file__).parent
    sites: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if path.name == "review_gate.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name not in {"classify", "lane", "review_lane"}:
                continue
            # Only the lane classifier takes this; any other `classify`/`lane` in the tree is a
            # different function and must not be dragged in by name alone.
            if "no_requirement_rows" not in {k.arg for k in node.keywords}:
                continue
            sites.append(path.relative_to(root).as_posix())
    assert sites == ["pipeline/runner.py", "store/delivery_queries.py"], (
        "the lane classifier must be called from exactly these two places; a new call site is a "
        f"second opinion about one lead (D-332). Found: {sites}"
    )


# ------------------------------------------------------------------------------------------
# The BODY seniority reader: the judge's `seniority_fit`, beside the title ladder.
# ------------------------------------------------------------------------------------------


def test_a_judged_senior_body_is_held_under_its_OWN_reason() -> None:
    """The lever, and the measurement that justifies it.

    In the 2026-09-13 blind audit `seniority_fit` was **18 of the 30 unapplyable calls (60%)** and
    13 of the 14 in the promoted `no_requirements_found` cohort — after 0-B it is the dominant
    residual defect in the apply lane, ahead of every eligibility family combined. And **every
    item in all three arms read `in_band`**: the title ladder reads the TITLE, and these postings
    wear an entry-level title over a senior body, so the gate beside this one cannot see them.

    Its own reason, not a second route to `seniority_above_band`: the two are found by different
    instruments, and the lane-composition report is the only way to tell whether the body reader
    is earning its keep.
    """
    assert classify(
        verdict="eligible", **_US_SWE, judge_seniority_above_band=True
    ) == LaneDecision(REVIEW_DIR, "seniority_judged_above_band")


def test_the_title_ladder_outranks_the_body_reader_when_both_fire() -> None:
    """Attribution. A title the operator can read at a glance is the stronger, cheaper claim, so
    a lead both gates catch is reported as the one that needs no LLM to verify."""
    assert classify(
        verdict="eligible", **_US_SWE,
        seniority_above_band=True, judge_seniority_above_band=True,
    ) == LaneDecision(REVIEW_DIR, "seniority_above_band")


def test_the_body_reader_holds_an_eligible_lead_and_outranks_the_promotion() -> None:
    """0-B promotes on a judge `eligible`; this must still hold such a lead. Both readings come
    from the SAME judge in the same call — it cleared the six families and said the body is
    senior — and the hold is the conservative half."""
    assert classify(
        verdict="uncertain", **_US_SWE,
        no_requirement_rows=True, judge_verdict="eligible", judge_seniority_above_band=True,
    ) == LaneDecision(REVIEW_DIR, "seniority_judged_above_band")


def test_the_body_reader_is_inert_by_default_so_an_unjudged_lead_is_unchanged() -> None:
    """`unclear` and absent are the same thing at the call sites (`== "no"`), and False here.

    This is the fail-open direction a reading no rule can quote a span for is owed (D-380): a
    lead judged before the field existed, under `p5-oracle-1`, or by a judge that omitted it,
    is never withheld because the reading is MISSING.
    """
    for verdict, locations, title in _CASES:
        assert classify(verdict=verdict, locations=locations, title=title) == classify(
            verdict=verdict, locations=locations, title=title,
            judge_seniority_above_band=False,
        )


def test_lane_projects_the_body_reader_too() -> None:
    """`lane` must not become a second opinion now that `classify` takes one more input (D-332)."""
    for held in (False, True):
        kwargs = {"verdict": "eligible", **_US_SWE, "judge_seniority_above_band": held}
        decision = classify(**kwargs)  # type: ignore[arg-type]
        assert decision.lane == lane(**kwargs)  # type: ignore[arg-type]
        assert (decision.reason is not None) == (decision.lane == REVIEW_DIR)


# ------------------------------------------------------------------------------------------
# T91 — the Greenhouse APPLICATION FORM's hard stops, which are not in the JD at all.
# ------------------------------------------------------------------------------------------


def test_a_form_question_hard_stop_holds_the_lead_under_its_own_reason() -> None:
    """The lever. Measured live 2026-09-17: three apply-lane leads a hand pre-flight withdrew
    carried a citizenship or export-control hard stop that appears ONLY on the Greenhouse
    application form — a `body_text` grep for citizen/clearance/ITAR/export returned 0 hits on
    all three.

    Its own member, never folded into `ineligible_verdict`: this writes NO verdict and cannot.
    The form is not the frozen JD, so the keystone's "INELIGIBLE must carry a quoted span from
    the frozen JD" cannot be met, and review is the fail-open direction D-380 requires for a
    reading no rule can quote a span for.
    """
    assert classify(
        verdict="eligible",
        **_US_SWE,
        form_question_hit="Are you currently a U. S. citizen?",
    ) == LaneDecision(REVIEW_DIR, "form_question_hard_stop")


def test_no_form_question_hit_leaves_the_lead_exactly_where_it_was() -> None:
    """The BEHAVIOURAL half of the gate above, and the arm a hold-everything mutant fails.

    `None` is both "this lead is not on Greenhouse" and "the fetch failed, so no questions are
    known", and the two must be indistinguishable here: an error is not evidence of a hard stop,
    so it can never cost the owner an application. Every fixture in this module reaches `classify`
    without the argument, so this also pins the default as inert.
    """
    assert lane(verdict="eligible", **_US_SWE, form_question_hit=None) == ""
    for verdict, locations, title in _CASES:
        assert classify(verdict=verdict, locations=locations, title=title) == classify(
            verdict=verdict, locations=locations, title=title, form_question_hit=None
        )


def test_a_closed_posting_outranks_a_form_question_hard_stop() -> None:
    """Ordering. The form branch sits directly UNDER `posting_closed` and above everything else:
    a dead requisition cannot be applied to whatever its form asks, and holding it for review
    would ask the owner to read a form for a job that no longer exists (D-383)."""
    assert classify(
        verdict="eligible",
        **_US_SWE,
        form_question_hit="Are you currently a U. S. citizen?",
        posting_closed=True,
    ) == LaneDecision(CLOSED_DIR, None)


def test_the_form_question_gate_outranks_every_review_reason_below_it() -> None:
    """A form hard stop is the strongest NON-CLOSURE reason, so it names the hold even when a
    weaker gate would also fire. Reporting `ineligible_verdict` or `non_us_location` for a lead
    whose form states a citizenship requirement would send the owner to the JD, which does not
    mention it — the whole class this gate exists to reach."""
    for extra in (
        {"verdict": "ineligible"},
        {"verdict": "uncertain", "locations": ["Kaunas, Lithuania"]},
        {"verdict": "uncertain", "title": "Registered Nurse Practitioner"},
        {"verdict": None},
        {"verdict": "uncertain", "eligibility_unconfirmed": True},
    ):
        kwargs = {**_US_SWE, "form_question_hit": "EXPORT COMPLIANCE", **extra}
        assert classify(**kwargs) == LaneDecision(  # type: ignore[arg-type]
            REVIEW_DIR, "form_question_hard_stop"
        )


def test_lane_projects_the_form_question_gate_too() -> None:
    """`lane` must not become a second opinion now that `classify` takes one more input (D-332)."""
    for hit in (None, "Are you a US Citizen or Green Card Holder"):
        kwargs = {"verdict": "eligible", **_US_SWE, "form_question_hit": hit}
        decision = classify(**kwargs)  # type: ignore[arg-type]
        assert decision.lane == lane(**kwargs)  # type: ignore[arg-type]
        assert (decision.reason is not None) == (decision.lane == REVIEW_DIR)


# ------------------------------------------------------------------------------------------
# T109 — the judge's NEGATIVE. The gate reads the verdict whole, not as a pair of booleans.
# ------------------------------------------------------------------------------------------


def test_a_current_judge_ineligible_HOLDS_an_eligible_lead() -> None:
    """The lever, and the population it was measured on.

    `classify` used to take `judge_eligible: bool`, which can say "not eligible" but never
    "rejected" — so a current, high-confidence, span-carrying `ineligible` could hold nothing and
    a deterministic `eligible` short-circuited above every gate below it. Measured live
    2026-09-19, read-only: 45 delivered posting-versions carried a current judge `ineligible`
    under the live identity, 17 of those also carried a deterministic `eligible` and therefore sat
    in the APPLY lane on that short-circuit alone, and 12 of the 17 were open and unapplied.
    """
    assert classify(
        verdict="eligible", **_US_SWE, judge_verdict="ineligible"
    ) == LaneDecision(REVIEW_DIR, "judged_ineligible_verdict")


def test_the_judges_rejection_is_HELD_and_never_drained_as_ineligible() -> None:
    """The owner's ruling, 2026-09-19: review, never the `_ineligible` drain.

    `verdict == "ineligible"` above is the DETERMINISTIC engine — a versioned rule fired against a
    resolved profile field, auditable, and drained. This is one reader's opinion of the same JD,
    and D-380's fail-open direction for a reading no rule produced is review: the lead stays
    visible and reviewable. The two must therefore report DIFFERENT members, which is what stops
    any downstream reader equating them.
    """
    judged = classify(verdict="uncertain", **_US_SWE, judge_verdict="ineligible")
    deterministic = classify(verdict="ineligible", **_US_SWE)
    assert judged.lane == deterministic.lane == REVIEW_DIR
    assert judged.reason != deterministic.reason
    assert (judged.reason, deterministic.reason) == (
        "judged_ineligible_verdict",
        "ineligible_verdict",
    )


def test_the_judges_rejection_outranks_its_own_seniority_note() -> None:
    """Attribution, on the rule this module already applies to the hard-family abstain: when two
    holds fire, reporting the weaker one understates the hold. Both readings come from the SAME
    judge in the same call, and "I reject this lead" is the stronger of the two."""
    assert classify(
        verdict="eligible", **_US_SWE,
        judge_verdict="ineligible", judge_seniority_above_band=True,
    ) == LaneDecision(REVIEW_DIR, "judged_ineligible_verdict")


@pytest.mark.parametrize(
    ("above", "reason"),
    [
        ({"posting_closed": True}, None),
        ({"form_question_hit": "Are you a U.S. citizen?"}, "form_question_hard_stop"),
        ({"verdict": "ineligible"}, "ineligible_verdict"),
        ({"locations": ["Kaunas, Lithuania"]}, "non_us_location"),
        ({"title": "Registered Nurse Practitioner"}, "role_vetoed"),
        ({"title": "Product Engineer"}, "role_unconfirmed"),
        ({"seniority_above_band": True}, "seniority_above_band"),
    ],
    ids=[
        "closed", "form-hard-stop", "deterministic-ineligible",
        "non-us", "role-vetoed", "role-unconfirmed", "title-band",
    ],
)
def test_every_gate_above_the_judges_rejection_still_outranks_it(
    above: dict[str, object], reason: str | None
) -> None:
    """The branch is INSERTED, not moved, so nothing that outranked the body reader stops doing so.

    Each of these is a cheaper or more auditable claim than an LLM's reading: closure is a fact
    about the world, the form quote is the only evidence of a requirement the JD never states, a
    deterministic `ineligible` carries a catalog rule, location and role are deterministic gates,
    and the title band is a token the operator can see at a glance.
    """
    kwargs = {"verdict": "uncertain", **_US_SWE, "judge_verdict": "ineligible", **above}
    assert classify(**kwargs).reason == reason  # type: ignore[arg-type]


@pytest.mark.parametrize("judged", [None, "uncertain"], ids=["absent", "uncertain"])
def test_a_judge_uncertain_is_indistinguishable_from_an_absent_row(judged: str | None) -> None:
    """The control. `uncertain` is an ABSTAIN, and spending it as though it were a finding is what
    the keystone forbids — so it must move nothing, in either direction, anywhere in the ladder.

    Compared against the absent row across every verdict/location/title case AND every
    requirement-flag combination, so a branch that started reading `judge_verdict is not None`
    rather than its value reddens here.
    """
    for verdict, locations, title in _CASES:
        for flags in ({}, {"no_requirement_rows": True}, {"experience_unconfirmed": True}):
            assert classify(
                verdict=verdict, locations=locations, title=title,
                judge_verdict=judged, **flags,
            ) == classify(verdict=verdict, locations=locations, title=title, **flags)


def test_only_eligible_releases_the_two_requirement_holds() -> None:
    """The other half of the narrowing: the verdict now travels whole, so the RELEASE must still
    key on `eligible` alone. `ineligible` holds (above), and `uncertain`/absent release nothing."""
    for flag in ("no_requirement_rows", "experience_unconfirmed"):
        for judged in (None, "uncertain"):
            assert classify(
                verdict="uncertain", **_US_SWE, judge_verdict=judged, **{flag: True}
            ).lane == REVIEW_DIR
        assert classify(
            verdict="uncertain", **_US_SWE, judge_verdict="eligible", **{flag: True}
        ) == LaneDecision("", None)


def test_lane_projects_the_rejection_too() -> None:
    """`lane` must not become a second opinion now that `classify` reads a verdict rather than a
    boolean (D-332)."""
    for judged in (None, "eligible", "uncertain", "ineligible"):
        kwargs = {"verdict": "eligible", **_US_SWE, "judge_verdict": judged}
        decision = classify(**kwargs)  # type: ignore[arg-type]
        assert decision.lane == lane(**kwargs)  # type: ignore[arg-type]
        assert (decision.reason is not None) == (decision.lane == REVIEW_DIR)


# ------------------------------------------------------------------------------------------
# T119 — the posting was REVISED after the lead was built, and the lead is still unapplied.
# ------------------------------------------------------------------------------------------


def test_a_lead_revised_since_its_build_is_held_under_its_OWN_reason() -> None:
    """The owner's ruling, 2026-09-20, and the placement that makes it reach anything.

    A `built` disposition governs its job permanently and `pipeline/policy.run_policy_version`
    hashes the five run-manifest components, NOT posting content — so a body change moves no
    stamp and D-103's stale-policy drain never fires for it. The lead sits in the apply queue
    against a JD that has since changed, held on the evidence it was built against.

    Asserted with `verdict="eligible"`, which is the whole of the placement claim: the hold sits
    directly ABOVE the `eligible` short-circuit, so a lead the engine cleared on the REVISED body
    is still held — the résumé was tailored against the body that moved, and the re-evaluation
    says nothing about that. Below the short-circuit this branch would be inert for exactly the
    population that reaches the blind-apply queue.
    """
    assert classify(verdict="eligible", **_US_SWE, revised_since_build=True) == LaneDecision(
        REVIEW_DIR, "revised_since_build"
    )


def test_an_unrevised_lead_is_untouched_by_the_new_hold() -> None:
    """The control, and it is the live majority: 853 of the 887 built-but-unapplied jobs
    measured on 2026-09-20 carry no posting version captured after their build decision."""
    assert classify(verdict="eligible", **_US_SWE, revised_since_build=False) == LaneDecision(
        "", None
    )
    assert classify(
        verdict="uncertain", **_US_SWE, judge_verdict="eligible", revised_since_build=False
    ) == LaneDecision("", None)


@pytest.mark.parametrize(
    ("above", "reason"),
    [
        ({"posting_closed": True}, None),
        ({"form_question_hit": "Are you a U.S. citizen?"}, "form_question_hard_stop"),
        ({"verdict": "ineligible"}, "ineligible_verdict"),
        ({"locations": ["Kaunas, Lithuania"]}, "non_us_location"),
        ({"title": "Registered Nurse Practitioner"}, "role_vetoed"),
        ({"title": "Product Engineer"}, "role_unconfirmed"),
        ({"seniority_above_band": True}, "seniority_above_band"),
        ({"judge_verdict": "ineligible"}, "judged_ineligible_verdict"),
        ({"judge_seniority_above_band": True}, "seniority_judged_above_band"),
    ],
    ids=[
        "closed", "form-hard-stop", "deterministic-ineligible", "non-us", "role-vetoed",
        "role-unconfirmed", "title-band", "judged-ineligible", "judged-senior-body",
    ],
)
def test_every_stronger_hold_outranks_the_revision(
    above: dict[str, object], reason: str | None
) -> None:
    """The ordering argument, asserted rather than asserted-in-a-comment.

    A revision makes the engine re-evaluate the NEW version, so `verdict`, `locations`, `title`
    and both judge readings above already describe the revised posting. A current `ineligible`,
    a confirmed non-US location or a vetoed title on the revised body is strictly MORE
    informative than "it changed", so each must win; "the JD moved under the résumé you built"
    is what is left when nothing more specific holds.
    """
    kwargs = {"verdict": "uncertain", **_US_SWE, "revised_since_build": True, **above}
    assert classify(**kwargs).reason == reason  # type: ignore[arg-type]


def test_the_revision_hold_outranks_nothing_below_it_because_nothing_is_below_it() -> None:
    """The other side of the placement: it is the LAST hold, so every reason that can still be
    reported under it is reported. `eligible` is the first apply exit and the hold sits above it;
    the three gates below that exit are only reachable with a non-`eligible` verdict, and there
    the revision must still win, because it is read first."""
    for flag in ("no_requirement_rows", "experience_unconfirmed", "eligibility_unconfirmed"):
        assert classify(
            verdict="uncertain", **_US_SWE, revised_since_build=True, **{flag: True}
        ) == LaneDecision(REVIEW_DIR, "revised_since_build")


def test_lane_projects_the_revision_hold_too() -> None:
    """`lane` must not become a second opinion now that `classify` takes one more input (D-332)."""
    for revised in (False, True):
        kwargs = {"verdict": "eligible", **_US_SWE, "revised_since_build": revised}
        decision = classify(**kwargs)  # type: ignore[arg-type]
        assert decision.lane == lane(**kwargs)  # type: ignore[arg-type]
        assert (decision.reason is not None) == (decision.lane == REVIEW_DIR)


# --- T92: the provider's structured `employmentType` holds for review and can never decide ------
#
# `provider_employment_type` is absent from `_INERT` for the reason `form_question_hit` is: it
# keeps a real default in production, because `None` there is a genuine third state (not an Ashby
# lead / provider stated nothing / stated a full-time value) rather than a dropped argument.
# `employment_type_preference` / `internship_preference` are absent from `_INERT` for the same
# reason (F8, 2026-09-23 review): `None` on either is a real state -- "undeclared" -- and every
# assertion below that wants the hold to actually FIRE has to state Mit's own shape explicitly,
# which is what makes those assertions the multi-tenant CONTROL rather than an assumed default.

#: Mit's own profile shape (F8's control): seeks full-time only, excludes internships.
_FTE_ONLY = {"employment_type_preference": "fte_only", "internship_preference": "exclude"}


def test_a_non_full_time_provider_field_holds_an_otherwise_eligible_lead() -> None:
    """The population T92 exists for, and it is ABOVE the `eligible` short-circuit.

    Measured live 2026-09-22 on the 1,807-board fleet: the field is Ashby-only and reads
    non-full-time on 1,090 open postings; on 671 the engine sees no contract or internship prose
    at all, and 10 of THOSE read `eligible` — so ten leads were reaching the blind-apply queue
    against a provider field that contradicts them. Below the short-circuit this gate would be
    inert for exactly that population, which is the trap T119's comment records.

    `**_FTE_ONLY` is Mit's own declared preference (F8's control): the hold still fires for a
    tenant who actually asked for full-time only.
    """
    assert classify(
        verdict="eligible", **_US_SWE, provider_employment_type="Contract", **_FTE_ONLY
    ) == LaneDecision(REVIEW_DIR, "provider_employment_type")


@pytest.mark.parametrize("value", ["Contract", "Intern", "PartTime", "Temporary"])
def test_every_non_full_time_value_the_live_fleet_carries_holds(value: str) -> None:
    """The four values actually present, not a hand-picked one (Contract 808, Intern 216,
    PartTime 38, Temporary 28 open postings on 2026-09-22), against Mit's own `**_FTE_ONLY`
    shape (F8's control)."""
    assert classify(
        verdict="eligible", **_US_SWE, provider_employment_type=value, **_FTE_ONLY
    ) == LaneDecision(REVIEW_DIR, "provider_employment_type")


def test_the_provider_field_is_inert_when_it_states_nothing() -> None:
    """`None` is the normal case: the field is written by ONE provider and is present on 23,630 of
    260,581 open postings, so absence must cost the owner nothing."""
    assert classify(verdict="eligible", **_US_SWE, **_FTE_ONLY) == LaneDecision("", None)
    assert classify(
        verdict="eligible", **_US_SWE, provider_employment_type=None, **_FTE_ONLY
    ) == LaneDecision("", None)


# --- F8 (2026-09-23 review): the hold reads the SEEKER's own preference, never assumes one -------


@pytest.mark.parametrize("value", ["Contract", "PartTime", "Temporary"])
def test_a_contract_seeking_profile_is_not_held_on_a_non_full_time_posting(value: str) -> None:
    """The multi-tenant defect this fixes: a contract seeker's own Ashby leads used to go to
    review regardless of what they asked for. `open_to_contract` is compatible with every
    non-full-time value the live fleet carries except `Intern` (a separate preference)."""
    assert classify(
        verdict="eligible",
        **_US_SWE,
        provider_employment_type=value,
        employment_type_preference="open_to_contract",
    ) == LaneDecision("", None)


def test_an_internship_seeking_profile_is_not_held_on_an_intern_posting() -> None:
    assert classify(
        verdict="eligible",
        **_US_SWE,
        provider_employment_type="Intern",
        internship_preference="open",
    ) == LaneDecision("", None)


def test_an_undeclared_employment_type_preference_abstains_from_the_hold() -> None:
    """The keystone, applied to a hold rather than a verdict: a rule that cannot fire abstains.
    RED before the fix -- the hold used to fire unconditionally, assuming `fte_only` for every
    tenant regardless of what their own profile said (or did not say)."""
    assert classify(
        verdict="eligible", **_US_SWE, provider_employment_type="Contract"
    ) == LaneDecision("", None)
    assert classify(
        verdict="eligible",
        **_US_SWE,
        provider_employment_type="Contract",
        employment_type_preference="prefer_not_to_say",
    ) == LaneDecision("", None)


def test_an_undeclared_internship_preference_abstains_from_the_hold() -> None:
    assert classify(
        verdict="eligible", **_US_SWE, provider_employment_type="Intern"
    ) == LaneDecision("", None)
    assert classify(
        verdict="eligible",
        **_US_SWE,
        provider_employment_type="Intern",
        internship_preference="prefer_not_to_say",
    ) == LaneDecision("", None)


def test_the_provider_employment_type_hold_can_never_yield_ineligible() -> None:
    """The ticket's load-bearing acceptance clause, and D-519 ruling 5's whole point.

    A provider-authored STRUCTURED field is not the frozen JD, so it can never satisfy
    `INELIGIBLE`'s quoted-span requirement. Asserted across every verdict the engine can produce
    AND every value the live fleet carries: wherever this reason is the one that held the lead,
    the lane is `_review` — never the `_ineligible` drain, never the apply queue.
    """
    seen = False
    for verdict in (None, "eligible", "uncertain", "ineligible"):
        for value in ("Contract", "Intern", "PartTime", "Temporary"):
            decision = classify(
                verdict=verdict, **_US_SWE, provider_employment_type=value, **_FTE_ONLY
            )
            if decision.reason == "provider_employment_type":
                seen = True
                assert decision.lane == REVIEW_DIR
    # Without this the loop above passes vacuously if the reason stops firing altogether.
    assert seen, "the hold never fired, so the assertion proved nothing"


def test_a_jd_grounded_hold_outranks_the_provider_field() -> None:
    """This module's stated rule: reporting the weaker of two holds understates the hold.

    Every reason asserted here quotes the POSTING; the provider field quotes metadata beside it,
    so each of these must win when both hold.
    """
    assert (
        classify(
            verdict="ineligible", **_US_SWE, provider_employment_type="Contract"
        ).reason
        == "ineligible_verdict"
    )
    assert (
        classify(
            verdict="eligible",
            locations=["Kaunas, Lithuania"],
            title="Software Engineer",
            provider_employment_type="Contract",
        ).reason
        == "non_us_location"
    )
    assert (
        classify(
            verdict="eligible",
            locations=["Austin, TX"],
            title="Registered Nurse Practitioner",
            provider_employment_type="Contract",
        ).reason
        == "role_vetoed"
    )
    assert (
        classify(
            verdict="eligible",
            **_US_SWE,
            judge_verdict="ineligible",
            provider_employment_type="Contract",
        ).reason
        == "judged_ineligible_verdict"
    )
    assert (
        classify(
            verdict="eligible",
            **_US_SWE,
            seniority_above_band=True,
            provider_employment_type="Contract",
        ).reason
        == "seniority_above_band"
    )


def test_the_provider_field_outranks_revised_since_build() -> None:
    """T119 is "what is left when nothing more specific holds": it says the document MOVED, while
    this says what the posting is. The more specific claim is reported."""
    assert (
        classify(
            verdict="eligible",
            **_US_SWE,
            revised_since_build=True,
            provider_employment_type="Contract",
            **_FTE_ONLY,
        ).reason
        == "provider_employment_type"
    )
    # and T119 still fires on its own, so the ordering above is not hiding it
    assert (
        classify(verdict="eligible", **_US_SWE, revised_since_build=True).reason
        == "revised_since_build"
    )


def test_lane_and_classify_agree_about_the_provider_hold() -> None:
    """The two wrappers cannot disagree about a lead — the whole reason `lane` is a projection."""
    kwargs = {
        "verdict": "eligible",
        **_US_SWE,
        "provider_employment_type": "Contract",
        **_FTE_ONLY,
    }
    decision = classify(**kwargs)  # type: ignore[arg-type]
    assert decision.lane == lane(**kwargs)  # type: ignore[arg-type]
    assert decision.lane == REVIEW_DIR


def test_a_dormant_board_holds_even_an_eligible_lead_below_the_holds_about_the_job_itself() -> None:
    """T452. The cleared job on a board nobody looks after is the one it exists for."""
    dormant = {**_US_SWE, "dormant_board": True}
    assert classify(verdict="eligible", **dormant) == LaneDecision(REVIEW_DIR, "dormant_board")
    assert classify(
        verdict="eligible", **{**dormant, "revised_since_build": True}
    ) == LaneDecision(REVIEW_DIR, "revised_since_build")
    assert classify(
        verdict="eligible", **{**dormant, "posting_closed": True}
    ) == LaneDecision(CLOSED_DIR, None)


def test_a_used_application_limit_holds_even_an_eligible_lead_and_only_when_it_is_used() -> None:
    """T451. `eligible` says the lead suits the owner, not that the employer will read one more
    application, so the hold has to sit above the `eligible` short-circuit to reach any lead."""
    assert classify(
        verdict="eligible", **{**_US_SWE, "application_limit_reached": True}
    ) == LaneDecision(REVIEW_DIR, "application_limit_reached")
    assert classify(verdict="eligible", **_US_SWE) == LaneDecision("", None)
    assert classify(
        verdict="eligible", **{**_US_SWE, "application_limit_reached": True, "posting_closed": True}
    ) == LaneDecision(CLOSED_DIR, None)


@pytest.mark.parametrize("verdict", ["eligible", "uncertain", None])
@pytest.mark.parametrize(
    "other",
    [
        {},
        {"locations": ["Kaunas, Lithuania"]},
        {"seniority_above_band": True},
        {"judge_verdict": "ineligible"},
        {"judge_seniority_above_band": True},
        {"eligibility_unconfirmed": True},
        {"experience_unconfirmed": True},
        {"no_requirement_rows": True},
        {"dormant_board": True},
        {"revised_since_build": True},
        {"application_limit_reached": True},
    ],
)
def test_a_shared_ad_holds_above_every_hold_about_level_requirements_and_place(
    verdict: str | None, other: dict[str, object]
) -> None:
    """That the employer is probably not real is what the user must read first."""
    kwargs = {**_US_SWE, **other, "shared_ad": True}
    assert classify(verdict=verdict, **kwargs) == LaneDecision(REVIEW_DIR, "shared_ad")


def test_a_shared_ad_stays_below_an_ineligible_verdict_and_a_closed_posting() -> None:
    shared = {**_US_SWE, "shared_ad": True}
    assert classify(verdict="ineligible", **shared) == LaneDecision(
        REVIEW_DIR, "ineligible_verdict"
    )
    assert classify(
        verdict="eligible", **{**shared, "posting_closed": True}
    ) == LaneDecision(CLOSED_DIR, None)
