"""`boardwatch companies names` — repair companies named after their slug (T74 part B).

`BOARDWATCH_CONFIG_DIR` is pinned in every test, never inherited: `conftest.py` autouses
`BOARDWATCH_DATA_DIR` but deliberately leaves the config dir alone, so without this these tests
would read the operator's real `config.toml`.

Every name here is synthetic (`acme.test`, "Acme Corp"). No real employer, host or slug appears.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.core.models import RawPosting
from boardwatch.core.normalize import normalize_company
from boardwatch.core.posting_identity import compute_identities
from boardwatch.lanes.base import lane_snapshot
from boardwatch.scan.apply import apply_board
from boardwatch.store import tables
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.identity_queries import load_identities, load_identity_inputs
from boardwatch.store.queries import insert_run

runner = CliRunner()


@pytest.fixture(autouse=True)
def _pinned_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


def _data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


def _seed(tmp_path: Path, rows: list[dict[str, object]]) -> None:
    engine = get_engine(_data_dir(tmp_path))
    ensure_schema(engine)
    with engine.begin() as conn:
        for row in rows:
            conn.execute(insert(tables.companies).values(**row))
    engine.dispose()


def _names(tmp_path: Path) -> dict[str, str]:
    engine = get_engine(_data_dir(tmp_path))
    with engine.connect() as conn:
        stored = {
            f"{row.provider}:{row.slug}": row.name
            for row in conn.execute(
                select(tables.companies.c.provider, tables.companies.c.slug,
                       tables.companies.c.name)
            ).all()
        }
    engine.dispose()
    return stored


def _cli(tmp_path: Path, args: list[str]):
    return runner.invoke(app, ["--data-dir", str(_data_dir(tmp_path)), "companies", *args])


# ---------------------------------------------------------------- `add` names the employer

def test_add_names_a_non_registry_board_after_its_employer_not_its_host(tmp_path: Path) -> None:
    """RED before T74: the stored name was the slug, `careers.acme.test`."""
    result = _cli(tmp_path, ["add", "eightfold:careers.acme.test"])
    assert result.exit_code == 0, result.output
    assert _names(tmp_path) == {"eightfold:careers.acme.test": "acme"}


def test_add_keeps_the_slug_as_the_name_when_no_employer_is_derivable(tmp_path: Path) -> None:
    """A host whose every label is the vendor's or a career-site word names no employer, and a
    guessed one would merge two companies. The slug stands and the row is reportable."""
    assert _cli(tmp_path, ["add", "eightfold:careers.eightfold.ai"]).exit_code == 0
    assert _names(tmp_path) == {"eightfold:careers.eightfold.ai": "careers.eightfold.ai"}


def test_add_still_prefers_the_bundled_registrys_own_name(tmp_path: Path) -> None:
    """The registry knows this board, and a curated name beats a derived token."""
    assert _cli(tmp_path, ["add", "greenhouse:stripe"]).exit_code == 0
    assert _names(tmp_path) == {"greenhouse:stripe": "Stripe"}


# ---------------------------------------------------------------- `add --name` (T273)

_WORKDAY_URL = "https://acmecorp.wd5.myworkdayjobs.com/en-US/AcmeExternal"
_WORKDAY_BOARD = "workday:acmecorp.wd5.myworkdayjobs.com/acmecorp/AcmeExternal"
_LANE_ROW = {
    "name": "Acme Corp", "provider": "linkedin", "slug": "acme-corp", "source": "lane",
    "watched": False,
}


def test_add_names_a_workday_board_after_its_tenant_when_no_name_is_given(tmp_path: Path) -> None:
    """The control for `--name`: a Workday host carries the tenant's token and nothing more, so
    the derived name is `acmecorp` and cannot group with a lane row that says `Acme Corp`."""
    _seed(tmp_path, [_LANE_ROW])
    assert _cli(tmp_path, ["add", _WORKDAY_URL]).exit_code == 0
    stored = _names(tmp_path)
    assert stored[_WORKDAY_BOARD] == "acmecorp"
    assert normalize_company(stored[_WORKDAY_BOARD]) != normalize_company(stored["linkedin:acme-corp"])


def test_add_name_gives_a_new_board_the_employer_name_its_lane_rows_carry(tmp_path: Path) -> None:
    """RED before T273: there was no `--name`, and a Workday board could only be named after its
    tenant slug, so the two rows for one employer normalized to different strings and could not
    group (the T74 failure). The grouping is read off what the store holds for BOTH rows."""
    _seed(tmp_path, [_LANE_ROW])
    result = _cli(tmp_path, ["add", _WORKDAY_URL, "--name", "  Acme Corp "])
    assert result.exit_code == 0, result.output
    stored = _names(tmp_path)
    assert stored[_WORKDAY_BOARD] == "Acme Corp"
    assert normalize_company(stored[_WORKDAY_BOARD]) == normalize_company(stored["linkedin:acme-corp"])


def test_add_refuses_a_blank_name_and_writes_nothing(tmp_path: Path) -> None:
    _seed(tmp_path, [])  # the schema, so "no rows" is read off a table rather than a missing one
    result = _cli(tmp_path, ["add", _WORKDAY_URL, "--name", "   "])
    assert result.exit_code == 1
    assert "--name must not be blank" in result.output
    assert _names(tmp_path) == {}


def test_add_name_leaves_a_stored_boards_name_alone_and_says_so(tmp_path: Path) -> None:
    """`companies.name` is a component of the `cross_host` identity, so renaming a stored row
    stales its identity rows (`identities backfill` is the drain). `add` is not that path: the
    stored name stands, and the operator is told rather than left believing it was applied."""
    slug = "acmecorp.wd5.myworkdayjobs.com/acmecorp/AcmeExternal"
    _seed(tmp_path, [
        {"name": "acmecorp", "provider": "workday", "slug": slug, "source": "user",
         "watched": False},
    ])
    result = _cli(tmp_path, ["add", _WORKDAY_URL, "--name", "Acme Corp"])
    assert result.exit_code == 0, result.output
    assert _names(tmp_path) == {_WORKDAY_BOARD: "acmecorp"}
    flat = re.sub(r"\s+", " ", result.output)
    assert "already stored under the name 'acmecorp'" in flat
    assert "--name names a new board only" in flat


# ---------------------------------------------------------------- the repair sweep

_LEGACY = [
    # named after its host by a pre-T74 `add`
    {"name": "careers.acme.test", "provider": "eightfold", "slug": "careers.acme.test",
     "source": "user", "watched": True},
    # named after its Workday triple by the same path
    {"name": "acme.wd1.myworkdayjobs.com/acme/Acme_External_Site", "provider": "workday",
     "slug": "acme.wd1.myworkdayjobs.com/acme/Acme_External_Site", "source": "user",
     "watched": True},
    # a curated registry name — must not be touched
    {"name": "Acme Corp", "provider": "greenhouse", "slug": "acmecorp",
     "source": "registry", "watched": True},
    # a lane-discovered name — must not be touched either
    {"name": "Acme Robotics", "provider": "lever", "slug": "acmerobotics",
     "source": "lane", "watched": False},
    # named after its slug, but the slug names no employer
    {"name": "careers.eightfold.ai", "provider": "eightfold", "slug": "careers.eightfold.ai",
     "source": "user", "watched": True},
]


def test_the_sweep_reports_without_writing_by_default(tmp_path: Path) -> None:
    _seed(tmp_path, _LEGACY)
    before = _names(tmp_path)
    result = _cli(tmp_path, ["names"])
    assert result.exit_code == 0, result.output
    assert "would rewrite" in result.output
    assert "not derivable" in result.output
    assert _names(tmp_path) == before


def test_the_sweep_rewrites_only_the_rows_named_after_their_slug(tmp_path: Path) -> None:
    """RED before T74: no `names` command existed, so these rows could only be repaired by
    hand-editing the live store."""
    _seed(tmp_path, _LEGACY)
    result = _cli(tmp_path, ["names", "--apply"])
    assert result.exit_code == 0, result.output
    assert _names(tmp_path) == {
        "eightfold:careers.acme.test": "acme",
        "workday:acme.wd1.myworkdayjobs.com/acme/Acme_External_Site": "acme",
        # untouched: a curated name and a lane-discovered one are already employer names
        "greenhouse:acmecorp": "Acme Corp",
        "lever:acmerobotics": "Acme Robotics",
        # untouched: nothing derivable, so nothing guessed
        "eightfold:careers.eightfold.ai": "careers.eightfold.ai",
    }


def test_the_sweep_is_idempotent(tmp_path: Path) -> None:
    _seed(tmp_path, _LEGACY)
    _cli(tmp_path, ["names", "--apply"])
    after_first = _names(tmp_path)
    second = _cli(tmp_path, ["names", "--apply"])
    assert second.exit_code == 0
    assert "rewrote 0 row(s)" in second.output
    assert _names(tmp_path) == after_first


def test_the_sweep_says_so_when_there_is_nothing_to_repair(tmp_path: Path) -> None:
    _seed(tmp_path, [_LEGACY[2]])
    result = _cli(tmp_path, ["names"])
    assert result.exit_code == 0
    assert "nothing to repair" in result.output


def test_the_sweep_never_downcases_a_registry_name_that_matches_its_slug(tmp_path: Path) -> None:
    """A curated name differing from its slug ONLY in capitalisation is already the employer's.

    `companies_named_by_slug` matches `name == slug` case-INSENSITIVELY — deliberately, because
    that is the fact about how `companies add` wrote the row. But that also admits every registry
    row whose catalog name is the slug re-capitalised, and `derive_employer_name` cannot
    re-capitalise: it returns the lowercase slug token. Comparing exactly therefore planned a
    REWRITE for each of them.

    RED against an exact `derived != row.name`: this read `{'greenhouse:openai': 'openai'}` — and
    on the live fleet that comparison planned 129 rewrites where only 31 rows are actually named
    after a host, downcasing 100 curated names. `companies.name` reaches the delivered folder and
    the résumé filename, so it is a visible regression.
    """
    _seed(tmp_path, [
        # Capitalisation is the ONLY difference from the slug, exactly like a registry row.
        {"name": "OpenAi", "provider": "greenhouse", "slug": "openai",
         "source": "registry", "watched": True},
        # A genuine host-named row, so the sweep is proven still to do its job in the same run.
        {"name": "careers.acme.test", "provider": "eightfold", "slug": "careers.acme.test",
         "source": "user", "watched": True},
    ])
    result = _cli(tmp_path, ["names", "--apply"])
    assert result.exit_code == 0, result.output
    assert _names(tmp_path) == {
        "greenhouse:openai": "OpenAi",
        "eightfold:careers.acme.test": "acme",
    }, "a name that differs from its slug only in case is already the employer's"
    assert "rewrote 1 row(s)" in result.output.replace("\n", " ")


def test_the_sweep_still_matches_a_host_named_row_after_its_slug_was_sliced(tmp_path: Path) -> None:
    """A Workday facet slice (T71) is an IN-PLACE slug edit that appends `#group=descriptor`.
    Applied to a row an earlier `add` named after its slug, the name is now the slug WITHOUT
    its fragment, so an exact `name == slug` test no longer sees the row and it stays
    host-named — and `companies.name` reaches the delivered folder and the résumé filename.

    RED before the fix: the sweep reported "nothing to repair" and left the host as the name.
    """
    _seed(tmp_path, [
        {"name": "acme.wd1.myworkdayjobs.com/acme/Acme_External_Site", "provider": "workday",
         "slug": "acme.wd1.myworkdayjobs.com/acme/Acme_External_Site#jobFamilyGroup=Technology",
         "source": "user", "watched": True},
    ])
    result = _cli(tmp_path, ["names", "--apply"])
    assert result.exit_code == 0, result.output
    assert _names(tmp_path) == {
        "workday:acme.wd1.myworkdayjobs.com/acme/Acme_External_Site#jobFamilyGroup=Technology":
            "acme",
    }


def test_add_of_the_whole_board_lands_on_its_slice_and_says_so(tmp_path: Path) -> None:
    """A facet slice is an in-place narrowing of the watched row, so `add` of the plain board
    resolves onto it (no second row). The message must name the slice, not call a `#` fragment
    a case difference — the widen-back path is editing the slice's slug, which it now says."""
    sliced = "acme.wd1.myworkdayjobs.com/acme/External#jobFamilyGroup=Technology"
    _seed(tmp_path, [
        {"name": "acme", "provider": "workday", "slug": sliced, "source": "user", "watched": True},
    ])
    result = _cli(tmp_path, ["add", "workday:acme.wd1.myworkdayjobs.com/acme/External"])
    assert result.exit_code == 0, result.output
    # Collapse ALL whitespace, not just newlines: Rich wraps a long note at the console width and
    # on Windows leaves a trailing space before the break, so a newline-only flatten reads
    # "watched as  the facet slice" and the phrase check fails there alone (matrix run 34714236194).
    flat = re.sub(r"\s+", " ", result.output)
    assert "already watched as the facet slice" in flat
    assert "differs only in slug case" not in flat
    assert _names(tmp_path) == {f"workday:{sliced}": "acme"}, "a second row was added"



