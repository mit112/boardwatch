"""Which lane postings are copies of another posting by their own text, and which `cross_host`
twins are provably different openings. Both feed the delivery holds in `cli/top_cmd.py` and the
employer links of `pipeline/local_twin.py`, and say nothing to the dedup identities (D-494)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import ColumnElement, Connection, Select, select

from boardwatch.core.identity_kinds import IDENTITY_ALGORITHM_VERSION
from boardwatch.core.near_duplicate import (
    PostingEvidence,
    body_pay_figures,
    distinguishing_evidence,
)
from boardwatch.core.normalize import normalize_company, normalize_title
from boardwatch.core.posting_identity import normalized_locations
from boardwatch.core.text_overlap import (
    Shingles,
    body_overlap,
    shingle_overlap,
    shingles,
    text_digest,
)
from boardwatch.lanes.quality import is_employer_body
from boardwatch.providers.registry import PROVIDER_NAMES
from boardwatch.rank.same_place import may_be_same_place
from boardwatch.store.identity_queries import load_near_duplicate_evidence
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.queries import current_posting_version_ids
from boardwatch.store.tables import (
    artifacts,
    companies,
    eligibility_evaluations,
    eligibility_inputs,
    posting_identities,
    posting_versions,
    postings,
)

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

# Two texts this long, in five-word runs, that share less than this part of the shorter one's runs
# are two openings. On the labeled pairs of 2026-12-10 that share a cross_host key and hold the
# employer's own text on both sides, 105 of 113 such pairs were different jobs (24 employers).
MIN_PROOF_RUNS = 400
MIN_SHARED_RUNS = 0.5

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
    stated on both sides: silence proves nothing), or two long texts of the employer's own that
    share less than half of the shorter one (`_other_text`; measured at `MIN_PROOF_RUNS`).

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
    if "experience_years" in distinguishing_evidence(a, b):
        return True
    return _other_text(a, b)  # last: the costliest


def _other_text(a: PostingEvidence, b: PostingEvidence) -> bool:
    """Two long texts that share less than half the five-word runs of the one with fewer. Not the
    Jaccard overlap: a long ad that holds the whole of a shorter one is not another job. An
    aggregator's page restates the ad in its own words, so there other words prove nothing."""
    # n words make at most n - 4 runs, so a shorter body needs no runs built.
    if any(len(_words(e.body_text)) < MIN_PROOF_RUNS + 4 for e in (a, b)):
        return False
    if not (is_employer_body(a.body_text) and is_employer_body(b.body_text)):
        return False
    left, right = _word_runs(a.body_text), _word_runs(b.body_text)
    fewer = min(len(left), len(right))
    return fewer >= MIN_PROOF_RUNS and len(left & right) < MIN_SHARED_RUNS * fewer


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


def possible_holders(conn: Connection, posting_id: int) -> set[int]:
    """The open postings that could hold this lane one as their copy, from its own keys (T573):
    those that share its `cross_host` key, and, where one of the two names no place, the lane
    postings of its company and title (that is mutual, so `open_copies` finds them from here too).

    More than do hold it, and only a few: 95 at most in one group on the live store. Whether one
    was ever delivered, or proves to be another job, is for the rule that asks
    (`cli/top_cmd._held_lane_copy_ids`)."""
    own = posting_identities.alias()
    group = conn.execute(
        select(posting_identities.c.posting_id)
        .join(
            own,
            (own.c.kind == posting_identities.c.kind)
            & (own.c.identity_key == posting_identities.c.identity_key)
            & (own.c.algorithm_version == posting_identities.c.algorithm_version),
        )
        .join(postings, postings.c.id == posting_identities.c.posting_id)
        .where(
            own.c.posting_id == posting_id,
            own.c.kind == "cross_host",
            own.c.algorithm_version == IDENTITY_ALGORITHM_VERSION,
            posting_identities.c.posting_id != posting_id,
            postings.c.status == "open",
        )
    ).scalars()
    return {*map(int, group), *open_copies(conn, lane_postings(conn, [posting_id]).values())}


def deliveries_of(posting_ids: Collection[int]) -> ColumnElement[bool]:
    """Narrows a read that starts at `artifacts` to the deliveries of these few postings.

    By version id: `artifacts` has no index by version, so SQLite walks all of it whatever is asked,
    and this turns every other row away before the joins (7 ms a statement against 60)."""
    return artifacts.c.posting_version_id.in_(
        select(posting_versions.c.id).where(posting_versions.c.posting_id.in_(posting_ids))
    )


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


def _words(body: str) -> list[str]:
    return _WORD.findall(_unescaped(body).lower())


def _word_runs(body: str) -> Shingles:
    """Five-word runs of the words alone, so the marks of a markdown body change nothing."""
    return shingles(" ".join(_words(body)))


def _shared_text(
    lane: PostingEvidence, other: PostingEvidence, ours: Shingles, theirs: Shingles
) -> float:
    """How much of their text two ads share when they are one job by it, else 0."""
    if len(ours) < MIN_RUNS:
        return 0.0
    overlap = shingle_overlap(ours, theirs)
    if overlap < MIN_SAME_TEXT:
        return 0.0
    # `proven_different` reads years and pay in the text, and "2\\+ years" hides a years bar.
    lane, other = (replace(e, body_text=_unescaped(e.body_text)) for e in (lane, other))
    return 0.0 if proven_different(lane, other) else overlap


