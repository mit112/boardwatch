"""The pay range read from a job's own text or its board's columns.

Every text is the shape of a real posting's sentence, with the employer taken out. The expected
figures are the ones the sentence states.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from boardwatch.extract.pay import Pay, pay_in_columns, pay_in_text


@pytest.mark.parametrize(
    ("text", "low", "high", "period", "sign"),
    [
        ("The base salary range is $110,500–$160,000 (Seattle base).", 110_500, 160_000, "year", "$"),
        ("Pay: $92,400.00 - $112,000.00 per year", 92_400, 112_000, "year", "$"),
        ("the selected city is $100320 - $177840 annually.", 100_320, 177_840, "year", "$"),
        ("$59K/yr - $99K/yr", 59_000, 99_000, "year", "$"),
        ("Competitive salary ($190K–$230K base)", 190_000, 230_000, "year", "$"),
        ("we pay $150-200k plus equity", 150_000, 200_000, "year", "$"),
        ("USD $43.27 - $45.19 / Hour", 43.27, 45.19, "hour", "$"),
        ("Hiring Range:\n$22.29 - $32.04", 22.29, 32.04, "hour", "$"),
        ("salary between €89,400/year and €108,500/year", 89_400, 108_500, "year", "€"),
        ("Salary: £45,000 to £60,000", 45_000, 60_000, "year", "£"),
        ("is $79,000 and $119,000", 79_000, 119_000, "year", "$"),
        # The first range that can be a wage, not the first range.
        ("We raised $20-$30 million. Pay is $120,000 - $150,000.", 120_000, 150_000, "year", "$"),
        (
            "Manage client budgets of $50,000–$100,000. Base salary is $120,000–$150,000.",
            120_000, 150_000, "year", "$",
        ),
        ("Weekly Hours\n40\nExpected Starting Pay Range\n$16.75 - $20.27", 16.75, 20.27, "hour", "$"),
        ("You own a budget. Pay: $90,000 - $110,000", 90_000, 110_000, "year", "$"),
        ("Paid weekly. Rate: $25 - $30 per hour", 25, 30, "hour", "$"),
        ("CAN: $218,420—$302,840 CAD\nUS: $180,000—$250,000 USD", 180_000, 250_000, "year", "$"),
    ],
)
def test_a_stated_range_is_read(text: str, low: float, high: float, period: str, sign: str) -> None:
    assert pay_in_text(text) == Pay(low, high, period, sign)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "text",
    [
        "Annual sales over $1 billion through 60+ offices.",
        "Customers of $50 to $100 million in revenue",
        "Fertility HRA (up to $10,000 per year)",
        "Referral bonus of $1,000 to $5,000",
        "Tickets cost $20 - $40 at the door",
        "Salary: CA$120,000 - CA$150,000",
        "Salary: $150,000 - $120,000",
        "Our $401 to 900 people",
        "Pay: $100–$150 per day",
        "Pay: $100 - $150/day",
        "Daily pay range: $200 - $250",
        "Salary: $20,000 - $25,000 per month",
        "Manage client budgets of $50,000–$100,000.",
        "",
    ],
)
def test_money_that_is_no_pay_range_is_not_read(text: str) -> None:
    assert pay_in_text(text) is None


def test_the_columns_need_both_ends_and_a_currency_and_period_we_know() -> None:
    low, high = Decimal(94_700), Decimal(142_100)
    assert pay_in_columns(low, high, "USD", "year") == Pay(94_700, 142_100, "year", "$")
    assert pay_in_columns(low, high, "CAD", "year") is None
    assert pay_in_columns(low, high, "USD", "month") is None
    assert pay_in_columns(low, None, "USD", "year") is None
    assert pay_in_columns(None, None, None, None) is None
