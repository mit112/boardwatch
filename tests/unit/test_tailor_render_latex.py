from __future__ import annotations

import re

import pytest

from boardwatch.tailor.model import Bullet, Entry, Resume, SkillGroup
from boardwatch.tailor.render import parse_bullets
from boardwatch.tailor.render.latex import escape, unescape


def test_escape_latex_specials():
    assert escape("40% & $5 #1 a_b {x} ~ ^ c\\d") == r"40\% \& \$5 \#1 a\_b \{x\} \textasciitilde{} \textasciicircum{} c\textbackslash{}d"


def test_escape_collapses_whitespace():
    assert escape("a   b\n c") == "a b c"


def test_escape_unescape_roundtrip():
    # includes backslash/tilde/caret to exercise unescape's longest-first ordering (re-review 2 minor)
    for s in ["Cut p99 latency 40%", "C/C++ & .NET", "a_b {x} $y$ #z", "path\\to ~file ^2"]:
        assert unescape(escape(s)) == " ".join(s.split())


def test_parse_bullets_brace_depth_and_unescape():
    src = (
        r"\resumeItem{Improved startup by 40\% via caching}" "\n"
        r"\resumeItem{Nested \emph{group} stays balanced}" "\n"
        r"\section{Skills}"
    )
    assert parse_bullets(src) == [
        "Improved startup by 40% via caching",
        "Nested \\emph{group} stays balanced",
    ]


def test_parse_bullets_handles_escaped_literal_braces():
    # re-review 2 M2: the fixture MUST carry a LONE/unbalanced brace. The earlier draft used a
    # BALANCED `{ … }` pair, so deleting the load-bearing `if c == "\\": pos += 2` skip still
    # extracted correctly — the test could not fail for its own claim. With ONE `{` and no matching
    # `}`, removing the skip makes depth never return to 0 at the wrapper's close, so the extraction
    # over-runs into `\resumeItemListEnd` and the assertion goes red.
    from boardwatch.tailor.render.latex import escape
    body = escape("Config uses { only and 100% coverage")  # lone '{' -> escape() -> \{
    src = f"\\resumeItem{{{body}}}\n\\resumeItemListEnd"
    assert parse_bullets(src) == ["Config uses { only and 100% coverage"]


def _r() -> Resume:
    return Resume(
        header=["Mit Sheth", "houston · m@example.com"],
        education=["MS — NEU — 2025"],
        skill_groups=[SkillGroup(label="Languages", items=["Python", "C/C++"])],
        entries=[
            Entry(entry_id="e1", heading="ignored", kind="experience",
                  title="SWE Co-Op", dates="Jul 2024 – Feb 2025",
                  subtitle="NIO, Northeastern", location="Boston, MA",
                  bullets=[Bullet(bullet_id="b1", text="Cut startup time 40%")]),
            Entry(entry_id="e2", heading="ignored", kind="project",
                  title="Knowledge Forge", dates="Sep 2023 – Dec 2023",
                  subtitle="Python, Django",
                  bullets=[Bullet(bullet_id="b2", text="Built REST APIs on AWS")]),
        ],
    )


def test_emit_is_deterministic():
    from boardwatch.tailor.render.latex import LatexRenderer

    r = _r()
    assert LatexRenderer().emit(r) == LatexRenderer().emit(r)


def test_emit_section_order_and_macros():
    from boardwatch.tailor.render.latex import LatexRenderer

    src = LatexRenderer().emit(_r())
    assert src.index(r"\section{Skills}") < src.index(r"\section{Experience}") < src.index(r"\section{Projects}")
    assert r"\textbf{Languages}: Python, C/C++\\" in src
    assert r"\resumeSubheading" in src and "{SWE Co-Op}{Jul 2024 -- Feb 2025}" in src
    assert r"{NIO, Northeastern}{Boston, MA}" in src
    assert r"\resumeProjectHeading" in src and r"{\textbf{Knowledge Forge} $|$ \emph{Python, Django}}{Sep 2023 -- Dec 2023}" in src


def _project_resume(**entry_overrides) -> Resume:
    base = dict(
        entry_id="p1", heading="ignored", kind="project", title="Hookrail",
        subtitle="Go, PostgreSQL, Redis", dates="June 2026 -- Present",
        bullets=[Bullet(bullet_id="b1", text="Built a webhook service")],
    )
    base.update(entry_overrides)
    return Resume(
        header=["N", "e@example.com"], education=["ed"],
        skill_groups=[SkillGroup(label="L", items=["Python"])],
        entries=[Entry(**base)],
    )


