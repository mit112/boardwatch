from pathlib import Path

import pytest

from boardwatch.rank.leveling import (
    LevelingError,
    field_tier,
    load_bindings,
    load_leveling,
)


def test_bundled_catalog_loads_and_is_content_addressed(tmp_path: Path) -> None:
    # The version is enforced at load (`test_version_mismatch_raises`) and travels inside the
    # digest, so the catalog carries no separate `version` field for anyone to read.
    catalog = load_leveling(tmp_path)
    assert catalog.digest  # content-addressed, for policy_version


def test_software_field_tier_carries_the_measured_words(tmp_path: Path) -> None:
    words = load_leveling(tmp_path).fields["software"].words
    assert words["senior"] == "senior"
    assert words["leader"] == "senior"        # required: `Lead` c `Leader` (spec 3.5)
    assert words["distinguished"] == "staff_plus"
    assert words["vice president"] == "staff_plus"
    # Measured false drop: `fellow` kills early-career fellowships (spec 3.4).
    assert "fellow" not in words
    # Dropped as ambiguous or field-inverting.
    for absent in ("architect", "specialist", "associate", "expert", "advanced", "master"):
        assert absent not in words


def test_bare_letter_grammars_are_declared_ambiguous(tmp_path: Path) -> None:
    catalog = load_leveling(tmp_path)
    assert "l_prefix" in catalog.ambiguous_grammars
    assert "e_prefix" in catalog.ambiguous_grammars
    assert "level_n" not in catalog.ambiguous_grammars


def test_no_company_name_appears_in_the_shipped_catalog(tmp_path: Path) -> None:
    """Shipped data must contain zero company names (spec 2.1); bindings are user config."""
    from importlib.resources import files

    text = (files("boardwatch.rank") / "leveling.yaml").read_text(encoding="utf-8").lower()
    for company in ("snap", "twilio", "google", "meta", "amazon", "microsoft", "cisco"):
        assert company not in text


def _write(tmp_path: Path, body: str) -> Path:
    (tmp_path / "leveling.yaml").write_text(body, encoding="utf-8")
    return tmp_path


def test_out_of_catalog_band_raises_rather_than_bucketing(tmp_path: Path) -> None:
    cfg = _write(tmp_path, """
leveling_version: 1
grammars: {level_n: {kind: self_describing}}
schemes: {s: {grammar: level_n, levels: {"5": archmage}}}
fields: {software: {words: {}, roman: {}}}
""")
    with pytest.raises(LevelingError, match="archmage"):
        load_leveling(cfg)


def test_a_field_with_no_tier_patterns_matches_nothing(tmp_path: Path) -> None:
    """A user's own leveling.yaml, written before the tier lists existed."""
    cfg = _write(tmp_path, """
leveling_version: 1
grammars: {level_n: {kind: self_describing}}
fields: {software: {words: {}, roman: {}}}
""")
    tier = load_leveling(cfg).fields["software"]
    assert not tier.tier_title("Software Engineer 2027")
    assert not tier.tier_clause("We are looking for new graduates.", tier.tier_hints)


def test_a_tier_pattern_that_is_none_raises(tmp_path: Path) -> None:
    cfg = _write(tmp_path, """
leveling_version: 1
grammars: {level_n: {kind: self_describing}}
fields: {software: {words: {}, roman: {}, tier_hints: ['(open']}}
""")
    with pytest.raises(LevelingError, match=r"tier_hints.*\(open"):
        load_leveling(cfg)


def test_unquoted_yaml_boolean_level_key_raises(tmp_path: Path) -> None:
    """YAML 1.1: an unquoted `no`/`on`/`y` loads as a bool and becomes a plausible token."""
    cfg = _write(tmp_path, """
leveling_version: 1
grammars: {level_n: {kind: self_describing}}
schemes: {s: {grammar: level_n, levels: {no: senior}}}
fields: {software: {words: {}, roman: {}}}
""")
    with pytest.raises(LevelingError, match="QUOTE"):
        load_leveling(cfg)


def test_version_mismatch_raises(tmp_path: Path) -> None:
    cfg = _write(tmp_path, """
leveling_version: 99
grammars: {}
schemes: {}
fields: {software: {words: {}, roman: {}}}
""")
    with pytest.raises(LevelingError, match="99"):
        load_leveling(cfg)


