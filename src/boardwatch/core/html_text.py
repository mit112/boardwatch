"""HTML → text behind selectolax (§3.3, §6.3-6).

Block-level elements produce line separators; inline tags merge into contiguous
text; entities are decoded by the parser. Basic correctness only is P0 — the
malformed-HTML fidelity suite is owned by P2 (§6.3-6); no robustness beyond
what selectolax gives for free.

Text a reader is never shown is dropped (T388, D-737): `<noscript>`, `<template>`, the `hidden`
attribute, and an inline `style` that hides the element, read the way a browser reads one
attribute. `aria-hidden="true"` is KEPT: it hides text from screen readers only, and a browser
shows it (T387 found whole job descriptions under it). After assembly, zero-width characters,
bidi embeddings, overrides and isolates, and tag characters are removed. A zero-width joiner stays
between two emoji, and a zero-width joiner or non-joiner between two letters of a script that
spells with them (Arabic, Persian, the Indic scripts). A body without any of these keeps its exact
bytes.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from html import unescape

from selectolax.parser import HTMLParser, Node

_BLOCK_TAGS = frozenset(
    {
        "p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
        "br", "table", "tr", "th", "td", "section", "article", "blockquote",
        "pre", "header", "footer", "hr",
    }
)
_DROP_TAGS = frozenset({"script", "style"})
_HTML_TAG_START = re.compile(r"</?[A-Za-z]|<![A-Za-z-]")
_OPEN_TAG = re.compile(r"<([A-Za-z][^\s/<>]*)(?:[\s/][^<>]*)?>")
_CLOSE_TAG = re.compile(r"</([A-Za-z][^\s/<>]*)\s*>")
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
    "source", "track", "wbr",
})

#: What an inline `style` can say to hide an element (T387). Closed catalog.
STYLE_CLASSES = (
    "display_none", "visibility_hidden", "opacity_0", "font_size_0", "color_transparent",
    "zero_clip", "off_page", "zero_height_overflow",
)
#: Classes a descendant can undo by setting the property again, so they hide TEXT, not a subtree.
_INHERITED = frozenset({"visibility_hidden", "font_size_0", "color_transparent"})
#: Reported by `element_classes`, never dropped: a browser shows it (the owner's ruling, D-737).
_KEPT = frozenset({"aria_hidden"})

# One CSS token at a time: an unquoted `url(...)` (a `/*` inside it is not a comment), a comment
# (an unclosed one runs to the end), a string (likewise), a parenthesis, a semicolon, or a run of
# anything else. A `;` inside a string or `(...)` is not a declaration's end.
_CSS_TOKEN = re.compile(
    r"""url\(\s*[^\s"'()]*\s*\)|/\*.*?(?:\*/|$)|"(?:\\.|[^"\\])*"?|'(?:\\.|[^'\\])*'?"""
    r"""|[();]|(?:(?!url\()[^"'();/])+|.""",
    re.DOTALL | re.IGNORECASE,
)
_IMPORTANT = re.compile(r"!\s*important\s*$")
#: Where `_declarations` lists its `!important` properties; no property name holds a `!`.
_IMPORTANT_KEY = "!important"
_NUMBER = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))([a-z%]*)$")
_POSITIONED = frozenset({"absolute", "fixed", "relative"})
_LENGTH_UNITS = frozenset(
    {"px", "em", "rem", "ex", "ch", "vw", "vh", "vmin", "vmax", "pt", "pc", "in", "cm", "mm", "q",
     "%"}
)
#: Inline by default: `height` does not apply to them unless their `display` changes.
_INLINE_TAGS = frozenset(
    {
        "a", "abbr", "b", "bdi", "bdo", "big", "cite", "code", "data", "dfn", "em", "font", "i",
        "kbd", "label", "mark", "q", "s", "samp", "small", "span", "strike", "strong", "sub", "sup",
        "time", "tt", "u", "var",
    }
)
#: Font sizes that scale the parent's, so they cannot undo an inherited `font-size: 0`.
_RELATIVE_FONT_UNITS = frozenset({"em", "ex", "ch", "%"})
_FONT_SIZE_INHERITS = frozenset({"inherit", "unset", "revert", "revert-layer", "smaller", "larger"})
_FONT_KEYWORDS = frozenset(
    {"xx-small", "x-small", "small", "medium", "large", "x-large", "xx-large", "xxx-large"}
)
#: `color` values that keep the inherited colour rather than set a new one.
_COLOR_INHERITS = frozenset({"", "inherit", "unset", "currentcolor", "revert", "revert-layer"})

