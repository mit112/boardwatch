from pathlib import Path

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.eligibility.facts import parse_facts, parse_policy
from boardwatch.store import tables
from boardwatch.store.db import get_engine
from boardwatch.store.queries import get_profile

runner = CliRunner()

INIT_INPUT = (
    "3\n"  # path choice → paste
    "acme, globex\n"  # slugs
    "Backend engineer: Python, Go, PostgreSQL, Kubernetes.\n"  # profile text
    "Backend Engineer, Software Engineer\n"  # target titles
    "Staff, Principal\n"  # exclude titles
    "New York, Remote\n"  # locations
    "n\n"  # remote only?
    "n\n"  # set up eligibility now?
    "software\n"  # role taxonomy: the bundled field
)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    return tmp_path / "data"


def _invoke(data_dir: Path, args: list[str], input_text: str | None = None) -> object:
    return runner.invoke(app, ["--data-dir", str(data_dir), *args], input=input_text)


def test_init_creates_watches_and_profile(env: Path) -> None:
    result = _invoke(env, ["init"], INIT_INPUT)
    assert result.exit_code == 0
    engine = get_engine(env)
    with engine.connect() as conn:
        companies = conn.execute(select(tables.companies).order_by(tables.companies.c.slug)).all()
        profile = conn.execute(select(tables.profile)).one()
    assert [(c.slug, c.provider, c.source, c.watched) for c in companies] == [
        ("acme", "greenhouse", "user", True),
        ("globex", "greenhouse", "user", True),
    ]
    assert {"Python", "Go", "PostgreSQL", "Kubernetes"} <= set(profile.skills_json)
    assert profile.taxonomy_version
    assert profile.target_titles_json == ["Backend Engineer", "Software Engineer"]
    assert profile.exclude_titles_json == ["Staff", "Principal"]
    assert profile.locations_json == ["New York", "Remote"]
    assert profile.remote_only is False


def test_init_is_idempotent(env: Path) -> None:
    assert _invoke(env, ["init"], INIT_INPUT).exit_code == 0
    rerun_input = INIT_INPUT.replace("Kubernetes", "Terraform")
    assert _invoke(env, ["init"], rerun_input).exit_code == 0
    engine = get_engine(env)
    with engine.connect() as conn:
        companies = conn.execute(select(tables.companies)).all()
        profiles = conn.execute(select(tables.profile)).all()
    assert len(companies) == 2  # updated, never duplicated
    assert len(profiles) == 1
    assert "Terraform" in profiles[0].skills_json  # re-derived on save


def test_init_rerun_keeps_the_licence_inventory_it_never_asks_about(env: Path) -> None:
    assert _invoke(env, ["init"], INIT_INPUT).exit_code == 0
    inventory = (
        '{"complete":false,"entries":[{"type":"rn","jurisdiction":"US-TX",'
        '"status":"expired","expires_on":"2024-02-29"}]}'
    )
    command = ["eligibility", "facts", "set", "professional_licences", inventory]
    assert _invoke(env, command).exit_code == 0
    with get_engine(env).connect() as conn:
        before = parse_facts(get_profile(conn).eligibility_facts_json).professional_licences
    # yes to eligibility, one answered field of study, then blanks and default policies
    rerun = INIT_INPUT.replace("n\nsoftware\n", "y\ncomputer_science\n" + "\n" * 40)
    result = _invoke(env, ["init"], rerun)
    assert result.exit_code == 0, result.output
    with get_engine(env).connect() as conn:
        facts = parse_facts(get_profile(conn).eligibility_facts_json)
    assert facts.field_of_study == "computer_science"
    assert facts.professional_licences == before


def test_init_rerun_keeps_the_policy_settings_it_never_asks_about(env: Path) -> None:
    assert _invoke(env, ["init"], INIT_INPUT).exit_code == 0
    kept = {
        "near_miss_years_ceilings": {"experience_years": 1},
        "graduation_hemisphere": "southern",
        "degree_field_of_study": "ignore",
    }
    # A severity init DOES ask about, set to something other than its default.
    stored = {"families": {"work_auth": "ignore"}, **kept}
    with get_engine(env).begin() as conn:
        conn.execute(tables.profile.update().values(eligibility_policy_json=stored))
    rerun = INIT_INPUT.replace("n\nsoftware\n", "y\n" + "\n" * 40)
    result = _invoke(env, ["init"], rerun)
    assert result.exit_code == 0, result.output
    with get_engine(env).connect() as conn:
        policy = parse_policy(get_profile(conn).eligibility_policy_json)
    assert policy.model_dump(exclude={"families"}) == kept
    # The blank answer took the prompt's default, as a rerun always has.
    assert policy.families["work_auth"] == "blocker"


