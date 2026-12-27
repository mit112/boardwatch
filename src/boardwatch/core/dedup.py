"""Resolve which postings are suppressed as duplicates (P6 design §2–§5).

Pure: no DB, no I/O, no clock. Identities are passed in rather than computed here, because
that is the axis on which the production path (stored rows) and the verification recount
(recomputed rows) differ — see design §6.3.

Precision over recall throughout. Every ambiguous case resolves to "do not suppress": a
leaked duplicate is counted and recoverable, a suppressed real lead is neither.

`exact_quad` is the only kind that reaches a suppression, because resolve_duplicates
iterates SUPPRESSING_KINDS and the catalog lists nothing else. The cross_host election lives
here, is exercised directly by tests, and is currently unreachable from resolve_duplicates.
That is the deferral, not an oversight: design §3.1 records why cross_host may not suppress
(PROGRAM item 1, core/identity.py:3, and a concrete false-suppression counterexample) and
what has to become true before it can. Do not delete it, and do not enable it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from boardwatch.core.host_class import classify_host
from boardwatch.core.identity_kinds import SUPPRESSING_KINDS
from boardwatch.core.normalize import normalize_company, normalize_title
from boardwatch.core.posting_identity import (
    IdentityInputs,
    PostingIdentity,
    body_evidence,
    normalized_locations,
)

_HOST_RANK = {"ats": 0, "unknown": 1, "aggregator": 2}

# company id, normalized title, normalized locations, normalized body.
_QuadEvidence = tuple[int, str, str, str]


class MissingSuppressionResolver(ValueError):
    """A kind is marked `suppresses=True` in the catalog but has no resolver here."""

    def __init__(self, name: str) -> None:
        super().__init__(f"suppressing kind has no resolver: {name!r}")
        self.name = name


@dataclass(frozen=True)
class Suppression:
    posting_id: int
    survivor_posting_id: int
    kind: str


def _elect(
    members: Sequence[IdentityInputs], given: Collection[int] = frozenset()
) -> IdentityInputs:
    """Deterministic survivor. A copy the user was GIVEN stands for its group; without one, the
    newest copy does (D-831).

    `given` is the postings whose job was delivered, applied to, skipped or held. Electing any
    other copy would hand the user the same job twice, so among them the old key of D-086 holds:
    host class, then earliest first_seen_at, then lowest id.

    In a group nobody was given, the newest copy of the best host class stands. The old one ranks
    low because it is old, and a search lane's copy never closes, so an ad of today was hidden
    behind one last seen weeks ago and neither was shown (T549).

    Score is never a tiebreaker. Scores move when the profile, taxonomy or ranker changes, and
    the survivor would move with them. Here it moves only when a newer copy is found or a copy is
    given, both of which the store records.
    """
    delivered = [m for m in members if m.posting_id in given]
    if delivered:
        return min(
            delivered,
            key=lambda m: (_HOST_RANK[classify_host(m.url or "")], m.first_seen_at, m.posting_id),
        )
    best = min(_HOST_RANK[classify_host(m.url or "")] for m in members)
    peers = [m for m in members if _HOST_RANK[classify_host(m.url or "")] == best]
    newest = max(m.first_seen_at for m in peers)
    return min((m for m in peers if m.first_seen_at == newest), key=lambda m: m.posting_id)


def _verify_quad(survivor: _QuadEvidence | None, b: IdentityInputs) -> bool:
    """Re-compare the underlying strings before acting on a hash equality.

    `survivor` is the group survivor's `_quad_evidence`, computed once per group rather than
    once per member: the body normalization is a regex over the whole JD, and recomputing it
    per member was most of the funnel's dedup CPU (163k calls for 63.5k postings on the
    2026-11-29 store).

    Locations AND body are checked for PRESENCE, not merely for equality, and that is not
    belt-and-braces: `compute_identities` emits no exact_quad without either (design §2.1;
    §4.3 of the JD-acquisition spec), but this resolver groups **stored** identities, and
    nothing in the scan path rewrites them. `scan/apply.py` refreshes `locations_json` and
    `body_text` on every observation while `identities_complete` only checks that a
    current-version row EXISTS, never that it is fresh. So a stale exact_quad can group two
    postings that today carry no evidence at all — and two absent values compare EQUAL,
    which would pass this check and suppress on evidence the catalog marks non-suppressing.

    body_text and content_hash being NOT NULL does not close this: NOT NULL is not
    non-empty. A stub stores "" or whitespace, `content_hash` folds every stub to the
    SHA-256 of the empty string, and `"" == ""` passes — so before the presence check, two
    genuinely different body-less postings at one company sharing a normalized title and
    locations suppressed each other with this verifier agreeing.

    Requiring presence keeps D-083's rule ("no location evidence => no location-bearing
    suppression") and its body counterpart true on the stored path, not just the computed
    one. It also retires the stale rows without an IDENTITY_ALGORITHM_VERSION bump: they
    stop being actionable here, and `write_identities` drops each one as an unwanted kind
    the next time that posting's identities are written.
    """
    return survivor is not None and survivor == _quad_evidence(b)


def _quad_evidence(m: IdentityInputs) -> _QuadEvidence | None:
    """One posting's side of `_verify_quad`, or None when locations or body are absent."""
    locations = normalized_locations(m.locations)
    body = body_evidence(m.body_text)
    if locations is None or body is None:
        return None
    return (m.company_id, normalize_title(m.title), locations, body)


