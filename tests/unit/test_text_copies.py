"""D-802: `store/lane_twins.title_words` and `text_copies`, a lane copy joined to a posting by its
own text whatever employer name each carries. Every name is made up.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert
from sqlalchemy.engine import Engine

from boardwatch.core.near_duplicate import PostingEvidence
from boardwatch.store import lane_twins
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.lane_twins import proven_different, text_copies, title_words
from boardwatch.store.posting_blobs import insert_posting, update_posting
from boardwatch.store.tables import companies, jobs

NOW = datetime(2026, 11, 10, 12, 0, 0)


def _words(n: int, prefix: str = "w") -> str:
    """`n` distinct words, so `n - 4` distinct five-word runs."""
    return " ".join(f"{prefix}{i}" for i in range(n))


# 100 five-word runs. Its first 94 words share 90 of them (90%), its first 93 share 89 (89%).
BODY = _words(104)


def test_a_title_written_in_another_order_is_one_title() -> None:
    assert title_words("New Grad 2027: Software Engineer, Full Stack") == title_words(
        "Software Engineer, Full Stack - New College Grad 2027"
    )


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Software Engineer I", "Software Engineer II"),
        ("Software Engineer, Payments", "Software Engineer, Risk"),
    ],
)
def test_a_level_or_a_team_makes_another_title(a: str, b: str) -> None:
    assert title_words(a) != title_words(b)


def test_a_title_of_audience_words_only_says_nothing() -> None:
    assert title_words("New College Graduate 2027 - Early Career (Remote)") == frozenset()


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path / "data")
    ensure_schema(eng)
    return eng


def _add(
    engine: Engine,
    name: str,
    *,
    body: str = BODY,
    title: str = "Software Engineer",
    locations: list[str] | None = None,
    provider: str = "linkedin",
    number: str | None = None,
) -> int:
    """`provider` a registry name makes an employer's own board; `number` is the posting's own id."""
    with engine.begin() as conn:
        company = int(conn.execute(insert(companies).values(
            name=name, provider=provider, slug=name.lower().replace(" ", "-"),
            source="user", watched=False,
        )).inserted_primary_key[0])
        job = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
        return int(insert_posting(conn,
            company_id=company, job_id=job, provider_posting_id=number or name,
            title=title, normalized_title=title.lower(),
            url=f"https://jobs.example.com/{number or company}",
            locations_json=["Austin, TX"] if locations is None else locations,
            remote_policy="unknown", first_seen_at=NOW, last_seen_at=NOW, status="open",
            consecutive_missing=0, content_hash=f"hash-{name}", body_text=body,
        ))


def _copies(engine: Engine, lane: int, *holders: int) -> tuple[int, ...]:
    with engine.connect() as conn:
        return text_copies(conn, [lane], holders).get(lane, ())


def test_the_employers_name_is_not_compared(engine: Engine) -> None:
    lane = _add(engine, "Harbor Mutual | HM")
    holder = _add(engine, "Quill Insurance")
    assert _copies(engine, lane, holder) == (holder,)


@pytest.mark.parametrize(("kept_words", "copy"), [(94, True), (93, False)], ids=["90%", "89%"])
def test_ninety_percent_of_the_text_must_be_shared(
    engine: Engine, kept_words: int, copy: bool
) -> None:
    lane = _add(engine, "Acme")
    holder = _add(engine, "Bolt", body=_words(kept_words))
    assert _copies(engine, lane, holder) == ((holder,) if copy else ())


@pytest.mark.parametrize(("words", "copy"), [(64, True), (63, False)], ids=["60-runs", "59-runs"])
def test_a_short_text_is_no_evidence_even_when_identical(
    engine: Engine, words: int, copy: bool
) -> None:
    lane = _add(engine, "Acme", body=_words(words))
    holder = _add(engine, "Bolt", body=_words(words))
    assert _copies(engine, lane, holder) == ((holder,) if copy else ())


def test_an_empty_text_is_a_copy_of_nothing(engine: Engine) -> None:
    lane = _add(engine, "Acme", body="")
    holder = _add(engine, "Bolt", body="")
    assert _copies(engine, lane, holder) == ()


@pytest.mark.parametrize(
    ("lane_at", "holder_at"),
    [
        (["Austin, TX"], ["Austin, Texas, United States"]),
        (["Austin, TX"], []),
        ([], ["Austin, TX"]),
        (["Austin, TX"], ["United States"]),
        (["Remote"], ["Austin, TX"]),
        (["Denver, CO", "Austin, TX"], ["Austin, TX"]),
        (["Austin, TX"], ["US,TX,Austin"]),
        (["Texas, United States"], ["Austin, TX"]),
    ],
)
def test_places_that_can_be_the_same(
    engine: Engine, lane_at: list[str], holder_at: list[str]
) -> None:
    lane = _add(engine, "Acme", locations=lane_at)
    holder = _add(engine, "Bolt", locations=holder_at)
    assert _copies(engine, lane, holder) == (holder,)


@pytest.mark.parametrize(
    ("lane_at", "holder_at"),
    [
        (["Austin, TX"], ["Denver, CO"]),
        (["Columbus, OH"], ["Columbus, GA"]),
        # A board's "country,state,city" spelling names a city too.
        (["Denver, CO"], ["US,TX,Austin"]),
        (["Texas, United States"], ["Denver, CO"]),
    ],
)
def test_another_city_is_another_job(
    engine: Engine, lane_at: list[str], holder_at: list[str]
) -> None:
    lane = _add(engine, "Acme", locations=lane_at)
    holder = _add(engine, "Bolt", locations=holder_at)
    assert _copies(engine, lane, holder) == ()


def test_other_title_words_are_another_job(engine: Engine) -> None:
    lane = _add(engine, "Acme", title="Software Engineer, Payments")
    holder = _add(engine, "Bolt", title="Software Engineer, Risk")
    assert _copies(engine, lane, holder) == ()


@pytest.mark.parametrize(
    ("holder_says", "copy"),
    [
        ("Pay: $150,000 to $180,000.", True),
        ("Pay: $95,000 to $120,000.", False),
    ],
    ids=["same-pay", "disjoint-pay"],
)
def test_disjoint_pay_ranges_are_two_openings(
    engine: Engine, holder_says: str, copy: bool
) -> None:
    long = _words(400)
    lane = _add(engine, "Acme", body=f"{long} Pay: $150,000 to $180,000.")
    holder = _add(engine, "Bolt", body=f"{long} {holder_says}")
    assert _copies(engine, lane, holder) == ((holder,) if copy else ())


def test_the_closest_text_comes_first_then_the_lower_id(engine: Engine) -> None:
    lane = _add(engine, "Acme")
    near = _add(engine, "Bolt", body=_words(99))
    exact = _add(engine, "Cobalt")
    exact_later = _add(engine, "Dune")
    assert near < exact < exact_later
    assert _copies(engine, lane, exact_later, near, exact) == (exact, exact_later, near)


def test_a_posting_is_not_its_own_copy(engine: Engine) -> None:
    lane = _add(engine, "Acme")
    assert _copies(engine, lane, lane) == ()


# T261: one ad as an employer's board writes it, and as an aggregator writes it in markdown.
_PARTS = (
    "About the role",
    "We build the billing service that our customers use every day to pay their invoices on time",
    "You join the {team} and ship changes to production every week with a senior mentor",
    "What you need",
    "A degree in computer science or a related field and {years} years of experience",
    "Clear written communication and a habit of testing your own work before review",
    "Experience with Python SQL and cloud services is helpful but it is not required",
    "What we offer",
    "The base salary range is {pay} with health cover a retirement plan and paid leave",
)


def _ad(*, team: str = "payments platform group", years: str = "2+",
        pay: str = "$120,000 - $140,000", extra: str = "") -> str:
    head, *rest = (part.format(team=team, years=years, pay=pay) for part in _PARTS)
    return "\n".join([head, *rest, extra])


def _marked(plain: str) -> str:
    """The same words with the marks a markdown body carries."""
    lines = plain.replace("-", "\\-").replace("+", "\\+").splitlines()
    marks = ("## {}", "* {}", "- **{}**", "• {}")
    return "\n".join(marks[i % len(marks)].format(line) for i, line in enumerate(lines))


@pytest.mark.parametrize(
    ("lane_name", "holder_name", "lane_at", "holder_at"),
    [
        ("HPE", "Hewlett Packard Enterprise | HPE", ["San Jose"], ["San Jose, CA"]),
        ("Hewlett Packard Enterprise | HPE", "HPE", ["San Jose, CA"], ["San Jose"]),
    ],
)
def test_markdown_marks_do_not_make_another_text(
    engine: Engine, lane_name: str, holder_name: str, lane_at: list[str], holder_at: list[str]
) -> None:
    lane = _add(engine, lane_name, body=_marked(_ad()), locations=lane_at)
    holder = _add(engine, holder_name, body=_ad(), locations=holder_at)
    assert _copies(engine, lane, holder) == (holder,)


def test_a_marked_copy_in_another_city_stays_a_second_job(engine: Engine) -> None:
    lane = _add(engine, "Acme", body=_marked(_ad()), locations=["San Jose, CA"])
    holder = _add(engine, "Bolt", body=_ad(), locations=["Austin, TX"])
    assert _copies(engine, lane, holder) == ()


@pytest.mark.parametrize(
    "other",
    [
        {"team": "fraud detection group"},
        {"years": "6+"},
        {"pay": "$170,000 - $195,000"},
    ],
    ids=["team", "years", "salary"],
)
def test_one_real_requirement_apart_is_two_jobs(engine: Engine, other: dict[str, str]) -> None:
    lane = _add(engine, "Acme", body=_marked(_ad(**other)))
    holder = _add(engine, "Acme Corp", body=_ad())
    assert _copies(engine, lane, holder) == ()


@pytest.mark.parametrize(
    ("field", "value"),
    [("years", "6+"), ("pay", "$170,000 - $195,000")],
)
def test_a_long_marked_ad_with_another_bar_or_pay_is_two_jobs(
    engine: Engine, field: str, value: str
) -> None:
    """Long enough that the text is over 90% the same: only the years or the pay can say."""
    tail = _words(400)
    lane = _add(engine, "Acme", body=_marked(_ad(extra=tail, **{field: value})))
    holder = _add(engine, "Bolt", body=_ad(extra=tail))
    assert _copies(engine, lane, holder) == ()


def test_a_non_english_ad_matches_its_own_marked_copy(engine: Engine) -> None:
    plain = " ".join(
        f"Разработка платёжных сервисов и поддержка клиентов каждый день номер {i}"
        for i in range(20)
    )
    lane = _add(engine, "Acme", body="## " + plain.replace("клиентов", "**клиентов**"))
    holder = _add(engine, "Bolt", body=plain)
    assert _copies(engine, lane, holder) == (holder,)


def test_a_text_of_marks_only_is_a_copy_of_nothing(engine: Engine) -> None:
    marks = " ".join(["**", "\\-", "#", "•"] * 40)
    lane = _add(engine, "Acme", body=marks)
    holder = _add(engine, "Bolt", body=marks)
    assert _copies(engine, lane, holder) == ()


# T261: two proofs that near-identical texts are two openings. Only a proof: silence joins.
_LONG = _words(400)


def _pair(
    engine: Engine, lane_says: str, board_says: str, *, tag: str = "", **board: str
) -> tuple[int, int]:
    lane = _add(engine, f"Acme{tag}", body=f"{_LONG} {lane_says}", number=f"4471127458{tag}")
    holder = _add(engine, f"Bolt{tag}", body=f"{_LONG} {board_says}", **board)
    return lane, holder


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("a Master's degree", "a Bachelor's degree"),
        ("a master\u2019s degree", "a bachelor\u2019s degree"),
        ("B.S. in Computer Science", "M.S. in Computer Science"),
        ("a BS/MS in Computer Science", "a PhD in Computer Science"),
        ("a **Master\\'s** degree", "a Ph.D."),
        ("a Doctorate", "Bachelors or Masters"),
    ],
)
def test_degrees_with_none_shared_are_two_openings(engine: Engine, a: str, b: str) -> None:
    lane, holder = _pair(engine, f"You have {a}.", f"You have {b}.")
    assert _copies(engine, lane, holder) == ()


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("BS or MS in Computer Science", "MS in Computer Science"),
        ("a Bachelor's or Master's degree", "a BS degree"),
        ("a Master's degree", "a degree"),
        ("work with MS Office daily", "a Bachelor's degree"),
    ],
    ids=["BS-or-MS", "either", "one-side-silent", "MS-Office"],
)
def test_a_shared_or_missing_degree_proves_nothing(engine: Engine, a: str, b: str) -> None:
    lane, holder = _pair(engine, f"You have {a}.", f"You have {b}.")
    assert _copies(engine, lane, holder) == (holder,)


@pytest.mark.parametrize(
    ("number", "copy"), [("10575843", False), ("10505107", True)], ids=["other-job", "this-job"]
)
def test_a_stated_job_number_against_the_boards_own(
    engine: Engine, number: str, copy: bool
) -> None:
    lane, holder = _pair(engine, "Job ID: A10505107", "", provider="amazon", number=number)
    assert _copies(engine, lane, holder) == (() if copy is False else (holder,))


@pytest.mark.parametrize(
    "label",
    [
        "Requisition ID", "Req #", "Req ID:", "Job number", "Reference number",
        "**Job Code** :", "Job Requisition \\#",
    ],
)
def test_two_stated_numbers_with_none_shared_are_two_openings(engine: Engine, label: str) -> None:
    lane, holder = _pair(engine, f"{label} R-266836", f"{label} R-266999")
    assert _copies(engine, lane, holder) == ()


@pytest.mark.parametrize(
    ("lane_says", "board_says"),
    [
        ("Job ID: 266836", "Job ID: 266836"),
        ("Job ID: 266836", ""),
        ("", "Job ID: 266836"),
        ("Job ID: 1234", "Job ID: 5678"),
    ],
    ids=["shared", "lane-only", "board-text-only-on-a-lane", "four-digits"],
)
def test_a_number_on_one_side_or_shared_proves_nothing(
    engine: Engine, lane_says: str, board_says: str
) -> None:
    lane, holder = _pair(engine, lane_says, board_says)
    assert _copies(engine, lane, holder) == (holder,)


def test_a_lanes_own_number_alone_separates_nothing(engine: Engine) -> None:
    lane, holder = _pair(engine, "", "", provider="amazon", number="10575843")
    assert _copies(engine, lane, holder) == (holder,)
    other_lane, other = _pair(engine, "Job ID: 266836", "", tag="2", number="999999999")
    assert _copies(engine, other_lane, other) == (other,)


@pytest.mark.parametrize(
    "own", ["7a8f3e6c-d576-41af-a81e-123456789012", "pst_d6f0a2f38c48f77498837dc3"]
)
def test_an_opaque_board_id_is_no_job_number(engine: Engine, own: str) -> None:
    lane, holder = _pair(engine, "Job ID: 266836", "", provider="ashby", number=own)
    assert _copies(engine, lane, holder) == (holder,)


def test_one_text_under_two_ids_of_an_employers_board_is_one_job() -> None:
    """D-757, held by the rule itself: a posting on a board always has an id, so two always differ.
    A lane copy that states another number is still another opening."""
    def posting(board_id: str | None, body: str = _LONG) -> PostingEvidence:
        return PostingEvidence(
            posting_id=1, url=None, body_text=body, salary_min=None, salary_max=None,
            salary_currency=None, salary_period=None, board_id=board_id,
        )

    assert not proven_different(posting("10530257"), posting("10567489"))
    assert proven_different(posting(None, f"{_LONG} Job ID: 10530257"), posting("10567489"))


# T567: two long texts that share less than half of the shorter one are two openings.


def _runs(text: str) -> set[tuple[str, ...]]:
    """The five-word runs of a text of plain words, counted apart from the code under test."""
    words = text.split()
    return {tuple(words[i : i + 5]) for i in range(len(words) - 4)}


def _ev(body: str, url: str | None = None) -> PostingEvidence:
    return PostingEvidence(
        posting_id=1, url=url, body_text=body, salary_min=None, salary_max=None,
        salary_currency=None, salary_period=None,
    )


def _proven(a: PostingEvidence, b: PostingEvidence) -> bool:
    answer = proven_different(a, b)
    assert proven_different(b, a) is answer
    return answer


@pytest.mark.parametrize(
    ("shared_words", "shared_runs", "proof"),
    [(204, 200, False), (203, 199, True)],
    ids=["exactly-half", "just-under-half"],
)
def test_less_than_half_of_the_text_must_be_shared(
    shared_words: int, shared_runs: int, proof: bool
) -> None:
    ours = _words(404)
    theirs = f"{_words(shared_words)} {_words(404 - shared_words, 'x')}"
    assert (len(_runs(ours)), len(_runs(theirs))) == (400, 400)
    assert len(_runs(ours) & _runs(theirs)) == shared_runs
    assert _proven(_ev(ours), _ev(theirs)) is proof


def _cycle(period: int) -> str:
    """800 words that repeat every `period`, so `period` distinct five-word runs."""
    return " ".join(f"c{i % period}" for i in range(800))


@pytest.mark.parametrize(
    ("ours", "runs", "proof"),
    [
        (_words(403), 399, False),
        (_words(404), 400, True),
        (_cycle(399), 399, False),
        (_cycle(400), 400, True),
    ],
    ids=["399", "400", "399-of-800-words", "400-of-800-words"],
)
def test_each_text_needs_four_hundred_distinct_runs(ours: str, runs: int, proof: bool) -> None:
    theirs = _words(404, "x")
    assert (len(_runs(ours)), len(_runs(theirs))) == (runs, 400)
    assert not _runs(ours) & _runs(theirs)
    assert _proven(_ev(ours), _ev(theirs)) is proof


def test_a_long_text_that_holds_the_whole_of_a_shorter_one_is_no_proof() -> None:
    short, long = _words(404), f"{_words(404)} {_words(800, 'x')}"
    assert (len(_runs(short)), len(_runs(long)), len(_runs(short) & _runs(long))) == (400, 1200, 400)
    assert not _proven(_ev(short), _ev(long))


def test_the_marks_of_a_markdown_body_are_not_another_text() -> None:
    marked = " ".join(f"**w{i}**\\-" for i in range(404))
    assert not _proven(_ev(marked), _ev(_words(404)))


@pytest.mark.parametrize(
    ("page", "proof"),
    [
        ("", True),
        ("APPLY WITH AUTOFILL H1B Sponsor Likely", False),
    ],
    ids=["own-text", "an-aggregators-page"],
)
def test_different_words_prove_nothing_where_a_page_restates_the_ad(
    page: str, proof: bool
) -> None:
    """The text decides and not the link: the page was also stored under the employer's own URL."""
    theirs = _ev(_words(404, "x"), "https://jobs.example.com/2")
    assert _proven(_ev(f"{_words(404)} {page}", "https://jobs.example.com/1"), theirs) is proof


