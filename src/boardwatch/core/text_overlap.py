"""How much of two job descriptions is the same text."""

from __future__ import annotations

from boardwatch.core.normalize import normalize_body

_SHINGLE_WORDS = 5


def _shingles(text: str) -> frozenset[tuple[str, ...]]:
    words = normalize_body(text).split()
    last = max(1, len(words) - _SHINGLE_WORDS + 1)
    return frozenset(tuple(words[i : i + _SHINGLE_WORDS]) for i in range(last) if words)


def body_overlap(a: str, b: str) -> float:
    """Jaccard similarity of the two bodies' five-word runs, 0.0 to 1.0. An empty body shares
    nothing with anything, another empty one included: absence is not evidence of sameness."""
    left, right = _shingles(a), _shingles(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)
