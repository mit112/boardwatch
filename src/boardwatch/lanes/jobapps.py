"""Ingest job-apps' daily discovery output as a lane (D-385).

job-apps reaches postings boardwatch does not. Measured against the live store on 2026-08-31:
of its 189 direct-apply records, **160 are absent from this store by URL**, and 103 of its 149
employers are unknown here by name. 126 of those 189 -- two thirds -- arrived through job-apps'
hiring.cafe acquisition, which is exactly the reach boardwatch's OWN hiring.cafe lane cannot get
while it is taking 14 facet refusals per run. Routing around a lane that is down is this lane's
largest single contribution, not a side effect.

A LANE and not a seventh provider, for the reasons `lanes/base.py` states: the provider registry
is a closed six-member catalog asserted by set EQUALITY, and fixture rule R13 wants a pinned
fixture dir per registered provider in both directions. A lane returns the same `BoardSnapshot`
and inherits every persistence, identity and dedup invariant rather than restating them.

**job-apps contributes DISCOVERY; boardwatch keeps every DECISION.** No field this module reads
carries job-apps' judgement, and that is enforced by reading a WHITELIST -- `canonical`,
`posting_id`, `primary_acquisition`, `cohort_date`, `schema_version` -- rather than by skipping a
blacklist, because the leak paths here are easy to absorb by accident. Deliberately unread:
`dispositions[]` (stage / outcome / reason / artifact_path) and `observations[]` (employer
verification, target flags, query kind). Deliberately stripped: the authored JD header, which
carries `Template:`, `Fit: N/100` and `Target:` lines and has already leaked into one supposedly
blind audit set. Deliberately not walked: `_skipped/<reason>/`, whose DIRECTORY NAMES
(`posting_closed`, `eligibility_review`, `non_swe_role`, `senior_title`) are job-apps' verdicts
in path form -- an ingester that recursed would inherit them silently. Two systems' verdicts in
one queue is the second opinion `_review` exists to prevent.

## Why a structural break is detected without trusting the record count

The source is a directory, so the failure this lane must not have is the one an operator cannot
see: a renamed or moved queue, or a layout change, yielding an empty `LaneResult` that reads
exactly like a quiet feed. It cannot be distinguished by posting count in EITHER direction. The
tree does not hold a stable corpus -- `attempted` tracks the owner's unprocessed backlog, not a
fixed population: he drains each group folder as he works it, and the record moves out to
`_applied/`. That count was ~737 when this lane was designed and is 190 as of 2026-08-31, purely
from him catching up; several of its group folders already hold zero. If he ever stopped
processing it would instead grow monotonically. Neither a low count nor a high one is a health
signal, so this lane never uses the count as one.

What it checks instead is structural, not numeric:

* `_records` reads the whole tree every run, never just today's cohort, and distinguishes a
  directory layout that is intact from one that is not. The source being absent, unreadable, or
  containing no group folder at all is the layout itself having moved, and raises
  `JobAppsSourceError`. A tree that is there, with group folders present, but currently holding
  zero discovery records in them, is the owner having caught up -- not a break -- and returns an
  empty result rather than raising.
* `JobAppsSourceError` is caught PER LANE by `_run_lanes` into `summary.errors`. A lane may never
  fail the run, and this one does not; it fails LOUDLY instead of returning zeros for a break it
  could detect. Where the source is intact but no body could be recovered from it, the existing
  `AcquisitionTally.is_silent_outage` already says so, and it is already carried into the funnel
  and printed by `run`.

Per-record problems are counted, never raised: one malformed JD must not take the other 188 with
it.

## What this lane does NOT fix

Lane snapshots are always `partial`, so `_process_missing` never runs and a lane posting cannot
close by enumeration (D-314). Ingesting here therefore adds postings that only the death probe
and the zero-signal veto can ever retire. That is a known standing cost, recorded rather than
worked around: job-apps itself has 466 records under `_skipped/posting_closed`, so the closure
rate on this population is not small.
"""

from __future__ import annotations

import errno
import json
import os
import plistlib
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal
from xml.parsers.expat import ExpatError

from boardwatch.core.board_urls import UnknownBoardURL, parse_board_target
from boardwatch.core.models import CONVERGED_SECONDHAND, RawPosting, SecondhandField
from boardwatch.core.politeness import Fetcher
from boardwatch.lanes.base import (
    CompanyAdmission,
    LaneCompanySnapshot,
    LaneResult,
    PostingSlugReader,
    lane_snapshot,
    no_stored_postings,
)
from boardwatch.lanes.dereference import (
    PostingTarget,
    UnresolvablePostingURL,
    parse_posting_target,
)
from boardwatch.lanes.linkedin import LANE_PROVIDER as LINKEDIN_PROVIDER
from boardwatch.lanes.linkedin import job_id_from_view_url
from boardwatch.lanes.outcomes import AcquisitionTally

LANE_NAME = "jobapps"

# The provider string for a record whose URL this repo cannot dereference. Non-catalog by
# design: `upsert_lane_company` writes `watched=False`, so the scan coordinator's
# unknown-provider branch never fires for it.
LANE_PROVIDER = "jobapps"

_RECORD_NAME = "discovery_record.json"
_JD_NAME = "job_description.txt"

# Pinned so a source-format change FAILS rather than being read under the old assumptions. All
# 737 live records carry 2; a record at any other version is counted and skipped, because the
# field positions this module reads may have moved.
SUPPORTED_SCHEMA_VERSION = 2

# Skipped BY NAME, and the reason is the whole point: these two hold job-apps' own dispositions
# as directory names. `_applied` is a separate ingestion concern (marking a lead applied) with a
# separate design; it is not discovery and does not belong here.
_SKIP_DIRS = frozenset({"_applied", "_skipped"})

# job-apps' authored header sits above every JD body, and the separator is a THREE-line sandwich
# -- byte-identical in 930 of 930 sampled files. Parsing on the single rule line would match the
# first of the three and keep two lines of header.
_SEPARATOR = "=" * 80
_HEADER_MARKER = f"{_SEPARATOR}\nJOB DESCRIPTION\n{_SEPARATOR}"

