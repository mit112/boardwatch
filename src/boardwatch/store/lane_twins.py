"""Which lane postings are copies of another posting by their own text, and which `cross_host`
twins are provably different openings. Both feed the delivery holds in `cli/top_cmd.py` and the
employer links of `pipeline/local_twin.py`, and say nothing to the dedup identities (D-494)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import Connection, Select, select

from boardwatch.core.near_duplicate import (
    PostingEvidence,
    body_pay_figures,
    distinguishing_evidence,
)
from boardwatch.core.normalize import normalize_company, normalize_title
from boardwatch.core.posting_identity import normalized_locations
from boardwatch.core.text_overlap import Shingles, body_overlap, shingle_overlap, shingles
from boardwatch.providers.registry import PROVIDER_NAMES
from boardwatch.rank.same_place import may_be_same_place
from boardwatch.store.identity_queries import load_near_duplicate_evidence
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.tables import companies, postings

# Measured on the labeled pairs of 2026-12-11: at this overlap 96 pairs matched and all 96 were the
# same job; with no overlap asked for, 9 of 108 were not.
MIN_BODY_OVERLAP = 0.8

# An aggregator rounds pay ($99,500 for $99,400), so ends this close are one figure.
PAY_TOLERANCE = 0.02


# The text two copies must share when nothing else about them is spelled alike (`text_copies`).
MIN_SAME_TEXT = 0.9
# Five-word runs a body needs before its text is evidence. Two short bodies are alike by chance, and
# one stock line ("description not available") stands for hundreds of jobs.
MIN_RUNS = 60

# Words that say who a job is for, or how it is worked, and not what it is.
_AUDIENCE = frozenset(
    "new grad grads graduate graduates college university early career careers "
    "remote hybrid onsite".split()
)
_YEAR = re.compile(r"20\d\d")
_WORD = re.compile(r"[^\W_]+")


def title_words(title: str) -> frozenset[str]:
    """What the job is, whatever order it is written in: "New Grad 2027: Software Engineer, Full
    Stack" and "Software Engineer, Full Stack - New College Grad 2027" are one title."""
    return frozenset(
        word
        for word in normalize_title(title).split()
        if word not in _AUDIENCE and not _YEAR.fullmatch(word)
    )


# The degree levels a body names. The short forms are upper case, and "BS" or "MS" counts only where
# the words beside it say degree: "MS Office" and "Jackson, MS" are not one.
_SHORT = (
    r"(?=\s*(?:/|,\s*(?:MS|PhD|Ph\.D|or\b)|(?:or|and|in|degree|level|required|preferred)\b|\+|\)))"
)
_DEGREES = (
    re.compile(rf"(?i:\bbachelor)|\bB\.\s?(?:S|A|E|Sc|Tech)\b|\b(?:BS|BSc|BSCS|BTech)\b{_SHORT}"),
    re.compile(
        r"(?i:\bmaster(?:['\u2019]s|s['\u2019]?)\b"
        r"|\bmaster(?:\s?s)?\s+(?:degree|of\s+(?:science|engineering)|in)\b)"
        rf"|\bM\.\s?(?:S|Sc|Eng)\b|\b(?:MS|MSc|MSCS|MEng|MBA)\b{_SHORT}"
    ),
    re.compile(r"(?i:\bph\.?\s?d\b|\bdoctora(?:te|l)\b)"),
)
# A job number an ad states: a label, then a value of five digits or more.
_STATED_NUMBER = re.compile(
    r"(?i)\b(?:job|requisition|req|reference|ref|posting|position|vacancy)\b\.?[ \t]*"
    r"(?:(?:requisition|req)\b[ \t]*)?(?:id\b|number\b|no\.|code\b|#)?"
    r"[ \t:#.]*(?:[a-z]{1,4}[-_]?)?(\d+(?:-\d+)*)"
)
# An id that only looks like it holds a number.
_OPAQUE_ID = re.compile(r"(?i)pst_[0-9a-f]+|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_OWN_NUMBER = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{0,4}(\d{5,})(?![A-Za-z0-9])")