def test_scheme_naming_an_unknown_grammar_raises(tmp_path: Path) -> None:
    cfg = _write(tmp_path, """
leveling_version: 1
grammars: {level_n: {kind: self_describing}}
schemes: {s: {grammar: nonesuch, levels: {"5": senior}}}
fields: {software: {words: {}, roman: {}}}
""")
    with pytest.raises(LevelingError, match="nonesuch"):
        load_leveling(cfg)


def test_bindings_default_to_empty(tmp_path: Path) -> None:
    assert load_bindings(tmp_path) == {}


def test_bindings_are_keyed_on_provider_and_slug(tmp_path: Path) -> None:
    (tmp_path / "leveling-bindings.yaml").write_text(
        'bindings:\n'
        '  - provider: workday\n'
        '    slug: snapchat.wd1.myworkdayjobs.com/snapchat/snap\n'
        '    scheme: ic_1_to_7\n',
        encoding="utf-8",
    )
    got = load_bindings(tmp_path)
    assert got == {("workday", "snapchat.wd1.myworkdayjobs.com/snapchat/snap"): "ic_1_to_7"}


class TestFailDirectionIsPerGate:
    """A broken override raises; broken bindings degrade loudly. Deliberately different."""

    def test_a_catalog_for_another_field_loads_and_software_has_no_tier(
        self, tmp_path: Path
    ) -> None:
        # T187 C4: a tier is looked up by the user's field, so an override written for one field
        # is valid and a field it does not cover abstains (`None`), never a KeyError at a call
        # site. It used to be refused for lacking `software`, which no longer every user reads.
        cfg = _write(tmp_path, """
leveling_version: 1
grammars: {}
schemes: {}
fields: {nursing: {words: {}, roman: {}}}
""")
        catalog = load_leveling(cfg)
        assert field_tier(catalog, "nursing") is catalog.fields["nursing"]
        assert field_tier(catalog, "software") is None
        assert field_tier(catalog, None) is None

    def test_structurally_broken_bindings_degrade_instead_of_raising(self, tmp_path: Path) -> None:
        """Bindings only ever turn an abstain into a drop, so losing them cannot hide a job."""
        from boardwatch.rank.leveling import resolve_schemes

        (tmp_path / "leveling-bindings.yaml").write_text(
            "bindings:\n  provider: workday\n", encoding="utf-8"
        )
        schemes, warning = resolve_schemes(load_leveling(tmp_path), tmp_path)
        assert schemes == {}
        assert warning is not None and "unusable" in warning

    def test_an_unknown_scheme_name_is_ignored_with_a_warning(self, tmp_path: Path) -> None:
        from boardwatch.rank.leveling import resolve_schemes

        (tmp_path / "leveling-bindings.yaml").write_text(
            "bindings:\n  - provider: workday\n    slug: s\n    scheme: nope\n", encoding="utf-8"
        )
        schemes, warning = resolve_schemes(load_leveling(tmp_path), tmp_path)
        assert schemes == {}
        assert warning is not None and "nope" in warning

    def test_a_valid_binding_resolves_to_a_scheme_object(self, tmp_path: Path) -> None:
        from boardwatch.rank.leveling import resolve_schemes

        (tmp_path / "leveling-bindings.yaml").write_text(
            "bindings:\n  - provider: workday\n    slug: s\n    scheme: ic_1_to_7\n",
            encoding="utf-8",
        )
        schemes, warning = resolve_schemes(load_leveling(tmp_path), tmp_path)
        assert warning is None
        assert schemes[("workday", "s")].name == "ic_1_to_7"


@pytest.mark.parametrize("title", [
    "Software Engineer, New Grad",
    "NEW GRAD 2026: Software Engineer",
    "Software Engineer - New-Grad (Dec 2026)",
    "Software Development Engineer 1 - Early Career",
    "2027 University Graduate - Software Engineer",
    "Entry-Level Backend Engineer",
    "Junior Software Developer",
    "Software Engineer I",
    "Software Engineer I/II",
    # E4 (2026-09-26): campus-hire wordings the first list missed.
    "Software Engineer, College Grad 2026",
    "Campus Hire - Backend Engineer",
    "Machine Learning Engineer (2027 Start)",
    "2026 Start - Software Engineer",
    "Graduate Software Engineer",
])
def test_the_software_tier_reads_an_entry_marker(tmp_path: Path, title: str) -> None:
    assert load_leveling(tmp_path).fields["software"].has_entry_marker(title)