# `primary_acquisition` values whose `direct_url` is a real apply page. Measured: these yield a
# direct-apply URL 100% of the time, while `linkedin`, `indeed` and `jobright` yield one 0% of
# the time -- 74.9% of all records are aggregator pages with no reachable posting behind them.
# A closed set, so a NEW acquisition source is skipped-and-counted rather than silently trusted.
_DIRECT_APPLY_SOURCES = frozenset(
    {
        "hiringcafe",
        "simplify",
        "speedyapply",
        "zapply",
        "hn",
        "vanshb03",
        # ADDED 2026-09-01 (D-393 item 3, the 24.2% aggregator slice). Both carry a
        # posting-SPECIFIC url in `canonical.direct_url` -- `indeed.com/viewjob?jk=<key>` and
        # `jobright.ai/jobs/info/<id>` -- not a search page, and the JD body is already on disk,
        # so this costs ZERO network requests. Measured over the live tree: indeed 48 records,
        # jobright 5.
        #
        # `linkedin` is NOT here, and is admitted by a path of its own instead
        # (`linkedin_job_ref`): its `direct_url` is a LinkedIn job-view page, which is what the
        # owner applies through, and its job id is the key boardwatch's own LinkedIn lane
        # stores -- so it files onto that lane's identity rather than beside it.
        #
        # The accepted cost, stated rather than discovered later: the apply URL is the
        # aggregator's page, not the employer's, and these postings can never close by
        # enumeration (D-314), so they retire only via the death probe or the zero-signal veto.
        "indeed",
        "jobright",
        # A posting-specific /jobs/<id> page; the authenticated scraper already saved the JD.
        "handshake",
    }
)
_DIRECT_APPLY_SUFFIX = "_api"


# The stat errors that mean "nothing is there", the set `pathlib` itself treats as absence. Any
# OTHER error -- a PermissionError above all -- means something is there that cannot be read.
_ABSENT_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP})


def _classify(entry: Path) -> Literal["dir", "dangling", "other"]:
    """What one listed entry is, from explicit `os.stat`/`os.lstat` calls. Raises `OSError`
    when it cannot tell -- the caller counts that; it never reads as absence.

    Not `Path.is_dir()`/`is_symlink()`/`exists()`, because WHICH errors those swallow differs by
    interpreter (T238): a PermissionError on an entry's stat raises on 3.13 and reads as False
    on 3.14, so on 3.14 a group that lists but denies search lost every folder in silence.

    `"dangling"` is a link whose target is absent. An entry gone between the listing and this
    stat is `"other"`: it moved away (the owner working a posting), and nothing is lost.
    """
    try:
        mode = os.stat(entry).st_mode
    except OSError as error:
        if error.errno not in _ABSENT_ERRNOS:
            raise
        try:
            is_link = stat.S_ISLNK(os.lstat(entry).st_mode)
        except FileNotFoundError:
            return "other"
        return "dangling" if is_link else "other"
    return "dir" if stat.S_ISDIR(mode) else "other"


class JobAppsSourceError(ValueError):
    """The source tree is absent, unreadable, or holds no discovery record at all.

    Raised rather than returned as an empty result, so `_run_lanes` reports it into
    `summary.errors` instead of the run recording a zero nobody can tell from a quiet feed.
    """


@dataclass(frozen=True)
class _Record:
    """One discovery record, reduced to the fields this module is allowed to read."""

    posting_id: str
    company: str
    title: str
    direct_url: str
    location: str
    primary_acquisition: str
    cohort_date: str | None
    # Where it was read from. Travels with the record so the body read needs no lookup table and
    # `collect` keeps no state between calls.
    folder: Path
    # The employer's own posting URL job-apps' jobright resolver found (`employer_posting`), set
    # by `collect` only when the record is filed under it. The record's own `direct_url` stays
    # job-apps' value, so the provenance in `raw_json` is unchanged.
    resolved_url: str | None = None
    # Verified resolver evidence, refreshed even for records already stored under job-apps.
    employer_url: str | None = None


@dataclass(frozen=True)
class _Identity:
    provider: str
    slug: str
    posting_ref: str
    # What this hit is NOT the record of truth for (D-414(a), D-500). The COLUMN half rides WITH
    # the identity because the two are decided by the same fact: a tier-1 reference is the board's
    # OWN posting key, so the board scan is the record of truth for every column. Tiers 2 and 3
    # file under a `pst_` key of their own and declare no column -- there, this lane is the only
    # observer the row will ever have, and freezing its columns would pin whatever landed first
    # forever.
    #
    # `"liveness"` is on EVERY tier and is not decided by the identity at all (see
    # `_LIVENESS_UNOBSERVED`).
    secondhand: frozenset[SecondhandField]


# Every record this lane emits declares it, on all three tiers, because it is a property of HOW
# the record was observed and not of which key it resolved to: `collect` walks a static local
# directory (`_records_under`) and re-lists every record in it on every run. `scan/apply.py`
# otherwise reads a listing as evidence the posting is still served and resets the board scan's
# `consecutive_missing`, the death probe's `death_strikes`, `last_seen_at` and a `closed` status.
# Measured on the live store before this declaration: Twilio #110283 and Cohere #188104 are absent
# from their WATCHED boards' `complete` scans today, and both read `consecutive_missing = 0,
# status = open` because this lane re-listed them an hour after the scan counted the miss; 2,478
# of the 2,481 rows this lane created are open and 3 have ever closed.
#
# THE COMMENT THIS REPLACES CLAIMED THE OPPOSITE -- that a tier-1 reference "refreshes liveness
# only" -- and that was the bug, not the design: refreshing liveness is the one thing a directory
# read cannot do.
_LIVENESS_UNOBSERVED: frozenset[SecondhandField] = frozenset({"liveness"})


