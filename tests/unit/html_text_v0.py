"""`html_to_text` exactly as it stood before T388 (D-737), frozen for comparison.

The golden test requires the T388 function to return these bytes for every input without hidden
markup or invisible characters, and the T387 census tests use it to build the bodies the census
measured. Never edit it to follow the production function: its whole value is that it does not.
"""

from __future__ import annotations

from selectolax.parser import HTMLParser, Node

_BLOCK_TAGS = frozenset(
    {
        "p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
        "br", "table", "tr", "th", "td", "section", "article", "blockquote",
        "pre", "header", "footer", "hr",
    }
)
_DROP_TAGS = frozenset({"script", "style"})


def html_to_text_v0(html: str) -> str:
    if not html or not html.strip():
        return ""
    tree = HTMLParser(html)
    root = tree.body if tree.body is not None else tree.root
    if root is None:
        return ""
    parts: list[str] = []
    _collect(root, parts)
    lines = (" ".join(chunk.split()) for chunk in "".join(parts).split("\n"))
    return "\n".join(line for line in lines if line)


def _collect(node: Node, parts: list[str]) -> None:
    child = node.child
    while child is not None:
        if child.tag == "-text":
            parts.append((child.text_content or "").replace("\n", " "))
        elif child.tag not in _DROP_TAGS:
            is_block = child.tag in _BLOCK_TAGS
            if is_block:
                parts.append("\n")
            _collect(child, parts)
            if is_block:
                parts.append("\n")
        child = child.next