def _degrees(body: str) -> frozenset[int]:
    return frozenset(level for level, names in enumerate(_DEGREES) if names.search(body))


def _digits(value: str) -> str:
    return value.replace("-", "").lstrip("0")


def _job_numbers(evidence: PostingEvidence, body: str) -> frozenset[str]:
    """The numbers the text states, and on an employer's board the posting's own."""
    found = {_digits(v) for v in _STATED_NUMBER.findall(body) if len(v.replace("-", "")) >= 5}
    if evidence.board_id is not None:
        own = _OPAQUE_ID.sub(" ", f"{evidence.board_id} {evidence.url or ''}")
        found |= {_digits(v) for v in _OWN_NUMBER.findall(own)}
    return frozenset(found)


def _unmarked(body: str) -> str:
    return _unescaped(body).replace("*", "")


def _none_shared(ours: frozenset[Any], theirs: frozenset[Any]) -> bool:
    return bool(ours and theirs) and ours.isdisjoint(theirs)


def proven_different(a: PostingEvidence, b: PostingEvidence) -> bool:
    """Whether two copies in one `cross_host` group are provably two openings: pay ranges whose low
    AND high ends both differ, or years bars, degrees or job numbers with nothing in common (each
    stated on both sides: silence proves nothing).

    Measured on the labeled held pairs of 2026-12-11 in the queue: pay separated 28 different jobs
    and 2 copies of one job, years 2 and 0. The requisition ids in two LINKS are not proof: on the
    same pairs they would have released 15 copies for 7 different jobs (D-757). A number an ad
    STATES against another side that states one, or against the employer's own posting, is."""
    first, second = _unmarked(a.body_text), _unmarked(b.body_text)
    if _none_shared(_degrees(first), _degrees(second)):
        return True
    # Two postings of employers' own boards always carry two ids, and one text under two of them is
    # one job (D-757), so their numbers are not compared.
    if (a.board_id is None or b.board_id is None) and _none_shared(
        _job_numbers(a, first), _job_numbers(b, second)
    ):
        return True
    left, right = body_pay_figures(a.body_text), body_pay_figures(b.body_text)
    if left and right and _apart(min(left), min(right)) and _apart(max(left), max(right)):
        return True
    return "experience_years" in distinguishing_evidence(a, b)


def _apart(x: int, y: int) -> bool:
    return abs(x - y) > PAY_TOLERANCE * max(x, y)


@dataclass(frozen=True)
class LanePosting:
    posting_id: int
    key: tuple[str, str]  # normalized company name and title
    located: bool


def _lane_postings() -> Select[Any]:
    return (
        select(postings.c.id, postings.c.title, postings.c.locations_json, companies.c.name)
        .join(companies, companies.c.id == postings.c.company_id)
        .where(companies.c.provider.not_in(tuple(PROVIDER_NAMES)))
    )


def _read(row: Any) -> LanePosting:
    return LanePosting(
        posting_id=int(row.id),
        key=(normalize_company(str(row.name)), normalize_title(str(row.title))),
        located=normalized_locations(row.locations_json) is not None,
    )


def lane_postings(conn: Connection, posting_ids: Iterable[int]) -> dict[int, LanePosting]:
    """The named postings that sit on a lane company; a board posting is absent."""
    out: dict[int, LanePosting] = {}
    for chunk in id_chunks(sorted(set(posting_ids))):
        for row in conn.execute(_lane_postings().where(postings.c.id.in_(chunk))):
            out[int(row.id)] = _read(row)
    return out


def open_copies(
    conn: Connection, holders: Iterable[LanePosting]
) -> dict[int, tuple[int, ...]]:
    """Open lane posting -> the holders it may be a location-less copy of: same company, same
    title, and at least one of the two without a location. `is_copy` still has to agree."""
    by_key: dict[tuple[str, str], list[LanePosting]] = defaultdict(list)
    for holder in holders:
        by_key[holder.key].append(holder)
    if not by_key:
        return {}
    names = {name for name, _ in by_key}
    company_ids = [
        int(row.id)
        for row in conn.execute(
            select(companies.c.id, companies.c.name).where(
                companies.c.provider.not_in(tuple(PROVIDER_NAMES))
            )
        )
        if normalize_company(str(row.name)) in names
    ]
    out: dict[int, tuple[int, ...]] = {}
    for chunk in id_chunks(company_ids):
        rows = conn.execute(
            _lane_postings().where(
                postings.c.status == "open", postings.c.company_id.in_(chunk)
            )
        )
        for row in rows:
            copy = _read(row)
            found = tuple(
                holder.posting_id
                for holder in by_key.get(copy.key, ())
                if holder.posting_id != copy.posting_id and not (holder.located and copy.located)
            )
            if found:
                out[copy.posting_id] = found
    return out