# ---------------------------------------------------------------- nameless rows, boards, rename


def _board(provider: str, slug: str, name: str) -> dict[str, object]:
    return {"name": name, "provider": provider, "slug": slug, "source": "lane", "watched": False}


def _cross_host(tmp_path: Path) -> dict[str, tuple[str | None, str | None]]:
    """slug -> (stored `cross_host` key, the key `compute_identities` gives the stored row)."""
    engine = get_engine(_data_dir(tmp_path))
    with engine.connect() as conn:
        stored = load_identities(conn)
        out = {}
        for row in load_identity_inputs(conn):
            slug = conn.execute(
                select(tables.companies.c.slug).where(tables.companies.c.id == row.company_id)
            ).scalar_one()
            keys = {i.kind: i.identity_key for i in stored[row.posting_id]}
            expected = {i.kind: i.identity_key for i in compute_identities(row)}
            out[slug] = (keys.get("cross_host"), expected.get("cross_host"))
    engine.dispose()
    return out


def _seed_with_postings(tmp_path: Path, rows: list[dict[str, object]]) -> None:
    _seed(tmp_path, rows)
    engine = get_engine(_data_dir(tmp_path))
    run_id = insert_run(engine)
    with engine.connect() as conn:
        company_ids = conn.execute(select(tables.companies.c.id)).scalars().all()
    for company_id in company_ids:
        posting = RawPosting(
            provider_posting_id=f"p-{company_id}", title="Platform Engineer",
            url=f"https://acme.test/{company_id}", locations=["Austin, TX"],
            body_text="Build services.", raw_json={},
        )
        apply_board(
            engine, lane_snapshot([posting], "https://acme.test/search"), company_id, run_id
        )
    engine.dispose()