def is_direct_apply(primary_acquisition: str) -> bool:
    """Does this acquisition source yield a real apply URL?

    Named and exported because it is the single filter that decides reach.

    Getting it wrong in the permissive direction ingests aggregator landing pages the user cannot
    apply from -- which is why the set is CLOSED and a new acquisition source is skipped-and-
    counted rather than silently trusted. Two aggregators were admitted deliberately on
    2026-09-01 (see the set): they carry a posting-specific URL rather than a search page, and the
    owner already applies through those links in the source system, so "cannot apply from" does
    not hold for them. The remaining aggregator, `linkedin`, is False here and is admitted through
    `linkedin_job_ref` instead, because what makes it safe is not its URL but its job id: that is
    the key boardwatch's own LinkedIn lane stores, so the two converge on one row.
    """
    return (
        primary_acquisition in _DIRECT_APPLY_SOURCES
        or primary_acquisition.endswith(_DIRECT_APPLY_SUFFIX)
    )


def strip_header(text: str) -> str | None:
    """The JD body alone, or None when job-apps' header separator is absent.

    Fails CLOSED -- None, never the original text. A pass-through is what leaked `Template:`,
    `Fit: 40/100` and `Target: Yes (curated H-1B sponsor)` into a blind audit set and forced a
    re-judge. None is counted as `extracted_empty` at the call site, so a format change shows up
    as a body count that collapses rather than as verdicts entering the corpus.
    """
    index = text.find(_HEADER_MARKER)
    if index < 0:
        return None
    return text[index + len(_HEADER_MARKER) :].lstrip("\n")


# The one host in the tree whose links are codes that case alone tells apart. job-apps folds a
# link's case to compare it, so `/1vE` (Rubrik) and `/1VE` (ByteDance) are one job to it, and the
# record of one then lies beside the ad of the other. The ad file's own header still names the link
# its text was fetched from. Measured 2026-12-29 over 58,997 folders (T578): 533 records carry such
# a link, 69 of them beside a header with another one, and all 69 headers name another title too.
# Not every host: on Workday two spellings are one page, and three such records hold the right ad.
_SHORT_LINK = "https://go.vansh.nyc/"
_HEADER_LINK = re.compile(r"^URL:[ \t]*(\S+)", re.MULTILINE)


def is_another_jobs_ad(record: _Record) -> bool:
    """Does the header of this record's ad file name another short link than the record?

    The only line of the header this module reads. False when there is no header or no link in it:
    that is no evidence, and `_body` judges the file as it always has.
    """
    if not record.direct_url.startswith(_SHORT_LINK):
        return False
    try:
        text = (record.folder / _JD_NAME).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    found = _HEADER_LINK.search(text.partition(_HEADER_MARKER)[0])
    return found is not None and found.group(1) != record.direct_url


# Every other lane measures 0.0% backslash escapes over the live store; job-apps' files are
# markdown-escaped and 29.2% of the bodies this lane ingests (473 of 1,620) carry one. The
# escapes are INVISIBLE to the eligibility catalog rather than merely ugly: `3\+ years of
# non\-internship professional software development experience` writes NO requirement row
# where `3+ years ...` writes one, so the posting lands `uncertain` with nothing evaluable and
# routes to the apply lane. Measured: 175 ingested bodies carry an escaped years bar and
# `experience_years` is silent on the WHOLE BODY for 164 of them. Unescaping here fixes every
# family at once, which teaching ten regexes to tolerate a backslash would not.
#
# ONLY an ASCII-punctuation follower is unescaped -- that is exactly the markdown escape set,
# and the restriction is load-bearing. `\uXXXX` (150,665 occurrences on disk) and `\n`
# (16,361) are a DIFFERENT and unfixed upstream defect, undecoded JSON escapes; dropping their
# backslash would leave the literal text `u00e9` in the frozen JD, which is worse than the
# escape. They are left exactly as job-apps wrote them.
_MARKDOWN_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")


def unescape_markdown(text: str) -> str:
    """job-apps' markdown escapes removed, leaving every non-punctuation escape untouched."""
    return _MARKDOWN_ESCAPE.sub(r"\1", text)


# A record's body can be a signed-out capture of the whole LinkedIn job-view PAGE, not the JD:
# the site nav, the apply and sign-in forms, then the employer's text, then the job criteria,
# "Similar jobs", "People also viewed" and the footer. The foreign-body precondition is right to
# hold such a body (`quality.is_employer_body`). Measured 2026-09-27 over job-apps' tree: 54
# bodies are such captures -- 44 under `linkedin` records, 8 `jobright`, 2 `simplify` -- and it
# holds all 54. The employer's text sits between two anchors the page renders byte-identically in
# every one, so it is cut out HERE, before the body is stored, rather than the detector being
# taught to tolerate chrome. (jobright's own pages restate the JD in jobright's words, never match
# the shape, and are not sliced.)
#
# Every anchor is matched as a WHOLE LINE, and an anchor or a block between them that leaves the
# measured shape returns None: the caller then stores the page as it is and the quarantine holds
# it. A slice that guessed would freeze LinkedIn's text as the employer's, which is the failure
# the precondition exists to stop. The text between the anchors is NOT itself checked -- it is
# taken as the JD, and the detector still judges the stored body.
_LINKEDIN_TITLE_SUFFIX = " | LinkedIn"  # the capture's first line, the page's <title>
_LINKEDIN_START = "Report this job"  # the last line of the job's header block
# The JD's collapse toggle, then the first of LinkedIn's job-criteria rows.
_LINKEDIN_END = ("Show more", "Show less", "Seniority level")
# The sign-in consent every form on the page closes with.
_LINKEDIN_CONSENT = (
    "By clicking Continue to join or sign in, you agree to LinkedIn’s",
    "User Agreement",
    ",",
    "Privacy Policy",
    ", and",
    "Cookie Policy",
    ".",
)
# The "Use AI to assess how you fit" upsell, whose sign-in forms follow it.
_LINKEDIN_AI_UPSELL = (
    "Use AI to assess how you fit",
    "Get AI-powered advice on this job and more exclusive features.",
    "Am I a good fit for this job?",
    "Tailor my resume",
)
# The longest sign-in form measured is 12 lines; past this a form is not the shape measured.
_LINKEDIN_MAX_FORM_LINES = 20