def test_the_words_counted_are_the_words_of_the_runs() -> None:
    """202 hyphenated tokens are 404 words, so 400 runs."""
    ours = " ".join(f"w{i}-w{i + 1}" for i in range(0, 404, 2))
    assert (len(ours.split()), len(_runs(ours.replace("-", " ")))) == (202, 400)
    assert _proven(_ev(ours), _ev(_words(404, "x")))


# T576: what a comparison said is remembered, by all it reads of the two ads.


@pytest.fixture()
def compared(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Nothing remembered yet, and one entry per call of the two costly reads."""
    calls: list[str] = []

    def counting(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any) -> Any:
            calls.append(name)
            return real(*args)

        return call

    for name in ("proven_different", "_word_runs"):
        monkeypatch.setattr(lane_twins, name, counting(name, getattr(lane_twins, name)))
    lane_twins._COMPARED.clear()
    yield calls
    lane_twins._COMPARED.clear()


def test_the_same_rows_are_compared_once(engine: Engine, compared: list[str]) -> None:
    """One pair is a copy and one is not: a "no" is remembered too."""
    lane = _add(engine, "Acme")
    copy = _add(engine, "Bolt")
    unlike = _add(engine, "Cobalt", body=_words(93))
    assert _copies(engine, lane, copy, unlike) == (copy,)
    assert set(compared) == {"proven_different", "_word_runs"}
    compared.clear()
    assert _copies(engine, lane, copy, unlike) == (copy,)
    assert compared == []


@pytest.mark.parametrize("changed", ["lane", "holder"])
def test_an_ad_whose_text_changed_is_compared_again(
    engine: Engine, compared: list[str], changed: str
) -> None:
    """A kept answer would hide a live job. Same length and same first half as before."""
    ids = {"lane": _add(engine, "Acme"), "holder": _add(engine, "Bolt")}
    assert _copies(engine, ids["lane"], ids["holder"]) == (ids["holder"],)
    with engine.begin() as conn:
        update_posting(conn, ids[changed], {"body_text": f"{_words(50)} {_words(54, 'z')}"})
    assert _copies(engine, ids["lane"], ids["holder"]) == ()


@pytest.mark.parametrize(
    ("number", "url", "change"),
    [
        ("10505107", "careers", {"provider_posting_id": "10575843"}),
        (
            "7a8f3e6c-d576-41af-a81e-123456789012",
            "10505107",
            {"url": "https://jobs.example.com/10575843"},
        ),
    ],
    ids=["board-id", "url"],
)
def test_a_new_number_on_the_employers_board_is_compared_again(
    engine: Engine, compared: list[str], number: str, url: str, change: dict[str, str]
) -> None:
    """No text changes: only a column `proven_different` reads the board's own number from."""
    lane, holder = _pair(engine, "Job ID: A10505107", "", provider="amazon", number=number)
    with engine.begin() as conn:
        update_posting(conn, holder, {"url": f"https://jobs.example.com/{url}"})
    assert _copies(engine, lane, holder) == (holder,)
    with engine.begin() as conn:
        update_posting(conn, holder, change)
    assert _copies(engine, lane, holder) == ()


def test_a_full_memory_starts_again_and_answers_the_same(
    engine: Engine, compared: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lane_twins, "COMPARED_MAX", 1)
    lane = _add(engine, "Acme")
    near = _add(engine, "Bolt", body=_words(99))
    exact = _add(engine, "Cobalt")
    unlike = _add(engine, "Dune", body=_words(93))
    for _ in range(2):
        assert _copies(engine, lane, near, exact, unlike) == (exact, near)
        assert len(lane_twins._COMPARED) == 1
