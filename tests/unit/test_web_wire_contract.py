"""The web types against the wire the server actually sends.

`tsc` checks fixtures against `types.ts`; nothing checked the types against the server, so a
field the types declared and the server never sent shipped with a badge that could not render.
Here every GET the client names is called against a seeded store and compared with the parsed
interfaces. A declared field the server never sends, optional ones included, a null where the type
forbids one, or a value of the wrong JSON kind fails. A field the server sends and the types leave
out does not: `types.ts` types only what the page reads.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, insert, select, update

from boardwatch.core.clock import utcnow
from boardwatch.delivery.api import ApiContext
from boardwatch.lanes.base import SearchOutcome
from boardwatch.pipeline.funnel_writer import collect_run_funnel
from boardwatch.pipeline.progress import ProgressUpdate
from boardwatch.pipeline.run_status import RunStatus
from boardwatch.reports.run_funnel import (
    GateCounters,
    LaneReport,
    ScanContext,
    StageDuration,
    funnel_to_dict,
)
from boardwatch.store.applications import (
    SENT_KEYS,
    append_application_event,
    create_application,
)
from boardwatch.store.owner_holds import hold_job
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queue_state import mark_job_manual
from boardwatch.store.tables import (
    applications,
    companies,
    job_grouping_events,
    posting_events,
    posting_versions,
    postings,
    quarantined_bodies,
)
from tests.unit import test_web_server as h

ROOT = Path(__file__).resolve().parents[2]
TYPES = ROOT / "web" / "src" / "api" / "types.ts"
CLIENT = ROOT / "web" / "src" / "api" / "client.ts"

# Declared fields no answer here carries, each with its reason. An entry that IS sent fails the test.
NEVER_SENT: dict[str, str] = {
    "QueueRow.job_tier": "the seed's profile targets no level; test_api_job_tier.py pins the field",
}

# Interfaces this seed puts no object behind, each with its reason. One that gets compared fails.
UNPOPULATED = {
    "SponsorSeen": "no row carries a sponsor record in this seed",
    "JobTier": "see QueueRow.job_tier in NEVER_SENT",
    "CheckCounts": "the seed changes the profile last, so no listed row keeps a current evaluation; "
    "test_api_sponsor_seen.py compares it with the detail",
    "WaitingRow": "no run stored a list of older jobs in this seed; test_web_server.py pins the row",
    "NearMissRule": "no near-miss report is stored in this seed",
    "NearMissSample": "no near-miss report is stored in this seed",
    "RisingTerm": "the gaps comparison window holds no rising term in this seed",
    "FormQuestion": "no eligible form carries a non-standard question in this seed",
    "JdChangeRow": "compared only through its subclasses; listed so the gap is loud",
    "NearMisses": "no near-miss report is stored in this seed",
}

# GET paths in client.ts with no seeded comparison, each by name and reason.
NOT_CHECKED = {
    "/api/hello": "identity probe with no named response type in the client",
    "/api/pdf/<id>": "streams PDF bytes, not JSON; no response type",
    "/api/applications/<id>/sent/pdf": "streams the sent PDF bytes, not JSON; no response type",
}

# --------------------------------------------------------------------------- the TS reader


@dataclass(frozen=True)
class Field:
    name: str
    optional: bool
    typ: str


@dataclass
class Interface:
    name: str
    bases: tuple[str, ...] = ()
    fields: dict[str, Field] = dc_field(default_factory=dict)
    own: tuple[str, ...] = ()


_IDENT = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")


def _strip_comments(text: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if ch == "/" and nxt == "*":
            end = text.find("*/", i + 2)
            if end < 0:
                raise ValueError("unterminated block comment in types.ts")
            out.append(" ")
            i = end + 2
        elif ch == "/" and nxt == "/":
            end = text.find("\n", i)
            out.append("\n")
            i = len(text) if end < 0 else end + 1
        elif ch in "\"'":
            quote = ch
            j = i + 1
            while j < len(text) and text[j] != quote:
                j += 2 if text[j] == "\\" else 1
            out.append(text[i : j + 1])
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _split_top(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    i = 0
    while i < len(text):
        if text[i] in "\"'":
            quote = text[i]
            i += 1
            while i < len(text) and text[i] != quote:
                i += 2 if text[i] == "\\" else 1
        elif text[i] in "<([{": 
            depth += 1
        elif text[i] in ">)]}":
            depth -= 1
        elif depth == 0 and text.startswith(sep, i):
            parts.append(text[start:i])
            i += len(sep)
            start = i
            continue
        i += 1
    parts.append(text[start:])
    return parts


def _match_brace(text: str, start: int) -> int:
    depth = 0
    i = start
    while i < len(text):
        if text[i] in "\"'":
            quote = text[i]
            i += 1
            while i < len(text) and text[i] != quote:
                i += 2 if text[i] == "\\" else 1
        elif text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("unbalanced braces in types.ts")


def _parse_field(item: str, owner: str) -> Field:
    item = " ".join(item.split())
    if not item:
        raise ValueError(f"empty field in {owner}")
    match = _IDENT.match(item)
    if match is None:
        raise ValueError(f"cannot read field {item!r} in {owner}")
    name = match.group(0)
    rest = item[match.end() :].lstrip()
    optional = rest.startswith("?")
    if optional:
        rest = rest[1:].lstrip()
    if not rest.startswith(":"):
        raise ValueError(f"cannot read field {item!r} in {owner}: no colon")
    typ = " ".join(rest[1:].split())
    if not typ:
        raise ValueError(f"cannot read field {item!r} in {owner}: no type")
    return Field(name=name, optional=optional, typ=typ)


def _parse_body(body: str, owner: str) -> list[Field]:
    fields: list[Field] = []
    for chunk in _split_top(body, ";"):
        if chunk.strip():
            fields.append(_parse_field(chunk, owner))
    return fields


def parse_interfaces(text: str) -> dict[str, Interface]:
    """Every `export interface`, with fields from its bases first. Anything unreadable raises."""
    clean = _strip_comments(text)
    raw: dict[str, Interface] = {}
    pos = 0
    while True:
        match = re.search(r"\bexport\s+interface\s+([A-Za-z_$][\w$]*)", clean[pos:])
        if match is None:
            break
        name = match.group(1)
        if name in raw:
            raise ValueError(f"duplicate interface {name}")
        brace = clean.find("{", pos + match.end())
        if brace < 0:
            raise ValueError(f"interface {name} has no body")
        head = clean[pos + match.end() : brace].strip()
        bases: tuple[str, ...] = ()
        if head:
            if not head.startswith("extends"):
                raise ValueError(f"cannot read interface head {head!r} for {name}")
            words = head[len("extends") :].strip()
            if not words:
                raise ValueError(f"interface {name} extends nothing")
            bases = tuple(p.strip() for p in _split_top(words, ","))
            for base in bases:
                if _IDENT.fullmatch(base) is None:
                    raise ValueError(f"cannot read base {base!r} of {name}")
        end = _match_brace(clean, brace)
        fields = _parse_body(clean[brace + 1 : end], name)
        raw[name] = Interface(name=name, bases=bases, fields={}, own=tuple(f.name for f in fields))
        for f in fields:
            raw[name].fields[f.name] = f
        pos = end + 1
    for iface in raw.values():
        for base in iface.bases:
            if base not in raw:
                raise ValueError(f"interface {iface.name} extends unknown {base}")
    resolved: dict[str, Interface] = {}

    def resolve(iface: Interface, seen: tuple[str, ...]) -> Interface:
        if iface.name in resolved:
            return resolved[iface.name]
        if iface.name in seen:
            raise ValueError(f"interface cycle through {iface.name}")
        merged: dict[str, Field] = {}
        for base in iface.bases:
            for fname, f in resolve(raw[base], seen + (iface.name,)).fields.items():
                merged[fname] = f
        merged.update(iface.fields)
        done = Interface(name=iface.name, bases=iface.bases, fields=merged, own=iface.own)
        resolved[iface.name] = done
        return done

    for iface in raw.values():
        resolve(iface, ())
    return resolved


def _is_record(typ: str) -> bool:
    return typ.startswith("Record<")


def _is_array(typ: str) -> str | None:
    if typ.endswith("[]"):
        return typ[:-2].strip()
    match = re.fullmatch(r"Array<(.+)>", typ)
    return match.group(1).strip() if match else None


def _is_inline(typ: str) -> bool:
    return typ.startswith("{") and typ.endswith("}")


def _union_members(typ: str) -> list[str]:
    return [p.strip() for p in _split_top(typ, "|") if p.strip()]


def _kind_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _scalar_ok(value: Any, typ: str) -> bool:
    if typ == "string":
        return isinstance(value, str)
    if typ == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if typ == "boolean":
        return isinstance(value, bool)
    if typ == "null":
        return value is None
    if typ.startswith('"'):
        return isinstance(value, str) and value == json.loads(typ)
    return False


@dataclass
class _Ctx:
    interfaces: dict[str, Interface]
    compared: set[str] = dc_field(default_factory=set)
    sent: set[str] = dc_field(default_factory=set)  # "Interface.field" seen in a payload
    problems: list[str] = dc_field(default_factory=list)

    def fail(self, where: str, msg: str) -> None:
        self.problems.append(f"{where}: {msg}")


def _note(ctx: _Ctx, name: str, value: Any) -> None:
    ctx.compared.add(name)
    if isinstance(value, dict):
        ctx.sent |= {f"{name}.{key}" for key in ctx.interfaces[name].fields if key in value}


def _check_value(ctx: _Ctx, value: Any, typ: str, where: str) -> None:
    typ = " ".join(typ.split())
    while typ.startswith("(") and typ.endswith(")"):
        typ = typ[1:-1].strip()
    pieces = [p.strip() for p in _split_top(typ, "&")]
    if len(pieces) > 1:
        merged: dict[str, Field] = {}
        mergeable = True
        for piece in pieces:
            if piece in ctx.interfaces:
                _note(ctx, piece, value)
                for fname, f in ctx.interfaces[piece].fields.items():
                    merged[fname] = f
            elif _is_inline(piece):
                for f in _parse_body(piece[1:-1], where):
                    merged[f.name] = f
            else:
                mergeable = False
                break
        if mergeable and isinstance(value, dict):
            _check_object(ctx, value, list(merged.values()), where)
            return
        for piece in pieces:
            _check_value(ctx, value, piece, where)
        return
    members = _union_members(typ)
    if len(members) > 1:
        array_member = _is_array(typ)
        if isinstance(value, list) and array_member is None:
            array_members = [m for m in members if _is_array(m)]
            if array_members:
                for member in array_members:
                    _check_value(ctx, value, member, where)
                return
        if value is None and "null" in members:
            return
        before = len(ctx.problems)
        best: list[str] | None = None
        for member in members:
            trial_start = len(ctx.problems)
            compared, sent = set(ctx.compared), set(ctx.sent)
            _check_value(ctx, value, member, where)
            trial = ctx.problems[trial_start:]
            if not trial:
                del ctx.problems[before:]
                return
            ctx.compared, ctx.sent = compared, sent  # a member that did not fit proves nothing
            if best is None or len(trial) < len(best):
                best = list(trial)
        del ctx.problems[before:]
        deeper = [p for p in (best or []) if p.startswith(f"{where}/") or p.startswith(f"{where}[")]
        if deeper:
            ctx.problems.extend(p for p in (best or []) if p != f"{where}: value {_kind_of(value)} does not match {typ!r}")
        else:
            ctx.fail(where, f"value {_kind_of(value)} does not match {typ!r}")
        return
    if value is None and typ != "null":
        ctx.fail(where, f"null where the type is {typ!r}")
        return
    elem = _is_array(typ)
    if elem is not None:
        if not isinstance(value, list):
            ctx.fail(where, f"expected array for {typ!r}, got {_kind_of(value)}")
            return
        for idx, item in enumerate(value):
            _check_value(ctx, item, elem, f"{where}[{idx}]")
        return
    if _is_record(typ):
        if not isinstance(value, dict):
            ctx.fail(where, f"expected object for {typ!r}, got {_kind_of(value)}")
            return
        inner = _split_top(typ[len("Record<") : -1], ",")
        if len(inner) != 2:
            raise ValueError(f"cannot read record type {typ!r} at {where}")
        for key, item in value.items():
            _check_value(ctx, item, inner[1].strip(), f"{where}/{key}")
        return
    if _is_inline(typ):
        if not isinstance(value, dict):
            ctx.fail(where, f"expected object for inline {typ!r}, got {_kind_of(value)}")
            return
        _check_object(ctx, value, _parse_body(typ[1:-1], where), where)
        return
    if typ == "true" or typ == "false":
        want = typ == "true"
        if value is not want:
            ctx.fail(where, f"expected {typ}, got {_kind_of(value)}")
        return
    if typ in ctx.interfaces:
        if not isinstance(value, dict):
            ctx.fail(where, f"expected object {typ}, got {_kind_of(value)}")
            return
        _note(ctx, typ, value)
        _check_object(ctx, value, list(ctx.interfaces[typ].fields.values()), where)
        return
    if _scalar_ok(value, typ):
        return
    if typ in ("string", "number", "boolean", "null") or typ.startswith('"'):
        ctx.fail(where, f"value {_kind_of(value)} does not match {typ!r}")
        return
    if _IDENT.fullmatch(typ):
        raise ValueError(f"unresolved type name {typ!r} at {where}")
    # A tuple such as [number, number], or a parenthesised union already handled above.
    if typ.startswith("[") and typ.endswith("]"):
        if not isinstance(value, list):
            ctx.fail(where, f"expected tuple array for {typ!r}, got {_kind_of(value)}")
            return
        parts = [p.strip() for p in _split_top(typ[1:-1], ",")]
        if len(parts) != len(value):
            ctx.fail(where, f"tuple {typ!r} has {len(parts)} parts, value has {len(value)}")
            return
        for idx, (item, part) in enumerate(zip(value, parts, strict=True)):
            _check_value(ctx, item, part, f"{where}[{idx}]")
        return
    raise ValueError(f"cannot check type {typ!r} at {where}")


def _check_object(ctx: _Ctx, value: dict[str, Any], fields: list[Field], where: str) -> None:
    declared = {f.name: f for f in fields}
    for fname, f in declared.items():
        if fname not in value:
            if not f.optional:
                ctx.fail(f"{where}/{fname}", "required field is not sent")
            continue
        _check_value(ctx, value[fname], f.typ, f"{where}/{fname}")


def compare_payload(
    interfaces: dict[str, Interface], payload: Any, typ: str, route: str
) -> _Ctx:
    ctx = _Ctx(interfaces=interfaces)
    _check_value(ctx, payload, typ, route)
    return ctx


def _type_aliases(text: str) -> dict[str, str]:
    clean = _strip_comments(text)
    aliases: dict[str, str] = {}
    for match in re.finditer(r"\bexport\s+type\s+([A-Za-z_$][\w$]*)\s*=", clean):
        name = match.group(1)
        semi = clean.find(";", match.end())
        end = semi if semi >= 0 else len(clean)
        aliases[name] = " ".join(clean[match.end() : end].split())
    return aliases


def _expand_member(member: str, aliases: dict[str, str], depth: int = 0) -> str:
    stripped = member.strip()
    elem = _is_array(stripped)
    if elem is not None and elem in aliases and depth < 8:
        inner = _expand_member(elem, aliases, depth + 1)
        if " | " in inner:
            return f"({inner})[]"
        return f"{inner}[]"
    if stripped in aliases and depth < 8:
        return " | ".join(
            _expand_member(part, aliases, depth + 1) for part in _union_members(aliases[stripped])
        )
    return member


def expand_route_type(typ: str, aliases: dict[str, str]) -> str:
    return " | ".join(_expand_member(member, aliases) for member in _union_members(typ))


def expand_aliases(interfaces: dict[str, Interface], aliases: dict[str, str]) -> None:
    """Replace alias-typed fields with their expansion, or raise if it cannot be expanded."""
    for iface in interfaces.values():
        for fname, f in list(iface.fields.items()):
            expanded = " | ".join(
                _expand_member(member, aliases) for member in _union_members(f.typ)
            )
            if expanded != f.typ:
                iface.fields[fname] = Field(name=f.name, optional=f.optional, typ=expanded)


def client_get_routes(text: str) -> dict[str, str]:
    """GET path template -> response type expression, read from `client.ts` request calls."""
    routes: dict[str, str] = {}
    for match in re.finditer(r"(?<![A-Za-z0-9_$])request<([^;()]+?)>\(\s*([\"'`])", text, re.S):
        typ = " ".join(match.group(1).split())
        if typ == "T" or typ.startswith("T>"):
            continue
        quote = match.group(2)
        start = match.end()
        idx = start
        while idx < len(text):
            if text[idx] == "\\":
                idx += 2
                continue
            if text[idx] == quote:
                break
            idx += 1
        literal = text[start:idx]
        tail = text[idx:idx + 80]
        if '"POST"' in tail:
            continue
        path = literal
        path = re.sub(r"\$\{String\([^)]*\)\}", "<id>", path)
        path = re.sub(r"\$\{[^}]*\}", "<id>", path)
        path = path.split("?")[0]
        routes.setdefault(path, typ)
    return routes


# --------------------------------------------------------------------------- the reader tests


def test_reader_reads_optional_nullable_and_nested_names() -> None:
    parsed = parse_interfaces(
        "export interface Inner { a: string; }\n"
        "export interface Outer {\n"
        "  /* a note */\n"
        "  inner: Inner | null;\n"
        "  maybe?: number[];\n"
        "  items: Inner[];\n"
        "  lit: \"x\" |\n"
        "    \"y\";\n"
        "}\n"
    )
    outer = parsed["Outer"]
    assert outer.fields["inner"] == Field(name="inner", optional=False, typ="Inner | null")
    assert outer.fields["maybe"] == Field(name="maybe", optional=True, typ="number[]")
    assert outer.fields["items"] == Field(name="items", optional=False, typ="Inner[]")
    assert outer.fields["lit"].typ == '"x" | "y"'


def test_reader_merges_extended_interfaces() -> None:
    parsed = parse_interfaces(
        "export interface Base { id: number; name?: string; }\n"
        "export interface Child extends Base { extra: boolean; name: string; }\n"
    )
    child = parsed["Child"]
    assert list(child.fields) == ["id", "name", "extra"]
    assert child.fields["id"].typ == "number"
    assert child.fields["extra"].typ == "boolean"
    assert child.fields["name"].optional is False


def test_reader_handles_inline_objects_and_records() -> None:
    parsed = parse_interfaces(
        "export interface Bag { meta?: { ok: boolean }; counts: Record<string, number>; "
        "pair: { a: string; b: number | null }; }\n"
    )
    bag = parsed["Bag"]
    assert bag.fields["meta"].typ == "{ ok: boolean }"
    assert bag.fields["counts"].typ == "Record<string, number>"
    assert bag.fields["pair"].typ == "{ a: string; b: number | null }"


def test_reader_fails_loudly_on_what_it_cannot_read() -> None:
    with pytest.raises(ValueError, match="no colon"):
        parse_interfaces("export interface Bad { nope string; }\n")
    with pytest.raises(ValueError, match="unknown"):
        parse_interfaces("export interface Bad extends Missing { a: string; }\n")
    with pytest.raises(ValueError, match="unterminated"):
        parse_interfaces("/* never closed\nexport interface Bad { a: string; }\n")


def test_the_real_types_parse_and_every_field_type_resolves() -> None:
    interfaces = parse_interfaces(TYPES.read_text(encoding="utf-8"))
    expand_aliases(interfaces, _type_aliases(TYPES.read_text(encoding="utf-8")))
    assert "QueueRow" in interfaces
    assert "RunFunnel" in interfaces
    assert interfaces["QueueRow"].fields["judge_seniority_above_band"].optional is True
    assert interfaces["QueueRow"].fields["judge_seniority_above_band"].typ == "boolean"
    aliases = _type_aliases(TYPES.read_text(encoding="utf-8"))
    for iface in interfaces.values():
        for f in iface.fields.values():
            for member in _union_members(f.typ):
                elem = _is_array(member)
                base = elem if elem is not None else member
                if _IDENT.fullmatch(base) and base in aliases:
                    expansion = aliases[base]
                    for part in _union_members(expansion):
                        part_elem = _is_array(part)
                        part_base = part_elem if part_elem is not None else part
                        assert not _IDENT.fullmatch(part_base) or part_base in interfaces, (
                            f"{iface.name}.{f.name}: alias {base} expands to unresolved {part!r}"
                        )
                    continue
                assert not _IDENT.fullmatch(base) or base in interfaces or base in (
                    "string", "number", "boolean", "null", "true", "false",
                ), f"{iface.name}.{f.name}: unresolved {f.typ!r}"


def test_checker_flags_missing_null_and_wrong_kind() -> None:
    interfaces = parse_interfaces(
        "export interface Row { id: number; note: string | null; flag?: boolean; }\n"
    )

    def problems(payload: dict[str, Any]) -> list[str]:
        return compare_payload(interfaces, payload, "Row", "/x").problems

    assert problems({"id": 1, "note": None, "untyped": 2}) == []
    assert problems({"note": "n"}) == ["/x/id: required field is not sent"]
    assert problems({"id": None, "note": "n"}) == ["/x/id: null where the type is 'number'"]
    assert problems({"id": "one", "note": None}) == ["/x/id: value string does not match 'number'"]
    assert problems({"id": 1, "note": 3}) == ["/x/note: value number does not match 'string | null'"]


def test_checker_records_which_declared_fields_were_sent() -> None:
    interfaces = parse_interfaces("export interface Row { id: number; flag?: boolean; }\n")
    assert compare_payload(interfaces, {"id": 1}, "Row", "/x").sent == {"Row.id"}
    assert compare_payload(interfaces, {"id": 1, "flag": True}, "Row", "/x").sent == {
        "Row.id",
        "Row.flag",
    }


def test_client_routes_are_read_from_client_ts() -> None:
    routes = client_get_routes(CLIENT.read_text(encoding="utf-8"))
    assert routes["/api/queue"] == "QueueResponse"
    assert routes["/api/queue/<id>"] == "QueueDetail"
    assert routes["/api/withdrawals"] == "{ withdrawals: Withdrawal[] }"
    assert "/api/queue/skip" not in routes
    assert "/api/queue/<id>/applied" not in routes


# --------------------------------------------------------------------------- live contract

RESUME_YAML = (
    "header:\n  - \"Test Owner\"\n  - \"owner@example.com\"\n"
    "education:\n  - \"BSc Computer Science - Example University - thesis written in Rust\"\n"
    "skill_groups:\n  - label: \"Languages\"\n    items: [\"Python\"]\n"
    "entries:\n  - entry_id: \"one\"\n"
    "    heading: \"Engineer - Example Co - 2021\"\n"
    "    bullets:\n      - bullet_id: \"one-1\"\n        text: \"Built tooling\"\n"
)


def _lifetime_posting(
    conn: Any, company_id: int, key: str, *, closed_days: int | None, run_id: int
) -> int:
    now = h.NOW
    job = int(conn.execute(insert(h.jobs).values(created_at=now)).inserted_primary_key[0])
    posting = int(insert_posting(
        conn,
        company_id=company_id,
        job_id=job,
        provider_posting_id=key,
        title="Lifetime Engineer",
        normalized_title="lifetime engineer",
        url=f"https://boards.test/{key}",
        locations_json=["Boston, MA"],
        remote_policy="remote",
        posted_at=now - timedelta(days=20),
        first_seen_at=now - timedelta(days=20),
        last_seen_at=now,
        status="closed" if closed_days is not None else "open",
        closed_at=now - timedelta(days=20 - closed_days) if closed_days is not None else None,
        consecutive_missing=0,
        content_hash=f"hash-{key}",
        body_text="Lifetime body",
    ))
    conn.execute(insert(posting_events).values(
        posting_id=posting, kind="new", run_id=run_id, created_at=now - timedelta(days=20)
    ))
    if closed_days is not None:
        conn.execute(insert(posting_events).values(
            posting_id=posting, kind="closed", run_id=run_id,
            created_at=now - timedelta(days=20 - closed_days),
        ))
    return posting


def _seed_store(engine: Engine, ctx: ApiContext) -> dict[str, int]:
    """Seed every list the GET routes serve. Returns the ids the contract test needs."""
    settings = ctx.settings
    (settings.config_dir / "resume.yaml").write_text(RESUME_YAML, encoding="utf-8")
    (settings.config_dir / "answers.yaml").write_text(
        "identity:\n  full_name: 'Test Owner'\n  email: 'owner@example.com'\n"
        "questions:\n"
        "  - q: 'Are you authorized to work in the US?'\n    a: 'Yes'\n    note: 'a note'\n",
        encoding="utf-8",
    )
    sponsor = {
        "format": 1,
        "built": "2026-01-01",
        "sources": [],
        "employers": {
            "acme twin": {
                "name": "Acme Twin",
                "feins": ["1"],
                "certified_rows": 3,
                "computing_rows": 4,
                "computing_new_employment_rows": 2,
                "computing_low_wage_rows": 1,
                "secondary_entity_rows": 0,
                "naics2": "54",
                "state": "MA",
                "latest_decision": "2026-01-02",
            }
        },
    }
    (settings.config_dir / "sponsors.json").write_text(json.dumps(sponsor), encoding="utf-8")
    (settings.config_dir / "config.toml").write_text(
        "[gate]\nseniority_hold = true\n", encoding="utf-8"
    )
    out = ctx.out_root

    def pdf(key: str) -> str:
        path = out / key / "resume.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(h.PDF_BYTES)
        return str(path)

    ids: dict[str, int] = {}
    with engine.begin() as conn:
        run_id = h._run(conn)
        h._profile(conn, facts=h.BLOCKING_FACTS, policy=h.BLOCKING_POLICY)
        ids["apply"], ids["apply_job"] = h._deliver(
            conn, "apply", body=h.JD_ELIGIBLE, pdf_uri=pdf("apply"),
            facts=h.BLOCKING_FACTS, policy=h.BLOCKING_POLICY,
        )
        ids["twin"], ids["twin_job"] = h._deliver(
            conn, "twin", body=h.JD_ELIGIBLE, pdf_uri=pdf("twin"),
            facts=h.BLOCKING_FACTS, policy=h.BLOCKING_POLICY,
        )
        apply_company = int(conn.execute(
            select(postings.c.company_id).where(postings.c.id == ids["apply"])
        ).scalar_one())
        apply_hash = str(conn.execute(
            select(postings.c.content_hash).where(postings.c.id == ids["apply"])
        ).scalar_one())
        conn.execute(update(postings).where(postings.c.id == ids["twin"]).values(
            company_id=apply_company, content_hash=apply_hash
        ))
        conn.execute(update(companies).where(companies.c.id == apply_company).values(
            name="Acme Twin"
        ))
        conn.execute(update(postings).where(postings.c.id == ids["apply"]).values(
            salary_min=90_000, salary_max=120_000, salary_currency="USD", salary_period="year"
        ))
        ids["review"], ids["review_job"] = h._deliver(
            conn, "review", body=h.JD_UNCERTAIN, pdf_uri=pdf("review")
        )
        ids["senior"], ids["senior_job"] = h._deliver(
            conn, "senior", body=h.JD_ELIGIBLE, pdf_uri=pdf("senior")
        )
        h._gate(conn, ids["senior"], h.JD_ELIGIBLE, "eligible", seniority_fit="no")
        ids["manual"], ids["manual_job"] = h._deliver(
            conn, "manual", body=h.JD_ELIGIBLE, pdf_uri=pdf("manual")
        )
        rec_job = int(conn.execute(
            insert(h.jobs).values(created_at=h.NOW)
        ).inserted_primary_key[0])
        int(insert_posting(
            conn,
            company_id=apply_company,
            job_id=rec_job,
            provider_posting_id="recent",
            title="Recent Role",
            normalized_title="recent role",
            url="https://boards.test/recent",
            locations_json=["Boston, MA"],
            remote_policy="remote",
            posted_at=h.NOW - timedelta(days=3),
            first_seen_at=h.NOW - timedelta(days=5),
            last_seen_at=h.NOW,
            status="open",
            consecutive_missing=0,
            content_hash="hash-recent",
            body_text="Recent body",
        ))
        create_application(
            conn, job_id=rec_job, status="applied", source="web",
            occurred_at=utcnow() - timedelta(days=1),
        )
        create_application(
            conn, job_id=ids["twin_job"], status="applied", source="web", occurred_at=h.NOW
        )
        ids["twin_applied"], ids["twin_applied_job"] = h._deliver(
            conn, "twin-applied", body=h.JD_ELIGIBLE, pdf_uri=pdf("twin-applied"),
            judge=False,
        )
        conn.execute(update(postings).where(postings.c.id == ids["twin_applied"]).values(
            company_id=apply_company, content_hash=apply_hash
        ))
        create_application(
            conn, job_id=ids["twin_applied_job"], status="applied", source="web",
            occurred_at=h.NOW,
        )
        sent_app = create_application(
            conn,
            job_id=ids["apply_job"],
            status="applied",
            source="web",
            occurred_at=h.NOW,
            detail={"sent": {key: None for key in SENT_KEYS}},
        )
        mark_job_manual(conn, job_id=ids["manual_job"], at=h.NOW)
        hold_job(conn, job_id=ids["senior_job"], reason="a hold in this seed", at=h.NOW)
        h._deliver(
            conn, "gap1", body="We work in Python and Kubernetes.",
            delivered_at=utcnow() - timedelta(days=1), judge=False,
        )
        h._deliver(
            conn, "gap2", body="We work in Rust and Kubernetes.",
            delivered_at=utcnow() - timedelta(days=2), judge=False,
        )
        rej, _ = h._deliver(
            conn, "rej", body=h.JD_INELIGIBLE,
            facts=h.BLOCKING_FACTS, policy=h.BLOCKING_POLICY,
        )
        assert h._judge(
            conn, rej, h.JD_INELIGIBLE, facts=h.BLOCKING_FACTS, policy=h.BLOCKING_POLICY
        ) == "ineligible"
        ids["rej"] = rej
        # Its own lead: a withheld body has no verdict, so it could not also be the rejected one.
        withheld, _ = h._deliver(conn, "withheld", judge=False)
        conn.execute(insert(quarantined_bodies).values(
            posting_version_id=int(conn.execute(
                select(posting_versions.c.id).where(posting_versions.c.posting_id == withheld)
            ).scalar_one()),
            posting_id=withheld,
            markers_json=[],
            catalog_version=1,
            quarantined_at=utcnow(),
        ))
        first_version = int(conn.execute(
            select(posting_versions.c.id).where(posting_versions.c.posting_id == ids["apply"])
        ).scalar_one())
        revised = int(conn.execute(insert(posting_versions).values(
            posting_id=ids["apply"],
            content_hash="v-apply2",
            body_text=h.JD_ELIGIBLE + " v2",
            captured_at=h.NOW + timedelta(days=1),
            capture_reason="revised",
        )).inserted_primary_key[0])
        ids["diff_from"], ids["diff_to"] = first_version, revised
        conn.execute(insert(posting_events).values(
            posting_id=ids["apply"], kind="new", run_id=run_id, created_at=h.NOW
        ))
        conn.execute(insert(posting_events).values(
            posting_id=ids["apply"], kind="new", run_id=run_id, created_at=utcnow()
        ))
        h._store_form(conn, ids["review"], ["Are you authorized?", "Desired salary?"])
        withdrawn_job = h._undelivered(conn, "withdrawn-route")
        withdrawn_app = create_application(
            conn, job_id=withdrawn_job, status="applied", source="user",
            occurred_at=h.NOW,
        )
        append_application_event(
            conn,
            application_id=withdrawn_app,
            event_type="status_change",
            source="user",
            from_status="applied",
            to_status="withdrawn",
            note="role filled",
            occurred_at=h.NOW + timedelta(days=2),
        )
        conn.execute(
            update(applications)
            .where(applications.c.id == withdrawn_app)
            .values(status="withdrawn", submitted_at=h.NOW, updated_at=h.NOW)
        )
        fast_posting, fast_job = h._deliver(conn, "fastrej", body=h.JD_ELIGIBLE)
        fast_version = int(conn.execute(
            select(posting_versions.c.id).where(posting_versions.c.posting_id == fast_posting)
        ).scalar_one())
        fast_app = create_application(
            conn,
            job_id=fast_job,
            posting_version_id=fast_version,
            status="applied",
            source="user",
            occurred_at=utcnow(),
        )
        jd_app = create_application(
            conn,
            job_id=ids["apply_job"],
            posting_version_id=first_version,
            status="applied",
            source="user",
            occurred_at=h.NOW,
        )
        ids["jd_app"] = jd_app
        append_application_event(
            conn,
            application_id=fast_app,
            event_type="status_change",
            source="user",
            from_status="applied",
            to_status="rejected",
            occurred_at=utcnow() + timedelta(hours=1),
        )
        conn.execute(
            update(applications)
            .where(applications.c.id == fast_app)
            .values(status="rejected", updated_at=utcnow())
        )
        trouble, _ = h._deliver(conn, "trouble", judge=False)
        trouble_company = int(conn.execute(
            select(postings.c.company_id).where(postings.c.id == trouble)
        ).scalar_one())
        conn.execute(update(companies).where(companies.c.id == trouble_company).values(
            last_health="dead"
        ))
        conn.execute(insert(job_grouping_events).values(
            posting_id=ids["apply"],
            from_job_id=ids["twin_job"],
            to_job_id=ids["apply_job"],
            method="exact",
            algorithm_version="v1",
            evidence_json={},
            created_at=utcnow(),
        ))
        for n in range(5):
            _lifetime_posting(conn, apply_company, f"life{n}", closed_days=5 + n, run_id=run_id)
        _lifetime_posting(conn, apply_company, "life-open", closed_days=None, run_id=run_id)
        ids["run_id"], ids["sent_app"] = run_id, sent_app
    artifact = funnel_to_dict(collect_run_funnel(
        engine,
        settings,
        run_id=ids["run_id"],
        scan=ScanContext(ran=True, boards_attempted=3, boards_complete=2, boards_failed=1),
        shortlist=None,
        gate=GateCounters(
            judged=2, eligible=1, ineligible=0, uncertain=1, failed_open_batches=0
        ),
        tailored=[(ids["apply"], "Acme Twin", "Software Engineer", out, True, False)],
        tailor_failed=0,
        projection_ran=False,
        rewrite_rows=[],
        lanes=[LaneReport(
            name="probe-lane",
            counts={"found": 1},
            attempted=3,
            resolved=2,
            is_silent_outage=False,
            admitted=(("greenhouse", "acme-probe"),),
            refused=(),
            persisted_new=(("greenhouse", "acme-probe"),),
            search_pages=(("https://x.test/search", 2),),
            search_outcomes=(SearchOutcome(end="ended", failure=None, status_code=None),),
            fetch_seconds=1.5,
            apply_seconds=0.5,
            stage_elapsed_seconds=2.0,
            snapshots=1,
        )],
        stage_durations=[StageDuration(name="tailor", seconds=90.0)],
        errors=[],
        fatal=None,
    ))
    day = out / "2026-08-26"
    day.mkdir(parents=True, exist_ok=True)
    (day / f"funnel-{ids['run_id']}.json").write_text(json.dumps(artifact), encoding="utf-8")
    status = RunStatus(settings.data_dir)
    status.begin()
    status.set_run(9)
    status.stage_done("scan", 12.5)
    status.progress(ProgressUpdate(
        stage="tailor", total=10, done=3, elapsed_seconds=5.0,
        remaining_seconds=12.0, item="Acme", finished=False,
    ))
    folder = settings.data_dir / "companions"
    folder.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema": "boardwatch.companion/1",
        "name": "planner",
        "updated_at": "2026-08-26T12:00:00+00:00",
        "state": "ok",
        "summary": "all well",
        "counts": {"ready": 2},
        "items": [{
            "label": "thing", "reason": "why", "link": "https://x.test",
            "needs_owner": True,
        }],
        "history": [{"label": "2026-08-25", "counts": {"ready": 1}}],
    }
    (folder / "planner.json").write_text(json.dumps(doc), encoding="utf-8")
    return ids


@pytest.fixture()
def wire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The seeded store behind the real server; yields (live, engine, ctx, ids)."""
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path / "data"))
    from tests.conftest import write_bundled_role_taxonomy  # noqa: PLC0415

    write_bundled_role_taxonomy(tmp_path / "config")
    engine = h.get_engine(tmp_path / "data")
    h.ensure_schema(engine)
    from boardwatch.core.settings import load_settings  # noqa: PLC0415

    ctx = ApiContext(
        settings=load_settings(),
        out_root=(tmp_path / "out").resolve(),
        queue_root=(tmp_path / "queue").resolve(),
        owner_name="Example Owner",
        platform="darwin",
    )
    (tmp_path / "out").mkdir()
    ids = _seed_store(engine, ctx)
    with h.serving(ctx) as live:
        yield live, engine, ctx, ids