def test_init_rerun_replaces_an_unreadable_facts_row(env: Path) -> None:
    assert _invoke(env, ["init"], INIT_INPUT).exit_code == 0
    with get_engine(env).begin() as conn:
        conn.execute(tables.profile.update().values(eligibility_facts_json={"bogus": 1}))
    rerun = INIT_INPUT.replace("n\nsoftware\n", "y\n" + "\n" * 40)
    result = _invoke(env, ["init"], rerun)
    assert result.exit_code == 0, result.output
    with get_engine(env).connect() as conn:
        facts = parse_facts(get_profile(conn).eligibility_facts_json)
    assert facts.professional_licences is None


def test_zero_skill_warning(env: Path) -> None:
    no_skill_input = INIT_INPUT.replace(
        "Backend engineer: Python, Go, PostgreSQL, Kubernetes.",
        "I enjoy hiking and reading.",
    )
    result = _invoke(env, ["init"], no_skill_input)
    assert result.exit_code == 0
    assert "ranking will use" in result.output
    assert "title/recency/location only" in result.output


def test_profile_show(env: Path) -> None:
    _invoke(env, ["init"], INIT_INPUT)
    result = _invoke(env, ["profile", "show"])
    assert result.exit_code == 0
    assert "Python" in result.output
    assert "Taxonomy version" in result.output


def test_profile_show_without_profile_fails_cleanly(env: Path) -> None:
    result = _invoke(env, ["profile", "show"])
    assert result.exit_code == 1
    assert "boardwatch init" in result.output


def test_profile_edit_rederives_skills(env: Path) -> None:
    _invoke(env, ["init"], INIT_INPUT)
    edit_input = (
        "Now focused on Rust and Kafka stream processing.\n"  # new text
        "\n"  # keep target titles
        "\n"  # keep exclude titles
        "\n"  # keep locations
        "n\n"  # remote only
        "\n"  # keep resume max pages
        "\n"  # keep target seniority band
        "\n"  # keep target countries
        "n\n"  # update eligibility checks? no
    )
    result = _invoke(env, ["profile", "edit"], edit_input)
    assert result.exit_code == 0
    engine = get_engine(env)
    with engine.connect() as conn:
        profile = conn.execute(select(tables.profile)).one()
    assert "Rust" in profile.skills_json and "Kafka" in profile.skills_json
    assert "Python" not in profile.skills_json


def test_profile_input_validated_at_the_boundary() -> None:
    from pydantic import ValidationError

    from boardwatch.cli.profile_cmd import ProfileInput

    with pytest.raises(ValidationError):  # empty/whitespace-only text never persists
        ProfileInput(
            text="", target_titles=[], exclude_titles=[], locations=[], remote_only=False
        )


def test_help_smoke(env: Path) -> None:
    assert runner.invoke(app, ["init", "--help"]).exit_code == 0
    assert runner.invoke(app, ["profile", "--help"]).exit_code == 0


# --- Task 11: catalog-driven eligibility during init and profile edit ---

# Eligibility prompts, in catalog family order:
# work_auth(status,jurisdiction,needs_sponsorship,policy),
# experience_years(total,policy), clearance(scheme,level,state,accesses,obtainable,policy),
# degree(highest_degree,policy), contract_not_fte(preference,policy),
# internship(preference,policy),
# student_status(currently_enrolled,graduation_yyyymm,policy).
# A blank field is skipped; a blank policy takes the default.
# This script is POSITIONAL, so a new family (or field) shifts every later answer. That is
# why P9 and P2a had to edit it, and why
# test_init_reprompts_on_a_bad_eligibility_answer_instead_of_aborting in
# tests/pipeline/test_eligibility_flow.py builds its stdin from catalog.families instead.
_ELIG_INIT = (
    "3\nacme\nBackend engineer: Python, Go.\n\n\n\nn\n"  # companies, profile, filters, remote
    "y\n"                          # set up eligibility now?
    "\n"                           # field of study: skip
    "citizen\nus\n\nblocker\n"     # work_auth: skip needs_sponsorship
    "\n\n"                      # experience_years: skip field, default policy
    "\n\n\n\n\n\n"              # clearance: skip five fields, default policy
    "none\nblocker\n"           # degree
    "fte_only\nblocker\n"       # contract_not_fte
    "exclude\n\n"               # internship: default policy
    "\n\n\n"                    # student_status: skip both fields, default policy
    "software\n"                # role taxonomy: the bundled field
)


