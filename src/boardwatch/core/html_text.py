"""HTML → text behind selectolax (§3.3, §6.3-6).

Block-level elements produce line separators; inline tags merge into contiguous
text; entities are decoded by the parser. Basic correctness only is P0 — the
malformed-HTML fidelity suite is owned by P2 (§6.3-6); no robustness beyond
what selectolax gives for free.

Text a reader is never shown is dropped (T388, D-737): `<noscript>`, `<template>`, the `hidden`
attribute, and an inline `style` that hides the element, read the way a browser reads one
attribute. `aria-hidden="true"` is KEPT: it hides text from screen readers only, and a browser
shows it (T387 found whole job descriptions under it). After assembly, zero-width characters,
bidi embeddings, overrides and isolates, and tag characters are removed; a zero-width joiner
stays only between two emoji. A body without any of these keeps its exact bytes.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from selectolax.parser import HTMLParser, Node

_BLOCK_TAGS = frozenset(
    {
        "p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
        "br", "table", "tr", "th", "td", "section", "article", "blockquote",
        "pre", "header", "footer", "hr",
    }
)
_DROP_TAGS = frozenset({"script", "style"})

#: What an inline `style` can say to hide an element (T387). Closed catalog.
STYLE_CLASSES = (
    "display_none", "visibility_hidden", "opacity_0", "font_size_0", "color_transparent",
    "zero_clip", "off_page", "zero_height_overflow",
)
#: Classes a descendant can undo by setting the property again, so they hide TEXT, not a subtree.
_INHERITED = frozenset({"visibility_hidden", "font_size_0", "color_transparent"})
#: Reported by `element_classes`, never dropped: a browser shows it (the owner's ruling, D-737).
_KEPT = frozenset({"aria_hidden"})

_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_IMPORTANT = re.compile(r"!\s*important\s*$")
_NUMBER = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+))([a-z%]*)$")
_POSITIONED = frozenset({"absolute", "fixed", "relative"})
#: Font sizes that do not scale the parent's, so they undo an inherited `font-size: 0`.
_ABSOLUTE_FONT_UNITS = frozenset(
    {"px", "pt", "pc", "in", "cm", "mm", "q", "rem", "vw", "vh", "vmin", "vmax"}
)
_FONT_KEYWORDS = frozenset(
    {"xx-small", "x-small", "small", "medium", "large", "x-large", "xx-large", "xxx-large"}
)
#: `color` values that keep the inherited colour rather than set a new one.
_COLOR_INHERITS = frozenset({"", "inherit", "unset", "currentcolor", "revert", "revert-layer"})

_EMOJI = "\u2600-\u27bf\u2b00-\u2bff\ufe0f\U0001f000-\U0001faff"
_INVISIBLE_CHARS = {
    "zero_width": re.compile(
        rf"[\u200b\u200c\u2060\ufeff]|(?<![{_EMOJI}])\u200d|\u200d(?![{_EMOJI}])"
    ),
    "bidi_control": re.compile("[\u202a-\u202e\u2066-\u2069]"),
    "tag_character": re.compile("[\U000e0000-\U000e007f]"),
}


@dataclass(frozen=True)
class HiddenReport:
    """What `html_to_text` drops from one document, by class.

    `elements` counts each element that starts hiding its text: the outermost one of a dropped
    subtree, or the one that switches an inherited class on. `characters` counts removed
    characters. `kept` counts `aria-hidden` elements, which stay in the text.
    """

    elements: Counter[str] = field(default_factory=Counter)
    characters: Counter[str] = field(default_factory=Counter)
    kept: Counter[str] = field(default_factory=Counter)


def html_to_text(html: str) -> str:
    return _convert(html, None)


def hidden_report(html: str) -> HiddenReport:
    report = HiddenReport()
    _convert(html, report)
    return report


def _convert(html: str, report: HiddenReport | None) -> str:
    if not html or not html.strip():
        return ""
    tree = HTMLParser(html)
    root = tree.body if tree.body is not None else tree.root
    if root is None:
        return ""
    parts: list[str] = []
    _collect(root, parts, frozenset(), report)
    text = "".join(parts)
    for name, pattern in _INVISIBLE_CHARS.items():
        if report is not None:
            report.characters[name] += len(pattern.findall(text))
        text = pattern.sub("", text)
    lines = (" ".join(chunk.split()) for chunk in text.split("\n"))
    return "\n".join(line for line in lines if line)


def _collect(
    node: Node, parts: list[str], hiding: frozenset[str], report: HiddenReport | None
) -> None:
    """Append the subtree's text. `hiding` holds the inherited classes in force here."""
    child = node.child
    while child is not None:
        if child.tag == "-text":
            if not hiding:
                parts.append((child.text_content or "").replace("\n", " "))
        elif child.tag not in _DROP_TAGS:
            is_block = child.tag in _BLOCK_TAGS
            if is_block:
                parts.append("\n")
            classes = element_classes(child)
            dropped = [c for c in classes if c not in _INHERITED and c not in _KEPT]
            if report is not None:
                report.kept.update(c for c in classes if c in _KEPT)
            if dropped:
                # The whole subtree goes. A block keeps its line break, so the text on either
                # side does not run together; an inline element leaves none, as in a browser.
                if report is not None:
                    report.elements.update(dropped)
            else:
                inherited = _inherit(child, classes, hiding)
                if report is not None:
                    report.elements.update(inherited - hiding)
                _collect(child, parts, inherited, report)
            if is_block:
                parts.append("\n")
        child = child.next