def _linkedin_preamble(lines: list[str], index: int) -> int | None:
    """Where the employer's text starts, given the line after `_LINKEDIN_START`.

    Between the two, the page may render three blocks that are LinkedIn's, not the employer's,
    each in the one shape measured: the pay range LinkedIn restates ("<X> provided pay range",
    "This range is provided by <X>. ...", "Base pay range", the amount), the job poster's card
    (the name twice, then a headline), and the AI upsell with its sign-in forms. None when a
    block starts and does not keep that shape.
    """
    while index < len(lines):
        line = lines[index]
        if line.endswith(" provided pay range"):
            block = lines[index : index + 4]
            if not (
                len(block) == 4
                and block[1].startswith("This range is provided by ")
                and block[2] == "Base pay range"
                and any(character.isdigit() for character in block[3])
            ):
                return None
            index += 4
        elif line.startswith("Direct message the job poster from "):
            block = lines[index : index + 4]
            if not (len(block) == 4 and block[1] == block[2] and block[3].strip()):
                return None
            index += 4
        elif line == _LINKEDIN_AI_UPSELL[0]:
            if tuple(lines[index : index + len(_LINKEDIN_AI_UPSELL)]) != _LINKEDIN_AI_UPSELL:
                return None
            index += len(_LINKEDIN_AI_UPSELL)
            if not lines[index : index + 1] or not lines[index].startswith("Sign in to "):
                return None
            while index < len(lines) and lines[index].startswith("Sign in to "):
                window = lines[index : index + _LINKEDIN_MAX_FORM_LINES]
                try:
                    consent = window.index(_LINKEDIN_CONSENT[0])
                except ValueError:
                    return None
                closing = index + consent + len(_LINKEDIN_CONSENT)
                if tuple(lines[index + consent : closing]) != _LINKEDIN_CONSENT:
                    return None
                index = closing
        else:
            return index
    return None


def slice_linkedin_page(text: str) -> str | None:
    """The employer's own JD out of a captured LinkedIn job-view page, or None.

    None whenever the text is not the page shape measured -- its first line is not a LinkedIn
    page title, `_LINKEDIN_START` is not on exactly one line, a block between it and the JD
    breaks shape (`_linkedin_preamble`), `_LINKEDIN_END` does not follow, or nothing is left.
    The caller keeps the body as it is on None; it never falls back to a partial cut.

    The slice is the original text's own lines, not a re-rendering of them.
    """
    lines = text.splitlines(keepends=True)
    bare = [line.rstrip("\r\n") for line in lines]
    if not bare or not bare[0].endswith(_LINKEDIN_TITLE_SUFFIX):
        return None
    if bare.count(_LINKEDIN_START) != 1:
        return None
    start = _linkedin_preamble(bare, bare.index(_LINKEDIN_START) + 1)
    if start is None:
        return None
    end = next(
        (
            index
            for index in range(start, len(bare))
            if tuple(bare[index : index + len(_LINKEDIN_END)]) == _LINKEDIN_END
        ),
        None,
    )
    if end is None:
        return None
    body = "".join(lines[start:end])
    return body if body.strip() else None


# job-apps' authenticated jobright resolver (`autoapply/jobright_resolver.py`) clicks jobright's
# apply button and rewrites the folder's apply webloc to the page it opens, keeping the jobright
# URL it replaced in a sidecar. It is the only source of an employer URL for a jobright record:
# none of job-apps' record files carries one, and jobright's logged-out page does not either
# (D-406). Measured 2026-09-26: 55 of 450 held jobright rows had one, all written by it.
_JOBRIGHT_ACQUISITION = "jobright"
_APPLY_WEBLOC = "1_apply.webloc"
_JOBRIGHT_SOURCE = "jobright_source.url"
_JOBRIGHT_ID = re.compile(r"jobright\.ai/jobs/info/([0-9a-f]+)", re.IGNORECASE)
# The resolver writes its webloc from a template without XML-escaping the URL, so an `&` in it
# makes the file invalid XML; such a file's one string is read by pattern, as written.
_WEBLOC_URL = re.compile(r"<key>URL</key>\s*<string>([^<]*)</string>")


def _webloc_url(data: bytes) -> str | None:
    """The URL a webloc holds. A valid plist is read as one, so an escaped `&amp;` is unescaped;
    anything else is the resolver's unescaped template and its string is taken verbatim --
    unescaping that would turn a raw `&copy=1` into `(c)=1`."""
    try:
        payload = plistlib.loads(data)
    except (ExpatError, plistlib.InvalidFileException, ValueError):
        found = _WEBLOC_URL.search(data.decode("utf-8", errors="replace"))
        return found.group(1) if found else None
    url = payload.get("URL") if isinstance(payload, dict) else None
    return url if isinstance(url, str) else None


def employer_posting(record: _Record) -> tuple[str, PostingTarget] | None:
    """The employer's posting a jobright record was resolved to, or None.

    Read only when the evidence is the resolver's own: the folder's apply webloc no longer points
    at jobright, and the sidecar beside it names THIS record's jobright id -- so a webloc copied
    between folders, or one the owner rewrote by hand, is never taken for a resolution. And only
    an exact POSTING (`parse_posting_target`) counts: a board-level URL would file a job-apps key
    inside a board the scan enumerates, beside the scan's own row for the same job, where it never
    closes. Anything else is None, and the record keeps the identity it has always had.
    """
    if record.primary_acquisition != _JOBRIGHT_ACQUISITION:
        return None
    own = _JOBRIGHT_ID.search(record.direct_url)
    if own is None:
        return None
    try:
        source = (record.folder / _JOBRIGHT_SOURCE).read_text(encoding="utf-8", errors="replace")
        webloc = (record.folder / _APPLY_WEBLOC).read_bytes()
    except OSError:
        return None
    named = _JOBRIGHT_ID.search(source)
    found = _webloc_url(webloc)
    if named is None or found is None or named.group(1).lower() != own.group(1).lower():
        return None
    url = found.strip()
    try:
        return url, parse_posting_target(url)
    except (UnknownBoardURL, UnresolvablePostingURL):
        return None


