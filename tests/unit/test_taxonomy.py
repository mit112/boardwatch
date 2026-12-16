import re
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import Engine, insert, select

from boardwatch.extract.taxonomy import (
    EXTRACTOR_REVISION,
    Taxonomy,
    TaxonomyError,
    TaxonomyPattern,
    bundled_taxonomy_text,
    load_taxonomy,
    write_extraction,
)
from boardwatch.store import tables
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.posting_blobs import insert_posting
from tests.pipeline.test_eligibility_corpus import CASES
from tests.unit.test_taxonomy_caveats import NEGATIVE, POSITIVE


def test_bundled_taxonomy_has_115_patterns(tmp_path: Path) -> None:
    taxonomy = load_taxonomy(tmp_path)  # no override present -> bundled
    assert taxonomy.source == "bundled"
    assert len(taxonomy.patterns) == 115


def test_generic_buzzwords_are_not_in_the_taxonomy(tmp_path: Path) -> None:
    """P13 follow-up: 'Scalability', 'Concurrency', 'Real-time' and 'Agile/Scrum' are
    generic words that fire on non-technical prose. Each is in Mit's profile, so as a
    posting's SOLE recognized skill it degenerated skill_coverage to a perfect 1.0 on
    ops/finance roles the role gate rules 'uncertain'. None is ever the sole skill on a
    genuine software posting, so they are excluded from the skill taxonomy entirely."""
    taxonomy = load_taxonomy(tmp_path)
    names = {p.name for p in taxonomy.patterns}
    assert not (names & {"Scalability", "Concurrency", "Real-time", "Agile/Scrum"})
    # and they no longer fire on the real-world prose that motivated the change
    assert taxonomy.extract("We build scalable, resilient business processes") == set()
    assert "Real-time" not in taxonomy.extract("experience with real-time locating systems (RTLS)")
    assert "Concurrency" not in taxonomy.extract("pricing and structuring of multi-threaded deals")
    assert "Agile/Scrum" not in taxonomy.extract("thrive in an agile, fast-paced environment")


def test_override_wins_when_present(tmp_path: Path) -> None:
    (tmp_path / "taxonomy.yaml").write_text(
        "patterns:\n"
        "  - {name: 'OnlyOne', category: language, pattern: '\\bonlyone\\b', case_sensitive: false}\n",
        encoding="utf-8",
    )
    taxonomy = load_taxonomy(tmp_path)
    assert taxonomy.source == "override"
    assert [p.name for p in taxonomy.patterns] == ["OnlyOne"]


def test_override_changes_version(tmp_path: Path) -> None:
    bundled_version = load_taxonomy(tmp_path).version
    (tmp_path / "taxonomy.yaml").write_text(
        "patterns:\n"
        "  - {name: 'Zig', category: language, pattern: '\\bzig\\b', case_sensitive: false}\n",
        encoding="utf-8",
    )
    assert load_taxonomy(tmp_path).version != bundled_version


def test_override_identical_to_bundle_yields_bundle_version(tmp_path: Path) -> None:
    bundled_version = load_taxonomy(tmp_path).version
    (tmp_path / "taxonomy.yaml").write_text(bundled_taxonomy_text(), encoding="utf-8")
    assert load_taxonomy(tmp_path).version == bundled_version


def test_reformatted_override_yields_same_version(tmp_path: Path) -> None:
    # version hashes the CANONICAL form: formatting/key order do not matter
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "taxonomy.yaml").write_text(
        "patterns:\n"
        "  - {name: 'Zig', category: language, pattern: '\\bzig\\b', case_sensitive: false}\n",
        encoding="utf-8",
    )
    (tmp_path / "b" / "taxonomy.yaml").write_text(
        "patterns:\n"
        "  - case_sensitive: false\n"
        "    pattern: '\\bzig\\b'\n"
        "    category: language\n"
        "    name: Zig\n",
        encoding="utf-8",
    )
    assert load_taxonomy(tmp_path / "a").version == load_taxonomy(tmp_path / "b").version


def test_extractor_revision_bump_changes_version_without_yaml_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = load_taxonomy(tmp_path).version
    monkeypatch.setattr("boardwatch.extract.taxonomy.EXTRACTOR_REVISION", EXTRACTOR_REVISION + 1)
    assert load_taxonomy(tmp_path).version != before


def test_bad_regex_error_names_file_and_pattern(tmp_path: Path) -> None:
    (tmp_path / "taxonomy.yaml").write_text(
        "patterns:\n"
        "  - {name: 'Broken', category: language, pattern: '([unclosed', case_sensitive: false}\n",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError) as excinfo:
        load_taxonomy(tmp_path)
    assert "Broken" in str(excinfo.value)
    assert "taxonomy.yaml" in str(excinfo.value)


def test_duplicate_names_rejected(tmp_path: Path) -> None:
    (tmp_path / "taxonomy.yaml").write_text(
        "patterns:\n"
        "  - {name: 'Dup', category: language, pattern: '\\ba\\b', case_sensitive: false}\n"
        "  - {name: 'Dup', category: language, pattern: '\\bb\\b', case_sensitive: false}\n",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match="Dup"):
        load_taxonomy(tmp_path)