@pytest.mark.parametrize("title", [
    "Software Engineer",
    "Software Engineer II",
    "Software Engineer in Test",
    "Software Engineer 10x Team",
    "Undergraduate Software Engineer",
    "Senior Software Engineer",
])
def test_a_title_without_a_whole_marker_phrase_is_not_entry_marked(
    tmp_path: Path, title: str
) -> None:
    assert not load_leveling(tmp_path).fields["software"].has_entry_marker(title)


def test_entry_markers_that_are_not_a_list_raise(tmp_path: Path) -> None:
    (tmp_path / "leveling.yaml").write_text(
        "leveling_version: 1\nfields:\n  software:\n    entry_markers: new grad\n",
        encoding="utf-8",
    )
    with pytest.raises(LevelingError, match="entry_markers"):
        load_leveling(tmp_path)


def test_a_graduate_title_outside_the_field_cannot_reach_tier_zero(tmp_path: Path) -> None:
    """ "graduate" marks "Graduate Research Assistant" too; the tier-0 rule never sees it, because
    it applies only to a role-`in_field` title and this one is `out_of_field`."""
    from boardwatch.rank.role_gate import role_verdict

    assert load_leveling(tmp_path).fields["software"].has_entry_marker("Graduate Research Assistant")
    assert role_verdict("Graduate Research Assistant")[0] == "out_of_field"


@pytest.mark.parametrize("body", [
    "Requirements:\n0-2 years of professional experience.",
    "You bring 0\u20131 years of experience, internships count.",
    "0 to 2 years of experience with Python",
    # What cancels an entry STATEMENT (T475) does not cancel a marker.
    "0-2 years in business intelligence; a degree is not required.",
    "New grads are welcome to apply!",
    "This is an early-career role on a small team.",
    "Graduating class of 2027.",
    # The job-apps lane ships markdown-escaped bodies.
    "0\\-2 years of experience.",
    "An early\\-career role, **new grads** welcome.",
])
def test_the_software_tier_reads_an_entry_body_marker(tmp_path: Path, body: str) -> None:
    assert load_leveling(tmp_path).fields["software"].has_entry_body_marker(
        "We build payments infrastructure. " + body
    )


@pytest.mark.parametrize("body", [
    # A body label and EEO/benefits boilerplate, deliberately not markers.
    "Job level: Entry Level. We build payments infrastructure.",
    "Please state your graduation date on the form.",
    # Mixed-level boilerplate: the marker's own sentence names an exclusion.
    "We hire across levels, from new grads to domain experts.",
    "Whether you're early in your career or experienced, apply.",
    "0-2 years for junior; Senior roles need 5+ years.",
    "You will mentor early career engineers.",
    "3-6 years of experience (no new grads).",
    # Whole numbers only: "10-2 years" is not "0-2 years".
    "10-2 years of experience.",
    # Dropped once internships were vetoed: its remaining hits were enrolled students.
    "Expected graduation date: May 2027",
    # "U.S." does not end the sentence, so its exclusion still sees the marker.
    "Senior engineers in the U.S. welcome new grads.",
    "Staff engineers (e.g. Priya) welcome new grads.",
])
def test_a_body_without_a_clean_marker_sentence_is_not_entry_marked(
    tmp_path: Path, body: str
) -> None:
    assert not load_leveling(tmp_path).fields["software"].has_entry_body_marker(body)


@pytest.mark.parametrize(("title", "body"), [
    ("Full-Stack Software Engineer", "- 0 to 4 years of relevant engineering experience"),
    ("Founding Engineer", "0 to 5 years of experience, obsessed with product"),
    ("Engineer", "* 0\u20133 years of total professional experience."),
    ("Systems Software Engineer (Master's)", "a motivated Systems Software Engineer - New College Grad"),
    ("Software Engineer, Video", "strong new graduates with substantial projects are welcome."),
    ("ML Engineer", "Open to new graduates with strong internships"),
    ("Junior Back-End Software Engineer", "You have 1+ years of experience"),
    ("Software Engineer, New Grads", "We build payments."),
])
def test_an_ad_that_says_it_takes_a_starter_asks_for_entry(
    tmp_path: Path, title: str, body: str
) -> None:
    tier = load_leveling(tmp_path).fields["software"]
    assert tier.asks_for_entry(title, "We build payments.\n" + body + "\nCome join us.")


