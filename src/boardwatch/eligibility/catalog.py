"""The eligibility catalog: the SOLE source of family identity, questions, answer types,
choices, ranks, implies vocabularies, exclusive groups, refinement groups, superset relations,
negation cues and patterns (D-P2-4).

Nothing here is a source collection literal, because R9 flags any non-empty string
collection at a declaration position in a scoped module and has NO allowlist. A registry
dict, a degree ladder tuple, an implies vocabulary or a fact-to-type map in source would
each fail the gate this phase extends. They all live in rules.yaml instead.

Structurally this mirrors extract/taxonomy.py: a bundled package resource, a
{config_dir}/rules.yaml override that wins, and a content version that is the sha256 of
the CANONICAL parsed document combined with CATALOG_REVISION, so formatting never matters
and content always does.

The catalog is a TRUST ROOT and is content-pinned under R7 (D-P2-7): a wrong pattern is a
wrong verdict, which is the same treatment P0-5 gave its equivalence table.

Every optional pattern member is LOADED, COMPILED and CARRIED, never quietly ignored: the
five suppressor kinds, the jurisdiction map, the consumed cues and the doc-level cue
idioms are all mechanisms that keep a hedge, a company-side subject or a cross-sentence
escape from becoming a wrong verdict, so a loader that modelled only one of them would
report green while dropping the rest. Two of those drops were prototype findings 31 and
59, and their load-time guards (`_regex_list`, `_consumed_cues`) are ported here verbatim.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml

from boardwatch.core.yamlio import load_bundled
from boardwatch.eligibility.facts import Policy

CATALOG_REVISION = 2

_SCOPES = frozenset({"sentence", "clause"})
_REQUIREDNESS = frozenset({"required", "preferred", "bonus"})
_POLICIES = frozenset({"blocker", "preference", "ignore"})
_ANSWER_TYPES = frozenset({"bool", "int", "choice", "structured"})
_FIELD_TYPES = frozenset({"bool", "int", "choice", "choice_set"})
_TIERS = frozenset({"universal", "profile", "field"})


class CatalogError(ValueError):
    pass


@dataclass(frozen=True)
class FieldSpec:
    name: str
    type: str
    choices: tuple[str, ...]
    ranks: dict[str, int]
    # Choice -> the ISO-3 countries it stands for, for a field whose values are places. A choice
    # with no entry names no country.
    countries: dict[str, frozenset[str]]


@dataclass(frozen=True)
class PatternSpec:
    id: str
    family: str
    requiredness: str
    implies: str
    scope: str
    regex: re.Pattern[str]
    requirement_text: str
    jurisdiction: str | None
    required_scheme: str | None
    required_level: str | None
    required_accesses: tuple[str, ...]
    required_rank: int | None
    # Document-scoped suppressor: any match anywhere in the posting stands the detection
    # down. Unused by the current catalog but kept so an override can express it.
    suppressed_by: tuple[re.Pattern[str], ...]
    # Unit-scoped (the sentence the match sits in): a hedge belongs here.
    suppressed_by_unit: tuple[re.Pattern[str], ...]
    # Unit-scoped and NOT clause-bounded: a same-sentence qualifying escape needs this
    # third scope, which is neither of the other two (finding 39).
    suppressed_by_sentence: tuple[re.Pattern[str], ...]
    # Matched AT the span's end: a predicate whose SUBJECT is this bar ("One year of experience
    # will be credited for ..."). A sentence-scoped suppressor cannot say whose predicate it is:
    # the bar may open the sentence, where a prefix match is empty (T201).
    suppressed_by_predicate: tuple[re.Pattern[str], ...]
    # Must PRECEDE the detection inside its own clause: a grammatical subject only.
    subject_suppressors: tuple[re.Pattern[str], ...]
    # Document-scoped, but ABSTAINS instead of dropping: an escape that may waive the
    # requirement keeps the row visible rather than losing it to a wrong `eligible`.
    abstain_by: tuple[re.Pattern[str], ...]
    # The SAME abstain, bounded to the unit the detection sits in. A fifth scope rather than
    # a wider `abstain_by`, because whether an escape reaches a bar in ANOTHER sentence is a
    # claim about what the escape MEANS, and the owner has ruled both answers live: a degree
    # disjunction waives the bar its own `or` joins it to, and does NOT waive a separate
    # skill bar stated elsewhere in the posting (D-449). One scope cannot express both.
    abstain_by_sentence: tuple[re.Pattern[str], ...]
    # The same abstain, reaching the detection's own unit AND the one immediately after it,
    # never further. A SIXTH scope because neither neighbour expresses it: an equivalence
    # escape is inherently cross-sentence ("A Master's degree is required. Equivalent
    # experience may be substituted.") so `abstain_by_sentence` cannot see it, while
    # document scope lets an alternative in one sentence waive an unrelated bar in another.
    abstain_by_adjacent: tuple[re.Pattern[str], ...]
    # Surface form -> jurisdiction code, for a pattern that CAPTURES the jurisdiction its
    # sentence scopes itself to. An absent surface resolves to `other`, which abstains.
    jurisdiction_map: dict[str, str]
    # Negation cues this pattern legitimately CONTAINS in its own match, so the cue-inside
    # guard does not drop it. Only a pattern whose subject IS the restriction qualifies.
    consumes_cues: tuple[str, ...]
    # Doc-level idioms in which a cue carries no polarity, stamped identically onto every
    # pattern by the loader. Catalog vocabulary, not a code constant.
    cue_idioms: tuple[re.Pattern[str], ...]
    # A hedge that is the sentence-final PREDICATE of this bar's own phrase, across a clause
    # boundary the unit-scoped hedge cannot see ("5+ years of experience, not required but
    # preferred."). Whether it owns the bar or only a sub-clause is decided structurally by
    # `detect._hedged_tail`, never by these words alone (T170).
    hedged_by_tail: tuple[re.Pattern[str], ...]
    # The `preferred` pattern of this family a tail-hedged bar is carried as, so its one-line
    # form and its split form write the same row; None drops it, as the unit-scoped hedge does.
    hedged_as: str | None
    # An upper-bound cue TOUCHING this bar -- whitespace only between them -- makes its number a
    # CEILING ("Less than 2 years of experience", "2 years of experience or less"), and the bar is
    # carried as the `bounded_above_as` pattern of this family, a required ceiling (T178).
    bounded_above_by: tuple[re.Pattern[str], ...]
    bounded_above_as: str | None
    # A `preferred` pattern with no regex of its own: it never matches, and exists only as a
    # `hedged_as` target for bars with no preferred wording (T173). Its regex is `(?!)`.
    carrier: bool
    # Sibling patterns of this family whose row over EXACTLY this pattern's span, abstained or not
    # alike, is the same bar read another way: this pattern then writes no row there (T234).
    yields_to: tuple[str, ...] = ()
    # D-651. An ambiguous bar (a bare list item or a degree still in progress) can
    # clear but never fail: the engine renders its `unmet` as `unknown`. Its heading may be one
    # the detector does not read as a preference ("Desired Education:"), and a wrong `unmet`
    # there would be an `ineligible` the posting never stated.
    unmet_abstains: bool = False

    @property
    def rule_id(self) -> str:
        """Composite identity, persisted as-is (D-P2-17).

        eligibility_requirements has no family column, so requirement identity has to
        survive inside this one string.
        """
        return f"{self.family}:{self.id}"


@dataclass(frozen=True)
class StudyFieldSpec:
    """One catalogued field of study and the JD phrasings that NAME it.

    The surfaces are the JD side only; the profile stores the `id`. A field-of-study
    taxonomy is precisely what job-apps found did not port to a second user, so it ships as
    versioned catalog data rather than a Python vocabulary (D-P2-4).
    """

    id: str
    surfaces: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class FamilySpec:
    id: str
    label: str
    fact: str
    answer_type: str
    default_policy: str
    question: str
    fields: tuple[FieldSpec, ...]
    implies_vocabulary: frozenset[str]
    exclusive_groups: tuple[frozenset[str], ...]
    refinement_groups: tuple[frozenset[str], ...]
    patterns: tuple[PatternSpec, ...]
    superset_relations: tuple[dict[str, str], ...]
    tier: str
    applies_to: frozenset[str]
    # The NEAR-MISS band (D-333). A `minimum`-style requirement at or under this many years
    # abstains instead of resolving `unmet`, because a single declared total cannot represent
    # the internships, co-ops and project work that clear an early-career bar. `0` disables
    # the band, and every family that declares no ceiling parses to `0`, so a family or an
    # override without one behaves exactly as before.
    near_miss_years_ceiling: int = 0
    # The field-of-study vocabulary, its reviewed relatedness PARTITION, and the phrasings by
    # which a posting says it will accept a neighbouring field. All three are empty for every
    # family that declares none, so a family or an override without them behaves as before.
    # Carried on the family rather than the document because a resolver is handed a
    # FamilySpec and nothing else.
    fields_of_study: tuple[StudyFieldSpec, ...] = ()
    related_fields_of_study: tuple[frozenset[str], ...] = ()
    related_field_escapes: tuple[re.Pattern[str], ...] = ()
    # D-651. False only on a family `effective_family` handed a policy of
    # `degree_field_of_study = "ignore"`: a field-naming degree bar is then decided on its level.
    compare_field_of_study: bool = True
    # F9 (T156, 2026-09-23 review). The season->month mapping as HEMISPHERE-keyed catalog DATA
    # (CLAUDE.md "taxonomy as versioned DATA, not code"), replacing the module-level constant
    # `resolve._SEASON_MONTHS` used to be. Every catalog-declared hemisphere table, empty for
    # every family that declares none -- a family or an override without any behaves exactly as
    # before. `season_months` is the EFFECTIVE table a resolver actually reads: parsed to the
    # `northern` table (today's only behaviour) and only ever replaced by `effective_family`
    # when the user's policy names a hemisphere the catalog also declares a table for.
    season_months_by_hemisphere: Mapping[str, Mapping[str, tuple[int, int]]] = field(
        default_factory=dict
    )
    season_months: Mapping[str, tuple[int, int]] = field(default_factory=dict)
    # T474. How a posting NAMES each degree, by the choice the profile's `highest_degree` holds, and
    # how it labels a level (group `rung`). Read only by `other_paths`, for a bar that would reject:
    # empty/None on a family that declares neither, which then behaves exactly as before.
    route_degrees: Mapping[str, re.Pattern[str]] = field(default_factory=dict)
    ladder_label: re.Pattern[str] | None = None
    # T483. How a posting accepts education for the years of a bar, and how many years each degree
    # then counts as, beyond the lowest degree the bar names. Declared together or not at all.
    combination_escape: re.Pattern[str] | None = None
    combination_years: Mapping[str, int] = field(default_factory=dict)
    # T483. What stands straight before a count that is a credit's worth and no bar.
    credit_before_count: re.Pattern[str] | None = None
    # T490. What stands between a degree and the years the posting says it is worth, and how it
    # prices "each higher-level degree". Declared together or not at all.
    credit_worth_verb: re.Pattern[str] | None = None
    each_higher_degree: re.Pattern[str] | None = None
    # T483. Words that make years a substitute for a degree, other wording that joins two routes,
    # and a route that offers ability instead of years.
    degree_replaced: re.Pattern[str] | None = None
    route_link: re.Pattern[str] | None = None
    ability_route: re.Pattern[str] | None = None
    # T530. Words on a bar's line that count study towards it, and words anywhere in the posting
    # that invite people with no years.
    study_route: re.Pattern[str] | None = None
    beginner_route: re.Pattern[str] | None = None
    # T483. A whole line that heads a list of wishes, a line that opens some other section, and the
    # words by which a bar states its own mandate. Declared together or not at all.
    preference_heading: re.Pattern[str] | None = None
    preference_section_end: re.Pattern[str] | None = None
    preference_mandate: re.Pattern[str] | None = None
    # T483. The OR that opens a route of a degree alone, a bar stated for a later level, and an
    # entry-level line whose count is another route.
    degree_alone_or: re.Pattern[str] | None = None
    later_rung: re.Pattern[str] | None = None
    entry_route: re.Pattern[str] | None = None

    @property
    def ranks(self) -> dict[str, int]:
        """The rank map, if this family declares one. The degree family carries a rank
        per choice instead of a ladder tuple in source (spec §4.1)."""
        for field_spec in self.fields:
            if field_spec.ranks:
                return field_spec.ranks
        return {}


@dataclass(frozen=True)
class RulesCatalog:
    families: tuple[FamilySpec, ...]
    negation_cues: tuple[str, ...]
    version: str
    source: str  # "override" | "bundled"
    career_fields: frozenset[str]

    @property
    def fields_of_study(self) -> tuple[StudyFieldSpec, ...]:
        """Every declared field of study, across families.

        A PROPERTY, not stored state: the vocabulary is declared next to the family that
        resolves against it, and this is the one view the CLI needs to validate what a user
        types. Deriving it keeps a single source of truth rather than a second copy that can
        drift out of step with the family's own.
        """
        return tuple(spec for family in self.families for spec in family.fields_of_study)

    @property
    def degree_ranks(self) -> dict[str, int]:
        """The rank map of the family that reads `highest_degree`, or empty without one."""
        return next((f.ranks for f in self.families if f.fact == "highest_degree"), {})

    def family(self, family_id: str) -> FamilySpec:
        for candidate in self.families:
            if candidate.id == family_id:
                return candidate
        raise KeyError(family_id)

    def pattern_for(self, rule_id: str) -> PatternSpec | None:
        """The pattern behind a persisted composite rule_id, or None.

        None is a normal outcome, not an error: the audit render reaches here with a
        rule_id from an OLD catalog version, and D-P2-21 handles that by version-gating
        the label rather than by guessing.
        """
        family_id, _, pattern_id = rule_id.partition(":")
        if not pattern_id:
            return None
        for candidate in self.families:
            if candidate.id != family_id:
                continue
            for pattern in candidate.patterns:
                if pattern.id == pattern_id:
                    return pattern
        return None

    def materialised_policy(self, policy: Policy) -> dict[str, str]:
        """family id -> severity for EVERY declared family (D-P2-2).

        The stored map may be empty or partial; the hashed map never is. A family the
        catalog no longer declares is dropped rather than carried, so deleting a family
        cannot leave a phantom entry deciding a verdict.
        """
        return {
            family.id: policy.families.get(family.id, family.default_policy)
            for family in self.families
        }

    def effective_ceilings(self, policy: Policy) -> dict[str, int]:
        """family id -> near-miss ceiling for EVERY declared family.

        The same materialisation rule `materialised_policy` follows, for the same reason: the
        stored map may be empty or partial, the derived map never is, and a family the catalog
        no longer declares is DROPPED rather than carried so a phantom entry cannot decide a
        verdict. Only the entries that differ from the declared ceiling are hashed
        (`hashing.build_identity`), which is what keeps stating the default free.
        """
        return {
            family.id: policy.near_miss_years_ceilings.get(
                family.id, family.near_miss_years_ceiling
            )
            for family in self.families
        }

    def effective_family(self, family_id: str, policy: Policy) -> FamilySpec:
        """The family spec as the USER's policy leaves it.

        A resolver is handed a FamilySpec and nothing else, so a per-user ceiling -- or, since
        F9, a per-user hemisphere -- has to reach it as a spec. Routing it through the catalog
        rather than adding a policy argument to `resolve()` keeps every resolver signature where
        it is.

        The declared spec is returned UNCHANGED when the policy states nothing, or states the
        value it already has, for EITHER override: `replace` on a frozen dataclass rebuilds every
        field, and this runs once per detection over the whole open-posting set. `season_months`
        stays the catalog's `northern` table (the declared default) unless the policy names a
        hemisphere AND the family actually declares a table for it -- a family with no table for
        the stated hemisphere reads as if none were stated, matching the F9 rule that an
        unresolvable input defaults to the CURRENT (northern) behaviour. The hemisphere itself
        is a closed choice on `Policy`, so an unrecognised value never reaches here.
        """
        family = self.family(family_id)
        ceiling = policy.near_miss_years_ceilings.get(family_id)
        season_months = family.season_months
        if policy.graduation_hemisphere is not None:
            season_months = family.season_months_by_hemisphere.get(
                policy.graduation_hemisphere, season_months
            )
        effective_ceiling = family.near_miss_years_ceiling if ceiling is None else ceiling
        # D-651. Only a family that declares a field-of-study vocabulary has a comparison to skip.
        compare_field = not (family.fields_of_study and policy.degree_field_of_study == "ignore")
        if (
            effective_ceiling == family.near_miss_years_ceiling
            and season_months == family.season_months
            and compare_field == family.compare_field_of_study
        ):
            return family
        return replace(
            family,
            near_miss_years_ceiling=effective_ceiling,
            season_months=season_months,
            compare_field_of_study=compare_field,
        )


def bundled_rules_text() -> str:
    return (files("boardwatch.eligibility") / "rules.yaml").read_text(encoding="utf-8")


def load_rules(config_dir: Path) -> RulesCatalog:
    override = config_dir / "rules.yaml"
    if override.is_file():
        text, source, origin = override.read_text(encoding="utf-8"), "override", str(override)
    else:
        text, source, origin = bundled_rules_text(), "bundled", "bundled rules.yaml"
    # A deep copy per call, because the cached catalog is frozen only at its top level.
    # `FieldSpec.ranks`, `PatternSpec.jurisdiction_map`, `superset_relations` and both
    # `season_months` tables are dicts, and a caller that wrote into one would change every later
    # caller's catalog. deepcopy shares the compiled regexes, which are immutable. The wiring
    # check reads the resolver registry and `Facts`, not the text, so it runs on every call and a
    # cached catalog cannot skip it.
    catalog = copy.deepcopy(_parse_rules(text, source, origin))
    _verify_families_are_wired(catalog, origin)
    return catalog


@lru_cache(maxsize=8)
def _parse_rules(text: str, source: str, origin: str) -> RulesCatalog:
    """Parse and validate one catalog document. Pure in its arguments, so it is cached on them.

    The key is the text itself, so an edited or a different override is a different key. `source`
    is carried on the catalog and `origin` names it in every error, so both are part of the key.
    A document that raises is not cached.
    """
    try:
        document = load_bundled(text) if source == "bundled" else yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise CatalogError(f"{origin}: invalid YAML: {exc}") from exc
    if not isinstance(document, dict):
        raise CatalogError(f"{origin}: the document must be a mapping")
    raw_families = document.get("families")
    if not isinstance(raw_families, list) or not raw_families:
        raise CatalogError(f"{origin}: 'families' must be a non-empty list")
    raw_cues = document.get("negation_cues")
    if not isinstance(raw_cues, list) or not raw_cues:
        raise CatalogError(f"{origin}: 'negation_cues' must be a non-empty list")
    for cue in raw_cues:
        # Same silent class as _consumed_cues (finding 59): an unquoted `no` is a YAML 1.1
        # boolean, so str(False) becomes the non-matching cue "False" and a negation is
        # never detected. Reject at load rather than let a negated requirement survive.
        if not isinstance(cue, str):
            raise CatalogError(
                f"{origin}: negation_cues entry {cue!r} loaded as {type(cue).__name__}, "
                "not a string. QUOTE it: unquoted no/yes/on/off/true/false are YAML booleans"
            )
    cues = tuple(raw_cues)
    idioms = _regex_list(document.get("negation_cue_idioms"), origin, "negation_cue_idioms")
    raw_career_fields = document.get("career_fields")
    if raw_career_fields is None:
        career_fields: frozenset[str] = frozenset()
    else:
        if not isinstance(raw_career_fields, list):
            raise CatalogError(f"{origin}: 'career_fields' must be a list")
        values: list[str] = []
        for entry in raw_career_fields:
            # Same silent class as negation_cues and _consumed_cues: an unquoted `no` is a
            # YAML 1.1 boolean, so str(False) would admit the career field "False", which no
            # user could ever type to match. A closed vocabulary rejects it instead.
            if not isinstance(entry, str):
                raise CatalogError(
                    f"{origin}: career_fields entry {entry!r} loaded as "
                    f"{type(entry).__name__}, not a string. QUOTE it: unquoted "
                    "no/yes/on/off/true/false are YAML booleans"
                )
            values.append(entry.strip())
        if any(v == "" for v in values):
            raise CatalogError(f"{origin}: 'career_fields' has a blank entry")
        if len(set(values)) != len(values):
            raise CatalogError(f"{origin}: 'career_fields' has a duplicate entry")
        career_fields = frozenset(values)

    families: list[FamilySpec] = []
    seen_families: set[str] = set()
    for raw in raw_families:
        if not isinstance(raw, dict):
            raise CatalogError(f"{origin}: family entries must be mappings: {raw!r}")
        family = _family(raw, origin, cues, idioms)
        if family.id in seen_families:
            raise CatalogError(f"{origin}: duplicate family id {family.id!r}")
        seen_families.add(family.id)
        families.append(family)
    catalog = RulesCatalog(
        families=tuple(families),
        negation_cues=cues,
        version=_version_of(document),
        source=source,
        career_fields=career_fields,
    )
    for family in catalog.families:
        if family.tier == "field" and not family.applies_to <= career_fields:
            outside = ", ".join(sorted(family.applies_to - career_fields))
            raise CatalogError(
                f"{origin}: family {family.id!r} applies_to values not in career_fields: {outside}"
            )
        # Only the years resolver declares the inputs `other_paths` reads, so on any other family a
        # changed degree would change a verdict under the same input identity.
        years_only = {
            "route_degrees": family.route_degrees,
            "ladder_label": family.ladder_label,
            "combination_escape": family.combination_escape,
            "combination_years": family.combination_years,
            "credit_before_count": family.credit_before_count,
            "credit_worth_verb": family.credit_worth_verb,
            "each_higher_degree": family.each_higher_degree,
            "degree_replaced": family.degree_replaced,
            "route_link": family.route_link,
            "ability_route": family.ability_route,
            "study_route": family.study_route,
            "beginner_route": family.beginner_route,
            "preference_heading": family.preference_heading,
            "preference_section_end": family.preference_section_end,
            "preference_mandate": family.preference_mandate,
            "degree_alone_or": family.degree_alone_or,
            "later_rung": family.later_rung,
            "entry_route": family.entry_route,
        }
        declared = [key for key, value in years_only.items() if value]
        if declared and family.fact != "total_years_experience":
            raise CatalogError(
                f"{origin}: family {family.id!r} may not declare {', '.join(declared)}; "
                "only the family that reads total_years_experience may"
            )
        for key, named in (
            ("route_degrees", family.route_degrees),
            ("combination_years", family.combination_years),
        ):
            if unranked := sorted(set(named) - set(catalog.degree_ranks)):
                raise CatalogError(
                    f"{origin}: family {family.id!r} {key} names {', '.join(unranked)}, which "
                    "no 'highest_degree' field ranks"
                )
        if bool(family.credit_worth_verb) != bool(family.each_higher_degree) or (
            (family.credit_worth_verb or family.degree_replaced or family.route_link)
            and not family.route_degrees
        ):
            raise CatalogError(
                f"{origin}: family {family.id!r} credit_worth_verb and each_higher_degree go "
                "together, and they, degree_replaced and route_link need route_degrees"
            )
        preference = (
            family.preference_heading,
            family.preference_section_end,
            family.preference_mandate,
        )
        if any(preference) != all(preference) or (
            family.degree_alone_or and not family.route_degrees
        ):
            raise CatalogError(
                f"{origin}: family {family.id!r} preference_heading, preference_section_end and "
                "preference_mandate go together, and degree_alone_or needs route_degrees"
            )
        if bool(family.combination_escape) != bool(family.combination_years) or (
            family.combination_escape and not family.route_degrees
        ):
            raise CatalogError(
                f"{origin}: family {family.id!r} combination_escape needs combination_years and "
                "route_degrees, and combination_years needs combination_escape"
            )
    return catalog


def _verify_families_are_wired(catalog: RulesCatalog, origin: str) -> None:
    """Every DECLARED family needs a resolver and a Facts field it can read.

    A custom override can declare a family whose fact is absent from Facts or that has no
    resolver; without this, the first command to touch it dies with a raw AttributeError,
    ValidationError or RegistryError depending on which ran first. This is the FORWARD
    direction only, deliberately not verify_registry's bidirectional check: a partial
    override that declares fewer families than the registry is legitimate (the dropped
    families simply are not evaluated), so requiring every REGISTERED resolver to be declared
    would reject it. The bundled catalog's completeness is the two-directional invariant that
    test_eligibility_resolve pins. Deferred imports avoid the resolve -> catalog cycle.
    """
    from boardwatch.eligibility.facts import Facts
    from boardwatch.eligibility.resolve import registry

    entries = registry()
    fields = Facts.model_fields
    for family in catalog.families:
        if family.id not in entries:
            raise CatalogError(f"{origin}: family {family.id!r} has no resolver")
        if family.fact not in fields:
            raise CatalogError(
                f"{origin}: family {family.id!r} declares fact {family.fact!r}, which is not "
                "a field on Facts"
            )


def _family(
    raw: dict[str, Any],
    origin: str,
    cues: tuple[str, ...],
    idioms: tuple[re.Pattern[str], ...],
) -> FamilySpec:
    family_id = str(raw.get("id", "")).strip()
    if not family_id:
        raise CatalogError(f"{origin}: a family entry is missing 'id'")
    where = f"{origin}: family {family_id!r}"
    fact = str(raw.get("fact", "")).strip()
    if not fact:
        raise CatalogError(f"{where} is missing 'fact'")
    answer_type = str(raw.get("answer_type", "")).strip()
    if not answer_type:
        raise CatalogError(f"{where} is missing 'answer_type'")
    if answer_type not in _ANSWER_TYPES:
        raise CatalogError(f"{where} has unknown answer_type {answer_type!r}")
    default_policy = str(raw.get("default_policy", "")).strip()
    if default_policy not in _POLICIES:
        raise CatalogError(f"{where} has unknown default_policy {default_policy!r}")
    question = str(raw.get("question", "")).strip()
    if not question:
        raise CatalogError(f"{where} is missing 'question'")
    label = str(raw.get("label", "")).strip()
    if not label:
        raise CatalogError(f"{where} is missing 'label'")
    # Validated rather than coerced: a ceiling that arrives as "3" or as -1 would silently
    # disable or invert the band, and the band is invisible in the verdict counts (it moves
    # rows between `ineligible` and `uncertain`, both of which are non-delivery states from
    # the catalog's point of view), so a bad value would not surface anywhere.
    raw_ceiling = raw.get("near_miss_years_ceiling", 0)
    if isinstance(raw_ceiling, bool) or not isinstance(raw_ceiling, int):
        raise CatalogError(
            f"{where} has non-integer near_miss_years_ceiling {raw_ceiling!r}"
        )
    if raw_ceiling < 0:
        raise CatalogError(
            f"{where} has negative near_miss_years_ceiling {raw_ceiling!r}"
        )
    near_miss_years_ceiling = raw_ceiling
    season_months_by_hemisphere = _season_months(raw.get("season_months"), where)

    tier = str(raw.get("tier", "")).strip()
    if not tier:
        raise CatalogError(f"{where} is missing 'tier'")
    if tier not in _TIERS:
        raise CatalogError(f"{where} has unknown tier {tier!r}")
    raw_applies_to = raw.get("applies_to")
    if tier == "field":
        if not isinstance(raw_applies_to, list) or not raw_applies_to:
            raise CatalogError(
                f"{where} is a field-tier family and must declare a non-empty 'applies_to'"
            )
        for entry in raw_applies_to:
            # An unquoted `no` is a YAML 1.1 boolean; str(False) would silently name the
            # career field "False", which is outside any closed career_fields vocabulary.
            if not isinstance(entry, str):
                raise CatalogError(
                    f"{where}: applies_to entry {entry!r} loaded as {type(entry).__name__}, "
                    "not a string. QUOTE it: unquoted no/yes/on/off/true/false are YAML "
                    "booleans"
                )
        applies_to = frozenset(entry.strip() for entry in raw_applies_to)
        if "" in applies_to:
            raise CatalogError(f"{where}: 'applies_to' has a blank entry")
    else:
        if raw_applies_to is not None:
            raise CatalogError(
                f"{where}: only a field-tier family may declare 'applies_to', not a {tier!r} one"
            )
        applies_to = frozenset()

    fields = _fields(raw.get("fields"), where, answer_type)
    vocabulary = raw.get("implies_vocabulary")
    if not isinstance(vocabulary, list) or not vocabulary:
        raise CatalogError(f"{where} must declare a non-empty 'implies_vocabulary'")
    declared = frozenset(str(value) for value in vocabulary)
    groups = _groups(raw.get("exclusive_groups"), where, declared)
    refinement_groups = _groups(
        raw.get("refinement_groups"), where, declared,
        key="refinement_groups", label="refinement group",
    )
    shared_group_members = frozenset(
        member for group in groups for member in group
    ) & frozenset(member for group in refinement_groups for member in group)
    if shared_group_members:
        member = min(shared_group_members)
        raise CatalogError(
            f"{where}: {member!r} appears in both exclusive and refinement groups, which "
            "would make the conflict rewrite order-dependent"
        )

    raw_patterns = raw.get("patterns")
    if not isinstance(raw_patterns, list) or not raw_patterns:
        raise CatalogError(f"{where} declares no patterns")
    patterns: list[PatternSpec] = []
    seen_patterns: set[str] = set()
    for raw_pattern in raw_patterns:
        if not isinstance(raw_pattern, dict):
            raise CatalogError(f"{where}: pattern entries must be mappings")
        pattern = _pattern(raw_pattern, family_id, where, declared, cues, idioms)
        if pattern.id in seen_patterns:
            raise CatalogError(f"{where}: duplicate pattern id {pattern.id!r}")
        seen_patterns.add(pattern.id)
        patterns.append(pattern)
    by_id = {pattern.id: pattern for pattern in patterns}
    for pattern in patterns:
        if pattern.hedged_as is None:
            continue
        target = by_id.get(pattern.hedged_as)
        # The carried row takes the target's rule id, implies, text and resolver branch, so it
        # must be a real `preferred` pattern here and read every value the source captures.
        if (
            target is None
            or target.requiredness != "preferred"
            or not pattern.hedged_by_tail
            or not (
                target.carrier
                or set(pattern.regex.groupindex) <= set(target.regex.groupindex)
            )
        ):
            raise CatalogError(
                f"{where}: pattern {pattern.id!r} hedged_as {pattern.hedged_as!r} must name a "
                "preferred pattern of this family that captures what it captures, beside a "
                "non-empty hedged_by_tail"
            )
        # A carried bar is carried on its ONE-LINE hedge too (`detect`), so every one-line
        # suppression of it must be a hedge: anything else would be carried as a preference.
        hedges = {rx.pattern for rx in pattern.hedged_by_tail}
        if target.carrier and not {rx.pattern for rx in pattern.suppressed_by_unit} <= hedges:
            raise CatalogError(
                f"{where}: {pattern.id!r} is hedged_as a carrier pattern, so its "
                "suppressed_by_unit may hold only its hedged_by_tail hedges"
            )
    for pattern in patterns:
        if pattern.bounded_above_as is None and not pattern.bounded_above_by:
            continue
        target = by_id.get(pattern.bounded_above_as or "")
        # The carried row takes the target's rule id, implies and resolver branch, so it must be a
        # real `required` ceiling here, and one that is not itself a bar a ceiling can reach.
        if (
            target is None
            or target.requiredness != "required"
            or target.bounded_above_by
            or not pattern.bounded_above_by
        ):
            raise CatalogError(
                f"{where}: pattern {pattern.id!r} bounded_above_as "
                f"{pattern.bounded_above_as!r} must name a required pattern of this family that "
                "carries no bounded_above_by itself, beside a non-empty bounded_above_by"
            )
    for pattern in patterns:
        for sibling in pattern.yields_to:
            # Mutual yielding would drop both rows, and the bar with them.
            if (
                sibling == pattern.id
                or sibling not in by_id
                or pattern.id in by_id[sibling].yields_to
            ):
                raise CatalogError(
                    f"{where}: pattern {pattern.id!r} yields_to {sibling!r}, which must be another "
                    "pattern of this family that does not yield back to it"
                )
    named = {pattern.hedged_as for pattern in patterns}
    for pattern in patterns:
        if pattern.carrier and pattern.id not in named:
            raise CatalogError(
                f"{where}: {pattern.id!r} is a carrier pattern that no pattern is hedged_as, "
                "so it could never write a row"
            )

    relations: list[dict[str, str]] = []
    for relation in raw.get("superset_relations") or []:
        if not isinstance(relation, dict):
            raise CatalogError(f"{where}: superset_relations entries must be mappings")
        relations.append({str(k): str(v) for k, v in relation.items()})

    study_fields = _study_fields(raw.get("fields_of_study"), where)
    return FamilySpec(
        id=family_id, label=label, fact=fact, answer_type=answer_type,
        default_policy=default_policy, question=question, fields=fields,
        implies_vocabulary=declared, exclusive_groups=groups,
        refinement_groups=refinement_groups, patterns=tuple(patterns),
        superset_relations=tuple(relations),
        tier=tier, applies_to=applies_to,
        near_miss_years_ceiling=near_miss_years_ceiling,
        fields_of_study=study_fields,
        related_fields_of_study=_groups(
            raw.get("related_fields_of_study"), where,
            frozenset(spec.id for spec in study_fields),
            key="related_fields_of_study", label="related fields group",
        ),
        related_field_escapes=_regex_list(
            raw.get("related_field_escapes"), where, "related_field_escapes"
        ),
        season_months_by_hemisphere=season_months_by_hemisphere,
        # The declared default IS `northern`: today's only behaviour, and the F9 rule for an
        # absent or unresolvable hemisphere alike. A family that declares no table parses this
        # to `{}`, exactly the `near_miss_years_ceiling`-style "absent behaves as before" rule.
        season_months=season_months_by_hemisphere.get("northern", {}),
        route_degrees=_route_degrees(raw.get("route_degrees"), where),
        ladder_label=_ladder_label(raw.get("ladder_label"), where),
        combination_escape=_one_regex(raw, "combination_escape", where),
        credit_before_count=_one_regex(raw, "credit_before_count", where),
        combination_years=_combination_years(raw.get("combination_years"), where),
        credit_worth_verb=_one_regex(raw, "credit_worth_verb", where),
        each_higher_degree=_one_regex(raw, "each_higher_degree", where),
        degree_replaced=_one_regex(raw, "degree_replaced", where),
        route_link=_one_regex(raw, "route_link", where),
        ability_route=_one_regex(raw, "ability_route", where),
        study_route=_one_regex(raw, "study_route", where),
        beginner_route=_one_regex(raw, "beginner_route", where),
        preference_heading=_one_regex(raw, "preference_heading", where),
        preference_section_end=_one_regex(raw, "preference_section_end", where),
        preference_mandate=_one_regex(raw, "preference_mandate", where),
        degree_alone_or=_one_regex(raw, "degree_alone_or", where),
        later_rung=_later_rung(raw.get("later_rung"), where),
        entry_route=_one_regex(raw, "entry_route", where),
    )


def _one_regex(raw: Mapping[str, object], key: str, where: str) -> re.Pattern[str] | None:
    return _regex_list([raw[key]], where, key)[0] if key in raw else None


def _combination_years(raw: object, where: str) -> dict[str, int]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not all(type(n) is int and n > 0 for n in raw.values()):
        raise CatalogError(f"{where}: 'combination_years' must map a degree choice to whole years")
    return {str(choice): years for choice, years in raw.items()}


def _route_degrees(raw: object, where: str) -> dict[str, re.Pattern[str]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise CatalogError(f"{where}: 'route_degrees' must map a degree choice to a regex")
    return {
        str(choice): _regex_list([body], where, "route_degrees")[0] for choice, body in raw.items()
    }


def _ladder_label(raw: object, where: str) -> re.Pattern[str] | None:
    if raw is None:
        return None
    label = _regex_list([raw], where, "ladder_label")[0]
    if "rung" not in label.groupindex:
        raise CatalogError(f"{where}: 'ladder_label' must capture the level in a group 'rung'")
    return label


def _later_rung(raw: object, where: str) -> re.Pattern[str] | None:
    if raw is None:
        return None
    rung = _regex_list([raw], where, "later_rung")[0]
    if "noun" not in rung.groupindex:
        raise CatalogError(f"{where}: 'later_rung' must capture the role in a group 'noun'")
    return rung


#: F9's closed hemisphere vocabulary. A `season_months` table under any other key is a catalog
#: authoring error, not a new bucket -- caught here rather than silently never selected.
_HEMISPHERES = frozenset({"northern", "southern"})

#: The closed season vocabulary a `season_months` table may declare. `resolve._season_ordinal`
#: reads a posting's season word straight against the table's keys, so an unknown key would be
#: a new bucket the catalog invented at load -- and a misspelt one (`sumer`) a season the
#: resolver could never match, a permanent abstain that raises nothing.
_SEASONS = frozenset({"spring", "summer", "fall", "autumn", "winter"})


def _season_months(raw: object, where: str) -> dict[str, dict[str, tuple[int, int]]]:
    """F9 (T156, 2026-09-23 review): the season->month mapping as hemisphere-keyed catalog data.

    `{}` for a family that declares none, the same "absent behaves as before" rule
    `near_miss_years_ceiling` follows. Validated rather than coerced, for the identical reason:
    a malformed window would silently mis-resolve a graduation bound and the family's own
    verdict is the only place that would ever show it.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise CatalogError(f"{where}: 'season_months' must be a non-empty mapping")
    result: dict[str, dict[str, tuple[int, int]]] = {}
    for hemisphere, seasons in raw.items():
        if hemisphere not in _HEMISPHERES:
            raise CatalogError(
                f"{where}: 'season_months' has unknown hemisphere {hemisphere!r}"
            )
        if not isinstance(seasons, dict) or not seasons:
            raise CatalogError(
                f"{where}: 'season_months.{hemisphere}' must be a non-empty mapping"
            )
        parsed: dict[str, tuple[int, int]] = {}
        for season, window in seasons.items():
            if not isinstance(season, str) or season not in _SEASONS:
                raise CatalogError(
                    f"{where}: 'season_months.{hemisphere}' has unknown season {season!r}"
                )
            if (
                not isinstance(window, list)
                or len(window) != 2
                or any(isinstance(month, bool) or not isinstance(month, int) for month in window)
                or any(month < 1 or month > 12 for month in window)
            ):
                raise CatalogError(
                    f"{where}: 'season_months.{hemisphere}.{season}' must be "
                    "[first_month, last_month], each 1-12"
                )
            parsed[season] = (window[0], window[1])
        result[hemisphere] = parsed
    return result