def _verify_cross_host(a: IdentityInputs, b: IdentityInputs) -> bool:
    return (
        normalize_company(a.company_name) == normalize_company(b.company_name)
        and normalize_title(a.title) == normalize_title(b.title)
        and normalized_locations(a.locations) == normalized_locations(b.locations)
    )


def _resolve_exact_quad(
    members: Sequence[IdentityInputs], given: Collection[int]
) -> tuple[IdentityInputs, list[IdentityInputs]]:
    survivor = _elect(members, given)
    evidence = _quad_evidence(survivor)
    losers = [m for m in members if m is not survivor and _verify_quad(evidence, m)]
    return survivor, losers


def elect_cross_host_survivor(members: Sequence[IdentityInputs]) -> IdentityInputs | None:
    """The direct-ATS row to keep, or None when the choice is not forced.

    Public and directly tested, but NOT reachable from resolve_duplicates while
    cross_host.suppresses is False — see the module docstring. Keep exactly one ATS row and
    at least one aggregator to drop; anything else (no ATS, two ATS, nothing to drop) is
    ambiguous and elects nothing. `unknown` rows are neither kept nor dropped.
    """
    ats = [m for m in members if classify_host(m.url or "") == "ats"]
    aggregators = [m for m in members if classify_host(m.url or "") == "aggregator"]
    if len(ats) != 1 or not aggregators:
        return None
    return ats[0]


def _resolve_cross_host(
    members: Sequence[IdentityInputs], _given: Collection[int]
) -> tuple[IdentityInputs, list[IdentityInputs]]:
    survivor = elect_cross_host_survivor(members)
    if survivor is None:
        return members[0], []
    losers = [
        m
        for m in members
        if m is not survivor
        and classify_host(m.url or "") == "aggregator"
        and _verify_cross_host(survivor, m)
    ]
    return survivor, losers


# Dispatch table. resolve_duplicates iterates SUPPRESSING_KINDS, which today contains only
# exact_quad, so the cross_host entry is deliberately unreachable — see the module docstring.
_RESOLVERS = {"exact_quad": _resolve_exact_quad, "cross_host": _resolve_cross_host}


def resolve_duplicates(
    rows: Sequence[IdentityInputs],
    identities: Mapping[int, tuple[PostingIdentity, ...]],
    *,
    given: Collection[int] = frozenset(),
) -> tuple[Suppression, ...]:
    """The postings hidden behind another copy, and which copy. `given` decides WHICH copy stands
    and never how many are hidden (`_elect`), so a caller that only counts may leave it out. One
    that ranks or regroups must pass it, or a job the user already has comes back.
    """
    by_id = {r.posting_id: r for r in rows}
    suppressed: dict[int, Suppression] = {}
    for spec in SUPPRESSING_KINDS:
        groups: dict[str, list[IdentityInputs]] = defaultdict(list)
        for posting_id, row in sorted(by_id.items()):
            if posting_id in suppressed:
                continue
            for identity in identities.get(posting_id, ()):
                if identity.kind == spec.name:
                    groups[identity.identity_key].append(row)
        for members in groups.values():
            if len(members) < 2:
                continue
            try:
                resolver = _RESOLVERS[spec.name]
            except KeyError:
                # Typed at the raise site, not a bare KeyError surfacing from inside the
                # ranker. Reachable by a one-line catalog edit — flipping `suppresses=True`
                # on content_hash_only or company_title_location names a suppressing kind
                # with no resolver — which is exactly the "a config override reaches it"
                # case that must be handled rather than deferred as unreachable.
                raise MissingSuppressionResolver(spec.name) from None
            survivor, losers = resolver(members, given)
            for loser in losers:
                suppressed[loser.posting_id] = Suppression(
                    posting_id=loser.posting_id,
                    survivor_posting_id=survivor.posting_id,
                    kind=spec.name,
                )
    return tuple(sorted(suppressed.values(), key=lambda s: s.posting_id))