def test_emit_project_heading_includes_href_when_link_present():
    from boardwatch.tailor.render.latex import LatexRenderer

    src = LatexRenderer().emit(
        _project_resume(link_url="https://github.com/mit112/hookrail", link_label="GitHub")
    )
    # URL passes through byte-intact (never escape()d); label is escaped display text; the
    # full heading composes name | tech | link, in that order.
    assert (
        r"{\textbf{Hookrail} $|$ \emph{Go, PostgreSQL, Redis} $|$ "
        r"\href{https://github.com/mit112/hookrail}{\underline{GitHub}}}{June 2026 -- Present}"
    ) in src


def test_emit_project_heading_no_link_composes_name_and_tech_only():
    from boardwatch.tailor.render.latex import LatexRenderer

    # No link fields set: exactly name | tech, no \href and no trailing ' $|$ ' — the full macro
    # call is asserted, which encodes both.
    src = LatexRenderer().emit(_project_resume())
    assert (
        r"\resumeProjectHeading{\textbf{Hookrail} $|$ \emph{Go, PostgreSQL, Redis}}"
        r"{June 2026 -- Present}"
    ) in src


def test_emit_project_heading_link_without_subtitle_has_no_empty_emph():
    from boardwatch.tailor.render.latex import LatexRenderer

    src = LatexRenderer().emit(
        _project_resume(
            title="StreakSync", subtitle=None, dates="2025",
            link_url="https://apps.apple.com/us/app/x/id6755203446", link_label="App Store",
        )
    )
    assert (
        r"{\textbf{StreakSync} $|$ "
        r"\href{https://apps.apple.com/us/app/x/id6755203446}{\underline{App Store}}}{2025}"
    ) in src
    assert r"\emph{}" not in src  # empty tech segment is dropped, not rendered blank


def test_emit_project_heading_escapes_link_label_but_not_url():
    from boardwatch.tailor.render.latex import LatexRenderer

    # The label is display text and must be LaTeX-escaped (unlike "GitHub", `R&D` actually
    # exercises escape()); the URL is emitted verbatim, so its bytes survive intact.
    src = LatexRenderer().emit(
        _project_resume(link_url="https://example.test/r-and-d", link_label="R&D Repo")
    )
    assert r"\href{https://example.test/r-and-d}{\underline{R\&D Repo}}" in src
    assert "R&D Repo" not in src  # the raw, unescaped ampersand never reaches the source


def test_emit_project_heading_url_without_label_emits_no_link_segment():
    from boardwatch.tailor.render.latex import LatexRenderer

    # A directly-constructed Entry can carry link_url without link_label (the declaration forbids
    # it, but the renderer must not emit an empty `\underline{}` and ship an invisible link): the
    # whole link segment is dropped.
    src = LatexRenderer().emit(
        _project_resume(link_url="https://example.test/x", link_label=None)
    )
    assert "https://example.test/x" not in src  # the project's own link_url is never emitted
    assert r"\underline{}" not in src  # and no empty-anchor link is produced


def test_emit_link_in_first_bullet_moves_the_link_from_the_heading_onto_the_first_bullet():
    from boardwatch.tailor.render.latex import LatexRenderer

    src = LatexRenderer().emit(
        _project_resume(
            link_url="https://example.test/r-and-d",
            link_label="R&D Repo",
            link_in_first_bullet=True,
            bullets=[
                Bullet(bullet_id="b1", text="Released 511 datasets."),
                Bullet(bullet_id="b2", text="Wrote the ingestion path"),
            ],
        )
    )
    # The heading composes name | tech ONLY — the link is no longer in it, and there is no
    # trailing ' $|$ ' where it used to sit.
    assert (
        r"\resumeProjectHeading{\textbf{Hookrail} $|$ \emph{Go, PostgreSQL, Redis}}"
        r"{June 2026 -- Present}"
    ) in src
    # Instead the link is appended to the FIRST bullet: one space, URL verbatim, label escaped.
    assert (
        r"\resumeItem{Released 511 datasets. "
        r"\href{https://example.test/r-and-d}{\underline{R\&D Repo}}}"
    ) in src
    # Only the first bullet gets it; the raw, unescaped label never reaches the source.
    assert r"\resumeItem{Wrote the ingestion path}" in src
    assert "R&D Repo" not in src


