"""Typed boundary models for the user's eligibility facts and severity policy.

Facts are CLAIM-TYPED, never bare booleans (D-P2-11): a boolean
`needs_sponsorship=False` wrongly satisfies "US citizens or green card holders only"
for an EAD holder, and a boolean `has_clearance=True` wrongly satisfies "active
TS/SCI". Both are backwards `met` verdicts, the worst failure this design can produce.

Every value is optional and every parse failure yields the absent value rather than a
guess, so a resolver can only ever see a value that means what it says (D-P2-15). The
vocabularies themselves live in the catalog, not here (D-P2-4); this module owns TYPES.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

from boardwatch.eligibility.licences import LicenceInventory

PolicyChoice = Literal["blocker", "preference", "ignore"]


class WorkAuthFact(BaseModel):
    """Work authorization is STRUCTURED, and `met` requires jurisdiction EQUALITY
    (D-P2-19). A scalar status was jurisdiction-blind: a Canadian citizen storing
    `citizen` satisfied "must be a US citizen"."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str | None = None
    jurisdiction: str | None = None
    # P2a. Orthogonal to `status`: `ead_or_similar` alone cannot say whether sponsorship is
    # needed, which forced that status to UNKNOWN against a sponsorship restriction (D-P2-11
    # applies here too — the bit ONLY ever answers the sponsorship question, never
    # citizenship). Absent means "not declared"; the resolver then falls back to the
    # status-based inference exactly as before this field existed.
    needs_sponsorship: bool | None = None


class ClearanceFact(BaseModel):
    """Clearance has NO total order (D-P2-20). The parts are recorded separately so a
    resolver can require an exact match or a catalog-declared reviewed superset, and
    can never rank an active TS above a TS/SCI requirement."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scheme: str | None = None
    level: str | None = None
    state: str | None = None
    accesses: tuple[str, ...] = ()
    # Orthogonal to every field above, the same way `needs_sponsorship` is orthogonal to
    # `status`: what a person HOLDS cannot answer what they can OBTAIN. An F-1 holder holds
    # nothing and can obtain nothing (a US clearance needs citizenship); a Secret holder may
    # still be barred from an upgrade. Inferring either direction from the held clearance
    # inverts both, so obtain-after-hire is its own declared bit and an absent value abstains.
    obtainable: bool | None = None


class EducationTimingFact(BaseModel):
    """Student status and graduating cohort, STRUCTURED for the same reason work auth is:
    the two bits answer different questions and neither can be inferred from the other.

    `currently_enrolled` answers "must be actively enrolled"; `graduation_yyyymm` answers
    "graduation date between December 2026 and May 2027". A graduate is not necessarily
    outside a window, and someone inside a window is not necessarily still enrolled, so
    inferring either from the other produces the backwards `met` this design forbids.

    **NEITHER IS DERIVED FROM THE CURRENT DATE, deliberately.** A resolver that compared a
    stored graduation date against `utcnow()` would return different verdicts for identical
    facts on different days, and `build_identity` hashes the facts, not the clock -- so the
    ledger could not tell a real re-evaluation from the calendar moving. Both bits are
    declared, never computed.

    `graduation_yyyymm` is an INT in `YYYYMM` form (August 2025 is 202508) rather than a date:
    the catalog's field types are bool/int/choice/choice_set and there is no date type, so a
    real date would need a new type in `catalog._FIELD_TYPES` and a new `_coerce` branch --
    shared type-system code -- to buy an ordering that a zero-padded int already gives.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    currently_enrolled: bool | None = None
    graduation_yyyymm: StrictInt | None = None