def posting_identity(record: _Record) -> _Identity:
    """`(provider, slug, posting_ref)` for one record, preferring this repo's own dereference.

    A three-tier ladder, and the two upper tiers are worth their lines because they make a
    job-apps find CONVERGE with a board scan instead of sitting beside it under a parallel
    company row. Measured over the 189 usable records: 14 resolve as postings, 54 more resolve
    at board level, 121 reach the lane namespace.

    1. `parse_posting_target` -- a real provider, slug and posting reference. This is the same
       convergence `lanes/hiringcafe.py` seeks through `apply_url`.
    2. `parse_board_target` -- a recognised board whose URL carries no posting reference this
       repo can evidence. The company still converges; only the reference falls back.
    3. The lane namespace, keyed on the employer's name. Name-keyed undercounts slightly (two
       spellings of one employer become two unwatched rows), which is cosmetic: nothing
       downstream of the scan filters on `watched`, and posting identity is decided by
       `scan/apply.py` from name, title and URL rather than by this slug.

    `posting_id` is job-apps' own stable `pst_<hex>`, present on 737 of 737 records, and it is
    the fallback reference in tiers 2 and 3 rather than the URL: a reference has to be stable
    per posting, and a URL with a tracking query is not.

    **TIER 1 ALONE DECLARES `CONVERGED_SECONDHAND` (D-500).** Convergence is the point of the
    ladder, and it cuts both ways: the tier-1 row is one a board scan also writes, so this lane's
    rendering of the employer's page must not replace the employer's own on the columns the scan
    owns -- above all `body_text`, which is the document every eligibility rule quotes. Tiers 2
    and 3 declare no column because no board scan ever reaches those rows.

    **EVERY TIER DECLARES `_LIVENESS_UNOBSERVED`**, which is orthogonal and does not follow the
    ladder: the observation is a directory read whichever key it resolved to.
    """
    try:
        target = parse_posting_target(record.direct_url)
    except (UnknownBoardURL, UnresolvablePostingURL):
        pass
    else:
        return _Identity(
            target.provider,
            target.slug,
            target.posting_ref,
            CONVERGED_SECONDHAND | _LIVENESS_UNOBSERVED,
        )
    try:
        provider, slug = parse_board_target(record.direct_url)
    except UnknownBoardURL:
        pass
    else:
        return _Identity(provider, slug, record.posting_id, _LIVENESS_UNOBSERVED)
    return _Identity(
        LANE_PROVIDER, _name_slug(record.company), record.posting_id, _LIVENESS_UNOBSERVED
    )


# The acquisition whose records are keyed on a LinkedIn job id. The only one: a record from any
# other acquisition keeps the ladder above even when its URL is a LinkedIn page, so nothing this
# lane already stores is re-keyed.
_LINKEDIN_ACQUISITION = "linkedin"


def linkedin_job_ref(record: _Record) -> str | None:
    """The LinkedIn job id of a `linkedin`-acquired record, or None for any other record.

    None for a `linkedin` record whose `direct_url` is not a job-view URL, too: with no job id it
    has no key that converges, so it stays out, counted, as it always was. Measured 2026-09-26:
    all 1,503 `linkedin` records in the discovery and queue trees carried one.
    """
    if record.primary_acquisition != _LINKEDIN_ACQUISITION:
        return None
    return job_id_from_view_url(record.direct_url)


def linkedin_identity(record: _Record, job_id: str, stored: Mapping[str, str]) -> _Identity:
    """`(linkedin, slug, job id)` -- the identity boardwatch's own LinkedIn lane gives this job.

    **One posting per LinkedIn job, whichever source saw it first.** The LinkedIn lane keys a
    card `(linkedin, <company slug>, <job id>)`, and job-apps' record holds the same job id in its
    job-view URL. What it does NOT hold is LinkedIn's company slug -- none of job-apps' files
    carries one -- and a slug derived from the display name is the lane's own slug for only 122
    of 186 jobs the two already share (66%). So:

    * **The store already holds the job** (`stored`): file under the slug it holds it under, so
      the company is one the store knows and admission charges nothing for it.
    * **It does not**: file under `jobapps:<name slug>`. The namespace is what keeps a guess off a
      real LinkedIn company's row -- no stored LinkedIn slug carries a colon (1,007 of 1,007).

    Either way the runner files the posting by its job id, not its slug
    (`runner._route_by_stored_posting`): onto the row that already holds the job when one does,
    even one the LinkedIn lane wrote earlier in this same run, and it is there -- at apply, not
    here -- that an observation which did not look is made to declare every column. So this
    declares `_LIVENESS_UNOBSERVED` alone, for the reason every tier does: a directory read is not
    a sighting, and a first sighting is the only observer its row has yet.
    """
    slug = stored.get(job_id)
    return _Identity(
        LINKEDIN_PROVIDER,
        slug if slug is not None else f"{LANE_NAME}:{_name_slug(record.company)}",
        job_id,
        _LIVENESS_UNOBSERVED,
    )


def _name_slug(company: str) -> str:
    """A stable slug from an employer's display name.

    Lower-cased and reduced to `[a-z0-9-]`, so the same employer reaches one row whatever the
    source's spacing and punctuation. Never blank: `upsert_lane_company` keys on
    `UNIQUE(provider, slug)`, and a blank would collapse every unnameable employer into one row.
    """
    kept = [character if character.isalnum() else "-" for character in company.strip().lower()]
    slug = "".join(kept).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug or "unnamed"


def _locations(location: str) -> list[str]:
    """`canonical.location` split into the segments the location gate reads.

    Split on `;` ONLY. The comma is a within-segment separator here -- "Remote, Canada" is one
    location, not two -- and splitting on it would hand `classify_location` the fragment
    "Canada" alongside "Remote" and lose which country the posting is actually in.
    """
    return [segment.strip() for segment in location.split(";") if segment.strip()]