def test_emit_link_in_first_bullet_off_keeps_the_link_in_the_heading():
    from boardwatch.tailor.render.latex import LatexRenderer

    # Regression: default off ⇒ byte-for-byte the heading-link behaviour, and nothing on the bullet.
    src = LatexRenderer().emit(
        _project_resume(link_url="https://github.com/x/hookrail", link_label="GitHub")
    )
    assert (
        r"\href{https://github.com/x/hookrail}{\underline{GitHub}}}{June 2026 -- Present}"
    ) in src
    assert r"\resumeItem{Built a webhook service}" in src  # bullet unchanged, no appended link


def test_emit_escapes_bullets_and_firewall_roundtrips():
    from boardwatch.tailor.render.latex import LatexRenderer

    src = LatexRenderer().emit(_r())
    assert r"\resumeItem{Cut startup time 40\%}" in src
    assert parse_bullets(src) == ["Cut startup time 40%", "Built REST APIs on AWS"]


def test_emit_fills_sections_marker_only():
    from boardwatch.tailor.render.latex import LatexRenderer

    src = LatexRenderer().emit(_r())
    assert "%%SECTIONS_START%%" in src and "%%SECTIONS_END%%" in src  # markers preserved
    # title/summary left empty in Increment 1
    assert "Backend Software Engineer" not in src


def test_emit_heading_only_entry_does_not_crash():
    from boardwatch.tailor.render.latex import LatexRenderer

    # Blocker-2 regression: default kind="experience", title=None -> must fall back, not escape(None)
    r = Resume(header=["N", "e@example.com"], education=["ed"],
               skill_groups=[SkillGroup(label="L", items=["Python"])],
               entries=[Entry(entry_id="e1", heading="Engineer — Acme — 2020",
                              bullets=[Bullet(bullet_id="b1", text="Did a thing")])])
    src = LatexRenderer().emit(r)
    assert r"\resumeSubheading{Engineer -- Acme -- 2020}{}{}{}" in src  # one-line fallback


def test_emit_zero_bullet_entry_omits_its_item_list():
    """An entry with no bullets must render its subheading but NO \\resumeItemListStart/End pair.
    An itemize with zero \\item is a LaTeX compile error ("missing \\item"), so a bulletless entry
    inside a non-empty section — e.g. a projected project whose contribution facts are not yet
    effective — would otherwise crash the PDF. The section-level guard did not cover the per-entry
    case."""
    from boardwatch.tailor.render.latex import LatexRenderer

    r = Resume(
        header=["N", "e@example.com"],
        education=["ed"],
        skill_groups=[SkillGroup(label="L", items=["Python"])],
        entries=[
            Entry(entry_id="e1", heading="Acme", kind="experience", title="SWE", dates="2020",
                  bullets=[Bullet(bullet_id="b1", text="Did a thing")]),
            Entry(entry_id="e2", heading="SideCo", kind="experience", title="Proj", dates="2021",
                  bullets=[]),
        ],
    )
    src = LatexRenderer().emit(r)
    # The exact empty-itemize pattern that makes tectonic fail with "missing \\item".
    assert "\\resumeItemListStart\n\n\\resumeItemListEnd" not in src
    # The bulleted entry still opens its list; the bulletless one still shows its subheading.
    assert r"\resumeItem{Did a thing}" in src
    assert "{Proj}{2021}" in src


def test_emit_omits_skills_section_when_there_are_no_skill_groups():
    """A résumé with no skill groups omits the Skills section, mirroring the empty-section guard
    the experience/project/extracurricular emitters already apply. A field whose résumé carries no
    skills list (a multi-tenancy case) must not leave a stray empty "Skills" header."""
    from boardwatch.tailor.render.latex import LatexRenderer

    src = LatexRenderer().emit(_r().model_copy(update={"skill_groups": []}))
    assert r"\section{Skills}" not in src
    # present when there are groups
    assert r"\section{Skills}" in LatexRenderer().emit(_r())


def test_emit_extracurricular_section_when_present():
    from boardwatch.tailor.render.latex import LatexRenderer

    r = _r().model_copy(update={"extracurricular": ["Led the winning hackathon team (2022)."]})
    src = LatexRenderer().emit(r)
    assert r"\section{Extracurricular}" in src and "hackathon team" in src
    # absent when empty
    assert r"\section{Extracurricular}" not in LatexRenderer().emit(_r())