@pytest.mark.parametrize(("title", "body"), [
    # Real sentences from ads the judge read above level (2026-12-22), none about the person hired.
    ("Software Engineer", "one of 10 companies in the \"On the Rise: 0\u20134 Years in Business\" category"),
    ("Web Engineer", "gold badges in Growth and Early Career from Where You Work Matters"),
    ("Software Engineer", "still studying? please apply to our Campus/New Grad opportunities"),
    ("Founding Engineer", "this role is not intended for new graduates with no experience"),
    ("Engineer", "from new graduates to domain experts"),
    ("Engineer", "This position is not open to new graduates."),
    ("Engineer", "This role isn't open to new graduates"),
    ("Engineer", "This role isn\u2019t open to new graduates"),
    ("Engineer", "Whether you're new graduates with ideas or not, apply"),
    ("Runtime Engineer", "Early Career - $120,000 - $250,000 + equity"),
    ("AI Research Engineer", "we are not currently looking for new grad folks"),
    # A year or more is a bar, not an entry statement: the judge weighs it.
    ("Software Engineer", "1+ years of experience"),
    ("Software Engineer", "10-4 years of experience"),
    # A rung in the title does not say it either.
    ("Software Engineer I", "We build payments."),
    # A student job, whatever its text says.
    ("Software Engineer Intern", "0 to 2 years of experience"),
])
def test_an_ad_that_does_not_say_so_keeps_the_judges_reading(
    tmp_path: Path, title: str, body: str
) -> None:
    tier = load_leveling(tmp_path).fields["software"]
    assert not tier.asks_for_entry(title, "We build payments.\n" + body + "\nCome join us.")


def test_an_exclusion_cancels_only_its_own_sentence(tmp_path: Path) -> None:
    """The exclusion is scoped to the marker's sentence: a `senior` elsewhere in the JD (a line
    break or a full stop away) does not cancel a clean "new grad" sentence."""
    tier = load_leveling(tmp_path).fields["software"]
    assert tier.has_entry_body_marker("You will work with senior engineers\nNew grads welcome.")
    assert tier.has_entry_body_marker("Senior engineers review code. New grads welcome.")


def test_entry_body_markers_that_are_not_a_list_raise(tmp_path: Path) -> None:
    (tmp_path / "leveling.yaml").write_text(
        "leveling_version: 1\nfields:\n  software:\n    entry_body_markers: new grad\n",
        encoding="utf-8",
    )
    with pytest.raises(LevelingError, match="entry_body_markers"):
        load_leveling(tmp_path)


def test_a_body_marker_phrase_is_read_with_its_dash_as_a_space(tmp_path: Path) -> None:
    """A phrase written with a dash in the data matches the text it names: both sides go
    through the same normalisation, so an override author need not know it exists."""
    (tmp_path / "leveling.yaml").write_text(
        "leveling_version: 1\nfields:\n  software:\n"
        "    entry_body_markers: [\"0-3 Years\"]\n    entry_body_exclusions: [Senior]\n",
        encoding="utf-8",
    )
    tier = load_leveling(tmp_path).fields["software"]
    assert tier.has_entry_body_marker("Needs 0\u20133 years of Go.")
    assert not tier.has_entry_body_marker("Needs 0-3 years of Go as a senior.")


@pytest.mark.parametrize(("title", "vetoed"), [
    ("Software Engineering Intern (New Grad)", True),
    ("Graduate Software Engineer Internship", True),
    ("Embedded Software Co-Op", True),
    ("Working Student - Software Engineer", True),
    ("Software Engineer - Internal Tools", False),
    ("Software Engineer, International Payments", False),
])
def test_an_internship_title_is_vetoed_on_whole_words(
    tmp_path: Path, title: str, vetoed: bool
) -> None:
    assert load_leveling(tmp_path).fields["software"].has_entry_veto(title) is vetoed