def _study_fields(raw: object, where: str) -> tuple[StudyFieldSpec, ...]:
    """The field-of-study vocabulary, or an empty tuple for a family that declares none.

    Each entry needs at least one surface: an id nothing can match is an answer a user could
    store and the resolver could then never recognise in a posting, which is a permanent
    abstain that raises nothing.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list) or not raw:
        raise CatalogError(f"{where}: 'fields_of_study' must be a non-empty list")
    specs: list[StudyFieldSpec] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise CatalogError(f"{where}: fields_of_study entries must be mappings")
        study_id = str(entry.get("id", "")).strip()
        if not study_id:
            raise CatalogError(f"{where}: a fields_of_study entry is missing 'id'")
        if study_id in seen:
            raise CatalogError(f"{where}: duplicate field of study {study_id!r}")
        seen.add(study_id)
        surfaces = _regex_list(
            entry.get("surfaces"), f"{where}: field of study {study_id!r}", "surfaces"
        )
        if not surfaces:
            raise CatalogError(
                f"{where}: field of study {study_id!r} declares no 'surfaces', so no posting "
                "could ever name it"
            )
        specs.append(StudyFieldSpec(id=study_id, surfaces=surfaces))
    return tuple(specs)


def _fields(raw: object, where: str, answer_type: str) -> tuple[FieldSpec, ...]:
    """Every family declares 'fields', including the scalar ones.

    A uniform field list is what lets `init` dispatch over exactly two prompt call sites
    as families grow (D-P2-8), which is also what keeps R11's pin constant.
    """
    if not isinstance(raw, list) or not raw:
        raise CatalogError(f"{where} must declare a non-empty 'fields' list")
    fields: list[FieldSpec] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise CatalogError(f"{where}: field entries must be mappings")
        name = str(entry.get("name", "")).strip()
        field_type = str(entry.get("type", "")).strip()
        if not name:
            raise CatalogError(f"{where}: a field is missing 'name'")
        if field_type not in _FIELD_TYPES:
            raise CatalogError(f"{where}: field {name!r} has unknown type {field_type!r}")
        choices = tuple(str(choice) for choice in (entry.get("choices") or ()))
        if field_type in ("choice", "choice_set") and not choices:
            raise CatalogError(f"{where}: field {name!r} declares no 'choices'")
        ranks = {str(k): int(v) for k, v in (entry.get("ranks") or {}).items()}
        for ranked in ranks:
            if ranked not in choices:
                raise CatalogError(
                    f"{where}: field {name!r} ranks a value that is not a choice: {ranked!r}"
                )
        raw_countries = entry.get("countries", {})
        if not isinstance(raw_countries, dict):
            raise CatalogError(f"{where}: field {name!r} countries must be a mapping")
        countries: dict[str, frozenset[str]] = {}
        for choice, codes in raw_countries.items():
            if choice not in choices:
                raise CatalogError(
                    f"{where}: field {name!r} gives countries to a value that is not a choice: "
                    f"{choice!r}"
                )
            if not isinstance(codes, list) or not codes or not all(
                isinstance(code, str) and re.fullmatch("[A-Z]{3}", code) for code in codes
            ):
                raise CatalogError(
                    f"{where}: field {name!r} choice {choice!r} needs ISO-3 country codes"
                )
            countries[choice] = frozenset(codes)
        fields.append(
            FieldSpec(
                name=name, type=field_type, choices=choices, ranks=ranks, countries=countries
            )
        )
    if answer_type == "structured":
        if len(fields) < 2:
            raise CatalogError(f"{where}: a structured family needs at least two fields")
    elif len(fields) != 1 or fields[0].type != answer_type:
        raise CatalogError(
            f"{where}: a non-structured family needs exactly one field whose type equals "
            f"its answer_type {answer_type!r}"
        )
    return tuple(fields)


def _groups(
    raw: object,
    where: str,
    declared: frozenset[str],
    *,
    key: str = "exclusive_groups",
    label: str = "exclusive group",
) -> tuple[frozenset[str], ...]:
    """A PARTITION of `declared`: disjoint groups of at least two declared members.

    `key` and `label` name the block in every message and change nothing else. The
    relatedness partition reuses this because it wants the identical shape and the identical
    at-most-one-group rule: a field of study in two related-groups would make relatedness
    depend on which group was consulted first.
    """
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise CatalogError(f"{where}: '{key}' must be a list")
    groups: list[frozenset[str]] = []
    membership: dict[str, int] = {}
    for index, group in enumerate(raw):
        if not isinstance(group, list):
            raise CatalogError(f"{where}: {key} entries must be lists")
        members = [str(member) for member in group]
        if len(members) < 2:
            raise CatalogError(f"{where}: {label} {index} has fewer than 2 members")
        if len(set(members)) != len(members):
            raise CatalogError(f"{where}: {label} {index} repeats a member")
        for member in members:
            if member not in declared:
                raise CatalogError(
                    f"{where}: {label} member {member!r} is outside the family's "
                    "declared vocabulary"
                )
            if member in membership:
                raise CatalogError(
                    f"{where}: {member!r} appears in more than one group, which would make "
                    "the conflict rewrite order-dependent"
                )
            membership[member] = index
        groups.append(frozenset(members))
    return tuple(groups)


def _pattern(
    raw: dict[str, Any],
    family_id: str,
    where: str,
    declared: frozenset[str],
    cues: tuple[str, ...],
    idioms: tuple[re.Pattern[str], ...],
) -> PatternSpec:
    pattern_id = str(raw.get("id", "")).strip()
    if not pattern_id:
        raise CatalogError(f"{where}: a pattern is missing 'id'")
    requiredness = str(raw.get("requiredness", "")).strip()
    if requiredness not in _REQUIREDNESS:
        raise CatalogError(f"{where}: pattern {pattern_id!r} has unknown requiredness")
    implies = str(raw.get("implies", "")).strip()
    if implies not in declared:
        raise CatalogError(
            f"{where}: pattern {pattern_id!r} implies {implies!r}, outside the family's "
            "declared vocabulary"
        )
    scope = str(raw.get("scope", "")).strip()
    if scope not in _SCOPES:
        raise CatalogError(f"{where}: pattern {pattern_id!r} has unknown scope {scope!r}")
    requirement_text = str(raw.get("requirement_text", "")).strip()
    if not requirement_text:
        raise CatalogError(f"{where}: pattern {pattern_id!r} is missing 'requirement_text'")
    carrier = raw.get("carrier", False)
    if not isinstance(carrier, bool):
        raise CatalogError(f"{where}: pattern {pattern_id!r} 'carrier' must be true or false")
    unmet_abstains = raw.get("unmet_abstains", False)
    if not isinstance(unmet_abstains, bool):
        raise CatalogError(
            f"{where}: pattern {pattern_id!r} 'unmet_abstains' must be true or false"
        )
    body = str(raw.get("pattern", ""))
    if carrier:
        # Every value it renders comes from the bar it carries, so its text names none.
        if body or requiredness != "preferred" or "{" in requirement_text:
            raise CatalogError(
                f"{where}: {pattern_id!r} is a carrier pattern, so it must be `preferred`, "
                "declare no 'pattern', and name no placeholder in its requirement_text"
            )
        body = "(?!)"
    elif not body:
        raise CatalogError(f"{where}: pattern {pattern_id!r} is missing 'pattern'")
    try:
        regex = re.compile(body, re.IGNORECASE)
    except re.error as exc:
        raise CatalogError(
            f"{where}: pattern {pattern_id!r} does not compile: {exc}"
        ) from exc
    at = f"{where}: pattern {pattern_id!r}"
    required_rank = raw.get("required_rank")
    return PatternSpec(
        id=pattern_id, family=family_id, requiredness=requiredness, implies=implies,
        scope=scope, regex=regex, requirement_text=requirement_text,
        jurisdiction=_optional_str(raw.get("jurisdiction")),
        required_scheme=_optional_str(raw.get("required_scheme")),
        required_level=_optional_str(raw.get("required_level")),
        required_accesses=tuple(str(a) for a in (raw.get("required_accesses") or ())),
        required_rank=None if required_rank is None else int(required_rank),
        suppressed_by=_regex_list(raw.get("suppressed_by"), at, "suppressed_by"),
        suppressed_by_unit=_regex_list(
            raw.get("suppressed_by_unit"), at, "suppressed_by_unit"
        ),
        suppressed_by_sentence=_regex_list(
            raw.get("suppressed_by_sentence"), at, "suppressed_by_sentence"
        ),
        suppressed_by_predicate=_regex_list(
            raw.get("suppressed_by_predicate"), at, "suppressed_by_predicate"
        ),
        subject_suppressors=_regex_list(
            raw.get("subject_suppressors"), at, "subject_suppressors"
        ),
        abstain_by=_regex_list(raw.get("abstain_by"), at, "abstain_by"),
        abstain_by_sentence=_regex_list(
            raw.get("abstain_by_sentence"), at, "abstain_by_sentence"
        ),
        abstain_by_adjacent=_regex_list(
            raw.get("abstain_by_adjacent"), at, "abstain_by_adjacent"
        ),
        jurisdiction_map={
            str(k): str(v) for k, v in (raw.get("jurisdiction_map") or {}).items()
        },
        consumes_cues=_consumed_cues(raw.get("consumes_cues"), at, cues),
        cue_idioms=idioms,
        hedged_by_tail=_regex_list(raw.get("hedged_by_tail"), at, "hedged_by_tail"),
        hedged_as=_optional_str(raw.get("hedged_as")),
        bounded_above_by=_regex_list(raw.get("bounded_above_by"), at, "bounded_above_by"),
        bounded_above_as=_optional_str(raw.get("bounded_above_as")),
        carrier=carrier,
        yields_to=tuple(str(x) for x in (raw.get("yields_to") or ())),
        unmet_abstains=unmet_abstains,
    )


def _regex_list(raw: object, where: str, key: str) -> tuple[re.Pattern[str], ...]:
    """Compile a list of regexes, rejecting a bare string (prototype finding 31).

    A bare string is iterable, so `subject_suppressors: "our team"` silently compiled one
    regex per character, one of which was a space that matched every unit, and the family
    stopped producing rows with nothing raised. A list is the only accepted shape.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise CatalogError(
            f"{where}: {key} must be a list of patterns, got {type(raw).__name__}"
        )
    compiled: list[re.Pattern[str]] = []
    for entry in raw:
        try:
            compiled.append(re.compile(str(entry), re.IGNORECASE))
        except re.error as exc:
            raise CatalogError(
                f"{where}: {key} pattern {entry!r} does not compile: {exc}"
            ) from exc
    return tuple(compiled)