def test_emit_reworded_comment_is_inert(tmp_path):
    from boardwatch.tailor.render.latex import LatexRenderer

    src = LatexRenderer().emit(_r(), reworded=frozenset({"b1"}))
    assert "% reworded (Tier B)" in src
    assert parse_bullets(src) == ["Cut startup time 40%", "Built REST APIs on AWS"]  # comment inert


def test_resolve_template_prefers_config_dir(tmp_path):
    from boardwatch.tailor.render.latex import resolve_template

    (tmp_path / "resume_template.tex").write_text(
        "%%SECTIONS_START%%\n%%SECTIONS_END%%\nMY CUSTOM TEMPLATE\n")
    assert "MY CUSTOM TEMPLATE" in resolve_template(tmp_path)
    # bundled default when absent, but only for a caller that explicitly opts in (T2: a run
    # never opts in, so an absent config-dir template is a refusal, not a fallback).
    assert "%%SECTIONS_START%%" in resolve_template(
        tmp_path / "nonexistent", allow_bundled_default=True
    )


def test_resolve_template_run_mode_refuses_missing_config_template(tmp_path):
    """T2: a RUN never passes `allow_bundled_default`, so an absent
    `{config_dir}/resume_template.tex` (e.g. a machine reset that deleted exactly that file) must
    be a typed refusal naming the missing path — never a silent fallback to the bundled template,
    whose header/education are placeholder identity ("Your Name", "you@example.com", ...)."""
    from boardwatch.tailor.render.latex import TemplateArtifactError, resolve_template

    missing = tmp_path / "resume_template.tex"
    with pytest.raises(TemplateArtifactError) as excinfo:
        resolve_template(tmp_path)
    assert str(missing) in str(excinfo.value)


def test_validate_template_rejects_bundled_placeholder_phrase(tmp_path):
    """A config-dir template that is a verbatim, never-edited copy of the bundled default still
    carries "Your Name" / "you@example.com" / etc — the existing TODO/FIXME/lorem/ipsum/XXX/
    `<placeholder>` catalog does not catch these, so a copied-but-unedited template would
    otherwise pass validation and render placeholder identity into a delivered résumé."""
    from importlib.resources import files

    from boardwatch.tailor.render.latex import TemplateArtifactError, resolve_template

    bundled = (
        files("boardwatch.tailor.render.templates")
        .joinpath("resume_base.tex")
        .read_text(encoding="utf-8")
    )
    (tmp_path / "resume_template.tex").write_text(bundled, encoding="utf-8")
    with pytest.raises(TemplateArtifactError):
        resolve_template(tmp_path)


def test_resolve_template_refuses_a_template_saved_with_crlf_and_a_locale_encoding(tmp_path):
    """A Windows editor (or a locale-encoding copy) can leave `resume_template.tex` as CRLF
    bytes that are not valid UTF-8: the bundled template's em dashes in cp1252. It is refused
    as the typed `TemplateArtifactError` every caller already routes, not an uncaught
    `UnicodeDecodeError` that escapes `resolve_template`'s callers."""
    from boardwatch.tailor.render.latex import TemplateArtifactError, resolve_template

    text = resolve_template(None)
    (tmp_path / "resume_template.tex").write_bytes(
        text.replace("\n", "\r\n").encode("cp1252")
    )
    with pytest.raises(TemplateArtifactError, match="not saved as UTF-8"):
        resolve_template(tmp_path)


def test_resolve_template_refuses_an_edited_template_that_is_not_utf8(tmp_path):
    """An EDITED template in a locale encoding is refused too, never loaded with replacement
    characters: "José" saved as cp1252 would otherwise render as "Jos\ufffd" on every résumé."""
    from boardwatch.tailor.render.latex import TemplateArtifactError, resolve_template

    text = resolve_template(None).replace("Your Name", "José Núñez")
    (tmp_path / "resume_template.tex").write_bytes(text.encode("cp1252"))
    with pytest.raises(TemplateArtifactError, match="not saved as UTF-8"):
        resolve_template(tmp_path)


