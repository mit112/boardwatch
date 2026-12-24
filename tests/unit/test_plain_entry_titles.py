"""T471, T472, T473, T477 (D-786): a title that plainly says new grad, early career or junior.
T480 (D-787): a title that hires at rung I as well as above it.

Every title below is one a real posting carried on 2026-12-22 unless a comment says otherwise. The
expected answers come from the owner's ruling of that day: a plain entry marker beats "II",
"Senior" and "Staff"; "Software Engineer II" or "Sr Engineer" alone stays hidden; the research,
security and product-name exclusions always win.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from rich.console import Console
from sqlalchemy import Engine, select
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.cli.top_cmd import count_filter_matches, rank_open_postings
from boardwatch.core.settings import Settings
from boardwatch.delivery.api import _live_facts
from boardwatch.rank.heuristic import ProfileView, hard_filter_verdict
from boardwatch.rank.leveling import FieldTier, LevelingCatalog, load_leveling
from boardwatch.rank.listing_gate import build_listing_gate, listing_gate_key
from boardwatch.rank.role_gate import role_verdict, zero_signal_verdict
from boardwatch.rank.role_taxonomy import parse_role_taxonomy
from boardwatch.rank.seniority_gate import seniority_verdict
from boardwatch.rank.slate_order import unread_entry_title
from boardwatch.reports.stats import compute_stats
from boardwatch.scan.coordinator import _armed_listing_gate
from boardwatch.store.db import get_engine
from boardwatch.store.delivery_queries import QueueRow
from boardwatch.store.tables import postings, profile
from tests.unit.test_rank_verdict_tiers import (
    NOW,
    SKILL_BODY,
    _mark_gate_eligible,
    _seed,
    _settings,
)

SOFTWARE = parse_role_taxonomy({"version": 1, "field": "software", "bundled": True})
EXCLUDED = ("Senior", "Sr", "Staff", "Principal", "II", "III", "Engineering Manager",
            "Research Engineer", "Security Engineer", "Salesforce Developer")

BEATS_A_LEVEL_WORD = [
    "Software Engineer II, Early Career",
    "Software Development Engineer II – Life Hub (Super App) (New Grad / Early Career)",
    "Junior UI Developer II",
    "AI Engineer (Junior/Senior)",
    "Entry Level, Mid-Level, Senior Mobile Developers (Android & iOS)",
    "[Junior / Senior / Staff] Software Engineer, Inference",
    "JR and SR AI Developer",
    # Made up: a product, not a person.
    "Software Engineer II, New Grad, Password Manager",
    "Software Engineer II - Password Manager (New Grad)",
    "Software Engineer II: Password Manager, New Grad",
    "Software Engineer II New College Grad- Master's (Chandler, AZ)",
    "Software Engineer I/II",
    "Software Engineer I / II — AWS & .NET",
    "Software Quality Engineer I - II (Facets Application Services)",
    "Web Developer I or II",
    "Software Developer I, II",
    "Automation Engineer I/II/III",
    "DevOps Engineer (Level I, II, III) (6904)",
    "Research Animal Technicians I, II, or III",
    "Software Test Engineer, Levels I–III",
    "Systems Engineer I/II OR Software Engineer 0/I/II",
]
STAYS_HIDDEN = [
    "Software Engineer II",
    "Sr Engineer",
    "Sr Associate Engineer/Engineer",
    "Senior Software Engineer",
    "Staff Software Engineer",
    # A rung is not a plain marker: each of these is a senior job.
    "Senior Software Engineer I",
    "Staff Software Engineer I",
    "Sr. Software Engineer I",
    # A campaign or a start year is not one either.
    "Senior Software Engineer, Campus Technology",
    "Senior Machine Learning Engineer (2027 Start)",
    # An internship is not a new-grad job (the title is made up).
    "Software Engineer II, Early Career Internship",
    # Every other exclusion wins, though it is listed after the level word that lost.
    "Research Engineer II, New Grad",
    "Security Engineer II, Early Career",
    "Salesforce Developer. Jr./Mid/Sr.",
    "Senior Engineering Manager, Early Careers",
    # Made up: the level gate's role words do not know this field, so only the exclusion hides it.
    "Senior Manager, Machine Learning - Early Careers",
    "Manager II, Data Science - Early Careers",
    "Manager II: Data Science - Early Careers",
    "Early Careers - Data Science Manager II",
    # The first rung of a senior ladder, or no first rung at all.
    "Sr Software Engineer I/II, Operational AI",
    "Senior Machine Learning Engineer  I // II",
    "Application Engineer I/II/Sr",
    "Software Engineer II/III",
    # Made up: the span is a trial's phase; a manager; an internship; another exclusion.
    "Software Engineer II, Phase I/II Trials",
    "Engineering Manager I/II",
    "Data Science Manager I/II",
    "Software Engineering Intern I/II",
    "Security Engineer I/II",
]


@pytest.fixture(scope="module")
def catalog(tmp_path_factory: pytest.TempPathFactory) -> LevelingCatalog:
    return load_leveling(tmp_path_factory.mktemp("no-config"))


@pytest.fixture(scope="module")
def tier(catalog: LevelingCatalog) -> FieldTier:
    return catalog.fields["software"]


def _view(entry_tier: FieldTier | None) -> ProfileView:
    return ProfileView(
        skills=frozenset(), target_titles=(), exclude_titles=EXCLUDED, locations=(),
        remote_only=False, target_seniority_band="entry", target_countries=("USA",),
        entry_tier=entry_tier,
    )


def _hidden(title: str, view: ProfileView) -> bool:
    return hard_filter_verdict(title, ["Austin, TX"], "unknown", view, "hard") is not None


# ------------------------------------------------------------------------------ T472, the forms


@pytest.mark.parametrize("title", [
    "Jr. Software Developer", "JR Software Engineer", "Documentum Developer, Jr",
    "JR.ANDROID DEVELOPERS", "Jr-Java Developer", "Software Developer (Recent Grads)",
    "Software Developer (Recent Graduates)", "Software Engineer Grad 2027", "DevOps Grad",
    "Algorithm Developer (Quant Research & Trading) – 2027 Grads",
    "Forward Deployed Engineer | Graduates Considered", "Software Engineer (New College Grads)",
    "Software Engineer, New Grad", "Software Engineer - New Graduate", "Early-Career Developer",
    "Software Engineer (Early Careers)", "Entry-Level Developer", "Junior Developer",
    "Software Engineer, University Graduate", "Graduate Software Engineer",
])
def test_each_plain_form_marks_its_title(title: str, tier: FieldTier) -> None:
    assert tier.has_entry_marker(title) and tier.states_entry(title)


@pytest.mark.parametrize("title", [
    "Software Engineer I", "SDE 1", "Campus Hire - Backend Engineer", "2026 Start - Developer",
])
def test_a_rung_or_a_campaign_still_marks_a_title_but_is_not_plain(
    title: str, tier: FieldTier
) -> None:
    assert tier.has_entry_marker(title) and not tier.states_entry(title)


@pytest.mark.parametrize("title", [
    "Software Engineer", "Undergraduate Developer", "Java Developer (JRE)", "Upgrade Engineer",
    "Software Engineer - Juniper", "Associate Software Engineer", "Developer - Career Re-Entry",
])
def test_a_word_that_only_contains_a_form_marks_nothing(title: str, tier: FieldTier) -> None:
    assert not tier.has_entry_marker(title)


# ------------------------------------------------------------- T471, the excluded words and levels


@pytest.mark.parametrize("title", BEATS_A_LEVEL_WORD)
def test_a_plain_marker_beats_an_excluded_level_word_and_the_level_gate(
    title: str, tier: FieldTier, catalog: LevelingCatalog
) -> None:
    assert not _hidden(title, _view(tier))
    assert _hidden(title, _view(None))  # the control: the exclusion does match this title
    assert seniority_verdict(title, None, "entry", tier, catalog)[0] == "in_band"


@pytest.mark.parametrize("title", STAYS_HIDDEN)
def test_a_title_without_one_or_with_another_exclusion_stays_hidden(
    title: str, tier: FieldTier
) -> None:
    assert _hidden(title, _view(tier))


def test_the_level_gate_reads_a_team_called_lead_as_a_team(
    tier: FieldTier, catalog: LevelingCatalog
) -> None:
    title = "Machine Learning Engineer Graduate (Lead Ads) - 2027 Start"
    verdict, reason = seniority_verdict(title, None, "entry", tier, catalog)
    assert verdict == "in_band"
    assert 'seniority word "lead"' in reason  # what lost is still named
    unmarked = "Machine Learning Engineer (Lead Ads)"
    assert seniority_verdict(unmarked, None, "entry", tier, catalog)[0] == "above_band"


@pytest.mark.parametrize("title", [
    # Made up: the person who runs the programme, not someone in it.
    "Engineering Manager, Early Careers", "Senior Engineering Manager, New Grad Programs",
    "Director, Software Engineering - Graduate Programs", "VP Engineering, Early Careers",
])
def test_a_management_title_is_above_band_whatever_programme_it_names(
    title: str, tier: FieldTier, catalog: LevelingCatalog
) -> None:
    assert seniority_verdict(title, None, "entry", tier, catalog)[0] == "above_band"


def test_an_excluded_management_word_is_not_a_level_word(tier: FieldTier) -> None:
    view = replace(_view(tier), exclude_titles=("Manager", "Sr."))
    assert _hidden("Engineering Manager, Early Careers", view)
    assert not _hidden("Sr./Jr. Developer", view)  # a full stop does not hide the level word


def test_a_plain_marker_moves_nothing_for_a_user_targeting_a_higher_band(
    tier: FieldTier, catalog: LevelingCatalog
) -> None:
    title = "Senior Software Engineer, New Grad"
    assert seniority_verdict(title, None, "mid", tier, catalog)[0] == "above_band"


def test_the_listing_gate_keeps_what_the_ranker_keeps_and_its_key_covers_the_markers(
    tier: FieldTier,
) -> None:
    gate = build_listing_gate(_view(tier), SOFTWARE, "hard")
    for title in BEATS_A_LEVEL_WORD:
        assert gate(title, ["Austin, TX"], "unknown") is None, title
    for title in STAYS_HIDDEN:
        assert gate(title, ["Austin, TX"], "unknown") == "excluded_title", title

    # The markers are data, so the code digest cannot see them change.
    keys = {
        listing_gate_key(_view(entry_tier), SOFTWARE, "hard")
        for entry_tier in (None, tier, replace(tier, plain_entry_markers=("junior",)))
    }
    assert len(keys) == 3


def _one(data_dir: Path, title: str, *, band: str, body: str = SKILL_BODY) -> Engine:
    _seed(data_dir, [title], bodies={title: body}, target_band=band)
    engine = get_engine(data_dir)
    with engine.begin() as conn:
        conn.execute(profile.update().values(exclude_titles_json=list(EXCLUDED)))
    return engine


@pytest.mark.parametrize(("band", "kept"), [("entry", True), ("any", False)])
def test_every_surface_reads_the_marker_from_the_users_own_band(
    tmp_path: Path, band: str, kept: bool
) -> None:
    """The ranker, the match count, `stats` and the scan's own gate each build the profile view
    themselves. One that forgot the entry tier would hide a job the others show."""
    title = "Software Engineer II, Early Career"
    engine = _one(tmp_path, title, band=band)
    settings: Settings = _settings(tmp_path).model_copy(update={"listing_gate": True})

    ranked = rank_open_postings(engine, settings, limit=10, now=NOW)
    assert (ranked.hidden_hard_filter, len(ranked.visible)) == ((0, 1) if kept else (1, 0))
    assert count_filter_matches(engine, settings) == int(kept)
    report = compute_stats(engine, settings, window_days=7, now=NOW, output_console=Console())
    assert report is not None and report.passes_filters == int(kept)
    with engine.connect() as conn:
        gate = _armed_listing_gate(conn, settings)
    assert gate is not None
    assert (gate(title, ["Austin, TX"], "unknown") is None) is kept


@pytest.mark.parametrize(("title", "line"), [
    ("Research Engineer II, New Grad", "excluded_title (Research Engineer)"),
    ("Software Engineer II, Early Career", "cleared every hard filter"),
])
def test_show_explains_the_exclusion_the_ranker_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str, line: str
) -> None:
    """`show` built the profile view from a profile view, which has no `exclude_titles_json`, so it
    said every excluded title had cleared the filter."""
    engine = _one(tmp_path, title, band="entry")
    _settings(tmp_path)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path))
    with engine.connect() as conn:
        posting_id = conn.execute(select(postings.c.id)).scalar_one()
    result = CliRunner().invoke(app, ["show", str(posting_id)], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    assert f"Hard filter: {line}" in result.output


# -------------------------------------------------------------------- T473, the unread role

LLM_GRADUATE = "Large Language Model Inference System Engineer Graduate (Applied Machine Learning)"


@pytest.mark.parametrize("title", [
    LLM_GRADUATE, "Junior AI Enigneer",
    "Junior Business Systems & Automation Developer", "Entry Level QA/Test Developer",
])
def test_an_unread_new_grad_software_title_is_found(title: str, tier: FieldTier) -> None:
    role = role_verdict(title)[0]
    assert role == "uncertain"
    assert unread_entry_title(role, title, tier, "software")


@pytest.mark.parametrize(("title", "role", "field"), [
    ("Member Experience (New Grad)", "uncertain", "software"),      # no software word
    ("Campus Security, Software Building", "uncertain", "software"),  # no plain marker
    ("Engineer I - AI Platform", "uncertain", "software"),          # a rung
    ("Junior Software Developer", "in_field", "software"),          # already read
    ("Systems/Software Eng - Graduates", "in_field", "software"),   # already read (T266)
    ("AI Workflow Specialist Graduate", "out_of_field", "software"),
    (LLM_GRADUATE, "uncertain", "nursing"),
    (LLM_GRADUATE, "uncertain", None),
])
def test_another_title_is_not(title: str, role: str, field: str | None, tier: FieldTier) -> None:
    assert not unread_entry_title(role, title, tier, field)  # type: ignore[arg-type]


def test_nothing_is_unread_for_a_user_not_targeting_entry_roles() -> None:
    assert not unread_entry_title("uncertain", LLM_GRADUATE, None, "software")


def test_the_judge_lifts_an_unread_new_grad_title_to_the_first_tier(tmp_path: Path) -> None:
    """Unjudged it ranks below an undecided software lead, and is handed to the backlog apart from
    the in-field ones. Cleared, it ranks above a cleared software lead whose title says nothing."""
    ids = _seed(
        tmp_path, [LLM_GRADUATE, "Software Engineer"], bodies={LLM_GRADUATE: SKILL_BODY},
        target_band="entry",
    )
    graduate, plain = ids[LLM_GRADUATE], ids["Software Engineer"]
    engine, settings = get_engine(tmp_path), _settings(tmp_path)

    before = rank_open_postings(engine, settings, limit=1, now=NOW, record_surfaced=False)
    assert [p.posting_id for p in before.visible] == [plain]
    assert [pid for pid, _ in before.below_cutoff_unread_entry] == [graduate]
    assert before.below_cutoff_in_field == ()

    for posting_id in (graduate, plain):
        _mark_gate_eligible(engine, tmp_path, posting_id=posting_id, target_band="entry")
    after = rank_open_postings(engine, settings, limit=10, now=NOW, record_surfaced=False)
    assert [(p.posting_id, p.tier) for p in after.visible] == [(graduate, 0), (plain, 1)]


def _queue_row(posting_id: int, title: str, decision: str | None, fit: str) -> QueueRow:
    return QueueRow(
        posting_id=posting_id, job_id=1, title=title, company="Acme", company_id=1,
        provider="greenhouse", location=None, locations=(), remote_policy=None, posted_days=None,
        first_seen=NOW, status="open", verdict="uncertain", apply_url=None, delivered_run_id=None,
        tex_uri="", pdf_uri=None, target_flag=None, role="uncertain",
        judge_verdict=decision, judge_seniority_fit=fit,
    )


@pytest.mark.parametrize(("decision", "fit", "expected"), [
    ("eligible", "yes", 0), ("eligible", "unclear", 0),
    ("eligible", "no", 3), ("uncertain", "yes", 3), (None, "unclear", 3),
])
def test_the_web_lists_give_an_unread_title_the_rankers_tier(
    tmp_path: Path, decision: str | None, fit: str, expected: int
) -> None:
    ids = _seed(tmp_path, [LLM_GRADUATE], bodies={LLM_GRADUATE: SKILL_BODY}, target_band="entry")
    settings = _settings(tmp_path)
    row = _queue_row(ids[LLM_GRADUATE], LLM_GRADUATE, decision, fit)
    with get_engine(tmp_path).connect() as conn:
        assert _live_facts(conn, settings, [row])[row.posting_id].tier == expected


# ----------------------------------------------------------------------- T477, the small gaps

ARMED = {"taxonomy_field": "software", "role_field": "software"}


@pytest.mark.parametrize(("title", "expected"), [
    ("Junior Software QA Tester", "pass"),
    ("Web Tester (Entry level)", "pass"),
    ("Jr. Software Tester", "pass"),
    ("Front End Entry Level", "veto"),       # a grocery checkout
    ("Junior Business Developer", "veto"),   # sales
    ("R&D Junior Formulation Developer", "veto"),
])
def test_an_entry_title_with_a_software_word_is_not_hidden_for_an_empty_skill_list(
    title: str, expected: str, tier: FieldTier
) -> None:
    assert role_verdict(title)[0] == "uncertain"
    entry = tier.states_entry(title)
    assert entry
    assert zero_signal_verdict(
        "uncertain", {"skills": []}, title=title, body_empty=False, entry_title=entry, **ARMED
    )[0] == expected


def test_the_no_signal_veto_still_hides_a_tester_whose_title_does_not_say_entry_level() -> None:
    assert zero_signal_verdict(
        "uncertain", {"skills": []}, title="Software Tester", body_empty=False, entry_title=False,
        **ARMED,
    )[0] == "veto"


def test_a_body_never_read_is_still_an_abstain_for_an_entry_title() -> None:
    assert zero_signal_verdict(
        "uncertain", None, title="Jr. Software Tester", body_empty=False, entry_title=True, **ARMED
    )[0] == "unmeasured"


def test_the_tester_reaches_every_list(tmp_path: Path) -> None:
    title = "Jr. Software Tester"
    engine = _one(tmp_path, title, band="entry", body="You will run test cases by hand.")
    settings = _settings(tmp_path)
    ranked = rank_open_postings(engine, settings, limit=10, now=NOW)
    assert (ranked.hidden_zero_signal, [p.title for p in ranked.visible]) == (0, [title])
    report = compute_stats(engine, settings, window_days=7, now=NOW, output_console=Console())
    assert report is not None and report.zero_signal == 0


def test_an_applications_development_specialist_is_a_software_job() -> None:
    assert role_verdict("Applications Development Specialist I")[0] == "in_field"
    # Not every plural: this is process work at a chip-equipment maker.
    assert role_verdict("Applications Development Engineer - Surfscan")[0] == "uncertain"
    assert role_verdict("Business Development Specialist")[0] == "out_of_field"
