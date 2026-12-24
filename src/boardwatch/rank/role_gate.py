"""Title role gate: is this posting a software role at all? (P13, M2.)

Fuzzy title overlap cannot separate roles — Intel's "On Shift (IOS) Technology
Development Engineer" matches the target "iOS Engineer" through the literal "(IOS)"
token — so a categorical gate runs beside the score rather than inside it. The gate
reads the TITLE only: zero-recognized-skills postings were measured to have long
bodies genuinely empty of technical nouns (software-term density 0.50 per 1k chars
vs 0.25 for noise and 3.75 for real targets), so a body-text gate cannot separate
the two populations.

That paragraph is untouched by `zero_signal_verdict` below, because the two answer DIFFERENT
questions and neither is wrong. The paragraph doubts that a body-text signal can separate
software from noise *inside* the zero-skill set; nothing since has contradicted that, and the
new rule does not attempt it. What the new rule relies on is a different fact: the zero-skill
RATE separates cleanly ACROSS the role boundary. The function's own docstring carries that
table, the threshold, and the falsifier.

ORDER IS LOAD-BEARING, and it is the whole reason this module exists in this shape.
The deny patterns guard themselves with `\\bX\\b(?!.*\\bsoftware\\b)`, and a negative
lookahead only sees text to the RIGHT of the match. "Software Quality Engineer"
therefore matches `quality engineer`, looks to the right, finds no "software"
(it is on the LEFT) and is vetoed. Evaluating denies first buries 16 unambiguously
software titles this way — Software Test Engineer, Data Warehouse Engineer, Kernel
Driver Engineer, Server Engineer, Software Engineer Merchandising Systems among them.
Evaluating TITLE_SWE_RESCUE first fixes all 16 at zero measured precision cost and
runs 2.3x faster (0.30s vs 0.71s over a 19,262-posting rank), because a software
title short-circuits before any deny pattern is tried:

    rescue -> hard denies -> soft denies (only if no software signal) -> signal
        -> weak signal (only if no soft deny fired) -> uncertain

Nothing runs before the rescue. When a rescue token turns out to be a false positive the
fix belongs in the RESCUE, not in a stage that outranks it: a pre-rescue deny is reachable
by every software title, so it trades one measured false rescue for an unbounded number of
false vetoes (D-294).

`uncertain` passes through to scoring unchanged. That pass-through is why the gate
retains 100% of the protected population (software-titled postings whose skills the
taxonomy missed): those titles exit at the rescue or signal stage and never meet a
deny pattern. A `out_of_field` verdict is never silent — it carries the matched text so
the veto is auditable at `show`, countable in `stats`, and viewable in `top` behind
a flag. A gate you cannot audit is how a real job disappears unnoticed.

Deliberately NOT ported from the donor (job-apps' `TECH_NON_SWE_RE`): its denies for
devops / platform / cloud / ML / SRE / forward-deployed titles. Those are targets
here, and much of the protected population. Only the lookahead IDIOM transferred.

R9 note: this module is listed in `tools/generalization/defaults.py::SCOPED_MODULES`
even though it holds no user preference, because the alternative — moving title data
out of a scoped module to escape the rule — is the evasion R9 exists to catch. The
tuples are therefore built with `tuple(...)` constructor calls, the same documented
escape hatch `heuristic.GENERIC_TITLE_TOKENS` uses for `frozenset(...)`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal

from boardwatch.rank.role_taxonomy import BUNDLED_FIELDS, MISSING_ROLE_TAXONOMY, RoleTaxonomy

# `unmeasured` is the gate declining to fire because the user has no role taxonomy: never
# `in_field`, never `out_of_field`, and deliberately not `uncertain` either, because `uncertain`
# feeds the zero-signal VETO and an abstain must never become a drop (CLAUDE.md's keystone
# invariant). The field-neutral names (DESIGN-T183 R2) were `swe` and `not_swe`. The value never
# leaves the process, so nothing persisted moves; the names a user or an artifact sees keep the
# old spelling as aliases — `--include-non-swe`, `hidden_non_swe`, the `role_vetoed` reason —
# until an `ARTIFACT_VERSION` bump renames them.
RoleVerdict = Literal["in_field", "out_of_field", "uncertain", "unmeasured"]

# `unmeasured` is NOT a third outcome of the rule — it is the rule declining to fire because
# the input it reads is absent. Kept distinct from `pass` so "we looked and found signal" can
# never be confused with "nothing looked", which is the same reason an eligibility rule
# abstains instead of clearing (CLAUDE.md's keystone invariant).
ZeroSignalVerdict = Literal["pass", "veto", "unmeasured"]

# Anchored guard: `^(?!...)` makes the lookahead cover the WHOLE title rather than only
# the tail, so a bare business-domain noun can never veto an engineering title from the
# left. Used where a trailing `(?!...)` guard would be blind in the wrong direction.
_NOENG = (
    r"^(?!.*\b(?:engineer|engineering|developer|architect|programmer|swe|sde|sdet|"
    # The SWE-signal domain words. Without them the guard exempted only titles carrying a job
    # FAMILY noun, so "ML Platform Lead" and "Infrastructure Lead" were vetoed by the generic
    # manager/director/lead deny while "DevOps Lead" survived on a separate rescue list — the
    # same role, hidden or shown depending on which word its team happens to use.
    #
    # `data` and `ai`, which `_NOSW` does spare, are deliberately NOT here, and the difference
    # is measured rather than assumed. Over the 47,295 distinct open titles in the live corpus
    # (2026-09-04), the four words below release 166 titles from a hard veto; adding `data`
    # releases a further 321 and `ai` a further 187, and both populations are dominated by
    # business roles that merely name the technology — "Aladdin Data Risk, Controls &
    # Governance, Director", "AI Physics Sales Lead - EMEA", "Accounting AI Solutions Lead".
    # `data` also un-vetoes "Item Data Quality Analyst", which this repository's own suite
    # pins as `out_of_field`. `_NOSW` can afford them because it guards denies whose head noun is
    # already a software org word; this guard has no such backstop.
    r"platform|infrastructure|machine\s+learning|ml)\b).*"
)

# Like `_NOENG`, but spares the software SURFACE words that are not signals on their own.
# `_NOENG` is enough for a deny that runs after the rescue on a title whose software evidence
# is a head noun ("Engineering Manager"). It is NOT enough where the evidence is a surface
# word instead: "Backend Team Leader" carries no `engineer` token, so `_NOENG` would let the
# deny fire on a real software lead. Used only by denies whose head noun is a generic
# org word (`team leader`) rather than a job family.
_NOSW = (
    r"^(?!.*\b(?:software|engineer|engineering|developer|development|architect|programmer|"
    r"swe|sde|sdet|backend|back\s+end|frontend|front\s+end|full\s*stack|fullstack|devops|"
    r"sre|site\s+reliability|data|platform|infrastructure|cloud|machine\s+learning|ml|ai|"
    r"qa|automation|security|network|mobile|ios|android|web)\b).*"
)

# T441: the guard for plain job nouns ("associate", "operator", "agent"), which also end software
# titles. Any technical word anywhere in the title stands the deny down, so "ServiceNow Operations
# Associate", "Red Team Operator" and "Multi-Agent Learning Intern" stay `uncertain`. `senior`,
# `founder` and `technical` are here because those associates and operators were labelled unclear,
# and a title that is only the noun ("Operator I", "Associate III") names no work at all.
_NOTECHWORD = (
    r"^(?!\s*(?:associate|operator|processor|officer|assistant|agent|representative)"
    r"(?:\s+(?:i{1,3}|iv|\d))?\s*$)"
    r"(?!.*(?:\.net\b|\bc\+\+|\bc#))"
    r"(?!.*\b(?:software|sw|firmware|eng|engineer\w*|devs?|develop\w*|"
    r"architect\w*|program(?:mer|ming|ing)\w*|"
    r"swe|sde|sdet|back[\s-]?end|front[\s-]?end|full[\s-]?stack|devops|devsecops|mlops|sre|reliability|data\w*|"
    r"platform|infrastructure|cloud|server|low\s+code|machine\s+learning|learning|training|ml|ai|"
    r"artificial|intelligence|llms?|qa|quality\s+assurance|test\w*|validation|automation|"
    r"security(?!\s+(?:officers?|office|guards?))|cyber\w*|threats?|vulnerabilit\w*|malware|embedded|"
    r"gen\s?ai|nlp|big\s?data|models?|contingent|oss|"
    r"network\w*|mobile|ios|android|web|bioinformatic\w*|scien\w*|research\w*|comput\w*|cod(?:er|ing)|"
    r"technical|technolog\w*|tech|digital|algorithm\w*|math\w*|robot\w*|servicenow|salesforce|"
    r"oracle|sap|jde|ibm|dba|sql|etl|java|javascript|typescript|node(?:\.?js)?|angular|"
    r"golang|rust|scala|kotlin|swift|flutter|ruby|php|perl|cobol|kubernetes|python|react|"
    r"aws|azure|sharepoint|mainframe|linux|windows|"
    r"admin|scada|pentest\w*|api|red\s+team|incident|soc|it|systems?|apps?|applications?|agentic|product|"
    r"implementations?|deployed|deployment|founder\W?s?|founders|senior|sr)\b).*"
)

# Non-software engineering and technical disciplines.
_DENY_DISCIPLINE: tuple[str, ...] = tuple([
    r"\b(mechanical|civil|chemical|industrial|aerospace|structural|electrical|process|"
    r"manufacturing|packaging|optical|thermal|materials|metallurg\w*|nuclear|petroleum|"
    # Bare `tooling` dropped (live-run finding): across 7,745 ranked postings its ONLY
    # veto was "iOS Tooling Engineer" — a real iOS job. The rescue cannot save it because
    # `(ios|android|mobile)` there must sit next to engineer/developer, and widening that
    # would un-veto the Intel "(IOS)" row this gate exists to demote.
    r"mining|acoustic\w*|geotechnical|hydraulic|welding|facilities|hvac|"
    r"corrosion|reliability physics|rf|analog|mixed[- ]signal|asic|fpga|silicon|"
    r"semiconductor|photonic\w*|antenna|battery|powertrain|vehicle|flight|propulsion|"
    r"avionics|robotics hardware)\s+(engineer|engineering|technician|designer)\b"
    r"(?!.*\bsoftware\b)",
    r"\bhardware\s+(engineer|design|technician)\b(?!.*\bsoftware\b)",
    r"\bfield\s+(service|application|support)\s+(engineer|technician|specialist)\b",
    r"\bcontrols?\s+(systems?\s+)?engineer\b(?!.*\bsoftware\b)",
    r"\b(sales|solutions?|pre.?sales|customer|technical\s+account)\s+engineer\b"
    r"(?!.*\bsoftware\b)",
    r"\bservice\s+(technician|engineer)\b",
    r"\b(test|validation|verification|quality)\s+(engineer|technician|inspector)\b"
    r"(?!.*\b(software|automation|sdet)\b)",
    # Bare `manufacturing` dropped: marginal veto contribution 0 (every row it caught is
    # caught by the alternation above, `technician`, or `(product|program|project) manager`)
    # and it buried "Software Engineer, Manufacturing Systems".
    r"\bprocess\s+(engineer|technician)\b(?!.*\bsoftware\b)",
    r"\bcad\b|\bsolidworks\b|\bautocad\b",
    r"\bdrafter\b|\bdraftsman\b",
    r"\bsurveyor\b",
    # Bare `on shift` dropped: added for one Intel row, which the next two patterns still
    # veto twice over, so its marginal contribution is 0.
    r"\b(night|day|swing|weekend)\s+shift\b",
    r"\b(fab|wafer|lithograph\w*|etch|module|equipment|yield|packaging)\s+"
    r"(engineer|technician|operator)\b",
    r"\btechnology\s+development\s+engineer\b(?!.*\bsoftware\b)",
    # T423: other trades that a software word in the title used to clear. "HVAC Mobile Engineer",
    # "CNC Programmer", "CMM Programmer", "Manufacturing Automation Engineer", "Power Systems
    # Automation Engineer", "Product Development Engineer (... Packaging Hot Runner)".
    r"\bhvac\b(?!.*\bsoftware\b)",
    r"\b(?:cnc|cmm|plc)\b.{0,20}\bprogrammer\b",
    r"\b(?:manufacturing|power\s+systems?|industrial|factory|equipment|process)\s+automation\s+"
    r"engineer\b",
    r"\bproduct\s+development\s+engineer\b.*\bpackaging\b",
    # T423: building, road and construction engineering. "Building Automation Engineer" is controls
    # software and keeps its reading. `traffic` and `bridge` also name network and blockchain
    # products ("Traffic Infrastructure Engineer"), so they count only beside the noun. A bare
    # "Project Engineer" is the construction role (203 open rows), spared beside a software word.
    r"\b(?:mechanical|electrical|civil|structural|chemical|environmental|petroleum)\s+"
    r"(?:\w+\s+)?design\s+engineer\b(?!.*\b(?:software|firmware|embedded)\b)",
    r"\b(?:roadway|highway|drainage)\b.{0,30}\b(?:engineers?|designers?)\b(?!.*\bsoftware\b)",
    r"(?<!\bnetwork\s)(?<!chain\s)\b(?:traffic|bridge)\s+(?:design\s+)?(?:engineers?|designers?)\b"
    r"(?!.*\bsoftware\b)",
    r"\b(?:building\s+(?!automation\b)|low\s+voltage\s+)(?:\w+\s+)?(?:engineer|technician)\b"
    r"(?!.*\bsoftware\b)",
    r"\boperating\s+engineer\b",
    r"^(?!.*\b(?:software|systems?|automation|autonomy|cyber\w*|cloud|network|data|it|ai|ml|"
    r"firmware|infrastructure|embedded|mobile|platform|api|linux|robotics)\b).*\bproject\s+engineer\b",
])

# Manual trades, operations, logistics, facilities.
_DENY_TRADE: tuple[str, ...] = tuple([
    r"\btechnician\b(?!.*\b(software|devops|platform|sre|developer)\b)",
    r"\bmechanic\b|\bplumber\b|\belectrician\b|\bwelder\b|\bmachinist\b|\bpainter\b",
    r"\bforklift\b|\bjanitor\b|\bcustodian\b|\bhousekeep\w*\b",
    # Bare `warehouse` narrowed: it buried "Data Warehouse Engineer" and "Software
    # Engineer II, Warehouse Automation". Every noise row it caught is a
    # "Warehouse Operations"/"Warehouse Worker" and survives the narrowing.
    r"\bwarehouse\s+(associate|worker|operations?|operative|clerk|selector|"
    r"supervisor|lead|labor\w*)\b",
    # Bare `driver` narrowed: it hard-denied "Kernel Driver Engineer" / "Driver
    # Development Engineer" — device-driver work is a real software family. 0 fires
    # in the eval set, so the narrowing is free.
    r"\b(truck|delivery|cdl|route|shuttle|bus|forklift)\s+drivers?\b|"
    r"\bdrivers?\s*[-–]\s*(cdl|class\s+[ab])\b",
    r"\bassembler\b|\bassembly\s+(operator|associate|technician)\b",
    r"\b(machine|equipment|plant|production|manufacturing|forklift|press|line)\s+operator\b",
    r"\binstaller\b|\blineman\b|\brigger\b|\broofer\b|\blandscap\w*\b",
    # Bare `maintenance` narrowed (0 fires; buried "Software Engineer, Maintenance Platform").
    r"\bmaintenance\s+(tech(nician)?|mechanic|worker|planner|supervisor|associate|crew)\b",
    r"\bmaterial handler\b|\bpicker\b|\bpacker\b",
    r"\bsecurity\s+(guard|officer)\b",
    r"\bcustodial\b|\bgroundskeep\w*\b",
    # T423: trade and logistics heads found by labelling every open title. `_NOENG` spares "Data
    # Warehouse Engineer", "Device Driver Developer" and "Data Collection Engineer".
    r"\b(?:foreman|fabricator|carpenter|laborer|canvasser|houseperson|dispatcher|cdl)\b",
    _NOENG + r"\b(?:driver|warehouse|detailer|courier|key\s+(?:holder|carrier)|"
    r"store\s+(?:pro|professional)|data\s+(?:collector|contributor|collection))\b",
])

# Clinical, life sciences, care. None of these nouns appear in software titles.
_DENY_CLINICAL: tuple[str, ...] = tuple([
    r"\bnurse\b|\brn\b|\blpn\b|\bcna\b|\bphysician\b|\bsurgeon\b|\bdoctor\b",
    r"\b(physical|occupational|respiratory|speech|behavior\w*)\s+therap\w*\b|\btherapist\b",
    r"\bdental\b|\bhygienist\b|\bpharmac\w*\b|\bphlebotom\w*\b|\bsonograph\w*\b",
    r"\bradiolog\w*\b|\bmedical\s+(assistant|technologist|scribe|coder)\b",
    r"\bpatient\s+(access|care|service)\b|\bcaregiver\b|\bveterinar\w*\b",
    r"\bclinical\s+(specialist|coordinator|research|trial|liaison|educator)\b",
    r"\b(biolog|chemist|geolog|toxicolog|microbiolog|pathol)\w*\b",
    r"\blab(oratory)?\s+(technician|assistant|manager)\b",
    # T423. `technologist` counts only beside its discipline: "Distinguished Technologist -
    # Principal Architect, Platform Security" is software.
    r"\b(?:mri|ct|pet|mammograph\w*|ultrasound|surgical|x-?ray|nuclear\s+medicine|radiation|"
    r"cardiovascular|vascular|polysomnograph\w*|echocardio\w*)\s+(?:technologist|tech)\b",
    r"\b(?:histotechnician|cytotechnician|histolog\w*|cytotechnolog\w*|dietiti\w*|dietician|"
    r"nutrition\s+care|transporter|nursing\s+(?:assistant|aide)|advanced\s+practice\s+provider|"
    r"chaplain)\b",
    _NOSW + r"\b(?:(?:clinical|medical)\s+laboratory\s+scientist|lab(?:oratory)?\s+scientist|"
    r"endocrinologist|dermatologist|nephrologist|cardiologist|neurologist|oncologist|"
    r"anesthesiologist|gastroenterologist|pediatrician|obstetrician|gynecologist|hematologist|"
    r"ophthalmologist|psychiatrist|psychologist|counselor|counsellor|navigator|"
    r"community\s+health\s+worker|home\s+health\s+aide|dietary\s+aide)\b",
])

# T433: BJ's "Front End Lead Full Time" / "... Part Time" and Marshalls' "Front End Lead (Customer
# Experience Coordinator)" are shop jobs. The WHOLE title, because any other word beside it can name
# a software job ("React Frontend Lead Full-Time").
_SHOP_LEAD = (
    r"^(?:\$[\d,]+\s+sign[\s-]on\s+bonus\s+)?front[\s-]?end\s+lead\s+"
    r"(?:(?:full|part)[\s-]*time|\(customer\s+experience\s+coordinator\))\s*$"
)
# Food, retail, hospitality, front desk.
_DENY_SERVICE: tuple[str, ...] = tuple([
    r"\bchef\b|\bcook\b|\bbarista\b|\bbartender\b|\bbaker\b|\bbutcher\b|\bdishwasher\b",
    # Bare `server` narrowed: it vetoed "Server Engineer" / "Server Infrastructure
    # Engineer". `host(ess)?` narrowed to `hostess` (0 fires; "Host Networking Engineer").
    r"\bcashier\b|\breceptionist\b|\bhostess\b",
    r"\b(banquet|food|cocktail|dining|restaurant|bar)\s+servers?\b|\bserver\s+assistant\b",
    # Bare `merchandis*` narrowed: it buried "Software Engineer, Merchandising Systems",
    # and its noise rows are all caught by `sales associate`.
    r"\bsales\s+associate\b|\bstore\s+(manager|associate|lead)\b",
    r"\bmerchandis\w*\s+(associate|specialist|manager|coordinator|planner|lead)\b|"
    r"\bvisual\s+merchandis\w*\b",
    r"\bcrew\s+member\b|\bteam\s+member\b|\bshift\s+(lead|supervisor)\b",
    r"\bguest\s+(service|experience)\b|\bconcierge\b|\bvalet\b|\bflight attendant\b",
    r"\blifeguard\b|\bbarber\b|\bstylist\b",
    # Grocery / big-box "front end" is the checkout area, not the web tier: "Front End Lead
    # Trainee" (Giant Eagle), "Front End Coach" / "Front End Checkout Team Associate" (Walmart).
    # The rescue's `trainee` guard is what lets the first form reach this deny. `team lead(er)`
    # is spelled with a separator on purpose: "Frontend Team Leader" is a pinned software title
    # and stays clear, while the two-word store form is what retail HR writes.
    r"\bfront[\s-]?end\s+(?:lead\s+trainee|coach|checkout|cashier|clerk)\b|"
    # T433: a whole-title shop lead (the rescue has the same guard, or it would skip this deny).
    rf"{_SHOP_LEAD}|"
    r"\bfront[\s-]end\s+team\s+lead(?:er)?\b|\btrainee,\s+front[\s-]?end\b",
    # T423: store, kitchen and hotel heads. The largest are the merchandisers and demonstrators
    # (9,400 open rows) and "Delivery Expert", which the judge read as eligible entry-level jobs.
    _NOENG + r"\b(?:merchandis\w*|demonstrat\w*|stocker|stocking|cart\s+associate|loader|attendant|"
    r"porter|steward|usher|doorperson|doorman|broista|barista|(?:food|shift)\s+runner|"
    r"(?:dough|kitchen)\s+master|pizza|cast\s+member|cake\s+decorator|personal\s+trainer|"
    r"(?:deli|bakery|meat)\s+(?:clerk|associate|cutter)|front\s+desk|teller|delivery\s+expert|"
    r"retail\s+(?:associate|reset|data|representative|rep|specialist|supervisor|key\s+holder|"
    r"clerk)|"
    r"cleaning\s+(?:associate|specialist|crew|cleaner)|bracelet|bather|"
    r"(?:hotel|guest|recreation)\b.{0,25}\bexpert)\b",
    # A bare `server` waits tables; with any of these words it is a machine or a product.
    r"^(?!.*\b(?:software|developer|engineer|engineering|architect|platform|infrastructure|devops|"
    r"sre|backend|front\s*end|full\s*stack|machine\s+learning|ml|ad\s+server|server[\s-]?side|"
    r"web\s+server|sql|hive|linux|windows|unix|admin\w*|ops|process|programming|product\w*|"
    r"planning|"
    r"websphere|java)\b).*\bserver\b",
])

# Business, GTM, people, finance, legal, education, creative — HARD half: the head noun
# re-labels the role no matter what else the title says.
_DENY_BUSINESS_HARD: tuple[str, ...] = tuple([
    # Bare `recruit*` narrowed (buried "Software Engineer, Recruiting Products"); both
    # noise rows are "Technical Recruiter" and survive.
    r"\brecruiter\b|\brecruit(ing|ment)\s+(coordinator|manager|specialist|partner|"
    r"lead|associate|sourcer)\b|\btalent\s+acquisition\b|\bsourcer\b",
    r"\baccount\s+(executive|manager|director)\b|\bsales\s+(development|representative|"
    r"specialist|manager|director|associate)\b|\bbusiness\s+development\b",
    # Bare `tax` narrowed ("Software Engineer, Tax Platform"); bare `controller` narrowed
    # ("Ingress Controller Engineer" is Kubernetes work), its one noise fire survives.
    r"\baccountant\b|\bbookkeeper\b|\bauditor\b|"
    r"\b(financial|assistant|corporate|plant|divisional|legal\s+entity)\s+controller\b|"
    r"\bcontroller\b(?=\s*$)|"
    r"\btax\s+(manager|analyst|accountant|associate|specialist|preparer|counsel|"
    r"director|examiner)\b|\b(income|sales|property|corporate|indirect)\s+tax\b",
    r"\battorney\b|\blawyer\b|\bparalegal\b|\bcounsel\b|\bcompliance\s+(officer|analyst)\b",
    r"\b(marketing|brand|content|social media|seo|growth|communications?|pr)\s+"
    r"(manager|specialist|associate|coordinator|lead|strategist|analyst|director)\b",
    r"\bstrategist\b|\bstrategy\s+(manager|associate|analyst|lead)\b",
    r"\b(product|program|project|engagement|portfolio)\s+manager\b",
    r"\bchief of staff\b|\bexecutive assistant\b|\badministrative assistant\b",
    r"\b(office|facilities|operations)\s+(manager|coordinator|administrator)\b",
    r"\bteacher\b|\bprofessor\b|\btutor\b|\binstructor\b|\bcurriculum\b|\bfaculty\b",
    r"\b(ux|ui|visual|graphic|industrial|product)\s+design(er)?\b",
    # `head of`, `chief ... officer`, `vice president` and bare `president` moved OUT (D-412):
    # see `_DENY_EXEC_RANK_HARD` below.
])

# Executive/seniority phrases, split out of `_DENY_BUSINESS_HARD` (D-412, revised after review
# of 49c4d479). "Vice President" is a GRADE in banking title ladders, not a function -- "Java
# Developer - Vice President" is a real software req, so a hard deny here is defensible but the
# audit trail `role_verdict` recorded for it, "not software", was false.
#
# The first cut of this fix (49c4d479) split these four into TWO buckets: `head of`/`vice
# president` got the new honest wording, while `chief ... officer`/bare `president` kept "not
# software" on the theory that they "name the JOB itself ... no matter what follows". That theory
# is FALSE -- "Java Developer, Office of the President" and "Java Developer, Office of the Chief
# Technology Officer" are real software titles where the phrase names an ORGANIZATIONAL
# QUALIFIER, not the person's role, and the regex has no context to tell the two apart. None of
# these four patterns carries enough information to know whether it names the job or merely
# qualifies one, so all four now share ONE honest reason describing the INSTRUMENT's limit, not
# a claim about the posting: the gate matched an executive/seniority phrase and did not
# distinguish whether that phrase names the role or merely qualifies one. ("Not a role
# determination" -- this fix's own first wording -- was the SAME defect pointed the other way:
# for a bare "Chief Technology Officer" the phrase IS the whole role, so asserting it is "not a
# role determination" is its own false claim. Saying the gate did not distinguish is true either
# way, because it is a statement about what the regex checked, not about what the title is.)
#
# Kept as ONE regex -- the pre-D-412 alternation, unchanged, only the reason text differs --
# rather than two separately-looped patterns, on purpose: the two-loop split broke leftmost-match
# precedence ("President and Vice President" used to report "President", matched first at
# position 0, and instead reported "Vice President", because the whole first loop ran to
# completion before the second loop got a turn regardless of which phrase occurred first in the
# title). A single alternation scans by POSITION, not by which loop runs first, so unifying the
# wording removes the two loops and the ordering bug has nothing left to happen to.
_DENY_EXEC_RANK_HARD: tuple[str, ...] = tuple([
    r"\bhead\s+of\b|\bchief\b.{0,30}\bofficer\b|\bvice\s+president\b|\bpresident\b",
])

# SOFT half: skipped whenever the title carries any software signal.
_DENY_BUSINESS_SOFT: tuple[str, ...] = tuple([
    r"\bhuman\s+resources?\b|\bhr\s+(generalist|business partner|coordinator)\b",
    # Bare `benefits`/`payroll` narrowed — "Software Engineer, Payroll" (Gusto/Rippling)
    # and "Engineer, Benefits Platform" are real software titles.
    r"\bpeople\s+(partner|operations)\b|"
    r"\b(benefits|payroll)\s+(manager|specialist|analyst|administrator|coordinator|"
    r"associate|clerk)\b",
    r"\bcustomer\s+(success|support|service|experience)\b(?!.*\bengineer\b)",
    r"\b(financial|investment|credit|risk|treasury|actuarial)\s+analyst\b",
    # `developer` added to the guard (live-run finding): this pattern's only veto across
    # 7,745 ranked postings was "Consultant Developer (Kotlin + Java)", a real dev job.
    r"\bconsultant\b(?!.*\b(software|developer)\b)",
    r"\bcopywriter\b|\beditor\b|\bjournalist\b|\bvideographer\b|\billustrator\b",
    r"\btechnical\s+writer\b",
    r"\bbusiness\s+(systems?\s+)?analyst\b(?!.*\bengineer\b)",
    # Data Scientist / Data Analyst are out of scope (owner decision): not SWE roles. The
    # literal scientist/analyst token cannot match a "Data Engineer" / "Analytics Engineer"
    # title, and the SOFT lane means a signalled/rescued software title never reaches it.
    r"\bdata\s+(scientist|analyst)\b",
    # Run-63 ranked-pool leaks (owner decision, 2026-08-20): non-software business / ops /
    # admin / pricing surfaces that reached the visible top with no software signal. SOFT-lane,
    # so a rescued/signalled software title never reaches them; the engineer-guard on the
    # business pair spares a real IC "Business Operations Engineer".
    r"\bstrategy\s*(?:&|and|/)\s*(?:ops|operations)\b",
    r"\bbusiness\s+(?:operations|partner)\b(?!.*\bengineer\b)",
    r"\bstock\s+plan\b",
    r"\bpricing\s+(?:analyst|associate|manager|strategist|lead|specialist)\b",
    # Bare `logistics` narrowed ("Engineer, Logistics Platform"); bare `planner` narrowed
    # (0 marginal; "Engineer, Planner Platform"). The noise rows survive both.
    r"\bsupply\s+chain\b|\bprocurement\b|\bbuyer\b|"
    r"\blogistics?\s+(specialist|coordinator|manager|analyst|associate|supervisor|"
    r"planner|clerk)\b|\b(inbound|outbound|reverse)\s+logistics\b|"
    r"\b(demand|supply|material|production|capacity|financial|merchandise)\s+planner\b",
    # Bare `claims`/`loan`/`mortgage` narrowed — "Claims Platform Engineer" (Lemonade)
    # and "Engineer, Loan Origination" are real software titles.
    r"\bunderwrit\w*\b|"
    r"\bclaims\s+(adjuster|examiner|processor|specialist|analyst|representative|"
    r"manager|associate)\b|"
    r"\bloan\s+(officer|processor|originator|servicing|advisor)\b|"
    r"\bmortgage\s+(loan|banker|advisor|underwriter|specialist|consultant)\b|\bbanker\b",
    # Bare `property` narrowed (0 fires; "Property Graph Engineer").
    r"\breal estate\b|\bleasing\b|"
    r"\bproperty\s+(manager|management|accountant|administrator|coordinator)\b",
    # Bare `fellow` narrowed — "Engineering Fellow" is a senior IC software title at
    # several companies, and this pattern's marginal veto contribution is 0.
    r"\b(research|clinical|teaching|postdoctoral|policy|design)\s+fellow\b|"
    r"\bfellowship\b|\bpostdoc\w*\b|\bresearch\s+(scientist|associate|assistant)\b"
    r"(?!.*\b(software|engineer)\b)",
    r"\beconomist\b|\bstatistician\b|\bactuary\b",
    # Bare `portfolio` narrowed ("Engineer, Portfolio Analytics").
    r"\btrader\b|\bportfolio\s+(manager|management|analyst|associate)\b|"
    r"\bquantitative\s+researcher\b",
    # Bare `sales` kept but ANCHOR-guarded: its four real noise rows carry no engineering
    # head noun, so the guard keeps all four while making "Engineer, Sales Systems"
    # unreachable. Bare `retail` dropped outright — marginal contribution 0, and it is
    # exactly the pattern that would veto "Engineer, Retail Systems".
    _NOENG + r"\bsales\b",
    r"\bgtm\b|\bgo.?to.?market\b|\bpre.?sales\b|\bconsult(ing|ancy)\b",
    # Bare `coordinator`, anchor-guarded (D-245). "Disaster Response Coordinator" reached the
    # shortlist on run 61 because it verdicts `uncertain` and the ranker passes `uncertain`
    # through. Measured over 26,997 open postings: 135 flip to out_of_field, all non-software, and
    # 0 `in_field`-classified titles contain the word, so this cannot bury a software job. The
    # anchored guard additionally spares 4 administrative roles at engineering schools.
    _NOENG + r"\bcoordinator\b",
    # Bare `... Manager` / `... Director` / `... Lead`, anchor-guarded (owner decision,
    # 2026-08-20: hard-exclude non-engineering management). `_NOENG` spares every engineering
    # title (Engineering Manager, Director of Engineering, Lead Engineer; "Software Development
    # Manager" is rescued first), and the SOFT lane keeps any signalled software title out of
    # reach. `lead` added after run 65: removing bare `Lead` from `exclude_titles` (it
    # over-vetoed product nouns) left business/ops "Lead" titles — Technical Account Management,
    # Programs Operations, Insights — with no gate, and they crowded real software roles out
    # under the top-N cap. It is the exact mirror of the manager/director removal, which was
    # compensated here in the same session.
    _NOENG + r"\b(manager|director|lead)\b",
    # D-252 consistency gaps: the gate already denied "Solutions ENGINEER", "field support
    # engineer", and bare sales, but not these pre-sales / support / non-sales-BD twins. All
    # are in the SOFT lane, so a real "Software Architect" (rescued) or a signalled IC title is
    # never reached; a "Software Solutions Architect" is rescued software-first.
    r"\b(solutions?|enterprise|customer|pre.?sales|sales)\s+architect\b",
    r"\b(business|partner|account|channel|corporate|market|revenue)\s+development\s+"
    r"(representative|rep|manager|associate|executive|director|lead|specialist)\b",
    r"\b(customer|technical|it|desktop|help\s*desk)\s+support\s+engineer\b",
])

# Owner ruling 1 (D-294): the non-software title families that dominate what clears every
# other gate. Measured with the real ranker over a 33,572-posting snapshot: 51.1% of the
# uncapped shortlist carried no software signal at all, and these are the families it was
# made of. SOFT lane on purpose — every pattern here is skipped the moment a title carries
# any software signal, so none of them can bury a signalled or rescued software title. That
# is a structural guarantee, not a review outcome, and it is why a family list this broad is
# safe to add in one change.
_DENY_FAMILIES_SOFT: tuple[str, ...] = tuple([
    # Ruling 2: `Team Leader` is retail/ops throughout this corpus (364 of 380 live hits are
    # one retailer, 0 carry any engineering sense). SOFT, so a signalled software title never
    # reaches it, and `_NOSW` additionally spares the surface-word forms ("Backend Team
    # Leader") that carry no head noun for `_NOENG` to see.
    _NOSW + r"\bteam\s+leader\b",
    # Retail floor and store operations. `assets protection` / `loss prevention` is retail
    # physical security; it is not the `security engineer` family, which the SWE signal
    # already claims. NOT added, deliberately: bare `security specialist`, whose 73 live
    # hits are one retailer's in-store loss-prevention role but whose name is also a real
    # information-security title. That population is a COMPANY-list question, not a title one.
    r"\bassets?\s+protection\b|\bloss\s+prevention\b",
    r"\b(general\s+merchandise|service\s*(?:&|and)\s*engagement|small\s+format|"
    r"inbound\s+operations|fulfillment\s+operations|front\s+of\s+store|guest\s+advocate)\b",
    r"\bfulfillment\s+(specialist|associate|expert|attendant)\b",
    # `mobile` is a software word, which is exactly why these need the retail head noun:
    # "Mobile Associate, Store-in-Store" is a phone-shop job, "Mobile Engineer" is not here.
    r"\bmobile\s+(associate|expert)\b|\bstudio\s+associate\b|\bdelivery\s+associate\b",
    # Food service.
    r"\bfood\s+(service|and\s+beverage|&\s*beverage)\b|\bkitchen\s+operations\b",
    # People, admin and finance surfaces the business lanes above do not name.
    r"\b(employee|people)\s+relations\b",
    _NOENG + r"\badministrative\s+(associate|coordinator|specialist|support)\b",
    # `(?:...)` is load-bearing: a guard prefixed to a top-level alternation would apply to
    # the first branch only, leaving "strategic finance" unguarded.
    _NOENG + r"(?:\bfinance\s+(analyst|associate|manager|specialist)\b|\bstrategic\s+finance\b)",
    _NOENG + r"\baccounts\s+(payable|receivable)\b",
    _NOENG + r"(?:\b(revenue|expense)\s+operations\b|\border\s+management\b)",
    # Clinical and patient PRODUCT surfaces. Soft, not hard: "Patient Experience" and
    # "Clinical Operations" are real software product-area names (Epic, Cedar, Oscar), so a
    # signalled software title has to skip them. The noise rows carry no signal and are
    # still caught -- "Patient Journey Partner" is denied either way.
    r"\bpatient\s+(journey|experience)\b",
    r"\bclinical\s+(applications?|operations?|affairs)\b",
    # Life sciences production.
    r"\bbiotech\w*\b|\bfill\s*/\s*finish\b|\bbioprocess\w*\b",
    # Silicon: chip design, fab process and test. `_DENY_DISCIPLINE` already denies
    # "<discipline> Engineer", but the semiconductor titles that reach a shortlist put a
    # noun BETWEEN the discipline and the head noun -- "ASIC Design Engineer", "CPU Physical
    # Design Engineer" -- so the existing adjacency never fires. Bare `design engineer` was
    # measured as the alternative and REJECTED: it also catches "AI Native Design Engineer"
    # and "Infrastructure Design Engineer", which are software.
    r"\b(asic|soc|ic|cpu|gpu|rtl|dft|analog|mixed[\s-]?signal|physical|circuit|logic|"
    r"memory|digital|packag\w*|silicon)\s+design\b",
    r"\b(packaging\s+)?module\s+(development|equipment)\b|\bprocess\s+integration\b",
    # `foundry` is deliberately absent: it is also a shipped software product name, and this
    # package has already burned itself once on a gate colliding with a product noun.
    r"\bwafer\b|\blithograph\w*\b|\bmetrolog\w*\b|\bdry\s+etch\b|\bpost.?silicon\b|"
    r"\bsilicon\s+(product|process|design|packaging)\b",
    r"\bfailure\s+analysis\b|\bdevice\s+modeling\b",
    r"\bate\s+(test|hardware|engineer)\b",
    # Telecom outside plant and cell sites: civil/RF field work, not network software.
    r"\bcell\s+site\b|\boutside\s+plant\b",
    # Technical marketing is marketing. `_DENY_BUSINESS_HARD` denies "Marketing Manager"
    # and friends but not the "<X> Engineer" form this family uses.
    r"\btechnical\s+marketing\b",
    # The analyst / specialist / administrator / advisor families. Measured over 37,979 live
    # distinct titles: these dominated the non-SWE rows reaching DELIVERED leads (analyst and
    # specialist most of all), because the gate only denied SPECIFIC sub-forms (`data analyst`,
    # `business analyst`, `clinical specialist`, `logistics specialist`, ...) and left the bare
    # family head noun `uncertain`, which the ranker passes through. Bare `_NOENG`-guarded, the
    # exact mirror of the coordinator / manager / director / lead denies above: a title carrying
    # engineer/engineering/developer/architect/programmer/swe/sde/sdet is spared, and the SOFT
    # lane keeps a rescued or signalled software title out of reach. Deliberately NOT `_NOSW`-
    # guarded: `QA Analyst` / `QA Specialist` carry the software SURFACE word `qa`, so `_NOSW`
    # would spare the very retail/ops rows this deny exists to catch. `in_field`-classified titles
    # containing these words (e.g. "Analyst II, Full Stack", "Forward Deployed Engineer,
    # Infrastructure Specialist", "SRE Database Administrator") all match at the rescue or signal
    # stage and never reach here. This SUPERSEDES the earlier deliberate hold on bare `security
    # specialist` (its retail-vs-infosec ambiguity is a company-list question, but neither
    # reading is a software-engineer role, so `out_of_field` is correct for a SWE target either
    # way).
    _NOENG + r"\b(?:analyst|specialist|administrator|advisor|adviser)\b",
    # T423: office, sales, media and supervision heads. `_NOSW` where the noun also sits beside a
    # bare software word ("DevOps Supervisor"); `_NOENG` elsewhere, so "Data Entry Clerk" is denied.
    # `agent`, `associate` and `designer` alone are not evidence ("AI Agent Engineer", "Technology
    # Associate", "Web Designer/Developer").
    _NOSW + r"\b(?:supervisor|producer|designer)\b",
    _NOENG + r"\b(?:clerk|scheduler|superintendent|inspector|salesperson|sales\s+person|secretary|"
    r"adjuster|appraiser|brand\s+ambassador|surveillance|scrum\s+master|waiter|waitress|busser|"
    r"reporter|photojournalist|proofreader|photographer|meteorologist|linguist|csr|mailroom|"
    r"mail\s+sorter|office\s+services?|agent\s+trainee|maintenance\s+worker|worker,\s*maintenance|"
    r"(?:insurance|licensed|sales|travel|booking)\s+agent|"
    r"(?:service|production|inventory|temporary|client|facilities)\s+associate|"
    r"(?:legal|litigation)\s+(?:assistant|associate|aide)|activities\s+assistant|"
    r"(?:copy|content|grant|bid|proposal|creative)\s+writer|"
    r"field\s+(?:marketing|service)\s+representative|"
    r"account\s+(?:supervisor|representative|coordinator))\b",
    # T441: the plain job nouns, behind a wider guard than `_NOSW`. `associate` counts only after
    # another word: in front it is a level ("Associate, GenAI Model Fine-Tuning").
    _NOTECHWORD + r"\b(?:(?<=\w\s)(?:associates?|assoc)|operators?|"
    r"representatives?|reps?|assistants?|asst|agents?|estimators?|officers?|workers?|planners?|trainers?|jewell?ers?|ambassadors?|aides?|"
    r"coach(?:es)?|clinicians?|receiv(?:ing|er)|backroom|stockroom|maintenance|supervisors?|"
    r"processors?|handlers?|helpers?|runners?|hosts?|conductors?|investigators?|lecturers?|"
    r"marketers?|keynote|advocates?|mappers?|dealers?|clerks?|attendants?|cleaners?|custodians?|"
    r"technicians?|installers?|inspectors?|adjusters?|originators?|caseworkers?|interviewers?|"
    r"interpreters?|transcriptionists?|liaisons?|selectors?|sellers?|facilitators?|locksmiths?|"
    r"(?:store|shift|team|department)\s+leaders?|bar\s?backs?|bartenders?|waitstaff|commis|"
    r"houseman|bell(?:man|person)|mixologists?|pipefitters?|fitters?|stagehands?|estheticians?|"
    r"optometrists?|urologists?|dermatologists?|psychiatrists?|crna|aprn|np|emt|paramedics?|"
    r"paraprofessionals?|police|butler|crew|kitchen|banquet|housekeeping|catering|f&b|cnc|"
    r"accounting|event\s+staff)\b",
    # T441: engineering trades. None had a software title among the labelled ones.
    r"^(?!.*\b(?:software|firmware|embedded|simulation|tools?|automation|data|robotics|ai|ml|"
    r"machine\s+learning|platform|cloud)\b).*\b(?:environmental|(?:power\s+)?electronics|"
    r"electromechanical|electromagnetic|mechatronics?|structures|construction|plumbing|"
    r"wastewater|substation|transportation|mechanisms|stress|aerodynamics|microwave|"
    r"industrialization|sourcing|plant|hotel|rtl|dft|ddr|pcb|fpga|asic)\s+"
    r"(?:design\s+)?engineers?\b",
])

# Positive SWE signal on the title. Bare `reliability` is deliberately absent: it made a
# manufacturing "Reliability Engineer" a positive match while `reliability physics` was a
# deny. `site reliability` and `sre` still match, so genuine SRE titles are unaffected.
#
# E5 (measured over all 331,769 open postings, 2026-09-26): `cyber security`, `embedded systems`,
# `ML/AI systems engineer`, `deployed [agent] engineer`, `engineer, deep learning`, `engineer ...
# AI agent` and bare `test automation` were each added for a filter-passing software title that
# read `uncertain`. Two wider forms were measured and rejected: a 30-char gap in `engineer ... new
# grad` (4 of its 5 new clears were environmental / turbomachinery / analog roles), and any word
# between `deployed` and `engineer` ("Forward Deployed Legal Engineer"). `systems engineer` has no
# `\w*` so "Data Scientist - Agentic AI Systems Engineering" keeps its data-scientist veto, and
# it and `deep learning` stand down before `hardware` / `electrical` ("AI Systems Engineer - Data
# Center Electrical"). Bare `deployed engineer` is anchored-guarded against field-service words
# ("Deployed Engineer - Oil & Gas Field Service", "Customer Deployed Engineer").
#
# T423 (2026-12-15): every distinct open US title was labelled (189,467 titles), and 18% of the
# software postings with no senior word in the title read `uncertain`, because the list below knew
# only a few technologies next to the noun. `_TECH` is the missing vocabulary: a platform, language
# or tool that names a software job when a developer or engineer noun follows within a few words
# (".NET Developer", "Salesforce Developer", "DevSecOps Engineer", "Artificial Intelligence
# Engineer", "Java ATG Developer"). `sap`, `oracle` and `dynamics` need `developer`: their
# "engineer" titles are often infrastructure or functional consulting.
# Architects, people managers, leads and scientists are deliberately not here: they stay
# `uncertain`, so a senior title does not enter an entry-level queue on a word this gate added.
_TECH = (
    r"(?<![\w.])(?:(?:asp|vb)?\.net|dot\s?net|c#|c\s+sharp|java\s?script|typescript|j2ee|java|"
    r"python|golang|rust|scala|kotlin|swift|flutter|ruby|php|perl|cobol|mainframe|node(?:\.?js)?|"
    r"react(?:\.?js)?|react[\s-]+native|angular(?:\.?js)?|drupal|wordpress|magento|salesforce|"
    r"servicenow|share\s?point|power\s+(?:platform|bi|apps)|informatica|tableau|apigee|"
    r"mulesoft|pega|appian|peoplesoft|hadoop|spark|etl|sql|database|snowflake|databricks|kafka|splunk|linux|"
    r"kubernetes|middleware|business\s+intelligence|devsecops|dev\s+ops|ml\s?ops|ai\s?ops|"
    r"artificial\s+intelligence|gen(?:erative)?\s?ai|agentic|reinforcement\s+learning|"
    r"computer\s+vision|llm|runtime|algorithms?|embedded|firmware|autonomy|blockchain|ui|ux|game(?!\s+night)|"
    r"gameplay)(?!\w)"
)
# What turns one of those words back into another trade.
_NOTTECH = (
    r"^(?!.*\b(?:hardware|electrical|mechanical|power\s+systems|rtl|asic|soc|silicon|fpga|analog|"
    r"data\s?cent(?:er|re)|sales|solutions?|support|field|instruction\w*|e-?learning|curriculum|"
    r"training|marketing|recruit\w*|construction|architects?|managers?|director|lead)\b).*?"
)
_MORE_SWE_SIGNALS: tuple[str, ...] = tuple([
    _NOTTECH + _TECH + r".{0,25}?\b(?:engineer|developer|programmer)s?\b",
    r"\b(?:sap|oracle|dynamics|netsuite)\b.{0,25}?\bdevelopers?\b",
    # "Cloud Operations Engineer", "Cloud Systems Engineer"; "AI Product Engineer", "Machine
    # Learning Operations Engineer"; "Data Integration Engineer", "Analytics Engineer";
    # "Cybersecurity Systems Engineer", "Identity & Access Management Engineer".
    _NOTTECH + r"\b(?:cloud|ai|ml|machine\s+learning|data\s+(?:science|integration|platform|"
    r"pipeline|visualization|warehouse|infrastructure|operations|migration|analytics)|analytics|"
    r"cyber\s?security|identity|iam|threat|vulnerability)\s+(?:[\w&/+-]+\s+){0,3}?engineer\b",
    # The noun first: "Engineer II, Software", "Engineer - Software", "Associate Engineer, Java".
    _NOTTECH + r"\bengineer\b(?:\s+(?:i{1,3}|iv|\d))?\s*[,(/–-]?\s*(?:\w+\s+)?"
    r"(?:software|java|python|android|ios|kotlin|flutter|aws|azure|google\s+cloud)\b",
    r"\bfounding\s+(?:(?:product|ai|ml|platform|systems)\s+)?engineer\b",
    # QA unless the title marks a physical product.
    r"^(?!.*\b(?:manufactur\w*|food|pharma\w*|gmp|construction|hardware|mechatronic\w*|supplier|"
    r"materials?|medical|device|nuclear|civil|commissioning|qc|field|aerospace|aircraft|"
    r"production)\b)"
    r".*?\b(?:qa|quality\s+assurance)\s+(?:test\s+)?engineer\b",
    # A bare `developer` is a software job unless the title names something else that is developed:
    # the words found in the labelled titles, and their plain relatives.
    r"^(?!.*\b(?:business|land|real\s+estate|property|properties|curriculum|courses?|coursework|"
    r"content|training|talent|leadership|markets?|sales|franchise|recipe|menu|community|economic|"
    r"workforce|program|project|product|partner\w*|instruction\w*|assessment|exam|test|item|job|"
    r"e-?learning|learning|relations|advocate|advocacy|evangelist|experience|marketing|manager|"
    r"director|housing|wind|solar|energy|site|people|organi[sz]ation\w*|client|account|territory|"
    r"footwear|textile|apparel|soft\s?goods|colou?r|formulation|materials?|manuals?|category|"
    r"resource|hardware|support|educator|education|engagement|documentation|packaging|"
    r"courseware|lessons?|textbook|video|nx|cosmetics?|fragrance|flavou?r|beverage|drug|"
    r"residential|commercial|urban|mine|minerals?|policy|grants?|funding|suppliers?|vendor|channel|"
    r"careers?|youth)\b)"
    r".*?\bdevelopers?\b",
])
_TITLE_SWE_SIGNAL = (
    r"\bsoftware\s+(engineer|engineering|developer|development|architect)\w*\b|"
    r"\b(software|application|apps?|systems?|product)\s+development\s+engineer\b|"
    r"\b(web|application|app|api|full[\s-]?stack|fullstack|front[\s-]?end|frontend|"
    r"back[\s-]?end|backend|server[\s-]?side|client[\s-]?side|mobile|ios|android|"
    r"react|node|java|python|golang|rust|c\+\+|embedded software)\s+"
    r"(engineer|developer|programmer|architect)\w*\b|"
    # Not `network`: 15 of 15 sampled "Network Engineer" ads are network work, not software (T254).
    r"\b(dev[\s-]?ops|sre|site\s+reliability|platform|infrastructure|infra|cloud|"
    r"distributed\s+systems|data|machine\s+learning|ml|ai|applied\s+ai|"
    r"embedded\s+systems|perception|compiler|kernel|firmware|graphics|security|"
    r"cyber\s*security|"
    r"observability|search|payments|growth|productivity|tools|"
    r"automation|quality\s+engineering)\s+engineer\w*\b|"
    r"\b(engineer|developer)\s*,?\s*(backend|frontend|full[\s-]?stack|mobile|ios|android|"
    r"platform|infrastructure|distributed\s+systems|api|"
    r"deep\s+learning(?!.*\b(?:hardware|electrical)\b))\b|"
    r"\b(?:machine\s+learning|ml|ai)\s+systems\s+engineer\b(?!.*\b(?:hardware|electrical)\b)|"
    r"\b(?:engineer|developer)\b.{0,20}\bai\s+agents?\b|"
    r"\b(swe|sde|sdet|mts|amts|imts)\b|\bmember\s+of\s+technical\s+staff\b|"
    r"\bsw\s+engineer\w*\b|\bsoftware\s+eng\b|"
    r"\bprogrammer\b|\bprogrammer\s+analyst\b|"
    r"\bweb\s+develop\w*\b|\bapplication\s+develop\w*\b|"
    r"\bnew\s+grad\w*\b.{0,30}\b(engineer|developer)\b|"
    r"\b(engineer|developer)\b.{0,20}\bnew\s+grad\w*\b|"
    r"\bcomputer\s+scientist\b|\bresearch\s+engineer\b|"
    r"\bforward[\s-]+deployed\s+(?:(?:software|agents?|agentic|ai|infrastructure)\s+)?engineer\b|"
    r"^(?!.*\b(?:field|oil|gas|customer|on[\s-]?site)\b).*?\bdeployed\s+engineer\b"
)

# A software phrase with no role head noun ("R&D Rotational Program - Test Automation"). Checked
# only AFTER the soft denies, so a business head noun still decides: "Test Automation Manager" and
# "HVAC Test Automation Specialist" stay `out_of_field`. In `_TITLE_SWE_SIGNAL` it would skip them.
_TITLE_SWE_WEAK_SIGNAL = r"\btest\s+automation\b"

# Broad rescue: the title reads software-first, so every deny is skipped. Evaluated FIRST.
_TITLE_SWE_RESCUE = (
    r"\bsoftware\b.{0,40}\b(engineer|developer|development|architect)\w*\b|"
    r"\b(sde|swe|sdet)\b|"
    r"\b(full[\s-]?stack|fullstack|backend)\b|"
    # `back end` written as two words is also a store's stockroom and a pharmacy's filling area
    # ("Full Time - Back End Clerk - Day", "Pharmacy Technician Back End"): 180 open rows (T423).
    r"^(?!.*\b(?:clerk|pharmacy|dept|department|store|grocery)\b).*?\bback[\s-]end\b|"
    # `front end` is the ONE surface token with a non-software sense -- a store checkout
    # area -- so it alone needs a head noun. Bare, it rescued five retail rows
    # ("... Assistant Manager Front End"), and a rescue is unconditional, so that single
    # false positive cleared every deny below it. The other three tokens have no such
    # sense and stay bare, which is what keeps "AI First Full Stack Tech Lead" and
    # "Senior Backend Java Engineer - Vice President" classified software (D-294).
    # Both `front end` branches carry an anchored `trainee` guard (the `_NOENG` shape): Giant
    # Eagle's "Front End Lead Trainee" / "Trainee, Front End Lead" -- a checkout-supervisor
    # track, 47 open rows -- matched `front end ... lead` and, the rescue being unconditional,
    # reached the apply lane with tailored PDFs (D-487). A software title that says `trainee`
    # loses only the RESCUE; "Front End Developer Trainee" is still carried by the signal.
    r"^(?!.*\btrainee\b)"
    rf"(?!{_SHOP_LEAD})"
    r".*?\b(front[\s-]?end|frontend)\b.{0,30}"
    r"\b(?:(?:engineer|developer|architect|programmer)\w*|lead)\b|"
    # ...and the same pair in the other order ("AI/ML Agent Engineer - Front-End Focus").
    r"^(?!.*\btrainee\b).*?\b(?:(?:engineer|developer|architect|programmer)\w*|lead)\b.{0,30}"
    r"\b(front[\s-]?end|frontend)\b|"
    # `lead` is in the head-noun list because "Front End Tech Lead" is a real software
    # title that would otherwise lose the rescue and then be vetoed by the bare `lead`
    # deny. It must stay OUTSIDE the `\w*` suffix, which is why the head nouns are an
    # inner group: `(engineer|...|lead)\w*` spells `lead\w*`, which matches "Leader" and
    # re-rescued the exact retail rows this narrowing exists to deny -- "Front End Team
    # Leader", "Assistant Store Manager - Front End Leader", and Target's "Executive Team
    # Leader ... (Assistant Manager Front End)" at any gap under 30 characters. The other
    # four nouns keep `\w*` because "engineers"/"developers"/"programming" are wanted.
    # Verdict-neutral on the live corpus (0 changes over 27,680 unique titles) -- it closes
    # a latent hole rather than fixing a present miss, which is why only breadth would
    # have surfaced it (D-294 round 3).
    # `manager` is deliberately ABSENT and `development` was REMOVED: both re-rescue the
    # very rows this narrowing exists to catch -- "(Assistant Manager Front End)" matches
    # `manager` directly, and "Assistant Manager Front End Development Program" matches
    # `development`. Every real title they would have saved carries `engineer`,
    # `developer` or `lead` as well, so dropping them costs nothing measurable.
    # "HVAC Mobile Engineer" (77 open rows) is a field trade (T423).
    r"^(?!.*\bhvac\b).*?\b(ios|android|mobile)\s+(engineer|developer)\b|"
    r"\bweb\s+develop\w*\b|\bapplication\s+develop\w*\b|"
    # T477. Not the bare plural: "Applications Development Engineer" is a process job at the chip
    # equipment makers ("- Surfscan", "- eBeam"), 25 of the 84 jobs it would add.
    r"\bapplications\s+development\s+specialist\b|"
    r"\b(devops|sre|site\s+reliability)\b"
)

# Compiled once at import: the gate runs per posting over a full rank.
_RESCUE = re.compile(_TITLE_SWE_RESCUE, re.IGNORECASE)
_SIGNAL = re.compile(_TITLE_SWE_SIGNAL, re.IGNORECASE)
# Every one of these needs one of three nouns, so a title without it never runs them.
_MORE_SIGNAL_NOUN = re.compile(r"engineer|developer|programmer", re.IGNORECASE)
_MORE_SIGNAL = re.compile("|".join(_MORE_SWE_SIGNALS), re.IGNORECASE)
_WEAK_SIGNAL = re.compile(_TITLE_SWE_WEAK_SIGNAL, re.IGNORECASE)
_DENY_HARD = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in _DENY_DISCIPLINE
    + _DENY_TRADE
    + _DENY_CLINICAL
    + _DENY_SERVICE
    + _DENY_BUSINESS_HARD
)
_DENY_SOFT = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in _DENY_BUSINESS_SOFT + _DENY_FAMILIES_SOFT
)
_DENY_EXEC_RANK = tuple(re.compile(pattern, re.IGNORECASE) for pattern in _DENY_EXEC_RANK_HARD)


def role_verdict(title: str) -> tuple[RoleVerdict, str]:
    """Classify a posting TITLE as a software role, not one, or unknown.

    Returns the verdict and a one-line reason naming the text that decided it, so a
    `out_of_field` veto can always be audited against the posting it hid.
    """
    rescue = _RESCUE.search(title)
    if rescue is not None:  # software-first title: every deny below is skipped
        return "in_field", f'software title (matched "{rescue.group(0)}")'
    for pattern in _DENY_HARD:
        hard = pattern.search(title)
        if hard is not None:
            return "out_of_field", f'not software (matched "{hard.group(0)}")'
    # Checked immediately after `_DENY_HARD` -- the same position `_DENY_EXEC_RANK_HARD`'s
    # patterns held before D-412 split them out -- so no title's verdict moves. The reason names
    # the DENY PATTERN the gate matched and the substring that matched it, and makes NO claim about
    # what that substring means: the gate reads no context, so it cannot say whether the phrase
    # names a role ("Chief Technology Officer"), merely qualifies one ("Java Developer, Office of
    # the CTO"), or is incidental ("Survey Coordinator, Head of Household Study", where "Head of"
    # names the study, not a rank). A literal statement about the INSTRUMENT is the only wording
    # true for all three -- revised three times after review, because every wording that described
    # the TITLE was false for one of them: "not software" (claims the title is non-technical),
    # "not a role determination" (false for a bare CTO, where the phrase IS the whole role), and
    # "executive/seniority phrase ... role from qualifier" (false for the incidental "Head of").
    for pattern in _DENY_EXEC_RANK:
        exec_rank = pattern.search(title)
        if exec_rank is not None:
            return (
                "out_of_field",
                f'title matched the executive/seniority deny pattern '
                f'(matched "{exec_rank.group(0)}")',
            )
    signal = _SIGNAL.search(title)
    if signal is None and _MORE_SIGNAL_NOUN.search(title):
        signal = _MORE_SIGNAL.search(title)
    if signal is None:
        # Soft denies apply only to titles with no software signal at all.
        for pattern in _DENY_SOFT:
            soft = pattern.search(title)
            if soft is not None:
                return "out_of_field", f'not software (matched "{soft.group(0)}")'
        weak = _WEAK_SIGNAL.search(title)
        if weak is not None:
            return "in_field", f'software title (matched "{weak.group(0)}")'
        return "uncertain", "no role signal in title"
    return "in_field", f'software title (matched "{signal.group(0)}")'


def taxonomy_role_verdict(title: str, taxonomy: RoleTaxonomy | None) -> tuple[RoleVerdict, str]:
    """Classify a TITLE against the user's own role taxonomy (P2 item 8, D-054).

    No taxonomy ⇒ abstain, naming the missing profile field. A bundled field ⇒ the software
    classifier above, unchanged. A gathered taxonomy ⇒ rescue-first like the software gate
    (D-294): a family word decides `in_field` (on target) before any exclude word is tried, then an
    exclude word decides `out_of_field`, and a title matching neither is `uncertain` and passes.
    """
    if taxonomy is None:
        return "unmeasured", MISSING_ROLE_TAXONOMY
    if taxonomy.bundled:
        return role_verdict(title)
    for family in taxonomy.families:
        hit = family.pattern.search(title)
        if hit is not None:
            return "in_field", f'role family {family.id!r} (matched "{hit.group(0)}")'
    if taxonomy.exclude is not None:
        excluded = taxonomy.exclude.search(title)
        if excluded is not None:
            return "out_of_field", f'excluded by your role taxonomy (matched "{excluded.group(0)}")'
    return "uncertain", "no role signal in title"


# T443: the second arm of the zero-signal rule. A title with no technical word anywhere needs this
# many recognised terms in its body to pass; see `zero_signal_verdict`.
_PLAIN_TITLE_MIN_TERMS = 3
_PLAIN_TITLE_RE = re.compile(_NOTECHWORD, re.IGNORECASE)


# T473, T477. Words that say a title is about software without saying the job is a software one
# ("Web Tester", "AI & Analytics Associate"), so they never decide a role. "Front end" is absent: it
# is also a grocery checkout.
_SOFTWARE_WORD = re.compile(
    r"\b(?:software|web|ios|android|devops|swe|sde|ai|ml|llm|machine\s+learning|"
    r"artificial\s+intelligence)\b",
    re.IGNORECASE,
)
# Weaker: a "Business Developer" and a "Formulation Developer" are not software jobs.
_DEVELOPER_WORD = re.compile(r"\b(?:developers?|programmers?)\b", re.IGNORECASE)


def has_software_word(title: str, field: str | None) -> bool:
    """Whether a title the gate read as `uncertain` still carries a software word. A software list,
    so it says no for a user of any other field."""
    return field in BUNDLED_FIELDS and (
        _SOFTWARE_WORD.search(title) is not None or _DEVELOPER_WORD.search(title) is not None
    )


def zero_signal_verdict(
    role: RoleVerdict,
    extraction: Mapping[str, Any] | None,
    *,
    title: str,
    body_empty: bool,
    taxonomy_field: str | None,
    role_field: str | None,
    entry_title: bool,
) -> tuple[ZeroSignalVerdict, str]:
    """Veto a posting whose TITLE carried no role signal and whose BODY carried none either.

    Fires only on the intersection of two independently-computed abstains: `role ==
    "uncertain"` (never `in_field`, never `out_of_field`) and a taxonomy extraction that RAN, over a
    body that EXISTED, and recognised exactly zero terms.

    `body_empty` is keyword-only and has no default on purpose. It is the caller's assertion
    that it looked at `postings.body_text` and found something to read; a default would let a
    new caller inherit a claim it never checked, and every existing caller already had to be
    edited to pass it.

    **The argument that does not rest on precision numbers.** A posting with zero recognised
    requirement terms cannot be TAILORED to. The coverage report comes back empty and the
    delivered résumé is untailored by construction, so this is not "probably noise" — it is
    "the pipeline has nothing to work with". Every one of the 8 software-indicator titles the
    rule drops has a substantive body (1,646 to 10,324 characters) that yields no recognised
    term at all. That reasoning survives even if the numbers below are later disputed.

    **The evidence, over all 48,285 open postings.** Zero-skill rate by role verdict:

        role_verdict    open   zero-skill    rate
        in_field       8,002          121    1.5%
        uncertain      9,277        3,334   35.9%
        out_of_field  31,006       12,193   39.3%

    The zero-skill rate separates cleanly along the ROLE boundary — 23.8x between `in_field` and
    `uncertain` — and `uncertain` ∩ zero-skill sits with `out_of_field` (39.3%), not with `in_field`
    (1.5%). A title that gives no role signal and a substantial body that yields no recognised
    term behaves like the non-software population on every axis measurable here.

    **This is falsifiable, and here is the falsifier.** If `in_field` ∩ zero-skill were ~30% rather
    than 1.5%, the rule would be indefensible: the zero-skill signal would be telling us about
    the extractor's coverage rather than about the posting. That 23.8x gap is what shipping at
    exactly zero buys, and it is the number to re-measure before anyone widens the threshold.

    **How this squares with the module docstring's density measurement.** That paragraph
    doubts that a body-text signal can separate software from noise *inside* the zero-skill
    set (term densities 0.50 vs 0.25 per 1k chars, too close to split). Nothing here
    contradicts it — the table above does not separate inside the set either. It separates
    ACROSS the role boundary, which is a different question, and the one this rule rests on.

    **The §3.6 tension, noticed and decided — not absent.**
    `core/settings.py::zero_skill_coverage_prior = 0.50` is the shipped expression of §3.6's
    rule that a posting with unknown skill coverage gets neither a "free 1" nor a punitive 0.
    State the conflict plainly: a veto is the far end of the punitive direction §3.6 warns
    about, and this rule lets missing signal count against a posting decisively, which is the
    opposite of what that rule protects.

    The resolution: §3.6 governs **how to SCORE a posting whose coverage is unknown**. It
    protects such a posting from being marked down for the unknown. It does not oblige the
    system to spend one of ten daily delivery slots on a lead it has no signal to act on —
    a different question, and the untailorable argument above is what answers it. This is a
    deliberate judgement with the owner's ruling behind it, not a finding that the two rules
    never touched. Anyone who re-reads §3.6 and thinks it was overlooked should read this
    paragraph instead.

    `zero_skill_coverage_prior` is left untouched. It still governs every zero-skill posting
    that survives here — the `in_field`-titled ones, the `unmeasured` ones, and every drained row.

    **Exactly zero, and NOT tunable.** Measured over those 9,277 `uncertain` postings:

        threshold   vetoed   software-indicator titles lost
                0    3,334                                8
                1    5,116                               43
                2    6,044                               99

    The loss rate more than triples at ≤1, which starts taking a "Senior Compiler
    Optimization Engineer – LLVM" and eight SAP/ServiceNow/Pega developer roles. Zero is
    therefore hard-coded and no setting exposes it: a configurable threshold is an invitation
    to move it off the only defensible value.

    Of the 8 lost at zero, four are non-US and already die on the hard location gate and three
    carry Sr./Senior and already die on the seniority gate at `band=entry`, so the INCREMENTAL
    loss is **at least 1-2** of 3,334 — a "Mixed Reality Developer" and a "Business Systems
    Applications Developer". At least, never exactly: the instrument is title-based and is
    blind to a software role whose title carries no software word, which is by construction
    this very population.

    **Below three, for a PLAIN title only (T443, D-774).** The table above moves one threshold for
    every `uncertain` title, and what it loses are titles that name a technology. A title with no
    technical word anywhere (`_NOTECHWORD`, T441's guard) is a different population: over T423's
    labelled titles, "plain and fewer than 3 terms" withholds 39.7% of the non-software titles and
    0.9% of the software ones, and 38.6% and 0.7% on the held-out third. Such bodies name one or two
    terms in passing ("AI", "security"), which is what "Weekend Morning Anchor" and "Order Taker"
    carried. Of 194 unread-title leads built from 2026-11-25 to 2026-12-18 it withholds 50, none of
    them software, and none of the 6 unread titles ever applied to. The guard reads English words:
    the software titles it loses are mostly in another language or misspelled. A bare noun
    ("Operator I") names no work and stays on the zero threshold.

    **Scoped to `uncertain`, not unconditional.** "Embedded Software Engineer - MCU Platforms"
    and "Associate Software Engineer" both have zero-recognised-term bodies and are `in_field` by
    title; applied unconditionally this rule would delete them.

    **Three states, and each reason string names its own.** "0 recognised terms" is a claim
    about a body that was read. There are two distinct ways not to have read one, and neither
    may borrow that claim:

    * no extraction row at the current taxonomy version — the extractor never ran on this
      content hash;
    * an empty (whitespace-only) `body_text` — the extractor ran and had nothing to read.

    The second is the one that reaches production. `extract/preflight.py` backfills an
    extraction row for EVERY open posting regardless of body content, and
    `extract/taxonomy.py::write_extraction` writes `{"skills": [], "categories": {}}` for a
    whitespace-only body — so a stub posting always HAS a row and `extraction is None` never
    fires for it. If a lane adapter drifts and starts landing empty bodies (the pathology
    `run_funnel_queries.count_stub_postings` exists to instrument), reading that row as "0
    terms" would drop every `uncertain`-titled posting from that lane into
    `hidden_zero_signal` with `signal_unmeasured` at 0 — an inert gate that reads as clean
    noise removal, which is the monitoring failure the keystone invariant forbids.

    **The instrument's field (DESIGN-T183 R3).** "0 recognised terms" is measured against the
    skill taxonomy, and the bundled one is a TECH taxonomy: every nursing JD recognises zero of
    its terms, so for a nurse the veto would drop every `uncertain` title on a count that says
    nothing about the posting. `taxonomy_field` is the field the taxonomy declares
    (`Taxonomy.field`), `role_field` the user's own (`RoleTaxonomy.field`); the rule fires only
    when the two are the same field, and abstains otherwise, naming both. Keyword-only and
    without defaults for the reason `body_empty` is.

    **A plain entry-level title with a software word (T477).** `entry_title` is the caller's
    `FieldTier.states_entry(title)`. "Jr. Software Tester" and "Web Tester (Entry level)" carry a
    short body that names no tool, and the title itself is the signal, so neither arm vetoes them.
    Measured on 681,394 open postings: 5 more jobs pass, 2 of them rejected by a rule anyway. A bare
    "developer" is not enough ("Junior Business Developer").

    Returns the verdict and a one-line reason, so a veto is auditable against the posting it
    hid and an `unmeasured` abstain is auditable against the specific thing it could not read.
    """
    if role != "uncertain":
        # Checked first so `unmeasured` counts only the population the rule could act on:
        # a missing extraction under a `in_field` title is not this rule declining to fire.
        return "pass", ""
    if taxonomy_field is None or taxonomy_field != role_field:
        # Before every body check: with the wrong instrument, no reading of the body is evidence.
        return "unmeasured", (
            f"taxonomy field {taxonomy_field or '(undeclared)'} is not your field "
            f"{role_field or '(undeclared)'} — its term count says nothing about this role"
        )
    if body_empty:
        # BEFORE the row check, because when there is no body the row's contents are not
        # evidence of anything: an extraction over a whitespace-only body recognises zero
        # terms by construction, so naming the absent row instead would send the operator
        # after a backfill that would change nothing. The empty body is the fact.
        return "unmeasured", "empty JD body — nothing to read"
    if extraction is None:
        # PRESENCE, not emptiness — two conditions, and the caller must not collapse them.
        # `top_cmd.py`'s scoring line reads `(row.extraction_json or {}).get("skills", [])`,
        # which turns a NULL outer-join row into an empty skill set. Copying that here would
        # make this rule "veto everything un-extracted": measured today 0 of 9,277 `uncertain`
        # postings lack an extraction row, so the two cases are indistinguishable RIGHT NOW,
        # which is exactly what makes it dangerous — one failed backfill, or a taxonomy version
        # rolling ahead of it, and thousands of real jobs vanish silently. Fails OPEN, stays
        # visible, and is counted so the outage reads as an abstain rate rather than a clean gate.
        # Confirmed 0 of 48,285 open postings lack a row for their current content hash, so this
        # branch never fires today — which is exactly why it exists AND is tested: a rule whose
        # safety rests on an unmeasured coincidence is not safe.
        return "unmeasured", "no taxonomy extraction at the current version — body never read"
    skills = extraction.get("skills")
    if not isinstance(skills, list):
        # Same claim, different shape: a payload without a `skills` list is unreadable, not
        # empty. Typed at the read site rather than trusted, because the column is JSON.
        return "unmeasured", "extraction carries no skills list — body signal unreadable"
    if entry_title and role_field in BUNDLED_FIELDS and _SOFTWARE_WORD.search(title):
        return "pass", ""
    if not skills:
        return (
            "veto",
            "no role signal in title and 0 recognised requirement terms in the body",
        )
    # `_NOTECHWORD` lists software words, so it can call a title plain only for a software user.
    if (
        role_field in BUNDLED_FIELDS
        and len(skills) < _PLAIN_TITLE_MIN_TERMS
        and _PLAIN_TITLE_RE.match(title)
    ):
        return (
            "veto",
            f"no role signal or technical word in title and only {len(skills)} recognised "
            "requirement term(s) in the body",
        )
    return "pass", ""
