"""The runner's half of T546 (D-829): the LinkedIn lane is handed the tiers' and the ranker's own
rules, through the real stage, the real files and a real store. Only the network is stubbed."""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import Engine, select

from boardwatch.core.settings import Settings
from boardwatch.pipeline.lane_preference import lane_preference
from boardwatch.pipeline.runner import _run_lanes
from boardwatch.rank.role_taxonomy import ROLE_TAXONOMY_FILE
from boardwatch.store import tables
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.queries import get_profile, insert_run, save_profile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))
from linkedin_shape import (  # noqa: E402
    JOB_POSTING_PREFIX,
    Card,
    job_posting_html,
    search_page_html,
)

pytestmark = pytest.mark.usefixtures("no_real_sleep")

_SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path / "store")
    ensure_schema(eng)
    return eng


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    cfg = tmp_path / "cfg"
    cfg.mkdir(exist_ok=True)
    (cfg / ROLE_TAXONOMY_FILE).write_text(
        "version: 1\nfield: software\nbundled: true\n", encoding="utf-8"
    )
    return Settings(data_dir=tmp_path / "store", config_dir=cfg, retry_attempts=1).model_copy(
        update={"lanes_enabled": ("linkedin",), **overrides}
    )


def _profile(engine: Engine, band: str = "entry") -> None:
    with engine.begin() as conn:
        save_profile(
            conn, text="t", target_titles=["software engineer"], exclude_titles=["Senior"],
            locations=["United States"], remote_only=False, skills=["Python"],
            taxonomy_version="t1", resume_max_pages=1, target_seniority_band=band,
            target_countries=["USA"],
        )


def _ad(job_id: int, title: str, employer: str, place: str = "Austin, TX") -> Card:
    return Card(
        job_id=str(job_id), title=title, company_name=employer,
        company_slug=employer.lower().replace(" ", "-"), location=place,
        posted_date="2026-12-26",
    )


def _host(cards: list[Card]) -> respx.Route:
    respx.get(url__startswith=_SEARCH).mock(
        return_value=httpx.Response(200, text=search_page_html(cards))
    )
    by_id = {card.job_id: card for card in cards}
    return respx.get(url__startswith=JOB_POSTING_PREFIX).mock(
        side_effect=lambda request: httpx.Response(
            200, text=job_posting_html(by_id[str(request.url).rsplit("/", 1)[-1]])
        )
    )


def _opened(bodies: respx.Route) -> list[str]:
    return [str(call.request.url).rsplit("/", 1)[-1] for call in bodies.calls]


@respx.mock
def test_the_stage_opens_ads_by_the_owners_list_his_title_filter_and_the_store(
    engine: Engine, tmp_path: Path
) -> None:
    settings = _settings(tmp_path, location_filter_mode="hard")
    _profile(engine)
    (settings.config_dir / "job-tiers.toml").write_text(
        'top_employers = ["Bigcorp"]\n', encoding="utf-8"
    )
    first = _ad(10, "Software Engineer, New Grad", "Bigcorp")
    with respx.mock:
        _host([first])
        _run_lanes(engine, settings, insert_run(engine))

    bodies = _host([
        _ad(15, "Software Engineer", "Overseas", place="Berlin, Germany"),
        _ad(11, "Senior Software Engineer", "Bigcorp"),
        _ad(12, "Software Engineer", "Tinyco"),
        first,
        _ad(13, "Software Engineer", "Bigcorp"),
        _ad(14, "Software Engineer, New Grad", "Bigcorp"),
    ])
    reports, errors = _run_lanes(engine, settings, insert_run(engine))

    assert errors == []
    assert _opened(bodies)[:3] == ["14", "13", "12"]
    assert set(_opened(bodies)[3:]) == {"10", "11", "15"}, "held, excluded title, other country"
    assert reports[0].counts["body_fetched"] == 6


@respx.mock
def test_a_top_employer_gets_in_past_a_full_cap_and_uses_none_of_it(
    engine: Engine, tmp_path: Path
) -> None:
    settings = _settings(
        tmp_path, lane_new_companies_per_run_overrides={"linkedin": 1, "linkedin.tier1": "unlimited"}
    )
    _profile(engine)
    (settings.config_dir / "job-tiers.toml").write_text(
        'top_employers = ["Bigcorp", "Hugecorp"]\n', encoding="utf-8"
    )
    _host([
        _ad(1, "Software Engineer", "Tinyco"),
        _ad(2, "Software Engineer", "Othersmall"),
        _ad(3, "Software Engineer", "Bigcorp"),
        _ad(4, "Software Engineer", "Hugecorp"),
    ])

    reports, _ = _run_lanes(engine, settings, insert_run(engine))

    assert reports[0].refused == (("linkedin", "othersmall"),)
    with engine.connect() as conn:
        stored = set(conn.execute(select(tables.companies.c.slug)).scalars())
    assert stored == {"tinyco", "bigcorp", "hugecorp"}


def _preference(engine: Engine, settings: Settings):
    with engine.connect() as conn:
        return lane_preference(get_profile(conn), settings)


def test_no_title_goes_first_for_someone_who_does_not_look_for_entry_level_jobs(
    engine: Engine, tmp_path: Path
) -> None:
    settings = _settings(tmp_path)
    _profile(engine, band="entry")
    assert _preference(engine, settings)[0].entry_title("New Grad Software Engineer")
    _profile(engine, band="any")
    assert not _preference(engine, settings)[0].entry_title("New Grad Software Engineer")


def test_no_lists_and_no_profile_is_no_problem_and_prefers_nobody(
    engine: Engine, tmp_path: Path
) -> None:
    preference, problems = _preference(engine, _settings(tmp_path))

    assert problems == []
    assert not preference.top_employer("Bigcorp")
    assert not preference.entry_title("New Grad Software Engineer")
    assert preference.turned_down("Senior Software Engineer", ["Berlin, Germany"], "unknown") is None


@pytest.mark.parametrize(
    ("name", "text"),
    [("job-tiers.toml", "top_employers = ["), ("sponsors.json", "{"),
     (ROLE_TAXONOMY_FILE, "field: ["), ("leveling.yaml", "fields: ["),
     ("leveling.yaml", "fields: [software]")],
)
@respx.mock
def test_a_broken_file_is_said_and_costs_the_order_not_the_lane(
    engine: Engine, tmp_path: Path, name: str, text: str
) -> None:
    settings = _settings(tmp_path)
    _profile(engine)
    (settings.config_dir / name).write_text(text, encoding="utf-8")
    bodies = _host([_ad(1, "Software Engineer", "Tinyco")])

    reports, errors = _run_lanes(engine, settings, insert_run(engine))

    assert [error.split(":")[0] for error in errors] == ["lane order"]
    assert len(reports) == 1 and _opened(bodies) == ["1"]
