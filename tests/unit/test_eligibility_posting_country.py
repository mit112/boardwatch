"""The posting's country in work authorization (D-755, D-760).

Expected dispositions are the design table's, written by hand: a decision that holds only where the
applicant is at home is withheld everywhere else, and never replaced by a rejection.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, insert, select, update

from boardwatch.core.clock import utcnow
from boardwatch.core.settings import Settings
from boardwatch.eligibility.catalog import RulesCatalog, load_rules
from boardwatch.eligibility.engine import evaluate
from boardwatch.eligibility.facts import Facts, Policy, WorkAuthFact
from boardwatch.eligibility.preflight import run_eligibility
from boardwatch.eligibility.read import current_verdicts
from boardwatch.lanes import quality
from boardwatch.store import tables
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.jd_change_queries import _versions
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.quarantine_queries import is_quarantined
from boardwatch.store.queries import latest_revision_at, save_eligibility, save_profile

REFUSAL = "We do not offer visa sponsorship for this role."
US, CANADA, IRELAND, GERMANY = (
    frozenset({code}) for code in ("USA", "CAN", "IRL", "DEU")
)
UNREADABLE: frozenset[str] = frozenset()
BLOCKER = Policy(families={"work_auth": "blocker"})


@pytest.fixture(scope="module")
def catalog(tmp_path_factory: pytest.TempPathFactory) -> RulesCatalog:
    return load_rules(tmp_path_factory.mktemp("no-override"))


def _facts(status: str, jurisdiction: str, needs_sponsorship: bool | None = None) -> Facts:
    return Facts(
        work_authorization=WorkAuthFact(
            status=status, jurisdiction=jurisdiction, needs_sponsorship=needs_sponsorship
        )
    )


def _verdicts(
    catalog: RulesCatalog, body: str, facts: Facts, places: tuple[frozenset[str], ...]
) -> list[str]:
    return [evaluate(body, facts, BLOCKER, catalog, place).verdict for place in places]


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        # home, abroad, unreadable
        (_facts("citizen", "us"), ["eligible", "uncertain", "uncertain"]),
        (_facts("permanent_resident", "us"), ["eligible", "uncertain", "uncertain"]),
        (_facts("ead_or_similar", "us", False), ["eligible", "uncertain", "uncertain"]),
        # Someone who needs a sponsor stays refused everywhere, readable or not (D-760).
        (_facts("needs_sponsorship", "us"), ["ineligible"] * 3),
        (_facts("ead_or_similar", "us", True), ["ineligible"] * 3),
    ],
)
def test_an_unlocated_refusal_is_met_only_where_the_applicant_is_at_home(
    catalog: RulesCatalog, facts: Facts, expected: list[str]
) -> None:
    assert _verdicts(catalog, REFUSAL, facts, (US, CANADA, UNREADABLE)) == expected


def test_a_posting_in_several_countries_is_home_when_one_of_them_is(
    catalog: RulesCatalog,
) -> None:
    assert _verdicts(catalog, REFUSAL, _facts("citizen", "us"), (US | CANADA,)) == ["eligible"]


def test_a_country_named_in_the_sentence_wins_over_the_location(catalog: RulesCatalog) -> None:
    body = "For roles based in the United States, we do not offer visa sponsorship."
    assert _verdicts(catalog, body, _facts("citizen", "us"), (CANADA, UNREADABLE)) == [
        "eligible", "eligible",
    ]


def test_a_withheld_refusal_says_which_countries_it_read(catalog: RulesCatalog) -> None:
    facts = _facts("citizen", "us")
    (abroad,) = evaluate(REFUSAL, facts, BLOCKER, catalog, CANADA).requirements
    (unreadable,) = evaluate(REFUSAL, facts, BLOCKER, catalog, UNREADABLE).requirements
    (home,) = evaluate(REFUSAL, facts, BLOCKER, catalog, US | CANADA).requirements
    quotes = [
        [item.evidence_quote for item in row.support if item.support_kind == "posting_location"]
        for row in (abroad, unreadable, home)
    ]
    assert quotes == [["CAN"], ["unresolved"], ["CAN,USA"]]
    assert abroad.rationale is not None
    assert "CAN" in abroad.rationale and "us" in abroad.rationale


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        # Ireland, Germany, the United States
        (_facts("citizen", "irl", False), ["eligible", "eligible", "uncertain"]),
        (_facts("citizen", "eu", False), ["eligible", "eligible", "uncertain"]),
        (_facts("ead_or_similar", "irl", False), ["eligible", "uncertain", "uncertain"]),
        # A permit is for one member state, and "eu" does not say which.
        (_facts("ead_or_similar", "eu", False), ["uncertain"] * 3),
        (_facts("permanent_resident", "sgp", False), ["uncertain"] * 3),
    ],
)
def test_free_movement_is_a_citizens(
    catalog: RulesCatalog, facts: Facts, expected: list[str]
) -> None:
    assert _verdicts(catalog, REFUSAL, facts, (IRELAND, GERMANY, US)) == expected


@pytest.mark.parametrize(
    "body",
    [
        "Applicants must be authorized to work in the country in which they apply.",
        "Must have the legal right to work in the country where the position is based.",
        "Applicants must be eligible to work in this country.",
        "Candidates must have the right to work in the location to which they have applied.",
    ],
)
def test_the_postings_own_country_is_read_from_its_location(
    catalog: RulesCatalog, body: str
) -> None:
    places = (US, CANADA, UNREADABLE)
    assert _verdicts(catalog, body, _facts("citizen", "us"), places) == [
        "eligible", "uncertain", "uncertain",
    ]
    # Not authorized at home is a rejection there, and says nothing about another country.
    assert _verdicts(catalog, body, _facts("needs_sponsorship", "us"), places) == [
        "ineligible", "uncertain", "uncertain",
    ]


@pytest.mark.parametrize(
    "body",
    [
        "You must be authorized to work in the country in which you reside.",
        "We are proud to work in the country where this role is based.",
    ],
)
def test_a_sentence_about_another_country_or_no_right_writes_no_row(
    catalog: RulesCatalog, body: str
) -> None:
    assert evaluate(body, _facts("citizen", "us"), BLOCKER, catalog, US).requirements == ()


def test_a_country_named_outside_the_first_four_decides_for_its_own_people(
    catalog: RulesCatalog,
) -> None:
    body = "You must have the right to work in Singapore."
    assert [
        evaluate(body, facts, BLOCKER, catalog, US).verdict
        for facts in (
            _facts("citizen", "sgp"), _facts("needs_sponsorship", "sgp"), _facts("citizen", "us"),
            _facts("citizen", "irl"),
        )
    ] == ["eligible", "ineligible", "uncertain", "uncertain"]


# ------------------------------------------------------------------ a posting that moves


@pytest.fixture()
def store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> tuple[Engine, Settings, int]:
    body = getattr(request, "param", REFUSAL)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path))
    engine = get_engine(tmp_path)
    ensure_schema(engine)
    captured = utcnow() - timedelta(days=1)
    with engine.begin() as conn:
        save_profile(
            conn, text="x", target_titles=[], exclude_titles=[], locations=[], remote_only=False,
            skills=[], taxonomy_version="t", resume_max_pages=1,
        )
        save_eligibility(
            conn,
            facts_json={"work_authorization": {"status": "citizen", "jurisdiction": "us"}},
            policy_json={"families": {"work_auth": "blocker"}},
        )
        company = int(conn.execute(insert(tables.companies).values(
            name="Acme", provider="greenhouse", slug="acme", source="user", watched=True,
        )).inserted_primary_key[0])
        job = int(
            conn.execute(insert(tables.jobs).values(created_at=captured)).inserted_primary_key[0]
        )
        posting = int(insert_posting(
            conn, company_id=company, job_id=job, provider_posting_id="p1", title="Engineer",
            normalized_title="engineer", url="https://example.test/1",
            locations_json=["Austin, TX"], remote_policy="onsite", first_seen_at=captured,
            last_seen_at=captured, status="open", consecutive_missing=0, content_hash="h",
            body_text=body,
        ))
        conn.execute(insert(tables.posting_versions).values(
            posting_id=posting, content_hash="h", body_text=body, captured_at=captured,
            capture_reason="new",
        ))
    return engine, Settings(data_dir=tmp_path, config_dir=tmp_path), posting


def _move(engine: Engine, posting: int, locations: list[str]) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(tables.postings).where(tables.postings.c.id == posting)
            .values(locations_json=locations)
        )


def _verdict(engine: Engine, settings: Settings, posting: int) -> tuple[int, str | None]:
    stats = run_eligibility(engine, settings)
    with engine.connect() as conn:
        version = conn.execute(
            select(tables.posting_versions.c.id)
            .where(tables.posting_versions.c.posting_id == posting)
            .order_by(
                tables.posting_versions.c.captured_at.desc(), tables.posting_versions.c.id.desc()
            )
        ).scalars().first()
        assert version is not None
        verdict = current_verdicts(conn, [version], stats.profile_hash, stats.rules_hash)
    return stats.evaluated, verdict.get(posting)


def test_a_posting_that_moves_country_is_judged_again_with_no_body_change(
    store: tuple[Engine, Settings, int],
) -> None:
    engine, settings, posting = store
    assert _verdict(engine, settings, posting) == (1, "eligible")
    assert _verdict(engine, settings, posting) == (0, "eligible")

    _move(engine, posting, ["Toronto, Canada"])
    assert _verdict(engine, settings, posting) == (1, "uncertain")
    assert _verdict(engine, settings, posting) == (0, "uncertain")

    # And back: the first verdict's row is still in the ledger, and must not be what is read.
    _move(engine, posting, ["Austin, TX"])
    assert _verdict(engine, settings, posting) == (1, "eligible")


def test_a_move_inside_the_country_judges_nothing_again(
    store: tuple[Engine, Settings, int],
) -> None:
    engine, settings, posting = store
    _verdict(engine, settings, posting)
    _move(engine, posting, ["Seattle, WA", "Remote, US"])
    assert _verdict(engine, settings, posting) == (0, "eligible")


def test_the_version_a_move_adds_is_not_a_changed_jd(
    store: tuple[Engine, Settings, int],
) -> None:
    engine, settings, posting = store
    _verdict(engine, settings, posting)
    _move(engine, posting, ["Toronto, Canada"])
    _verdict(engine, settings, posting)
    with engine.connect() as conn:
        rows = _versions(conn, {posting})[posting]
        assert [revised for _, _, revised in rows] == [False, False]
        assert latest_revision_at(conn, [posting]) == {}
        bodies = conn.execute(
            select(tables.posting_versions.c.body_text, tables.posting_versions.c.content_hash)
        ).all()
    assert {tuple(row) for row in bodies} == {(REFUSAL, "h")}


# Two catalogued phrases the refusal body genuinely contains; assigning them moves the
# detector fingerprint, so the sweep re-judges the already-evaluated source version.
FOREIGN_MARKERS = ("we do not offer visa sponsorship", "visa sponsorship for this role")


def _version_ids(engine: Engine, posting: int) -> list[int]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                select(tables.posting_versions.c.id)
                .where(tables.posting_versions.c.posting_id == posting)
                .order_by(tables.posting_versions.c.id)
            ).scalars()
        )


def test_a_moved_posting_under_quarantine_creates_no_new_version(
    store: tuple[Engine, Settings, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, settings, posting = store
    assert _verdict(engine, settings, posting) == (1, "eligible")
    (source,) = _version_ids(engine, posting)

    # The held body is judged foreign by the edited catalog; the move to Canada is what would
    # otherwise clone it.
    monkeypatch.setattr(quality, "_FOREIGN_BODY_MARKERS", FOREIGN_MARKERS)
    _move(engine, posting, ["Toronto, Canada"])
    stats = run_eligibility(engine, settings)

    assert stats.quarantined == 1
    with engine.connect() as conn:
        assert is_quarantined(conn, source)
    assert stats.evaluated == 0
    assert _version_ids(engine, posting) == [source], "the country move cloned a held body"
    # Still held on the next pass: the drain must not release it via a superseding clone.
    assert run_eligibility(engine, settings).evaluated == 0
    with engine.connect() as conn:
        assert is_quarantined(conn, source)
    assert _version_ids(engine, posting) == [source]


def test_a_fresh_only_pass_does_not_clone_an_older_moved_posting(
    store: tuple[Engine, Settings, int],
) -> None:
    engine, settings, posting = store
    assert _verdict(engine, settings, posting) == (1, "eligible")

    _move(engine, posting, ["Toronto, Canada"])
    stats = run_eligibility(engine, settings, first_seen_since=utcnow())

    assert stats.evaluated == 0
    assert len(_version_ids(engine, posting)) == 1, "a fresh-only pass cloned an old posting"
    # The ordinary pass still re-evaluates the move.
    assert _verdict(engine, settings, posting) == (1, "uncertain")


@pytest.mark.parametrize("location", ["London, ON", "London, ON, Canada", "London, Canada"])
def test_a_canadian_location_does_not_clear_a_uk_refusal(
    catalog: RulesCatalog, location: str
) -> None:
    from boardwatch.eligibility.posting_country import countries_of

    countries = countries_of([location])
    assert countries == CANADA
    assert _verdicts(catalog, REFUSAL, _facts("citizen", "uk"), (countries,)) == ["uncertain"]


@pytest.mark.parametrize("store", [
    (
        "We do not intend to hire experienced or entry level job seekers who will need, "
        "now or in the future, visa sponsorship through the H-1B lottery, except as set "
        "forth within the following policy."
    ),
], indirect=True)
def test_a_waived_refusal_is_rechecked_after_a_move_home(
    store: tuple[Engine, Settings, int],
) -> None:
    engine, settings, posting = store
    _move(engine, posting, ["Toronto, Canada"])
    assert _verdict(engine, settings, posting) == (1, "uncertain")
    _move(engine, posting, ["Austin, TX"])
    assert _verdict(engine, settings, posting) == (1, "eligible")
    assert _verdict(engine, settings, posting) == (0, "eligible")


@pytest.mark.parametrize(("location", "country", "jurisdiction"), [
    ("Bangalore, IN", "IND", "us"),
    ("Office, Bengaluru, IN", "IND", "us"),
    ("Amsterdam, NL", "NLD", "ca"),
])
def test_a_country_code_agreeing_with_the_city_is_not_a_subdivision(
    catalog: RulesCatalog, location: str, country: str, jurisdiction: str
) -> None:
    from boardwatch.eligibility.posting_country import countries_of

    places = countries_of([location])
    assert places == {country}
    assert _verdicts(catalog, REFUSAL, _facts("citizen", jurisdiction), (places,)) == ["uncertain"]
    body = "Applicants must be authorized to work in the country in which they apply."
    applicant = _facts("needs_sponsorship", jurisdiction)
    assert _verdicts(catalog, body, applicant, (places,)) == ["uncertain"]


def test_country_code_disambiguation_preserves_subdivisions_and_other_locations() -> None:
    from boardwatch.eligibility.posting_country import countries_of
    from boardwatch.rank.location_gate import classify_location

    assert countries_of(["Indianapolis, IN"]) == US
    assert countries_of(["St. John's, NL"]) == CANADA
    assert countries_of(["Bangalore, IN / Amsterdam, NL", "Austin, TX"]) == {"IND", "NLD", "USA"}
    assert classify_location(["Bangalore, IN"]) == "non_us"
