"""Whether two postings name one place: `rank/same_place`. A wrong "yes" hides an open job."""

from __future__ import annotations

import pytest

from boardwatch.rank.same_place import may_be_same_place, same_city


@pytest.mark.parametrize(("a", "b"), [
    (["Austin, TX"], ["US,TX,Austin"]),
    (["Austin, TX"], ["Austin, Texas, United States"]),
    (["US,TX,Austin"], ["Austin, Texas, United States"]),
    (["New York, NY"], ["HQ - New York City"]),
    (["New York, NY"], ["US, NY, New York"]),
    (["New York, NY"], ["New York, New York"]),
    (["New York, NY"], ["New York City Metropolitan Area"]),
    (["New York, NY"], ["NYC"]),
    (["Cedar Rapids, IA"], ["US-IA-CEDAR RAPIDS-193 ~ 1120 X"]),
    (["San Jose, CA"], ["San Jose (CA)"]),
    (["Houston, TX"], ["Greater Houston"]),
    (["San Francisco, CA"], ["San Francisco Bay Area"]),
    (["Winston-Salem, NC"], ["HQ - Winston-Salem, NC"]),
    (["Washington, D.C."], ["Washington, DC"]),
    (["Denver, CO", "Austin, TX"], ["Austin, TX"]),
    (["Kansas City, MO"], ["Kansas City, Missouri"]),
    (["Bala Cynwyd, PA"], ["Bala-Cynwyd, PA"]),
    (["Fort Meade, MD"], ["US-MD-Fort Meade"]),
    (["Andover, MA"], ["US-MA-ANDOVER-AN1 ~ 350 Lowell St ~ AN1 ESSEX BLDG"]),
    (["Miami Beach, FL"], ["US-FL-Miami-Beach"]),
    (["Austin, TX"], ["TX-Austin"]),
    (["Burlington, MA"], ["Burlington Massachusetts"]),
    (["Irving, TX"], ["Irving Texas United States"]),
    (["Jersey City, NJ"], ["Jersey City New Jersey United States"]),
    (["San Juan, PR"], ["San Juan, Puerto Rico, Puerto Rico, Puerto Rico"]),
    (["San Francisco, CA"], ["San Francisco - In-Office"]),
    (["Lebanon, PA"], ["Lebanon, Pennsylvania, United States"]),
])
def test_one_city_written_two_ways(a: list[str], b: list[str]) -> None:
    for left, right in ((a, b), (b, a)):
        assert same_city(left, right)
        assert may_be_same_place(left, right)


@pytest.mark.parametrize(("a", "b"), [
    ("Miami, FL", "Miami Lakes, FL"),
    ("Kansas City, MO", "North Kansas City, MO"),
    ("York, PA", "New York, NY"),
    ("Palm Beach, FL", "Palm Beach Gardens, FL"),
    ("Union, NJ", "Union City, NJ"),
    ("Columbus, OH", "Columbus, GA"),
    ("Hybrid - Austin", "Hybrid - Denver"),
    ("Austin, TX", "US, NY, New York"),
    ("Cambridge, MA", "Cambridge, England, United Kingdom"),
    ("Albany, New York", "New York, NY"),
    ("Lebanon, PA", "Harleysville, PA"),
    ("Salem, NC", "Winston-Salem, NC"),
    ("Hudson, NY", "Croton-on-Hudson, NY"),
    ("Bedford, NY", "Bedford-Stuyvesant, NY"),
    ("Miami, FL", "Miami-Dade County, FL"),
    ("Miami, FL", "US-FL-Miami-Beach"),
    ("Lebanon, PA", "Lebanon, NH"),
    ("Toronto, ON, Canada", "New Jersey, United States"),
    ("Fort Washington, PA", "Fort Meade, MD"),
])
def test_two_places(a: str, b: str) -> None:
    for left, right in (([a], [b]), ([b], [a])):
        assert not same_city(left, right)
        assert not may_be_same_place(left, right)


@pytest.mark.parametrize(("a", "b"), [
    (["Remote"], ["Austin, TX"]),
    (["United States"], ["Austin, TX"]),
    ([], ["Austin, TX"]),
    (["Texas, United States"], ["Austin, TX"]),
    (["Texas"], ["Remote"]),
    (["California, United States"], ["Remote - United States & Canada"]),
])
def test_a_side_with_no_city_may_be_the_same_place(a: list[str], b: list[str]) -> None:
    for left, right in ((a, b), (b, a)):
        assert not same_city(left, right)
        assert may_be_same_place(left, right)


@pytest.mark.parametrize(("a", "b"), [
    ("Texas, United States", "Denver, CO"),
    ("New York", "Austin, TX"),
    ("Connecticut, United States", "North Carolina, United States"),
])
def test_a_side_with_no_city_in_another_state_is_another_place(a: str, b: str) -> None:
    for left, right in (([a], [b]), ([b], [a])):
        assert not same_city(left, right)
        assert not may_be_same_place(left, right)
