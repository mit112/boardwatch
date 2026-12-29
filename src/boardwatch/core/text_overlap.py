"""How much of two job descriptions is the same text."""

from __future__ import annotations

import hashlib

from boardwatch.core.normalize import normalize_body

_SHINGLE_WORDS = 5


Shingles = frozenset[tuple[str, ...]]


def shingles(text: str) -> Shingles:
    """The body's five-word runs. Read once for a body compared with many (`shingle_overlap`)."""
    words = normalize_body(text).split()
    last = max(1, len(words) - _SHINGLE_WORDS + 1)
    return frozenset(tuple(words[i : i + _SHINGLE_WORDS]) for i in range(last) if words)


def shingle_overlap(left: Shingles, right: Shingles) -> float:
    """Jaccard similarity, 0.0 to 1.0. An empty body shares nothing with anything, another empty
    one included: absence is not evidence of sameness."""
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def body_overlap(a: str, b: str) -> float:
    return shingle_overlap(shingles(a), shingles(b))


def text_digest(text: str) -> str:
    """Stands for a text in the key of a remembered answer, so that no body is kept in memory."""
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()