def test_placeholder_refusal_names_every_phrase_and_the_marker_at_once(tmp_path):
    """T268: one refusal lists everything left to edit, so a newcomer does not rerun once per
    phrase. The unedited starter carries all eight catalog phrases and the marker line."""
    from boardwatch.tailor.render.latex import TemplateArtifactError, resolve_template

    (tmp_path / "resume_template.tex").write_text(resolve_template(None), encoding="utf-8")
    with pytest.raises(TemplateArtifactError) as excinfo:
        resolve_template(tmp_path)
    message = str(excinfo.value)
    for phrase in (
        "Your Name", "you@example.com", "555 555 5555", "Example University", "Example Field",
        "Your City, ST", "linkedin.com/in/[username]", "Course One",
    ):
        assert repr(phrase) in message, phrase
    assert "BOARDWATCH-STARTER-TEMPLATE marker line" in message


@pytest.mark.parametrize(
    "phrase", ["Your City, ST", "linkedin.com/in/[username]", "Course One"]
)
def test_each_added_starter_phrase_is_refused_on_its_own(tmp_path, phrase):
    """A copy seeded before the marker existed carries no marker line, so the sample values no
    real résumé holds are still caught by content."""
    from boardwatch.tailor.render.latex import TemplateArtifactError, resolve_template
    from tests.conftest import TEST_RESUME_TEMPLATE

    (tmp_path / "resume_template.tex").write_text(
        TEST_RESUME_TEMPLATE.replace("\\end{document}", phrase + "\n\\end{document}"),
        encoding="utf-8",
    )
    with pytest.raises(TemplateArtifactError, match=re.escape(repr(phrase))):
        resolve_template(tmp_path)


def test_the_marker_line_alone_is_refused_and_sample_like_real_values_are_not(tmp_path):
    """The marker covers the sample block the phrase catalog deliberately does not match:
    "GPA: 3.5/4", the dates and the github link could be a real owner's own text, so a template
    that still carries them but has had its marker deleted must load."""
    from boardwatch.tailor.render.latex import TemplateArtifactError, resolve_template
    from tests.conftest import TEST_RESUME_TEMPLATE

    assert "GPA: 3.5/4" in TEST_RESUME_TEMPLATE
    assert "github.com/example" in TEST_RESUME_TEMPLATE
    (tmp_path / "resume_template.tex").write_text(TEST_RESUME_TEMPLATE, encoding="utf-8")
    assert "GPA: 3.5/4" in resolve_template(tmp_path)

    marked = TEST_RESUME_TEMPLATE.replace(
        "\\begin{center}", "% BOARDWATCH-STARTER-TEMPLATE -- delete me\n\\begin{center}", 1
    )
    (tmp_path / "resume_template.tex").write_text(marked, encoding="utf-8")
    with pytest.raises(TemplateArtifactError, match="BOARDWATCH-STARTER-TEMPLATE"):
        resolve_template(tmp_path)


def test_the_owner_name_must_be_printed_by_the_template():
    """T268: the file name and /Info Author come from the owner's files while the page prints
    the template's header, so a name the template never prints is refused with a typed subclass
    every `TemplateArtifactError` handler already routes."""
    from boardwatch.tailor.render.latex import (
        TemplateArtifactError,
        TemplateOwnerMismatchError,
        require_owner_printed,
    )

    template = "\\textbf{\\Huge \\scshape Pat   Example} \\\\ \\small Jo\\_Ann Ltd\n"
    require_owner_printed(template, "Pat Example")
    require_owner_printed(template, "pat example")  # case never refuses
    require_owner_printed(template, "Pat\nExample")  # nor does whitespace
    require_owner_printed(template, "Jo_Ann")  # the name as LaTeX-escaped in the template
    with pytest.raises(TemplateOwnerMismatchError) as excinfo:
        require_owner_printed(template, "Ada Lovelace")
    assert isinstance(excinfo.value, TemplateArtifactError)
    assert "'Ada Lovelace'" in str(excinfo.value)


@pytest.mark.parametrize(
    ("printed", "owner"),
    [
        # A name split across styling macros, so no raw span of the source holds it.
        ("\\textbf{\\Huge Pat} \\textit{Example} \\\\ pat@example.com", "Pat Example"),
        # Accent macros, symbol and braced-letter forms, against the name as the owner types it.
        ("\\scshape Jos\\'e Mu\\~noz", "José Muñoz"),
        ("\\scshape Fran\\c{c}ois Lef\\`{e}vre", "François Lefèvre"),
        # LaTeX-escaped specials, and a name typed with the accents already in UTF-8.
        ("\\textbf{AT\\&T Jo\\_Ann}", "AT&T Jo_Ann"),
        ("\\textbf{José Muñoz}", "Jose Munoz"),
        # An uppercased, re-spaced header (the template styles it, the owner types it plain).
        ("\\textbf{PAT\n   EXAMPLE}", "Pat Example"),
    ],
)
def test_the_owner_name_matches_what_the_page_prints_not_the_latex_source(printed, owner):
    """T268: Codex found the source-substring match refused a name written with accent macros
    or split across styling macros, and `runner.py` treats that refusal as fatal for the whole
    tailor stage. The name is compared with what the page prints."""
    from boardwatch.tailor.render.latex import require_owner_printed

    require_owner_printed(printed, owner)