def test_every_named_get_route_matches_its_type(wire: Any) -> None:
    live, _engine, _ctx, ids = wire
    moved = h.call(
        live,
        f"/api/applications/{ids['sent_app']}/status",
        method="POST",
        bearer=live.token,
        body={"status": "rejected"},
    )
    assert moved.status == 200, moved.body[:300]
    interfaces = parse_interfaces(TYPES.read_text(encoding="utf-8"))
    aliases = _type_aliases(TYPES.read_text(encoding="utf-8"))
    expand_aliases(interfaces, aliases)
    routes = {
        path: expand_route_type(typ, aliases)
        for path, typ in client_get_routes(CLIENT.read_text(encoding="utf-8")).items()
    }
    checked = {
        "/api/queue",
        "/api/queue/<id>",
        "/api/applied",
        "/api/applications/<id>/events",
        "/api/applications/<id>/sent",
        "/api/version",
        "/api/rejected",
        "/api/waiting",
        "/api/answers",
        "/api/lead-aging",
        "/api/outcomes",
        "/api/fast-rejections",
        "/api/source-yield",
        "/api/judge-agreement",
        "/api/near-misses",
        "/api/withdrawals",
        "/api/form-questions",
        "/api/posting-lifetime",
        "/api/store-hygiene",
        "/api/jd-changes",
        "/api/postings/<id>/diff",
        "/api/company-hiring",
        "/api/gaps",
        "/api/companions",
        "/api/runs",
        "/api/run-status",
        "/api/board-health",
        "/api/runs/trends",
        "/api/build-economics",
        "/api/runs/<id>",
    }
    assert checked == set(routes), (
        f"checked-only {sorted(checked - set(routes))}; "
        f"client-only {sorted(set(routes) - checked)}; "
        f"unchecked by name: {sorted(NOT_CHECKED)}"
    )
    concrete: dict[str, str] = {
        "/api/queue/<id>": f"/api/queue/{ids['apply']}",
        "/api/applications/<id>/events": f"/api/applications/{ids['sent_app']}/events",
        "/api/applications/<id>/sent": f"/api/applications/{ids['sent_app']}/sent",
        "/api/postings/<id>/diff": (
            f"/api/postings/{ids['apply']}/diff"
            f"?from={ids['diff_from']}&to={ids['diff_to']}"
        ),
        "/api/gaps": "/api/gaps?days=14",
        "/api/runs/<id>": f"/api/runs/{ids['run_id']}",
    }
    problems: list[str] = []
    compared: set[str] = set()
    sent: set[str] = set()
    for template in sorted(checked):
        path = concrete.get(template, template)
        resp = h.call(live, path, bearer=live.token)
        assert resp.status == 200, f"{path}: {resp.body[:300]!r}"
        result = compare_payload(interfaces, resp.json(), routes[template], template)
        problems += result.problems
        compared |= result.compared
        sent |= result.sent
    assert problems == [], "\n".join(sorted(set(problems)))

    declared = {f"{name}.{field}" for name in compared for field in interfaces[name].fields}
    assert declared - sent == set(NEVER_SENT), (
        "the first set is declared in types.ts and never sent, or listed in NEVER_SENT and sent: "
        f"{sorted((declared - sent) ^ set(NEVER_SENT))}"
    )
    assert compared & set(UNPOPULATED) == set(), "now compared, so drop it from UNPOPULATED"
    missing = set(interfaces) - compared - {
        "ApplicationStatusResponse",
        "ApplicationNoteResponse",
        "DisputeResponse",
        "AppliedResponse",
        "SkipResponse",
        "BatchSkipResponse",
        "BatchManualResponse",
        "ReportResponse",
        "FollowUpResponse",
        "RevealResponse",
    } - set(UNPOPULATED)
    assert missing == set(), f"interfaces compared against nothing: {sorted(missing)}"