def test_extract_returns_hit_names(tmp_path: Path) -> None:
    taxonomy = load_taxonomy(tmp_path)
    hits = taxonomy.extract("We use Python, PostgreSQL, and Kubernetes on AWS.")
    assert {"Python", "PostgreSQL", "Kubernetes", "AWS"} <= hits


def test_write_extraction_is_idempotent(tmp_path: Path) -> None:
    engine: Engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    with engine.begin() as conn:
        company_id = int(
            conn.execute(
                insert(tables.companies).values(
                    name="Acme", provider="greenhouse", slug="acme", source="user", watched=True
                )
            ).inserted_primary_key[0]
        )
        from datetime import datetime

        job_id = int(
            conn.execute(
                insert(tables.jobs).values(created_at=datetime(2026, 1, 1))
            ).inserted_primary_key[0]
        )
        posting_id = int(
            insert_posting(conn,
                    company_id=company_id, job_id=job_id, provider_posting_id="1", title="SWE",
                    normalized_title="swe", first_seen_at=datetime(2026, 1, 1),
                    last_seen_at=datetime(2026, 1, 1), status="open",
                    consecutive_missing=0, content_hash="h1",
                    body_text="Python and Go.",
                )
        )
    taxonomy = load_taxonomy(tmp_path)
    with engine.begin() as conn:
        assert write_extraction(conn, taxonomy, posting_id, "h1", "Python and Go.") is True
        assert write_extraction(conn, taxonomy, posting_id, "h1", "Python and Go.") is False
    with engine.connect() as conn:
        rows = conn.execute(select(tables.extractions)).all()
    assert len(rows) == 1
    assert rows[0].engine_version == taxonomy.version
    assert "Python" in rows[0].json["skills"] and "Go" in rows[0].json["skills"]


def test_the_bundled_taxonomy_declares_the_field_it_was_written_for(tmp_path: Path) -> None:
    """DESIGN-T183 R3: the zero-signal rule counts THESE terms, so it may only fire for a user
    whose field is the one the terms describe. The bundled file is the tech taxonomy."""
    assert load_taxonomy(tmp_path).field == "software"


def test_an_override_declares_its_own_field_or_none(tmp_path: Path) -> None:
    pattern = "  - {name: 'Zig', category: language, pattern: '\\bzig\\b', case_sensitive: false}\n"
    (tmp_path / "taxonomy.yaml").write_text(
        "field: clinical_care\npatterns:\n" + pattern, encoding="utf-8"
    )
    assert load_taxonomy(tmp_path).field == "clinical_care"
    # An override that says nothing is not assumed to be software: the user wrote its terms.
    (tmp_path / "taxonomy.yaml").write_text("patterns:\n" + pattern, encoding="utf-8")
    assert load_taxonomy(tmp_path).field is None


@pytest.mark.parametrize("field", ["7", "Clinical Care", "''", "[a]"])
def test_an_override_field_that_is_not_a_token_is_refused(tmp_path: Path, field: str) -> None:
    (tmp_path / "taxonomy.yaml").write_text(
        f"field: {field}\npatterns:\n"
        "  - {name: 'Zig', category: language, pattern: '\\bzig\\b', case_sensitive: false}\n",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match="field"):
        load_taxonomy(tmp_path)


def _searched_one_by_one(taxonomy: Taxonomy, text: str) -> set[str]:
    return {p.name for p in taxonomy.patterns if re.search(p.pattern, text, p.regex.flags)}


def test_extract_finds_exactly_what_searching_every_pattern_finds(tmp_path: Path) -> None:
    """The literal prefilter only skips searches that could not match: over every caveat
    sentence, every corpus body, every term's own name, and each of those upper-cased."""
    taxonomy = load_taxonomy(tmp_path)
    bodies = [text for _name, text in (*POSITIVE, *NEGATIVE)]
    bodies += [body for _id, body, *_rest in CASES]
    bodies += [f"Experience with {p.name} is required." for p in taxonomy.patterns]
    found: set[str] = set()
    for body in bodies:
        for text in (body, body.upper()):
            expected = _searched_one_by_one(taxonomy, text)
            assert taxonomy.extract(text) == expected, text[:120]
            found |= expected
    assert len(found) > 50  # the bodies really exercise the patterns


def test_extract_keeps_a_match_lower_casing_would_hide(tmp_path: Path) -> None:
    """U+017F LONG S matches `s` under IGNORECASE and lower-cases to itself, so the word the
    prefilter looks for is not in the lowered text. Text holding such a character is searched in
    full."""
    taxonomy = load_taxonomy(tmp_path)
    assert "TypeScript" in taxonomy.extract("We write Type\u017fcript in production.")


def test_extract_searches_only_for_patterns_whose_words_are_present(tmp_path: Path) -> None:
    taxonomy = load_taxonomy(tmp_path)
    searched: list[str] = []

    class Counting:
        def __init__(self, pattern: TaxonomyPattern) -> None:
            self.pattern, self.flags = pattern.regex.pattern, pattern.regex.flags
            self._of = pattern

        def search(self, text: str) -> object:
            searched.append(self._of.name)
            return self._of.regex.search(text)

    counted = replace(
        taxonomy,
        patterns=tuple(replace(p, regex=Counting(p)) for p in taxonomy.patterns),  # type: ignore[arg-type]
    )
    assert counted.extract("We use Kafka.") == {"Kafka"}
    assert "Kafka" in searched
    assert len(searched) < len(taxonomy.patterns) / 4
