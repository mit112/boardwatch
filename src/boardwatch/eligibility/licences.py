"""Declared credentials only. Nothing here decides permission to practise."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)

from boardwatch.rank.location_data import US_STATE_ABBREVS

# Nursing vocabulary v1. A scheme here identifies the applicant's declaration only.
# Membership, reciprocity and recognition are deliberately unspecified.
LICENCE_CATALOG_VERSION = 1
JURISDICTIONS = frozenset(f"US-{state.upper()}" for state in US_STATE_ABBREVS)
COMPACT_SCHEMES = {"rn": ("nlc",), "lpn": ("nlc",)}


class ProfessionalLicence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: str
    jurisdiction: str
    status: Literal["active", "pending", "expired", "not_held", "eligible_to_obtain"]
    compact: str | None = None
    eligible_to_obtain: StrictBool | None = None
    obtainable_within_days: Annotated[StrictInt, Field(ge=0)] | None = None
    expires_on: date | None = None

    @field_validator("expires_on", mode="before")
    @classmethod
    def iso_date(cls, value: object) -> object:
        # Pydantic also accepts Unix timestamps. Only calendar dates are declarations.
        if value is None or type(value) is date:
            return value
        if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
            raise ValueError("expected YYYY-MM-DD")
        return value

    @model_validator(mode="after")
    def check_record(self) -> Self:
        if self.type not in COMPACT_SCHEMES:
            raise ValueError(f"expected a credential from {sorted(COMPACT_SCHEMES)}")
        if self.jurisdiction not in JURISDICTIONS:
            raise ValueError("expected a US jurisdiction such as US-TX")
        if self.compact is not None and (
            self.status != "active" or self.compact not in COMPACT_SCHEMES[self.type]
        ):
            raise ValueError("a compact privilege requires an active, supported credential")
        if self.eligible_to_obtain is False and (
            self.status == "eligible_to_obtain" or self.obtainable_within_days is not None
        ):
            raise ValueError("conflicting declarations of obtainability")
        return self


class LicenceInventory(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    complete: StrictBool
    entries: tuple[ProfessionalLicence, ...]

    @field_validator("entries")
    @classmethod
    def distinct(cls, entries: tuple[ProfessionalLicence, ...]) -> tuple[ProfessionalLicence, ...]:
        if len({(entry.type, entry.jurisdiction) for entry in entries}) != len(entries):
            raise ValueError("provide one record per credential and jurisdiction")
        return entries