class _Boards:
    """Stands in for `employer_name`: the name each slug's board states, None when it fails."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, stated: dict[str, str | None]) -> None:
        def lookup(provider: str, slug: str, postings: object, fetcher: object) -> str | None:
            return stated[slug]

        monkeypatch.setattr("boardwatch.cli.companies_cmd.employer_name", lookup)


def test_names_lists_and_repairs_a_nameless_row_offline(tmp_path: Path) -> None:
    _seed(tmp_path, [_board("greenhouse", "acme%20labs", ""), _board("lever", "beta", "\u21b3")])
    listed = _cli(tmp_path, ["names"])
    assert "2 row(s) would be rewritten" in re.sub(r"\s+", " ", listed.output)
    assert _cli(tmp_path, ["names", "--apply"]).exit_code == 0
    assert _names(tmp_path) == {"greenhouse:acme%20labs": "acme labs", "lever:beta": "beta"}


def test_ask_boards_prefers_the_stated_name_and_survives_a_failed_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path, [
        _board("greenhouse", "acme", ""),
        _board("greenhouse", "databento", "databento"),
        _board("greenhouse", "gone", "gone"),
        _board("greenhouse", "lost%20co", ""),
    ])
    _Boards(monkeypatch, {
        "acme": "Acme Corp", "databento": "Databento", "gone": None, "lost%20co": None,
    })
    result = _cli(tmp_path, ["names", "--ask-boards", "--apply"])
    assert result.exit_code == 0, result.output
    assert _names(tmp_path) == {
        "greenhouse:acme": "Acme Corp",
        "greenhouse:databento": "Databento",
        "greenhouse:gone": "gone",
        "greenhouse:lost%20co": "lost co",
    }


def test_ask_boards_keeps_a_name_somebody_wrote_and_does_not_ask_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T501: "Chime" on `chime` is a name, and what the board states ("Chime Financial, Inc") lost
    23 matches. A slug keeps being asked for when its capitals are the address's own."""
    workday = "acme.wd1.myworkdayjobs.com/acme/Acme_External_Site"
    _seed(tmp_path, [
        _board("greenhouse", "chime", "Chime"),
        _board("ashby", "Turbo", "Turbo"),
        _board("ashby", "sign", "\u24c7"),  # changes case, and names nobody
        _board("greenhouse", "raft", "raft"),
        _board("ashby", "Kobalt%20Labs", "Kobalt%20Labs"),
        _board("workday", workday, workday),
    ])
    # A slug that is not here must not be asked: the lookup raises on it.
    _Boards(monkeypatch, {"raft": "Raft", "sign": "Sign", "Kobalt%20Labs": "Kobalt Labs", workday: "Acme"})
    result = _cli(tmp_path, ["names", "--ask-boards", "--apply"])
    assert result.exit_code == 0, result.output
    assert _names(tmp_path) == {
        "greenhouse:chime": "Chime",
        "ashby:Turbo": "Turbo",
        "ashby:sign": "Sign",
        "greenhouse:raft": "Raft",
        "ashby:Kobalt%20Labs": "Kobalt Labs",
        f"workday:{workday}": "Acme",
    }