def _length(value: str) -> float | None:
    """A CSS number with an optional unit, in its own unit; None when it is not one."""
    match = _NUMBER.match(value.strip())
    return float(match.group(1)) if match else None


def _declarations(style: str) -> dict[str, str]:
    """Property -> value, read the way a browser reads one `style` attribute.

    Comments out, case folded, the last declaration wins unless an earlier one of the same
    property is `!important` and the later one is not.
    """
    out: dict[str, str] = {}
    important: set[str] = set()
    for declaration in _CSS_COMMENT.sub("", style).lower().split(";"):
        name, sep, value = declaration.partition(":")
        if not sep:
            continue
        name = name.strip()
        is_important = _IMPORTANT.search(value) is not None
        if name in important and not is_important:
            continue
        out[name] = _IMPORTANT.sub("", value).strip()
        if is_important:
            important.add(name)
    return out


def style_classes(style: str) -> frozenset[str]:
    """The `STYLE_CLASSES` one inline `style` attribute declares on its own element."""
    d = _declarations(style)
    found: set[str] = set()
    positioned = d.get("position") in _POSITIONED
    if d.get("display") == "none":
        found.add("display_none")
    if d.get("visibility") in ("hidden", "collapse"):
        found.add("visibility_hidden")
    if _length(d.get("opacity", "")) == 0:
        found.add("opacity_0")
    if _length(d.get("font-size", "")) == 0:
        found.add("font_size_0")
    if d.get("color") == "transparent":
        found.add("color_transparent")
    clip = d.get("clip", "")
    # `clip` applies only to an absolutely positioned element.
    if (
        d.get("position") in ("absolute", "fixed")
        and clip.startswith("rect(")
        and all(_length(v) == 0 for v in re.split(r"[\s,]+", clip[5:].rstrip(")").strip()))
    ):
        found.add("zero_clip")
    clip_path = d.get("clip-path", "")
    inset = _length(clip_path[6:].rstrip(")")) if clip_path.startswith("inset(") else None
    if clip_path.endswith("%)") and inset is not None and inset >= 50:
        found.add("zero_clip")
    # `left`/`top`/`right` move only a positioned element. `margin-left` and `text-indent` are
    # not read: a long paragraph still shows the part of its text that wraps back on screen.
    if positioned and any(
        (n := _length(d.get(prop, ""))) is not None and n <= -999
        for prop in ("left", "top", "right")
    ):
        found.add("off_page")
    zero_height = any(_length(d.get(p, "")) == 0 for p in ("height", "max-height"))
    # Padding is drawn inside the clip, so a padded zero-height box still shows content.
    padded = any(
        (n := _length(v)) is None or n != 0
        for p in ("padding", "padding-top", "padding-bottom")
        for v in d.get(p, "0").split()
    )
    if zero_height and not padded and "hidden" in (d.get("overflow"), d.get("overflow-y")):
        found.add("zero_height_overflow")
    return frozenset(found)


def element_classes(node: Node) -> tuple[str, ...]:
    """Every hidden class this element's own markup declares, `aria_hidden` included."""
    if node.tag in ("noscript", "template"):
        return (str(node.tag),)
    attrs = node.attributes
    if not attrs:
        return ()
    found: list[str] = []
    style = attrs.get("style") or ""
    styled = style_classes(style) if style else frozenset()
    # An author `display` overrides the browser's own `[hidden] { display: none }`, and
    # `hidden="until-found"` is collapsed text the reader can open.
    hidden = attrs.get("hidden", "")
    if "hidden" in attrs and (hidden or "").strip().lower() != "until-found" and (
        "display" not in _declarations(style) or "display_none" in styled
    ):
        found.append("hidden_attr")
    if (attrs.get("aria-hidden") or "").strip().lower() == "true":
        found.append("aria_hidden")
    found.extend(c for c in STYLE_CLASSES if c in styled)
    return tuple(found)


def _inherit(node: Node, classes: tuple[str, ...], hiding: frozenset[str]) -> frozenset[str]:
    """The inherited classes in force inside `node`: its own switch some on, or undo them."""
    if not hiding and not _INHERITED.intersection(classes):
        return hiding
    attrs = node.attributes
    d = _declarations(attrs.get("style") or "")
    out = set(hiding)
    out.update(c for c in classes if c in _INHERITED)
    if d.get("visibility") == "visible":
        out.discard("visibility_hidden")
    color = d.get("color")
    if "color_transparent" not in classes and (
        (color is not None and color not in _COLOR_INHERITS)
        or (color is None and node.tag == "a" and "href" in attrs)  # the browser's link colour
        or (color is None and node.tag == "font" and attrs.get("color"))
    ):
        out.discard("color_transparent")
    size = d.get("font-size")
    match = _NUMBER.match(size.strip()) if size else None
    if "font_size_0" not in classes and (
        size in _FONT_KEYWORDS
        or (match is not None and float(match.group(1)) > 0
            and match.group(2) in _ABSOLUTE_FONT_UNITS)
        or (size is None and node.tag == "font" and attrs.get("size"))
    ):
        out.discard("font_size_0")
    return frozenset(out)