def test_init_eligibility_path_persists_facts_and_policy(env: Path) -> None:
    assert _invoke(env, ["init"], _ELIG_INIT).exit_code == 0
    with get_engine(env).connect() as conn:
        row = get_profile(conn)
    assert row is not None
    facts = parse_facts(row.eligibility_facts_json)
    policy = parse_policy(row.eligibility_policy_json)
    assert facts.work_authorization is not None
    assert facts.work_authorization.status == "citizen"
    assert facts.work_authorization.jurisdiction == "us"
    assert facts.highest_degree == "none"
    assert facts.total_years_experience is None  # blank field stayed absent
    assert policy.families["work_auth"] == "blocker"
    assert policy.families["degree"] == "blocker"
    # P9's two families are prompted by the same catalog-driven loop, with no new call site.
    assert facts.employment_type_preference == "fte_only"
    assert facts.internship_preference == "exclude"
    assert policy.families["contract_not_fte"] == "blocker"
    # A blank policy answer takes the catalog default, which is `preference` for both.
    assert policy.families["internship"] == "preference"






def test_init_skipping_eligibility_leaves_columns_null(env: Path) -> None:
    # n: skip eligibility; then the role taxonomy
    skip = "3\nacme\nBackend engineer: Python, Go.\n\n\n\nn\nn\nsoftware\n"
    assert _invoke(env, ["init"], skip).exit_code == 0
    with get_engine(env).connect() as conn:
        row = get_profile(conn)
    assert row is not None
    assert row.eligibility_facts_json is None
    assert row.eligibility_policy_json is None


# The edit-side counterpart of _ELIG_INIT, and just as POSITIONAL: `profile edit` re-asks the
# profile and filter prompts first, then the same eligibility prompts as init.
_ELIG_EDIT = (
    "\n\n\n\n\n"                        # keep profile text and all filters
    "\n"                               # keep resume max pages
    "\n"                               # keep target seniority band
    "\n"                               # keep target countries
    "y\n"                              # update eligibility checks?
    "\n"                               # field of study: skip (keeps stored value)
    "permanent_resident\nus\n\n\n"     # work_auth: change status, skip bit, default policy
    "\n\n"                             # experience_years
    "\n\n\n\n\n\n"                     # clearance (five fields plus policy)
    "master\n\n"                       # degree: change to master, default policy
    "open_to_contract\n\n"             # contract_not_fte: change, default policy
    "\n\n"                             # internship: keep `exclude` from init
    "\n\n\n"                           # student_status: keep both fields, default policy
)


def test_profile_edit_updates_eligibility(env: Path) -> None:
    assert _invoke(env, ["init"], _ELIG_INIT).exit_code == 0
    assert _invoke(env, ["profile", "edit"], _ELIG_EDIT).exit_code == 0
    with get_engine(env).connect() as conn:
        row = get_profile(conn)
    facts = parse_facts(row.eligibility_facts_json)
    assert facts.work_authorization is not None
    assert facts.work_authorization.status == "permanent_resident"
    assert facts.work_authorization.jurisdiction == "us"  # preserved from init
    assert facts.highest_degree == "master"
    assert facts.employment_type_preference == "open_to_contract"  # changed
    assert facts.internship_preference == "exclude"  # blank kept the init value






def test_a_bad_seniority_band_reprompts_instead_of_discarding_the_edit(env: Path) -> None:
    """A typo must not abort the edit and throw away every answer already typed.

    The eligibility prompts loop for exactly this reason. A bare `typer.prompt` would let
    "Entry" raise a pydantic literal_error inside persist_profile, after the operator had
    already retyped their profile text, titles and locations.
    """
    _invoke(env, ["init"], INIT_INPUT)
    edit_input = (
        "\n"  # keep text
        "\n"  # keep target titles
        "\n"  # keep exclude titles
        "\n"  # keep locations
        "n\n"  # remote only
        "\n"  # keep resume max pages
        "Entry\n"  # BAD band — wrong case
        "entry\n"  # corrected
        "\n"  # keep target countries
        "n\n"  # update eligibility checks? no
    )
    result = _invoke(env, ["profile", "edit"], edit_input)
    assert result.exit_code == 0
    assert "is not a seniority band" in result.output
    engine = get_engine(env)
    with engine.connect() as conn:
        assert get_profile(conn).target_seniority_band == "entry"