def _raw_posting(identity: _Identity, record: _Record, *, body_text: str) -> RawPosting:
    """The posting, carrying job-apps' provenance and none of its judgement.

    `raw_json` holds the whitelist and NOT the whole record, which is the one place this lane
    must depart from `lanes/hiringcafe.py`'s `{"hit": hit}`: a job-apps record's unread fields
    are its dispositions and observations, so persisting the record verbatim would write
    job-apps' verdicts into this store even though nothing reads them today.

    `posted_at` stays None deliberately. `cohort_date` is the day job-apps DISCOVERED the
    posting, not the day it was posted, and the ranker is recency-dominated -- feeding a
    discovery date in as a posting date would let a re-ingested five-month-old record outrank a
    genuinely fresh one. `first_seen_at`, which the store sets itself, is the honest answer to
    when boardwatch became aware of this posting.
    """
    return RawPosting(
        provider_posting_id=identity.posting_ref,
        secondhand=identity.secondhand,
        title=record.title,
        # The employer's own apply page -- what the user clicks, and in the tier-1 convergence
        # case the same URL the provider itself would have recorded.
        url=record.resolved_url or record.direct_url,
        locations=_locations(record.location),
        body_text=body_text,
        raw_json={
            "jobapps": {
                "posting_id": record.posting_id,
                "primary_acquisition": record.primary_acquisition,
                "cohort_date": record.cohort_date,
                "schema_version": SUPPORTED_SCHEMA_VERSION,
                **({"employer_url": record.employer_url} if record.employer_url else {}),
                "canonical": {
                    "company": record.company,
                    "title": record.title,
                    "direct_url": record.direct_url,
                    "location": record.location,
                },
            }
        },
    )