def test_a_name_inside_a_latex_comment_is_not_printed():
    """T268: the page does not print a `%` comment, so a name that appears only there leaves the
    header printing someone else. An escaped `\\%` starts no comment."""
    from boardwatch.tailor.render.latex import TemplateOwnerMismatchError, require_owner_printed

    template = "% Pat Example (old header)\n\\textbf{Grace Hopper} 100\\% remote\n"
    with pytest.raises(TemplateOwnerMismatchError):
        require_owner_printed(template, "Pat Example")
    require_owner_printed(template, "Grace Hopper")
    require_owner_printed(template, "Hopper 100% remote")  # text after an escaped percent
    with pytest.raises(TemplateOwnerMismatchError):
        require_owner_printed("\\textbf{Pat} % Example\n", "Pat Example")


def test_resolve_template_bundled_default_is_not_refused_by_the_phrase_catalog(tmp_path):
    """The bundled default's own header/education literally ARE "Your Name" / "Example
    University" / etc, so the phrase catalog must not fire when the caller has explicitly asked
    for the bundled default (tests/examples), only when a config-dir file still carries them."""
    from boardwatch.tailor.render.latex import resolve_template

    assert "Your Name" in resolve_template(None)
    assert "Your Name" in resolve_template(tmp_path, allow_bundled_default=True)


def test_validate_template_rejects_leftover_artifact(tmp_path):
    from boardwatch.tailor.render.latex import TemplateArtifactError, resolve_template

    (tmp_path / "resume_template.tex").write_text(
        "%%SECTIONS_START%%\n%%SECTIONS_END%%\n<placeholder>\n")
    with pytest.raises(TemplateArtifactError):
        resolve_template(tmp_path)


def test_validate_template_rejects_leftover_todo_word(tmp_path):
    from boardwatch.tailor.render.latex import TemplateArtifactError, resolve_template

    (tmp_path / "resume_template.tex").write_text(
        "%%SECTIONS_START%%\n%%SECTIONS_END%%\n% TODO fill in real content\n")
    with pytest.raises(TemplateArtifactError):
        resolve_template(tmp_path)


def test_validate_template_rejects_unrecognized_marker(tmp_path):
    from boardwatch.tailor.render.latex import TemplateArtifactError, resolve_template

    (tmp_path / "resume_template.tex").write_text(
        "%%SECTIONS_START%%\n%%SECTIONS_END%%\n%%BOGUS_START%%\n%%BOGUS_END%%\n")
    with pytest.raises(TemplateArtifactError):
        resolve_template(tmp_path)


def test_validate_template_rejects_missing_sections_markers(tmp_path):
    from boardwatch.tailor.render.latex import TemplateArtifactError, resolve_template

    (tmp_path / "resume_template.tex").write_text("NO MARKERS HERE AT ALL\n")
    with pytest.raises(TemplateArtifactError):
        resolve_template(tmp_path)


def test_emit_renders_escaped_title_when_template_has_the_pair():
    from boardwatch.tailor.render.latex import LatexRenderer

    r = _r().model_copy(update={"title": "iOS & Backend Engineer"})
    src = LatexRenderer().emit(r)  # bundled template carries the TITLE pair
    assert r"iOS \& Backend Engineer" in src  # escaped title present
    # no stray marker survives, regardless of whether a title was injected
    assert "%%TITLE_START%%" not in src and "%%TITLE_END%%" not in src


def test_emit_title_none_renders_no_title_line_and_no_stray_marker():
    from boardwatch.tailor.render.latex import LatexRenderer

    src = LatexRenderer().emit(_r())  # _r() has title=None
    assert "%%TITLE_START%%" not in src and "%%TITLE_END%%" not in src
    # sections markers still survive untouched
    assert "%%SECTIONS_START%%" in src and "%%SECTIONS_END%%" in src


