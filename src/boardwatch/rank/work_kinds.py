"""What kind of work a title names, for a filter on the Jobs page (T538).

A label and nothing more: no gate, rank or verdict reads it. A user with role families of their own
(`role-taxonomy.yaml`) gets those; a user of a field boardwatch ships knowledge for gets that
field's kinds from `work_kinds.yaml`; anyone else gets none, and the page offers no such filter.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from functools import cache
from importlib.resources import files

import yaml

from boardwatch.rank.role_taxonomy import RoleFamily, RoleTaxonomy, words_pattern

WORK_KINDS_FILE = "work_kinds.yaml"


@cache
def _bundled() -> dict[str, tuple[RoleFamily, ...]]:
    raw = yaml.safe_load(
        files("boardwatch.rank").joinpath(WORK_KINDS_FILE).read_text(encoding="utf-8")
    )
    return {
        field: tuple(
            RoleFamily(kind["name"], words := tuple(kind["title_words"]), words_pattern(words))
            for kind in kinds
        )
        for field, kinds in raw["fields"].items()
    }


def work_kinds(taxonomy: RoleTaxonomy | None) -> tuple[RoleFamily, ...]:
    """The kinds this user's titles are read for."""
    if taxonomy is None:
        return ()
    return _bundled().get(taxonomy.field, ()) if taxonomy.bundled else taxonomy.families


def kinds_named(title: str, kinds: Sequence[RoleFamily]) -> list[str]:
    """Every kind `title` names, in the list's order and in words for the page."""
    return [_words(kind.id) for kind in kinds if kind.pattern.search(title)]


def _words(name: str) -> str:
    """A bundled kind is named in words already; a user's own family by a lowercase token."""
    return name if name[:1].isupper() else re.sub("[-_]", " ", name).capitalize()