#: What `_shared_text` said about two ads, by all it reads of them, with a digest for the text. The
#: rows are read each time and only the comparison is remembered, so an ad that changed is another
#: key. The page asks twice for each list and again after every click: 11,158 pairs, the same ones.
_COMPARED: dict[tuple[PostingEvidence, PostingEvidence], float] = {}
#: Past this many the memory starts again. A run's shortlist has more pairs than a page.
COMPARED_MAX = 100_000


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
    keys = {
        posting_id: replace(e, body_text=text_digest(e.body_text))
        for posting_id, e in evidence.items()
    }
    runs: dict[int, Shingles] = {}

    def shared(lane_id: int, other: int) -> float:
        pair = (keys[lane_id], keys[other])
        if (known := _COMPARED.get(pair)) is not None:
            return known
        for posting_id in (lane_id, other):
            if posting_id not in runs:
                runs[posting_id] = _word_runs(evidence[posting_id].body_text)
        answer = _shared_text(evidence[lane_id], evidence[other], runs[lane_id], runs[other])
        if len(_COMPARED) >= COMPARED_MAX:
            _COMPARED.clear()
        _COMPARED[pair] = answer
        return answer

    out: dict[int, tuple[int, ...]] = {}
    for lane_id, near in pairs.items():
        same = sorted((-overlap, other) for other in near if (overlap := shared(lane_id, other)))
        if same:
            out[lane_id] = tuple(other for _, other in same)
    return out


def rejected_by_own_ad(
    conn: Connection, leads: Iterable[int], employer_of: Callable[[str], str]
) -> frozenset[int]:
    """The lane postings among `leads` whose employer posts the same title on its own board and has
    no copy of it there that the applicant can take (T544).

    An aggregator's text can leave out, or replace, what the employer's own ad asks for, and most
    links of LinkedIn and Indeed name no requisition, so the requisition rule (T514) cannot see it.
    One copy that is not rejected clears the lead: which of several openings it is, nothing says.

    `employer_of` maps a company name to its employer, so that two names of one employer meet. The
    reading of a copy is the last one of its newest text, whatever rules or facts it was made
    under: a closed ad is never read again, and its last reading still says what it asked for.
    """
    boards = tuple(PROVIDER_NAMES)
    wanted: dict[tuple[str, frozenset[str]], list[int]] = defaultdict(list)
    for chunk in id_chunks(sorted(set(leads))):
        for row in conn.execute(
            select(postings.c.id, postings.c.title, companies.c.name)
            .join(companies, companies.c.id == postings.c.company_id)
            .where(postings.c.id.in_(chunk), companies.c.provider.not_in(boards))
        ):
            if words := title_words(str(row.title)):
                wanted[employer_of(str(row.name)), words].append(int(row.id))
    if not wanted:
        return frozenset()
    employers = {employer for employer, _ in wanted}
    owners = {
        int(row.id): employer
        for row in conn.execute(
            select(companies.c.id, companies.c.name).where(companies.c.provider.in_(boards))
        )
        if (employer := employer_of(str(row.name))) in employers
    }
    copies: dict[int, tuple[str, frozenset[str]]] = {}
    for chunk in id_chunks(sorted(owners)):
        for row in conn.execute(
            select(postings.c.id, postings.c.company_id, postings.c.title)
            .where(postings.c.company_id.in_(chunk))
        ):
            key = (owners[int(row.company_id)], title_words(str(row.title)))
            if key in wanted:
                copies[int(row.id)] = key
    rejected = _last_read_ineligible(conn, copies)
    open_to = {key for posting_id, key in copies.items() if posting_id not in rejected}
    return frozenset(
        lead for key in set(copies.values()) - open_to for lead in wanted[key]
    )


def _last_read_ineligible(conn: Connection, posting_ids: Iterable[int]) -> frozenset[int]:
    """The postings whose newest text the rules or the judge last read as `ineligible`."""
    versions = {v: p for p, v in current_posting_version_ids(conn, sorted(posting_ids)).items()}
    last: dict[tuple[int, str], str] = {}
    for chunk in id_chunks(sorted(versions)):
        for row in conn.execute(
            select(
                eligibility_inputs.c.posting_version_id,
                eligibility_evaluations.c.engine_kind,
                eligibility_evaluations.c.verdict,
            )
            .join(eligibility_inputs, eligibility_inputs.c.id == eligibility_evaluations.c.input_id)
            .where(eligibility_inputs.c.posting_version_id.in_(chunk))
            .order_by(eligibility_evaluations.c.id)
        ):
            last[versions[int(row.posting_version_id)], str(row.engine_kind)] = str(row.verdict)
    return frozenset(
        posting_id for (posting_id, _), verdict in last.items() if verdict == "ineligible"
    )


def evidence_for(
    conn: Connection, pairs: Mapping[int, Iterable[int]]
) -> dict[int, PostingEvidence]:
    """The evidence of every posting named on either side of `pairs`."""
    wanted = {*pairs, *(other for others in pairs.values() for other in others)}
    return {e.posting_id: e for e in load_near_duplicate_evidence(conn, sorted(wanted))}
