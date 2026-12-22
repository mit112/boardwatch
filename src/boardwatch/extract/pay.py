"""The pay range a job's own text lists, for display and for a filter the reader sets.

Never an eligibility or ranking input. A range is read only when both ends are there, so one figure
("up to $10,000 a year for care") is never taken for a salary. No range found means exactly that:
the text may still state pay in another form.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Literal, NamedTuple

Period = Literal["year", "hour"]


class Pay(NamedTuple):
    low: float
    high: float
    period: Period
    #: The currency sign as the text prints it. No conversion is ever made.
    sign: str


#: The columns a board fills name a code, the text a sign. Any other code is left to the text.
_SIGNS = {"USD": "$", "GBP": "£", "EUR": "€"}

_AMOUNT = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{4,6}(?:\.\d+)?|\d{2,3}(?:\.\d+)?)\s?([kK]\b)?"
_UNIT = (
    r"(?:\s*(?:/|per|an?)?\s*(?:year|yr|annum|annually|hour|hr|h)\b\.?|\s*(?:USD|GBP|EUR)\b)*"
)
_CODE = r"(?:US|USD\s?)?"
_RANGE = re.compile(
    # Not after a letter, so CA$, A$ and HK$ are not read as US dollars.
    rf"(?<![A-Za-z$£€]){_CODE}([$£€])\s?{_AMOUNT}{_UNIT}"
    rf"\s*\\?(?:-{{1,2}}|–|—|\bto\b|\band\b)\s*{_CODE}[$£€]?\s?{_AMOUNT}"
    r"(?!\s?(?:million|billion|[mMbB]\b)|[\d,]*\d|\s*(?:CAD|AUD|NZD|SGD|HKD|TWD|MXN|BRL)\b"
    # A period we do not convert is not read as one we know.
    r"|\s*(?:USD|GBP|EUR)?\s*(?:(?:/|per|an?|each)\s*(?:day|diem|week|wk|month|mo)\b|(?:daily|weekly|monthly)\b))"
)
#: What has to stand near two small figures before they are an hourly rate and not a price.
_RATE_WORDS = re.compile(
    r"\b(?:hour|hourly|hrs?|pay|range|rate|wage|salary|compensation)\b", re.IGNORECASE
)
_HOUR_WORDS = re.compile(r"\b(?:hour|hourly|hrs?)\b", re.IGNORECASE)
_OTHER_PERIOD = re.compile(
    r"\b(?:per diem|day rate|(?:daily|weekly|monthly)\s+(?:base\s+)?"
    r"(?:pay|rate|wage|salary|range|compensation))\b",
    re.IGNORECASE,
)
#: Money that is an employer's and not a wage, when nothing in the same sentence speaks of pay.
_OTHER_MONEY = re.compile(
    r"\b(?:budgets?|revenues?|funding|grants?|loans?|donations?|invoices?)\b", re.IGNORECASE
)
_PAY_WORDS = re.compile(
    r"\b(?:pay|paid|salary|salaries|wages?|compensation|base|annual(?:ly)?|OTE|year|yr|hour|hourly|hr)\b",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"[.!?;]\s")

_YEAR = (20_000.0, 900_000.0)
_HOUR = (10.0, 300.0)


def _figure(digits: str, thousands: str | None) -> float:
    return float(digits.replace(",", "")) * (1000 if thousands else 1)


def pay_in_text(text: str) -> Pay | None:
    """The first range in `text` that can be a wage, or None."""
    for match in _RANGE.finditer(text):
        sign, low_digits, low_k, high_digits, high_k = match.groups()
        # "$150-200k": the K belongs to both ends when the first is too small to stand alone.
        shared = high_k if _figure(low_digits, None) < 1000 else None
        low, high = _figure(low_digits, low_k or shared), _figure(high_digits, high_k)
        if low > high:
            continue
        before = text[max(0, match.start() - 80) : match.start()]
        after = text[match.end() : match.end() + 40]
        if low >= _YEAR[0] and high <= _YEAR[1]:
            own = _SENTENCE_END.split(before)[-1] + match[0] + _SENTENCE_END.split(after)[0]
            if _OTHER_MONEY.search(own) and not _PAY_WORDS.search(own):
                continue
            return Pay(low, high, "year", sign)
        around = before + match[0] + after
        if low >= _HOUR[0] and high <= _HOUR[1] and _RATE_WORDS.search(around):
            if _OTHER_PERIOD.search(around) and not _HOUR_WORDS.search(around):
                continue
            return Pay(low, high, "hour", sign)
    return None


def pay_in_columns(
    low: Decimal | None, high: Decimal | None, currency: str | None, period: str | None
) -> Pay | None:
    """The range the board itself filed, given both ends, and a currency and period we know."""
    sign = _SIGNS.get((currency or "").upper())
    if low is None or high is None or sign is None or low > high:
        return None
    if period == "year":
        return Pay(float(low), float(high), "year", sign)
    if period == "hour":
        return Pay(float(low), float(high), "hour", sign)
    return None