def _consumed_cues(
    raw: object, where: str, cues: tuple[str, ...]
) -> tuple[str, ...]:
    """Validate `consumes_cues` at LOAD time, because both failure modes are SILENT
    (prototype finding 59).

    Unquoted `no` is a YAML 1.1 boolean, so it arrives as False, str(False) is "False",
    and the `no` cue is never consumed; and an entry that is not a declared negation cue
    could never be consumed by anything, so a typo is a guard that does nothing. Both
    return a wrong `eligible` with zero rows and nothing raised, so both fail here.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise CatalogError(
            f"{where}: consumes_cues must be a list, got {type(raw).__name__}"
        )
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            raise CatalogError(
                f"{where}: consumes_cues entry {entry!r} loaded as {type(entry).__name__}, "
                "not a string. QUOTE it: unquoted no/yes/on/off/true/false are YAML booleans"
            )
        if entry not in cues:
            raise CatalogError(
                f"{where}: consumes_cues names {entry!r}, which is not a declared negation "
                "cue, so it could never be consumed"
            )
        out.append(entry)
    return tuple(out)


def _optional_str(value: object) -> str | None:
    return None if value is None else str(value)


def _version_of(document: object) -> str:
    """SHA-256 of the CANONICAL parsed document combined with CATALOG_REVISION.

    Same construction as extract/taxonomy.py:95-103. Formatting and mapping key order
    never matter; content does, including pattern order.
    """
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(
        f"{canonical}|catalog_revision={CATALOG_REVISION}".encode()
    ).hexdigest()