def _read_record(folder: Path) -> _Record | None:
    """One folder's record, or None when it is unreadable or not at the supported version."""
    try:
        payload: Any = json.loads((folder / _RECORD_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != SUPPORTED_SCHEMA_VERSION:
        return None
    canonical = payload.get("canonical")
    if not isinstance(canonical, dict):
        return None
    posting_id = str(payload.get("posting_id") or "").strip()
    company = str(canonical.get("company") or "").strip()
    title = str(canonical.get("title") or "").strip()
    direct_url = str(canonical.get("direct_url") or "").strip()
    if not (posting_id and company and title and direct_url):
        return None
    cohort = payload.get("cohort_date")
    return _Record(
        posting_id=posting_id,
        company=company,
        title=title,
        direct_url=direct_url,
        location=str(canonical.get("location") or "").strip(),
        primary_acquisition=str(payload.get("primary_acquisition") or "").strip(),
        cohort_date=str(cohort) if cohort else None,
        folder=folder,
    )


class JobAppsLane:
    """Reads job-apps' discovery tree from disk. Makes no requests."""

    name = LANE_NAME

    def __init__(
        self,
        source_dir: Path | None,
        queue_dir: Path | None = None,
        stored_posting_slugs: PostingSlugReader = no_stored_postings,
    ) -> None:
        # TWO roots, because job-apps MOVES a folder out of the discovery tree when it promotes
        # it. Measured: discovery holds 190 records and the promoted queue holds 737 -- so a
        # posting became invisible to boardwatch at exactly the moment it became one the owner
        # was working on. Each root keeps its own structural check; `queue_dir` unset is the
        # previous behaviour exactly.
        self._source_dir = source_dir
        self._queue_dir = queue_dir
        self._roots = tuple(root for root in (source_dir, queue_dir) if root is not None)
        # Which LinkedIn job ids the store already holds (`linkedin_identity`). The default finds
        # none, so a lane built without a store files every LinkedIn record under its namespace.
        self._stored_posting_slugs = stored_posting_slugs

    def collect(self, fetcher: Fetcher, admits: CompanyAdmission) -> LaneResult:
        """Every direct-apply record in the tree, grouped by the company identity it resolves to.

        `fetcher` is accepted and unused: the bodies are already on disk, and this lane opens no
        socket. Keeping the protocol's signature is what lets it register in `LANE_FACTORIES`
        beside the two network lanes with no change to the stage that drives them.

        `lane_posting_budget` is deliberately NOT charged. That knob is a ceiling on JD-body
        GETs, and there are none here -- charging it would throttle a free local read to 60 of
        189 records for no saving. Ingestion is still bounded where boundedness matters: the
        per-run NEW-company cap (`lane_new_companies_per_run`) admits new employers gradually,
        and the delivery cap bounds what reaches the operator.

        `search_pages` is empty, which is honest -- there is no search and nothing paginated.
        """
        del fetcher  # on disk; see the docstring
        records, rejected, dangling, unreadable = self._records()
        tally = AcquisitionTally()
        for _ in range(rejected):
            # Seen (a candidate folder existed) and never attempted: `_read_record` could not
            # parse it -- unreadable JSON, an unsupported `schema_version`, or a missing required
            # `canonical` field. Same bucket and same reason as every other drop in this method:
            # a silent drop is indistinguishable from a record the lane never saw.
            tally.record("not_attemptable")
        for _ in range(dangling):
            # A group link whose target is gone, once per GROUP: its records were never seen,
            # so this is not `not_attemptable`. See `_records_under`.
            tally.record("dangling_group_link")
        for _ in range(unreadable):
            # A group that resolves but could not be listed, once per GROUP, for the same
            # reason. See `_records_under`.
            tally.record("unreadable_group")

        grouped: dict[tuple[str, str], list[tuple[_Identity, _Record]]] = {}
        names: dict[tuple[str, str], str] = {}
        seen_posting_ids: set[str] = set()
        # Keyed on what the STORE keys on, which is not job-apps' id. `apply.py` snapshots
        # `existing` once before its loop and never re-reads it, so two postings carrying one
        # `provider_posting_id` both take the INSERT branch and the second violates
        # UNIQUE(company_id, provider_posting_id) -- inside `apply_board`'s single transaction,
        # which rolls the whole board back, escapes to the lane stage's handler, and discards
        # every later company AND the tally that would have explained it. An ATS enumerates a
        # board once and may assume distinct ids; an AGGREGATOR may not, and job-apps aggregates
        # aggregators, so two of its records (different `posting_id`, found through hiring.cafe
        # and simplify) can dereference to ONE posting through the same `direct_url`. That
        # convergence is the POINT of the identity ladder, which is exactly why it has to be
        # deduplicated here. Zero collisions in the live tree today -- the hazard is structural,
        # not hypothetical, and `lanes/hiringcafe.py` records the same one.
        seen_identities: set[tuple[str, str, str]] = set()
        # ONE read for the whole tree, before any record is filed: it decides the slug of every
        # LinkedIn record (`linkedin_identity`).
        linkedin_ids = {ref for record in records if (ref := linkedin_job_ref(record))}
        stored = self._stored_posting_slugs(LINKEDIN_PROVIDER, linkedin_ids) if linkedin_ids else {}
        # And ONE for the jobright records job-apps' resolver sent to an employer's own posting
        # (`employer_posting`). Such a record is filed under that posting -- tier 1, where the
        # board scan is the record of truth and converges with it on the exact key -- but ONLY
        # while job-apps' own key for it is not stored: re-filing a stored row under a second key
        # would leave the first one open forever (a lane row never closes, D-314). So a record
        # boardwatch first saw unresolved keeps the key it has.
        employer_postings = {
            record.posting_id: found
            for record in records
            if (found := employer_posting(record)) is not None
        }
        filed_own = (
            self._stored_posting_slugs(LANE_PROVIDER, employer_postings)
            if employer_postings
            else {}
        )
        # Companies holding a resolved record: admitted as a tier-1 convergence and watched, so
        # the next scan writes the employer's own JD over the jobright text this lane stores and
        # the quarantine's drain releases it -- Indeed's D-414(a) path, done the same way.
        converged: set[tuple[str, str]] = set()
        for record in records:
            linkedin_ref = linkedin_job_ref(record)
            if linkedin_ref is None and not is_direct_apply(record.primary_acquisition):
                # Seen, and no acquisition attempted: the URL is an aggregator landing page with
                # no posting behind it. Counted, because a silent drop is indistinguishable from
                # a record the lane never saw.
                tally.record("not_attemptable")
                continue
            if is_another_jobs_ad(record):
                # Before the id is taken: a folder with this job's own ad shares it (T578).
                tally.record("rejected_quality_gate")
                continue
            if record.posting_id in seen_posting_ids:
                # One duplicated `posting_id` exists in the live tree. Same bucket, same reason.
                tally.record("not_attemptable")
                continue
            seen_posting_ids.add(record.posting_id)
            identity = (
                posting_identity(record)
                if linkedin_ref is None
                else linkedin_identity(record, linkedin_ref, stored)
            )
            if record.posting_id in employer_postings:
                url, target = employer_postings[record.posting_id]
                # Evidence refreshes even when the stored job-apps identity must stay put.
                record = replace(record, employer_url=url)
                if record.posting_id not in filed_own:
                    record = replace(record, resolved_url=url)
                    identity = _Identity(
                        target.provider,
                        target.slug,
                        target.posting_ref,
                        CONVERGED_SECONDHAND | _LIVENESS_UNOBSERVED,
                    )
                    converged.add((identity.provider, identity.slug))
            # A LinkedIn job is ONE job whatever company spelling filed it, so its slug is left
            # out of the key: two records naming one job id under two spellings are one posting.
            resolved = (
                identity.provider,
                identity.slug if linkedin_ref is None else "",
                identity.posting_ref,
            )
            if resolved in seen_identities:
                # A second record resolving to a posting this run already took. Same bucket, and
                # dropping it is what keeps `apply_board` from aborting the stage.
                tally.record("not_attemptable")
                continue
            seen_identities.add(resolved)
            key = (identity.provider, identity.slug)
            grouped.setdefault(key, []).append((identity, record))
            # First spelling wins, matching `upsert_lane_company`, which touches nothing on
            # conflict: a later record cannot rename an employer already stored.
            names.setdefault(key, record.company)

        snapshots: list[LaneCompanySnapshot] = []
        for (provider, slug), entries in grouped.items():
            # `tier1` is passed only when it is True; the protocol's default is False.
            tier1 = (provider, slug) in converged
            if not (admits(provider, slug, tier1=True) if tier1 else admits(provider, slug)):
                # Asked exactly once per distinct identity, as the protocol requires. Nothing is
                # tallied for a refusal -- `admission.CompanyBudget.refused` names them.
                continue
            postings: list[RawPosting] = []
            for identity, record in entries:
                body = self._body(record)
                if body is None:
                    tally.record("extracted_empty")
                    continue
                tally.record("body_inline")
                postings.append(_raw_posting(identity, record, body_text=body))
            if postings:
                snapshots.append(
                    LaneCompanySnapshot(
                        provider=provider,
                        slug=slug,
                        name=names[(provider, slug)],
                        # The source is a directory, so the "URL" this company was found at is
                        # the tree itself. `board_scans` wants the place the claim came from,
                        # and inventing an http URL for a local read would name a request that
                        # was never made.
                        snapshot=lane_snapshot(postings, self._source_url()),
                        watch=tier1,
                    )
                )
        return LaneResult(snapshots=tuple(snapshots), tally=tally)

    def _records(self) -> tuple[list[_Record], int, int, int]:
        """Every readable record in the tree, how many candidates `_read_record` rejected, how
        many group links were dangling, and how many groups could not be listed.

        Two levels deep and never recursive: `<queue>/<ATS>/<posting folder>/`. Recursing would
        reach `_skipped/<reason>/`, whose directory names are job-apps' verdicts.

        Raises `JobAppsSourceError` only for a STRUCTURAL break -- the source is absent,
        unreadable, holds no group folder at all, holds no group folder that can be listed, or
        holds candidate records none of which parse. A tree that exists and holds group folders
        but currently has zero records in them is the owner having caught up, not a break, and
        returns an empty list with a zero rejected count.
        """
        if not self._roots:
            raise JobAppsSourceError(
                "no source directory configured; set `jobapps_discovery_dir` or take "
                f"{LANE_NAME!r} out of `lanes_enabled`"
            )
        records: list[_Record] = []
        rejected = 0
        dangling = 0
        unreadable = 0
        for root in self._roots:
            root_records, root_rejected, root_dangling, root_unreadable = self._records_under(root)
            records.extend(root_records)
            rejected += root_rejected
            dangling += root_dangling
            unreadable += root_unreadable
        return records, rejected, dangling, unreadable

    def _records_under(self, root: Path) -> tuple[list[_Record], int, int, int]:
        """One root's readable records plus its rejected-candidate, dangling-group-link and
        unreadable-group counts, with that root's own structural check.

        Per root rather than across them: a break in EITHER tree has to be visible. Folding them
        would let a moved discovery tree hide behind a healthy queue tree, which is the exact
        failure this lane's structural check exists to catch.
        """
        try:
            if _classify(root) != "dir":
                raise JobAppsSourceError(f"source directory is absent or not a directory: {root}")
            entries = sorted(root.iterdir())
        except OSError as error:
            raise JobAppsSourceError(f"source directory is unreadable: {root}: {error}") from error
        groups: list[Path] = []
        # The owner's staging root links GROUP directories, and a link whose target is gone (the
        # refresher's link-refresh race) is not a directory, so without this its whole group
        # would drop out here uncounted. Counted per group, since its records are unknowable. It
        # does not stand in for a group below: a tree of only broken links still has none.
        dangling = 0
        # Groups that are there but cannot be read -- an entry here whose stat raises, or (below)
        # a group whose listing or whose entries' stats raise. Counted once per group, since its
        # records are unknowable (T238); until then these dropped with no trace. A skip folder is
        # never read, so a broken or unreadable one loses nothing and is counted as neither.
        unreadable = 0
        for entry in entries:
            skip = entry.name in _SKIP_DIRS
            try:
                kind = _classify(entry)
            except OSError:
                if not skip:
                    unreadable += 1
                continue
            if kind == "dir":
                groups.append(entry)
            elif kind == "dangling" and not skip:
                dangling += 1
        # `_SKIP_DIRS` (`_applied`, `_skipped`) are job-apps' own bookkeeping, never a group the
        # owner adds postings under, so their presence alone cannot stand in for the queue being
        # there. If NEITHER a group folder nor a skip folder exists, the layout itself is gone. A
        # root whose every group is unreadable is the raise below, with its own message.
        if not groups and not unreadable:
            raise JobAppsSourceError(
                f"no group folder anywhere under {root} -- the source directory is probably not "
                f"job-apps' queue, or the queue has moved"
            )
        records: list[_Record] = []
        # Counted separately so the two structural causes do not share one message. "The queue
        # moved" and "job-apps bumped its record format" both end with zero usable records and
        # want completely different fixes; a single line reading "no readable record" is the
        # difference between a five-minute and a fifty-minute diagnosis on return.
        candidates = 0
        # Groups that yielded a readable listing. A group whose every entry failed to stat read
        # nothing, so it is not one.
        listable = 0
        for group in groups:
            if group.name in _SKIP_DIRS:
                continue
            try:
                listed = sorted(group.iterdir())
            except OSError:
                unreadable += 1
                continue
            folders: list[Path] = []
            failed = 0
            for entry in listed:
                try:
                    kind = _classify(entry)
                except OSError:
                    failed += 1
                    continue
                if kind == "dir":
                    folders.append(entry)
                elif kind == "dangling":
                    # A posting-FOLDER link whose target is gone (T238). One folder is one
                    # record, seen and never read, so it is a candidate `_read_record` never
                    # gets to parse -- a rejection, like a dangling record link below.
                    candidates += 1
            # An entry that cannot be stat'ed hides a folder whose record count is unknowable, so
            # the GROUP is counted once in `unreadable_group` -- not a record in
            # `not_attemptable` -- while its readable folders are still read below. A partly
            # readable group therefore yields its readable records AND one group count.
            if failed:
                unreadable += 1
            if failed < len(listed) or not listed:
                listable += 1
            for folder in folders:
                record_path = folder / _RECORD_NAME
                # An lstat, never resolved: a `_RECORD_NAME` that is a file or a link of any
                # kind -- a dangling one included -- is a candidate, so `_read_record`'s OSError
                # handling counts it like any other unreadable record. So is one whose stat
                # raises for any reason but absence (a folder that denies search, T238): the
                # record is there and cannot be read. Only a truly absent one is no candidate.
                try:
                    record_mode = os.lstat(record_path).st_mode
                except OSError as error:
                    if error.errno in _ABSENT_ERRNOS:
                        continue
                else:
                    if not (stat.S_ISREG(record_mode) or stat.S_ISLNK(record_mode)):
                        continue
                candidates += 1
                record = _read_record(folder)
                if record is not None:
                    records.append(record)
        # Every group there but none listable: nothing was read, which is this root being
        # unreadable one level down -- a structural break, raised like the root itself failing
        # to list, never counted into a zero that reads like an owner who caught up. A root of
        # skip folders only is not this: it has no group to list.
        if unreadable and not listable:
            raise JobAppsSourceError(
                f"no group folder under {root} could be listed ({unreadable} unreadable) -- "
                f"check the permissions on the source tree"
            )
        if not records and candidates:
            raise JobAppsSourceError(
                f"found {candidates} discovery record(s) under {root}, none readable at "
                f"schema version {SUPPORTED_SCHEMA_VERSION} -- job-apps' record format has "
                f"probably moved, so this lane needs updating rather than reconfiguring"
            )
        # Zero records with zero candidates and at least one group folder present: the owner has
        # processed every posting out of the tree. Benign, and reported as a clean zero rather
        # than raised -- see the module docstring. Whatever the cause, every candidate this root
        # held that did not become a record is one `_read_record` rejected, and the caller counts
        # it rather than dropping it silently.
        return records, candidates - len(records), dangling, unreadable

    def _body(self, record: _Record) -> str | None:
        try:
            text = (record.folder / _JD_NAME).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        body = strip_header(text)
        if body is None or not body.strip():
            return None
        body = unescape_markdown(body)
        # Sliced by the page's shape, whatever the acquisition: job-apps also captures a LinkedIn
        # page for jobright- and simplify-acquired records. jobright's own pages restate the JD
        # in the aggregator's words and never match the shape, so they are stored as they are.
        sliced = slice_linkedin_page(body)
        return body if sliced is None else sliced

    def _source_url(self) -> str:
        return f"file://{self._source_dir}"