@pytest.mark.parametrize("args", [
    ["names", "--apply"],
    ["rename", "greenhouse:acme", "Acme Widgets"],
])
def test_a_rename_rebuilds_only_that_companys_identities(
    tmp_path: Path, args: list[str]
) -> None:
    _seed_with_postings(tmp_path, [
        _board("greenhouse", "acme", ""), _board("lever", "beta", "Beta Robotics"),
    ])
    # Deliberately stale, so a rebuild that reaches the other company would repair it.
    engine = get_engine(_data_dir(tmp_path))
    with engine.begin() as conn:
        beta = select(tables.postings.c.id).join(
            tables.companies, tables.companies.c.id == tables.postings.c.company_id
        ).where(tables.companies.c.slug == "beta")
        conn.execute(
            update(tables.posting_identities)
            .where(
                tables.posting_identities.c.kind == "cross_host",
                tables.posting_identities.c.posting_id.in_(beta),
            )
            .values(identity_key="stale")
        )
    engine.dispose()
    before = _cross_host(tmp_path)
    result = _cli(tmp_path, args)
    assert result.exit_code == 0, result.output
    after = _cross_host(tmp_path)
    assert after["acme"][0] is not None
    assert after["acme"][0] == after["acme"][1]
    assert after["acme"][0] != before["acme"][0]
    assert after["beta"][0] == "stale"