def is_copy(a: PostingEvidence, b: PostingEvidence) -> bool:
    return body_overlap(a.body_text, b.body_text) >= MIN_BODY_OVERLAP and not proven_different(a, b)


@dataclass(frozen=True)
class _Titled:
    posting_id: int
    words: frozenset[str]
    locations: object


def _titled(conn: Connection, posting_ids: Iterable[int]) -> list[_Titled]:
    found: list[_Titled] = []
    for chunk in id_chunks(sorted(set(posting_ids))):
        found += [
            _Titled(int(row.id), title_words(str(row.title)), row.locations_json)
            for row in conn.execute(
                select(postings.c.id, postings.c.title, postings.c.locations_json).where(
                    postings.c.id.in_(chunk)
                )
            )
        ]
    return found


def _unescaped(body: str) -> str:
    """The body with no markdown escapes."""
    return body.replace("\\", "")


def _word_runs(body: str) -> Shingles:
    """Five-word runs of the words alone, so the marks of a markdown body change nothing."""
    return shingles(" ".join(_WORD.findall(_unescaped(body).lower())))


def text_copies(
    conn: Connection, lanes: Iterable[int], holders: Iterable[int]
) -> dict[int, tuple[int, ...]]:
    """Lane posting -> the `holders` that are the same job, closest text first (D-802).

    The same words in the title, a place that can be the same, and nearly the same text. Whose name
    each carries is NOT asked, and that is the point: "HPE" and "Hewlett Packard Enterprise | HPE",
    three brands of one insurer, and an agency that reposts an employer's ad share no name key, so
    no other rule can see them. Read by hand over the 1,528 leads standing on 2026-12-23, all 24
    pairs this held were one job. The 30 pairs with the same text in two different cities were left
    alone: a job in another city may be the one the owner wants.
    """
    by_words: dict[frozenset[str], list[_Titled]] = defaultdict(list)
    for holder in _titled(conn, holders):
        by_words[holder.words].append(holder)
    pairs = {
        lane.posting_id: near
        for lane in _titled(conn, lanes)
        if lane.words
        and (
            near := [
                holder.posting_id
                for holder in by_words.get(lane.words, ())
                if holder.posting_id != lane.posting_id
                and may_be_same_place(lane.locations, holder.locations)
            ]
        )
    }
    evidence = evidence_for(conn, pairs)
    runs = {posting_id: _word_runs(e.body_text) for posting_id, e in evidence.items()}
    # `proven_different` reads years and pay in the text, and "2\\+ years" hides a years bar.
    evidence = {
        posting_id: replace(e, body_text=_unescaped(e.body_text))
        for posting_id, e in evidence.items()
    }
    out: dict[int, tuple[int, ...]] = {}
    for lane_id, near in pairs.items():
        if len(runs[lane_id]) < MIN_RUNS:
            continue
        ranked = sorted((-shingle_overlap(runs[lane_id], runs[other]), other) for other in near)
        same = tuple(
            other
            for overlap, other in ranked
            if -overlap >= MIN_SAME_TEXT
            and not proven_different(evidence[lane_id], evidence[other])
        )
        if same:
            out[lane_id] = same
    return out


def evidence_for(
    conn: Connection, pairs: Mapping[int, Iterable[int]]
) -> dict[int, PostingEvidence]:
    """The evidence of every posting named on either side of `pairs`."""
    wanted = {*pairs, *(other for others in pairs.values() for other in others)}
    return {e.posting_id: e for e in load_near_duplicate_evidence(conn, sorted(wanted))}