class Facts(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    work_authorization: WorkAuthFact | None = None
    # StrictInt, not int: pydantic coerces a stored boolean True->1 / False->0, which is a
    # GUESS that resolves `unmet` where the fact should be absent (D-P2-15). Strict rejects
    # a bool (and a numeric string), so parse_facts fails it closed to absent.
    total_years_experience: StrictInt | None = None
    security_clearance: ClearanceFact | None = None
    highest_degree: str | None = None
    # The field the HIGHEST degree is in, so it pairs with `highest_degree` above and needs no
    # second rank. `str | None`, validated against the catalog's declared study fields at the
    # resolver (authoritative) and the CLI (friendly), exactly as `highest_degree` is: the
    # vocabulary belongs to the catalog, never to this module (D-P2-4). A value the catalog
    # does not declare is unresolvable, not a new bucket, so the resolver abstains on it.
    field_of_study: str | None = None
    # P9. Both are PREFERENCES over the posting's employment type, not credentials, so a
    # missing value means "not stated" and abstains rather than defaulting to a stance. Kept
    # as `str | None` and validated against the catalog's declared choices at the CLI
    # boundary (eligibility_cmd._coerce), the same way `highest_degree` is: the choice
    # vocabulary belongs to the catalog, never to this module (D-P2-4).
    employment_type_preference: str | None = None
    internship_preference: str | None = None
    # P2 item 4. The profile's career field, gating field-tier families in the engine (never a
    # resolver input, so it is hashed EXPLICITLY in build_identity, not via declared_fields).
    # Its SOURCE is the role taxonomy's `field` (`preflight.engine_facts`, D-586/T208), never a
    # stored value. Validated against catalog.career_fields at the engine, never in this type —
    # the vocabulary belongs to the catalog (D-P2-4).
    # P10. Student status and graduating cohort. Structured because the two bits are
    # orthogonal; see EducationTimingFact. Absent means "not declared" and the resolver
    # abstains, exactly as every other profile-tier fact does.
    education_timing: EducationTimingFact | None = None
    career_field: str | None = None
    professional_licences: LicenceInventory | None = None


class Policy(BaseModel):
    """Severity is USER-OWNED (D-P2-1). Only `blocker` can yield `ineligible`.

    An absent family means "use the catalog's declared default"; the full map is
    MATERIALISED from those defaults before hashing (D-P2-2), so an empty map and a
    materialised map cannot be two fingerprints for identical behaviour.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    families: dict[str, PolicyChoice] = Field(default_factory=dict)
    # Stretch tolerance is a PER-USER preference, not a property of the catalog (D-480 D1).
    # The near-miss band (D-333) abstains on a `required` bar at or under this many years
    # because one declared total cannot represent internships and co-ops; how far that
    # tolerance reaches is the user's call, so it is carried here beside severity rather
    # than as a whole-file `rules.yaml` override, which would win outright over the bundled
    # catalog and freeze it silently at today's content.
    #
    # family id -> ceiling. An absent family means "use the catalog's declared ceiling", the
    # same absence rule `families` uses. Only entries that DIFFER from that declared value
    # are hashed (`hashing.build_identity`), so setting a family to the value it already has
    # is not a second fingerprint for identical behaviour (D-P2-2).
    near_miss_years_ceilings: dict[str, Annotated[int, Field(ge=0)]] = Field(
        default_factory=dict
    )
    # F9 (T156, 2026-09-23 review). The `student_status` family's graduation-season window used
    # to read a Northern-Hemisphere-only month table baked into `resolve.py`. This selects which
    # of the catalog's DECLARED hemisphere tables (`rules.yaml`'s `season_months`) a graduation
    # window resolves against -- a PER-USER setting, not a property of the catalog, for the
    # identical reason the ceiling above is. `None` means undeclared and reads as `northern`,
    # the catalog's declared default and today's only behaviour, so landing this field re-keys
    # nobody until they set it (D-P2-2). A CLOSED choice: a misspelt hemisphere is a malformed
    # document and is refused by `parse_policy` like any other, because reading `souhtern` as
    # undeclared would decide a southern graduate's Spring window against the northern months
    # and never say so (T182 review).
    graduation_hemisphere: Literal["northern", "southern"] | None = None
    # D-651. Whether a degree bar that names a field of study ("Bachelor's degree in Computer
    # Science") is decided on the LEVEL alone. `compare` is the catalog's behaviour: the declared
    # `field_of_study` is checked against the field the posting names. `ignore` is a PER-USER
    # choice that any degree at or above the bar's level qualifies, whatever field it is in --
    # the level comparison itself is unchanged, so a doctorate bar still fails a master's.
    # `None` reads as `compare`, and only `ignore` is hashed, so landing this re-keys nobody
    # (D-P2-2), for the reason `graduation_hemisphere` gives above.
    degree_field_of_study: Literal["compare", "ignore"] | None = None


class ProfileRowInvalid(ValueError):
    """A stored profile column holds something that is not a valid document.

    NOT the same as absent. An unset column is legitimate — a fresh install, a schema
    upgraded before the facts were entered — and reads as the empty model. A column that
    holds a MALFORMED document is a defect, and failing it closed to the empty model is
    a CLEARING failure, not a conservative one: an empty `Policy` materialises the
    catalog defaults, where only `work_auth` is a `blocker` and the other five families
    fall back to `preference`, a severity that can never yield `ineligible` (D-P2-1). The
    run would then report success while clearing postings the user's own policy rejects.
    """

    def __init__(self, column: str, reason: str) -> None:
        self.column = column
        self.reason = reason
        super().__init__(f"{column}: {reason}")


def _reason(exc: ValidationError) -> str:
    """The pydantic errors as one line, naming every offending key.

    `str(exc)` is multi-line and repeats the model name; the operator needs the key they
    have to edit, which is the `loc`.
    """
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or '(root)'}: {error['msg']}"
        for error in exc.errors()
    )


def parse_facts(raw: object) -> Facts:
    """Stored JSON to Facts. Absent reads as absent; malformed is REFUSED."""
    if raw is None:
        return Facts()
    if not isinstance(raw, dict):
        raise ProfileRowInvalid(
            "eligibility_facts_json", f"expected a JSON object, got {type(raw).__name__}"
        )
    try:
        return Facts.model_validate(raw)
    except ValidationError as exc:
        raise ProfileRowInvalid("eligibility_facts_json", _reason(exc)) from exc


def parse_policy(raw: object) -> Policy:
    """Stored JSON to Policy. Absent reads as no overrides; malformed is REFUSED."""
    if raw is None:
        return Policy()
    if not isinstance(raw, dict):
        raise ProfileRowInvalid(
            "eligibility_policy_json", f"expected a JSON object, got {type(raw).__name__}"
        )
    try:
        return Policy.model_validate(raw)
    except ValidationError as exc:
        raise ProfileRowInvalid("eligibility_policy_json", _reason(exc)) from exc


def facts_payload(facts: Facts) -> dict[str, object]:
    """A JSON-ready dict with an explicit null for every absent value.

    Absent values are serialised as null rather than dropped: a vanishing key changes
    the hashed payload, which would make "fact not set" and "fact set then cleared"
    two different fingerprints for the same behaviour.
    """
    return facts.model_dump(mode="json")


def without_judge_excluded(payload: dict[str, object]) -> dict[str, object]:
    """A facts document minus what no judge request may carry. Every path that puts facts in
    front of a model goes through this, so the exclusion cannot differ between them.

    Professional licences are stored for future rules (D-777)."""
    return {key: value for key, value in payload.items() if key != "professional_licences"}