_EMOJI = "\u2600-\u27bf\u2b00-\u2bff\ufe0f\U0001f000-\U0001faff"
# Scripts whose spelling uses the zero-width (non-)joiner: Arabic and its extensions, Syriac,
# Thaana, NKo, the Indic blocks, Myanmar, Khmer, Mongolian, and Arabic presentation forms.
_JOINING = "\u0600-\u08ff\u0900-\u0dff\u1000-\u109f\u1780-\u18af\ufb50-\ufdff\ufe70-\ufefc"
_INVISIBLE_CHARS = {
    "zero_width": re.compile(
        rf"[\u200b\u2060\ufeff]"
        rf"|(?<![{_JOINING}])\u200c|\u200c(?![{_JOINING}])"
        rf"|(?<![{_EMOJI}{_JOINING}])\u200d|\u200d(?![{_EMOJI}{_JOINING}])"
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


def unescape_html_field(value: str, *, outer_encoded: bool = False) -> str:
    """Recover wholly escaped markup in a provider HTML field.

    Leave real markup intact so quoted tags stay text. Greenhouse applies an
    outer entity encoding to its content field, even when it contains plain text.
    """
    if "&" not in value or _HTML_TAG_START.search(value):
        return value
    decoded = unescape(value)
    # An opening-tag shape alone can be an encoded comparison in prose.
    closed = {tag.casefold() for tag in _CLOSE_TAG.findall(decoded)}
    if any(
        (tag := match.group(1).casefold()) in closed or tag in _VOID_TAGS
        for match in _OPEN_TAG.finditer(decoded)
    ):
        return decoded
    if outer_encoded and not _HTML_TAG_START.search(decoded):
        return unescape_html_field(decoded)
    return value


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
    has_visible_text = False
    gap: int | None = None
    while child is not None:
        start = len(parts)
        if child.tag == "-text":
            text = child.text_content or ""
            if not hiding:
                parts.append(text.replace("\n", " "))
            elif text.isspace() and has_visible_text:
                # Separate visible children of this hidden parent without adding a space
                # at its edges, where it could split a word in the surrounding text.
                gap = start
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
        if hiding and (not has_visible_text or gap is not None) and any(
            _has_visible_text(parts[index]) for index in range(start, len(parts))
        ):
            has_visible_text = True
            if gap is not None:
                parts.insert(gap, " ")
                gap = None
        child = child.next


def _has_visible_text(text: str) -> bool:
    for pattern in _INVISIBLE_CHARS.values():
        text = pattern.sub("", text)
    return bool(text.strip())


def _number(value: str) -> tuple[float, str] | None:
    match = _NUMBER.match(value.strip())
    return (float(match.group(1)), match.group(2)) if match else None


def _length(value: str) -> float | None:
    """A CSS length in its own unit; None when it is not a valid one (a non-zero length needs a
    unit, as in standards mode)."""
    parsed = _number(value)
    if parsed is None:
        return None
    number, unit = parsed
    if (unit or number != 0) and unit not in _LENGTH_UNITS:
        return None
    return number


def _declarations(style: str) -> dict[str, str]:
    """Property -> value, read the way a browser reads one `style` attribute.

    Comments out (an unclosed one runs to the end), case folded, a `;` inside a string or
    parentheses kept, and the last declaration wins unless an earlier one of the same property is
    `!important` and the later one is not. A property's position is where it last took effect.
    """
    out: dict[str, str] = {}
    important: set[str] = set()
    current: list[str] = []
    depth = 0
    declarations: list[str] = []
    for token in _CSS_TOKEN.findall(style):
        if token.startswith("/*"):
            current.append(" ")
            continue
        if token == ";" and depth == 0:
            declarations.append("".join(current))
            current = []
            continue
        if token == "(":
            depth += 1
        elif token == ")" and depth:
            depth -= 1
        current.append(token)
    declarations.append("".join(current))
    for declaration in declarations:
        name, sep, value = declaration.lower().partition(":")
        if not sep:
            continue
        name = name.strip()
        is_important = _IMPORTANT.search(value) is not None
        if name in important and not is_important:
            continue
        out.pop(name, None)
        out[name] = _IMPORTANT.sub("", value).strip()
        if is_important:
            important.add(name)
    if important:
        out[_IMPORTANT_KEY] = " ".join(sorted(important))
    return out


def _top_level_tokens(value: str) -> list[str]:
    """`value` split at whitespace outside parentheses, so `calc(1rem + 0px)` stays one token."""
    tokens: list[str] = []
    current: list[str] = []
    depth = 0
    for char in value:
        if char.isspace() and depth == 0:
            if current:
                tokens.append("".join(current))
                current = []
            continue
        if char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        current.append(char)
    if current:
        tokens.append("".join(current))
    return tokens


def _font_size(d: dict[str, str]) -> str | None:
    """The font size the declarations set: `font-size` or the `font` shorthand.

    An `!important` one beats one that is not; otherwise the later one wins. A function in the
    shorthand (`calc()`, `var()`) is returned whole, so it never reads as a zero size.
    """
    names = [name for name in d if name in ("font-size", "font")]
    if not names:
        return None
    important = set(d.get(_IMPORTANT_KEY, "").split()).intersection(names)
    winner = important.pop() if len(important) == 1 else names[-1]
    if winner == "font-size":
        return d["font-size"]
    for token in _top_level_tokens(d["font"]):
        size = token.split("/")[0]
        if "(" in size:
            return size
        if size in _FONT_KEYWORDS or size in _FONT_SIZE_INHERITS or _length(size) is not None:
            return size
    return d["font"]


def _paints_text(d: dict[str, str]) -> bool:
    """Text with `color: transparent` still shows through a background, stroke, fill or shadow."""
    return (
        "text" in d.get("background-clip", "")
        or "text" in d.get("-webkit-background-clip", "")
        or _strokes(d)
        or d.get("-webkit-text-fill-color", "currentcolor") not in ("transparent", "currentcolor")
        or d.get("text-shadow", "none") != "none"
    )


def _strokes(d: dict[str, str]) -> bool:
    """A `-webkit-text-stroke` wider than zero; an unreadable width counts as one."""
    width = d.get("-webkit-text-stroke-width")
    if width is None and "-webkit-text-stroke" in d:
        tokens = _top_level_tokens(d["-webkit-text-stroke"])
        width = next((t for t in tokens if _length(t) is not None), tokens[0] if tokens else "")
    return width is not None and _length(width) != 0


def style_classes(style: str, *, inline: bool = False) -> frozenset[str]:
    """The `STYLE_CLASSES` one inline `style` attribute declares on its own element.

    `inline` says the element is inline by default (`_INLINE_TAGS`), so `height` does not apply
    to it unless the style makes it a box.
    """
    d = _declarations(style)
    found: set[str] = set()
    position = d.get("position")
    if d.get("display") == "none":
        found.add("display_none")
    if d.get("visibility") in ("hidden", "collapse"):
        found.add("visibility_hidden")
    opacity = _number(d.get("opacity", ""))
    if opacity is not None and opacity[0] == 0 and opacity[1] in ("", "%"):
        found.add("opacity_0")
    size = _font_size(d)
    if size is not None and _length(size) == 0:
        found.add("font_size_0")
    if d.get("color") == "transparent" and not _paints_text(d):
        found.add("color_transparent")
    clip = d.get("clip", "")
    # `clip` applies only to an absolutely positioned element.
    if (
        position in ("absolute", "fixed")
        and clip.startswith("rect(")
        and all(_length(v) == 0 for v in re.split(r"[\s,]+", clip[5:].rstrip(")").strip()))
    ):
        found.add("zero_clip")
    clip_path = d.get("clip-path", "")
    inset = _length(clip_path[6:].rstrip(")")) if clip_path.startswith("inset(") else None
    if clip_path.endswith("%)") and inset is not None and inset >= 50:
        found.add("zero_clip")

    def far_off(prop: str) -> bool:
        return (n := _length(d.get(prop, ""))) is not None and n <= -999

    # `left`/`top`/`right` move only a positioned element, and `left` wins over `right`.
    # `margin-left` and `text-indent` are not read: a long paragraph still shows the part of its
    # text that wraps back on screen.
    if position in _POSITIONED and (
        far_off("left") or far_off("top") or (far_off("right") and d.get("left", "auto") == "auto")
    ):
        found.add("off_page")
    zero_height = any(_length(d.get(p, "")) == 0 for p in ("height", "max-height"))
    # Padding is drawn inside the clip, and `min-height` overrides `height`.
    padded = any(
        (n := _length(v)) is None or n != 0
        for p in ("padding", "padding-top", "padding-bottom", "min-height")
        for v in d.get(p, "0").split()
    )
    boxed = (
        not inline
        or d.get("display", "inline") not in ("inline", "contents")
        or position in ("absolute", "fixed")
        or d.get("float", "none") != "none"
    )
    clipped = "hidden" in (d.get("overflow"), d.get("overflow-y"))
    if zero_height and boxed and not padded and clipped:
        found.add("zero_height_overflow")
    return frozenset(found)


def element_classes(node: Node) -> tuple[str, ...]:
    """Every hidden class this element's own markup declares, `aria_hidden` included.

    Reads each attribute's FIRST occurrence, as an HTML parser keeps it (`node.attrs`, not
    `node.attributes`, which keeps the last).
    """
    if node.tag in ("noscript", "template"):
        return (str(node.tag),)
    attrs = node.attrs
    style = attrs.get("style") or ""
    has_hidden = "hidden" in attrs
    aria = attrs.get("aria-hidden")
    if not style and not has_hidden and aria is None:
        return ()
    found: list[str] = []
    styled = style_classes(style, inline=node.tag in _INLINE_TAGS) if style else frozenset()
    # An author `display` overrides the browser's own `[hidden] { display: none }`, and
    # `hidden="until-found"` is collapsed text the reader can open.
    if has_hidden and (attrs.get("hidden") or "").strip().lower() != "until-found" and (
        "display" not in _declarations(style) or "display_none" in styled
    ):
        found.append("hidden_attr")
    if (aria or "").strip().lower() == "true":
        found.append("aria_hidden")
    found.extend(c for c in STYLE_CLASSES if c in styled)
    return tuple(found)


def _inherit(node: Node, classes: tuple[str, ...], hiding: frozenset[str]) -> frozenset[str]:
    """The inherited classes in force inside `node`: its own switch some on, or undo them."""
    if not hiding and not _INHERITED.intersection(classes):
        return hiding
    attrs = node.attrs
    d = _declarations(attrs.get("style") or "")
    out = set(hiding)
    out.update(c for c in classes if c in _INHERITED)
    if d.get("visibility") == "visible":
        out.discard("visibility_hidden")
    color = d.get("color")
    if "color_transparent" not in classes and (
        (color is not None and color not in _COLOR_INHERITS)
        or _paints_text(d)
        or (color is None and node.tag == "a" and "href" in attrs)  # the browser's link colour
        or (color is None and node.tag == "font" and attrs.get("color"))
    ):
        out.discard("color_transparent")
    size = _font_size(d)
    # Any size that does not scale the parent's undoes it; an unreadable one (`calc()`, `var()`)
    # counts as undoing, so text is kept when in doubt.
    scales = size is not None and (
        size in _FONT_SIZE_INHERITS
        or ((parsed := _number(size)) is not None and parsed[1] in _RELATIVE_FONT_UNITS)
    )
    if "font_size_0" not in classes and (
        (size is not None and not scales)
        or (size is None and node.tag == "font" and attrs.get("size"))
    ):
        out.discard("font_size_0")
    return frozenset(out)