def test_names_keeps_a_rename_made_after_the_rows_were_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path, [_board("greenhouse", "acme", "acme"), _board("greenhouse", "beta", "")])

    def lookup(provider: str, slug: str, postings: object, fetcher: object) -> str | None:
        if slug == "acme":  # someone renames it while the boards are being asked
            assert _cli(tmp_path, ["rename", "greenhouse:acme", "Acme By Hand"]).exit_code == 0
        return f"{slug.title()} Stated"

    monkeypatch.setattr("boardwatch.cli.companies_cmd.employer_name", lookup)
    result = _cli(tmp_path, ["names", "--ask-boards", "--apply"])
    assert result.exit_code == 0, result.output
    assert _names(tmp_path) == {
        "greenhouse:acme": "Acme By Hand",
        "greenhouse:beta": "Beta Stated",
    }
    flat = re.sub(r"\s+", " ", result.output)
    assert "rewrote 1 row(s)" in flat
    assert "1 changed meanwhile" in flat


def test_names_keeps_the_companies_done_before_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path, [_board("greenhouse", "acme", ""), _board("greenhouse", "beta", "")])
    done: list[int] = []

    def rebuild(conn: object, company_id: int) -> None:
        if done:
            raise RuntimeError("interrupted")
        done.append(company_id)

    monkeypatch.setattr("boardwatch.cli.companies_cmd._rebuild_identities", rebuild)
    assert _cli(tmp_path, ["names", "--apply"]).exit_code != 0
    assert _names(tmp_path) == {"greenhouse:acme": "acme", "greenhouse:beta": ""}


def test_rename_reports_the_old_and_new_name(tmp_path: Path) -> None:
    _seed(tmp_path, [_board("greenhouse", "acme", "eabc")])
    result = _cli(tmp_path, ["rename", "greenhouse:ACME", "  Acme Corp "])
    assert result.exit_code == 0, result.output
    assert "from 'eabc' to 'Acme Corp'" in result.output
    assert _names(tmp_path) == {"greenhouse:acme": "Acme Corp"}


@pytest.mark.parametrize(("target", "name", "message"), [
    ("greenhouse:acme", "\u21b3", "at least one letter or digit"),
    ("greenhouse:acme", "  ", "at least one letter or digit"),
    ("greenhouse:absent", "Acme Corp", "No such board"),
    ("nonsense", "Acme Corp", "supported"),
])
def test_rename_refuses_and_writes_nothing(
    tmp_path: Path, target: str, name: str, message: str
) -> None:
    _seed(tmp_path, [_board("greenhouse", "acme", "Acme")])
    result = _cli(tmp_path, ["rename", target, name])
    assert result.exit_code == 1, result.output
    assert message in re.sub(r"\s+", " ", result.output)
    assert _names(tmp_path) == {"greenhouse:acme": "Acme"}