def test_emit_degrades_when_template_lacks_the_title_pair(tmp_path):
    from boardwatch.tailor.render.latex import LatexRenderer

    (tmp_path / "resume_template.tex").write_text(
        "HEADER ONLY\n%%SECTIONS_START%%\n%%SECTIONS_END%%\n"
    )
    r = _r().model_copy(update={"title": "iOS Engineer"})
    src = LatexRenderer(config_dir=tmp_path).emit(r)  # no crash even though title is set
    assert "iOS Engineer" not in src  # nowhere to put it; degrade silently
    assert "%%TITLE" not in src


def test_to_pdf_writes_tex_and_deletes_stale_pdf(tmp_path):
    from boardwatch.tailor.render.latex import LatexRenderer
    from boardwatch.tailor.render.outcome import CompileOutcome, CompileReason

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    stale_pdf = out_dir / "acme.pdf"
    stale_pdf.write_text("stale")

    captured: dict[str, object] = {}

    def fake_runner(tex_path, pdf_path):
        captured["tex_path"] = tex_path
        captured["pdf_path"] = pdf_path
        captured["pdf_existed"] = pdf_path.exists()
        return CompileOutcome(reason=CompileReason.OK, pdf_path=pdf_path, page_count=1, log="")

    outcome = LatexRenderer().to_pdf("SOURCE", out_dir, "acme", fake_runner)

    assert outcome.reason is CompileReason.OK
    assert (out_dir / "acme.tex").read_text() == "SOURCE"
    assert captured["tex_path"] == out_dir / "acme.tex"
    assert captured["pdf_path"] == out_dir / "acme.pdf"
    assert captured["pdf_existed"] is False  # stale pdf deleted before the runner ran


# --- PDF /Info metadata ------------------------------------------------------------------


def test_emit_puts_the_pdf_metadata_in_the_preamble_with_latex_specials_escaped():
    """The block is injected here rather than written into the bundled template, so that a
    user's own `{config_dir}/resume_template.tex` gets it too instead of shadowing it — and it
    lands in the PREAMBLE, where hyperref's documentation puts the PDF-info keys. Measured, the
    escaping is the load-bearing half: an unescaped `&`/`%`/`_` inside `\\hypersetup` fails the
    tectonic compile outright, which would cost the lead its résumé."""
    from boardwatch.tailor.render.latex import LatexRenderer

    src = LatexRenderer(
        pdf_title="Ada Lovelace - Backend Engineer - Procter & Gamble_Labs 100%",
        pdf_author="Ada Lovelace",
    ).emit(_r())

    assert (
        r"\hypersetup{pdftitle={Ada Lovelace - Backend Engineer - "
        r"Procter \& Gamble\_Labs 100\%},pdfauthor={Ada Lovelace}}"
    ) in src
    body = src.index("\\begin{document}")
    assert src.index("\\hypersetup{pdftitle=") < body, "the block landed after the preamble"
    # A template that never loads hyperref must lose the metadata, not fail to compile: a
    # failed compile costs the owner the lead.
    assert src.index("\\providecommand{\\hypersetup}[1]{}") < src.index("\\hypersetup{pdftitle=")


def test_emit_omits_the_metadata_block_entirely_when_none_is_supplied():
    from boardwatch.tailor.render.latex import LatexRenderer

    src = LatexRenderer().emit(_r())
    assert "hypersetup" not in src
    assert "providecommand" not in src


def test_emit_injects_the_metadata_into_a_users_own_template_too(tmp_path):
    """The shadowing question, pinned: the fix must reach a config-dir template."""
    from boardwatch.tailor.render.latex import LatexRenderer

    (tmp_path / "resume_template.tex").write_text(
        "\\documentclass{article}\n"
        "\\usepackage[hidelinks]{hyperref}\n"
        "\\begin{document}\nMY CUSTOM TEMPLATE\n"
        "%%SECTIONS_START%%\n%%SECTIONS_END%%\n\\end{document}\n"
    )
    src = LatexRenderer(tmp_path, pdf_title="T", pdf_author="A").emit(_r())
    assert "MY CUSTOM TEMPLATE" in src
    assert r"\hypersetup{pdftitle={T},pdfauthor={A}}" in src
    assert src.index("\\hypersetup{pdftitle=") < src.index("\\begin{document}")
