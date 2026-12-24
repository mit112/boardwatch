"""Title role gate (P13, M2).

The ordering assertions are the point of this file. The deny patterns guard themselves
with `(?!.*\\bsoftware\\b)`, which only sees text to the RIGHT of the match, so a
denies-first gate vetoes "Software Quality Engineer" (it matches `quality engineer`,
looks right, and finds no "software" because the word is on the LEFT). 16 real software
titles were buried that way in the measured prototype. Rescue-first fixes all 16, and
these tests pin that ordering so it cannot silently regress.
"""

import re

import pytest

from boardwatch.rank import role_gate
from boardwatch.rank.role_gate import role_verdict

# Live false positives the gate exists to demote — all three surfaced in a real `top` run.
NOT_SWE_TITLES = [
    "Deal Strategist",
    "Asset Tracking Technician",
    "On Shift (IOS) Technology Development Engineer – Night Shift 6",
]

# Real software titles. A `out_of_field` here is the exact failure mode — a silently hidden job.
NEVER_NOT_SWE_TITLES = [
    "Software Engineer I, Backend (Collections)",
    "Forward Deployed Software Engineer",  # a real protected zero-skill row
    "DevOps Engineer",
    "Machine Learning Engineer",
    "Software Quality Engineer",
    "Software Engineer II, Warehouse Automation",
    "Data Warehouse Engineer",
    "Site Reliability Engineer (Night Shift)",
    "Kernel Driver Engineer",
]

# T18. A software LEAD whose title carries no job-family head noun. `_NOENG` exempted only
# engineer/developer/architect/programmer/swe/sde/sdet, so the generic manager|director|lead
# deny fired on these while "DevOps Lead" was rescued by a separate list — the same role,
# hidden or shown depending on which word the team happens to use.
SOFTWARE_LEADS_WITHOUT_A_FAMILY_NOUN = [
    "ML Platform Lead",
    "Infrastructure Lead",
    "Machine Learning Manager, Feed Relevance (Retrieval)",
    "Director, Data & ML Platform",
]


class TestVerdicts:
    @pytest.mark.parametrize("title", NOT_SWE_TITLES)
    def test_noise_titles_are_vetoed(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict == "out_of_field"
        assert reason  # never silent: the veto always names what it matched

    @pytest.mark.parametrize("title", NEVER_NOT_SWE_TITLES)
    def test_software_titles_are_never_vetoed(self, title: str) -> None:
        # `in_field` or `uncertain` both pass: `uncertain` falls through to scoring unchanged,
        # which is why the gate retains 100% of the protected population.
        assert role_verdict(title)[0] != "out_of_field"

    @pytest.mark.parametrize("title", SOFTWARE_LEADS_WITHOUT_A_FAMILY_NOUN)
    def test_a_software_lead_with_no_family_noun_is_not_vetoed(self, title: str) -> None:
        """T18. Not asserted as `in_field` — the title carries no positive software signal either,
        so `uncertain` is the honest verdict and the ranker passes it through to scoring. What
        must not happen is a hard `out_of_field`, which hides the posting outright."""
        assert role_verdict(title)[0] != "out_of_field"

    def test_the_widened_guard_still_vetoes_a_non_software_domain_title(self) -> None:
        """The control on the other side. `_NOENG` spares the domain words; it does not spare
        a title whose only engineering-adjacent word is a business one."""
        assert role_verdict("Deal Strategist")[0] == "out_of_field"
        assert role_verdict("Payroll Coordinator")[0] == "out_of_field"

    def test_uncertain_is_reachable_and_reasoned(self) -> None:
        verdict, reason = role_verdict("Product Engineer")
        assert verdict == "uncertain"
        assert reason == "no role signal in title"


class TestOrdering:
    """Rescue runs BEFORE denies. Each of these matches a deny pattern textually."""

    def test_software_test_engineer_is_swe(self) -> None:
        # Matches `(test|validation|verification|quality) engineer`, whose trailing
        # lookahead cannot see the "Software" to its left. Rescue-first is what saves it.
        assert role_verdict("Software Test Engineer")[0] == "in_field"

    def test_software_quality_engineer_is_swe(self) -> None:
        assert role_verdict("Software Quality Engineer")[0] == "in_field"

    def test_night_shift_deny_loses_to_the_rescue(self) -> None:
        # "(night|day|swing|weekend) shift" is a hard deny; `site reliability` rescues first.
        assert role_verdict("Site Reliability Engineer (Night Shift)")[0] == "in_field"
        # ...and with no software signal, the same deny still fires.
        assert role_verdict("Production Associate – Night Shift")[0] == "out_of_field"

    def test_soft_denies_are_skipped_when_the_title_signals_software(self) -> None:
        # `consultant(?!.*software)` is a SOFT deny: it applies only to titles with no
        # software signal at all, so a signal-matched title is never reached by it.
        assert role_verdict("Consultant")[0] == "out_of_field"
        assert role_verdict("Machine Learning Engineer, Consultant Tools")[0] == "in_field"


class TestPrecisionAdditions:
    """Consistency gaps closed (D-252): the gate denied 'Solutions Engineer' but not
    'Solutions Architect', denied 'field support engineer' but not 'technical support
    engineer', and let sales 'Development Representative' through. All are pre-sales / support /
    sales by definition, and all sit in the SOFT deny lane, so a real software title with a
    signal or a rescue is never reached by them."""

    @pytest.mark.parametrize(
        "title",
        [
            "Solutions Architect",
            "Enterprise Solutions Architect",
            "AI Solutions Architect",
            "Pre-Sales Architect",
            "Sales Development Representative",
            "Business Development Representative",
            "Partner Development Manager",
            "Technical Support Engineer",
            "Customer Support Engineer",
            "IT Support Engineer",
        ],
    )
    def test_presales_support_sales_titles_are_vetoed(self, title: str) -> None:
        assert role_verdict(title)[0] == "out_of_field"

    @pytest.mark.parametrize(
        "title",
        [
            "Software Architect",  # rescued before any deny
            "Backend Software Engineer",
            "Software Development Manager",  # 'software development' is a signal
            "Software Support Engineer",  # rescued: software-first
            "Developer Support Engineer",  # spared: not a customer/technical support role
            "Support Engineer",  # bare, ambiguous — stays uncertain, not vetoed
        ],
    )
    def test_real_or_ambiguous_software_titles_are_not_vetoed(self, title: str) -> None:
        assert role_verdict(title)[0] != "out_of_field"

    def test_sw_engineer_abbreviation_is_software(self) -> None:
        # "SW Engineer" is unambiguously software; "SW" alone (=southwest) is not added.
        assert role_verdict("SW Engineer")[0] == "in_field"


class TestNarrowedPatterns:
    """Patterns the audit dropped or narrowed stay dropped, and what they were dropped
    FOR still gets vetoed by the rest of the list."""

    @pytest.mark.parametrize(
        "title", ["Engineer, Retail Systems", "Backend Engineer, Manufacturing Cloud"]
    )
    def test_dropped_bare_domain_nouns_no_longer_veto(self, title: str) -> None:
        assert role_verdict(title)[0] != "out_of_field"

    @pytest.mark.parametrize(
        "title",
        [
            "Retail Sales Associate",
            "Warehouse Operations",
            "Truck Driver",
            "Financial Controller",
            "Research Fellow",
        ],
    )
    def test_the_noise_those_patterns_caught_is_still_caught(self, title: str) -> None:
        assert role_verdict(title)[0] == "out_of_field"


class TestAuditability:
    def test_reason_names_the_matched_title_text(self) -> None:
        # Mit's stated fear is a gate that silently hides a real job. The reason has to be
        # checkable against the posting, so it quotes the text that decided the verdict.
        _, reason = role_verdict("Asset Tracking Technician")
        assert 'matched "Technician"' in reason

    @pytest.mark.parametrize(
        "title", NOT_SWE_TITLES + NEVER_NOT_SWE_TITLES + ["Data Warehouse Engineer"]
    )
    def test_every_reason_is_one_line(self, title: str) -> None:
        assert "\n" not in role_verdict(title)[1]


class TestLiveRunNarrowings:
    """Two patterns whose ONLY veto across 7,745 live postings was a real software job.
    Same marginal-veto criterion the original pattern audit used."""

    @pytest.mark.parametrize(
        "title", ["iOS Tooling Engineer", "Consultant Developer (Kotlin + Java) Hybrid position"]
    )
    def test_live_false_positives_are_released(self, title: str) -> None:
        assert role_verdict(title)[0] != "out_of_field"

    @pytest.mark.parametrize("title", ["Tooling Technician", "Solutions Consultant, Mid-Market"])
    def test_the_manufacturing_and_gtm_readings_are_still_vetoed(self, title: str) -> None:
        assert role_verdict(title)[0] == "out_of_field"


class TestCoordinatorDeny:
    """A bare `… Coordinator` with no engineering noun is not a software role (D-245).

    Measured 2026-08-19 over 26,997 live open postings: 135 postings / 125 distinct titles
    flip `uncertain` -> `out_of_field`, and ZERO `in_field`-classified titles contain `coordinator`,
    so the deny cannot bury a software job.
    """

    @pytest.mark.parametrize("title", [
        "Disaster Response Coordinator",          # the D-245 lead
        "Talent Coordinator",
        "Workplace Coordinator",
        "People Ops Coordinator",
        "Coordinator, Content Operations",
    ])
    def test_bare_coordinator_is_vetoed(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict == "out_of_field"
        assert "coordinator" in reason.lower()

    @pytest.mark.parametrize("title", [
        # The _NOENG guard spares anything carrying an engineering noun anywhere.
        "Administrative Coordinator - College of Engineering - Information Networking Institute",
        "Student Program Coordinator, Engineering Student Success Center",
        # A real software title must never reach the soft denies at all.
        "Software Engineer, Release Coordinator Tooling",
    ])
    def test_engineering_titles_are_never_vetoed_by_the_coordinator_deny(self, title: str) -> None:
        assert role_verdict(title)[0] != "out_of_field"


class TestManagerDirectorDeny:
    """A bare `... Manager` / `... Director` with no engineering noun is not a software role.

    Owner decision (2026-08-20): hard-exclude non-engineering management. The `_NOENG`
    anchored guard spares any title carrying engineer/engineering/developer/architect/
    programmer/swe/sde/sdet, so engineering managers and directors are never vetoed. The
    pattern sits in the SOFT lane, so a rescued or signalled software title never reaches it.
    """

    @pytest.mark.parametrize("title", [
        "Director of Operations",
        "General Manager",
        "Regional Manager",
        "Delivery Manager",
        "Technical Director",
    ])
    def test_non_engineering_managers_and_directors_are_vetoed(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict == "out_of_field"
        assert "manager" in reason.lower() or "director" in reason.lower()

    @pytest.mark.parametrize("title", [
        "Engineering Manager",            # carries an engineering noun -> spared
        "Software Engineering Manager",   # rescued software-first
        "Director of Engineering",        # carries an engineering noun -> spared
        "Software Development Manager",   # 'software development' rescues before any deny
    ])
    def test_engineering_managers_and_directors_are_never_vetoed(self, title: str) -> None:
        assert role_verdict(title)[0] != "out_of_field"


class TestDataRolesOutOfScope:
    """Data Scientist / Data Analyst are out of scope (owner decision, 2026-08-20): they are
    not software-engineering roles. Data *engineering* stays in scope -- the deny needs the
    literal `scientist`/`analyst` token, so it cannot touch a `... Engineer` title.
    """

    @pytest.mark.parametrize("title", [
        "Data Scientist",
        "Senior Data Scientist",
        "Data Analyst",
        "Lead Data Analyst",
    ])
    def test_data_science_and_analyst_titles_are_vetoed(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict == "out_of_field"
        assert reason  # never silent: the veto names what it matched

    @pytest.mark.parametrize("title", [
        "Data Engineer",
        "Data Platform Engineer",
        "Machine Learning Engineer",
        "Data Warehouse Engineer",  # no signal -> stays uncertain, still not vetoed
    ])
    def test_data_engineering_titles_are_never_vetoed(self, title: str) -> None:
        assert role_verdict(title)[0] != "out_of_field"


class TestBusinessOpsDeny:
    """Non-software business / ops / admin / pricing surfaces that leaked into run 63's ranked
    pool (owner decision, 2026-08-20). All SOFT-lane, so a rescued or signalled software title
    is never reached; the engineer-guard spares a real IC variant like 'Business Operations
    Engineer' where one plausibly exists.
    """

    @pytest.mark.parametrize("title", [
        "Strategy & Ops, Enterprise",
        "Strategy and Operations",
        "Business Operations Associate",
        "Business Partner Analyst",
        "Stock Plan Administrator",
        "Trucking Pricing Associate",
        "Pricing Analyst",
    ])
    def test_business_ops_titles_are_vetoed(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict == "out_of_field"
        assert reason  # never silent

    @pytest.mark.parametrize("title", [
        "Software Engineer, Pricing Platform",   # rescued software-first
        "Business Operations Engineer",          # engineer-guarded -> not vetoed
        "Platform Engineer, Business Systems",   # signalled software
        "Software Engineer, Strategy Tools",     # rescued
    ])
    def test_real_software_titles_are_not_vetoed(self, title: str) -> None:
        assert role_verdict(title)[0] != "out_of_field"


class TestBareLeadDeny:
    """A bare `... Lead` / `Lead, ...` with no engineering noun is not a software role.

    Run 65 regression (2026-08-20): the precision pass removed bare `Lead` from the operator's
    `exclude_titles` (it over-vetoed product nouns) and compensated the parallel `Manager` /
    `Director` removal with the `_NOENG` management deny above -- but `Lead` was left with no
    gate, so business / ops "Lead" titles (Technical Account Management, Programs Operations,
    Insights) passed both stages and crowded real software roles out under the top-N cap. `lead`
    is the exact mirror of the manager/director deny: the `_NOENG` anchor spares any title
    carrying an engineering noun, and the SOFT lane keeps a rescued or signalled software title
    out of reach.
    """

    @pytest.mark.parametrize("title", [
        "Lead, Technical Account Management (SMB Merchants)",  # run-65 leak
        "Programs Operations Lead, Growth Levers",             # run-65 leak
        "Insights Lead, Instacart Business",                   # run-65 leak
        "Product Lead",
    ])
    def test_non_engineering_lead_titles_are_vetoed(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict == "out_of_field"
        assert "lead" in reason.lower()

    @pytest.mark.parametrize("title", [
        "Lead Software Engineer",                     # rescued software-first
        "Lead Engineer",                              # carries an engineering noun -> spared
        "Engineering Lead",                           # carries an engineering noun -> spared
        "Software Engineer, Lead Scoring Platform",   # product noun 'Lead' -> rescued
    ])
    def test_engineering_lead_titles_are_never_vetoed(self, title: str) -> None:
        assert role_verdict(title)[0] != "out_of_field"


class TestOwnerRulingNonSoftwareFamilies:
    """Ruling 1 (D-294): deny the non-software title families that dominate the shortlist.

    Measured before the change: 51.1% of everything clearing every other filter carried no
    software signal at all. These are the families it was made of.
    """

    @pytest.mark.parametrize(
        "title",
        [
            # Retail floor and store operations.
            "General Merchandise Team Leader",
            "Service & Engagement Team Leader",
            "Assets Protection Specialist",
            "Fulfillment Specialist",
            "Mobile Associate, Store-in-Store",
            "Sr Mobile Expert",
            # Food service.
            "Food & Beverage Team Leader",
            "Kitchen Operations Associate, DashMart",
            # People, admin and finance surfaces.
            "Human Resource Expert",
            "Administrative Coordinator",
            "Accounts Payable Specialist",
            "Strategic Finance Manager",
            # Clinical.
            "Patient Journey Partner",
            "Clinical Operations Manager",
            # Silicon: chip design, fab process and test.
            "ASIC Design Engineer",
            "CPU Physical Design Engineer",
            "Analog Circuit Design Engineer",
            "Senior CPU RTL Design Engineer",
            "Packaging Module Development Engineer",
            "Process Integration Development Engineer",
            "Package Failure Analysis Engineer",
            "ATE Test Development Engineer",
            "Shift Yield Defect Metrology Engineer",
            "Manufacturing Operator 1",
            # Telecom outside plant and cell sites.
            "Cell Site Engineer",
            "Outside Plant Engineer",
            # Technical marketing is marketing.
            "Technical Marketing Engineer",
        ],
    )
    def test_family_titles_are_denied(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict == "out_of_field", (title, reason)

    @pytest.mark.parametrize(
        "title",
        [
            # A guarded business/commerce surface must not bury the software team that owns
            # it. Order management, AP/AR and revenue operations are literal product-team
            # names at Shopify, Ramp, Coupa and Stripe.
            "Engineer, Order Management Platform",
            "Order Management Engineer",
            "Engineer, Accounts Payable Platform",
            "Engineer, Revenue Operations",
            "Administrative Specialist, School of Engineering",
            "Finance Manager, Engineering",
            # Health-tech product areas. These went into the SOFT lane precisely so a
            # signalled software title skips them.
            "Senior Data Engineer, Patient Experience",
            "ML Engineer, Patient Experience",
            "Data Engineer, Clinical Operations",
            "Platform Engineer, Clinical Operations",
            "Software Engineer, Patient Experience",
        ],
    )
    def test_software_titles_on_those_surfaces_survive(self, title: str) -> None:
        """`!= "out_of_field"` and not `== "in_field"` on purpose, and the difference is real.

        Most of these land on `uncertain`, not `in_field`: `_TITLE_SWE_SIGNAL` requires an
        adjacency, so a bare `Engineer` head noun beside a business noun is not a positive
        software signal. `uncertain` still passes through to scoring, which is the property
        under test — the guard must stop the veto, not manufacture a signal.
        """
        verdict, reason = role_verdict(title)
        assert verdict != "out_of_field", (title, reason)


class TestOwnerRulingTeamLeader:
    """Ruling 2 (D-294): `Team Leader` is retail/ops, and blocking it must not cost a real
    software lead.

    The measurement that forced the SHAPE of this: five retail rows were classified `in_field`
    because a store's checkout area is called the FRONT END and the bare token rescued them.
    The fix is in the rescue, not in a stage that outranks it — a deny evaluated before the
    rescue is reachable by every software title.
    """

    @pytest.mark.parametrize(
        "title",
        [
            "Team Leader",
            "Closing Team Leader",
            "Beauty Team Leader",
            "Inbound Operations Team Leader",
            "Small Format Team Leader",
            # The rows that motivated the ruling: rescued on the bare `Front End` token before
            # the fix. Note they are denied by the pre-existing anchored `manager` deny once
            # the false rescue stops shielding them, NOT by the `team leader` pattern above --
            # which is why fixing the rescue was the right place and a pre-rescue lane was not.
            "Executive Team Leader Service & Engagement (Assistant Manager Front End)",
            "Executive Team Leader Service & Engagement (Assistant Manager Front End)- Cypress",
        ],
    )
    def test_retail_team_leaders_are_denied(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict == "out_of_field", (title, reason)

    @pytest.mark.parametrize(
        "title",
        [
            # A head noun `_NOENG` can see.
            "Engineering Team Leader",
            "Software Team Leader",
            "Team Leader, Software Engineering",
            # ...and the SURFACE words it cannot: these carry no engineer/developer token, so
            # `_NOENG` alone would let the deny fire on a real software lead.
            "Backend Team Leader",
            "Team Leader, Backend",
            "Frontend Team Leader",
            "Full Stack Team Leader",
            "DevOps Team Leader",
            "SRE Team Leader",
            "Site Reliability Team Leader",
            "Team Leader - Data Platform",
            "Team Leader Machine Learning",
            "QA Automation Team Leader",
            "Web Development Team Leader",
        ],
    )
    def test_software_team_leaders_are_never_denied(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict != "out_of_field", (title, reason)

    def test_front_end_still_rescues_a_real_front_end_role(self) -> None:
        for title in (
            "Front End Engineer",
            "Frontend Developer",
            "Front-End Software Engineer",
            "Full Stack Java Developer - Vice President",
            "Senior Backend Java Engineer - Aladdin Engineering, Vice President",
            "AI/ML Agent Engineer - Front-End Focus",
        ):
            assert role_verdict(title)[0] == "in_field", title

    @pytest.mark.parametrize("title", [
        # Giant Eagle's checkout supervisor track: 47 open rows reached the apply lane with
        # tailored PDFs on 2026-09-05/06 (D-487). `front end` is the store checkout area here.
        "Front End Lead Trainee",
        "Trainee, Front End Lead",
        "Front End Team Leader",
        # Walmart's store-floor forms.
        "(USA) Front End Coach",
        "(CAN) Front End Checkout Team Associate",
        # T433: BJ's Wholesale Club (23 open rows) and Marshalls, whose body is a store shift.
        "Front End Lead Full Time",
        "Front End Lead Part Time",
        "Front End Lead Full TIme",
        "$1000 Sign On Bonus Front End Lead Full Time",
        "Front End Lead (Customer Experience Coordinator)",
    ])
    def test_a_store_front_end_title_is_vetoed(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict == "out_of_field", (title, reason)

    @pytest.mark.parametrize("title", [
        "Front End Tech Lead",  # the rescue's `lead` head noun exists for exactly this title
        "Frontend Team Leader",  # pinned software above; the store deny must not reach it
        "Front End Developer Trainee",  # `trainee` drops the rescue, the signal still carries it
        # T433: the shift tail vetoes only `lead` itself, never an engineer or a tech lead.
        "Front End Lead Engineer - Full Time",
        "React Frontend Lead Full-Time",
        "Angular Front End Lead Full Time - Remote",
        "Frontend Lead (Customer Experience Platform)",
        "Front End Development Lead",
        "Front-End Tech Lead – Angular & Accessibility || Des Moines, IA",
        "Senior Front End Developer Part Time",
    ])
    def test_the_store_deny_spares_a_real_front_end_role(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict != "out_of_field", (title, reason)


class TestNonSoftwareFamiliesAnalystSpecialist:
    """The analyst / specialist / administrator / advisor families leaked as delivered leads.

    Measured over 37,979 live distinct titles: ~10% of delivered lead-rows carried a non-SWE
    raw title, dominated by `analyst` and `specialist`. These are SOFT-lane, `_NOENG`-guarded
    denies (the exact mirror of the coordinator / manager / lead denies above), so a title
    carrying an engineer/developer/architect/programmer/swe token is spared, and a rescued or
    signalled software title never reaches them at all. Going broad (a bare family word) rather
    than `_NOSW`-guarded is deliberate: `QA Analyst` / `QA Specialist` carry the software SURFACE
    word `qa`, so a `_NOSW` guard would spare the very rows this deny exists to catch.
    """

    @pytest.mark.parametrize("title", [
        # analyst — the dominant leaked family (delivered as résumés).
        "Oracle Fusion ERP Technical Analyst",
        "Risk Strategy Execution Analyst",
        "QA Analyst",
        "Analyst, Inventory Analytics",
        "Category Analyst",
        "Quantitative Analyst",
        "Markets Quantitative Analyst",
        "Item Data Quality Analyst",
        "Billing Operations Analyst",
        "Fraud Patterns Analyst",
        "Credit Operations Collections Analyst",
        "Analyst",
        # specialist.
        "Bioinformatic Specialist",
        "Clinical Study Specialist",
        "Human Factors Specialist",
        "QA Specialist",
        "Category Specialist",
        # administrator.
        "Database Administrator",
        "Stock Administrator",
        "Contract Administrator",
        # advisor.
        "Parts Advisor",
        "Service Advisor",
        "Strategic Customer Advisor",
    ])
    def test_non_software_family_titles_are_vetoed(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict == "out_of_field", (title, reason)
        assert reason  # never silent: the veto names what it matched

    @pytest.mark.parametrize("title", [
        # A software SIGNAL or RESCUE outranks the SOFT lane -- these never reach the deny.
        "Software Engineer / Data Analyst",          # rescued software-first
        "Programmer Analyst",                        # a positive SWE signal
        "Analyst II, Full Stack (Revenue Analytics)",  # rescued on `full stack`
        "Forward Deployed Engineer, Infrastructure Specialist",  # signalled software
        "Senior Software Engineer - Database Administrator",      # rescued software-first
        # The `_NOENG` guard spares anything carrying an engineering noun anywhere, even
        # without a full signal (these stay `uncertain`, which still passes to scoring).
        "Business Systems Engineering Analyst",
        "Systems Analyst/Storage Engineer",
        "Senior System Administrator (Storage Engineer)",
        "Career Advisor, Cockrell School of Engineering",
    ])
    def test_software_and_engineering_titles_are_never_vetoed(self, title: str) -> None:
        assert role_verdict(title)[0] != "out_of_field", title


class TestGuardedPatternsGuardEveryBranch:
    """An anchored PREFIX guard applied to a top-level alternation guards only the first branch.

    `_NOENG + r"\bA\b|\bB\b"` parses as `(guard.*A)|(B)`, so B is unguarded and can veto an
    engineering title from the left — the exact failure the guard exists to prevent. This is a
    property of every prefix-guarded pattern in the module, so it is asserted structurally
    rather than by naming titles one at a time.

    SCOPE, stated because a check whose reach is overestimated is worse than none: this covers
    `^(?!...)` PREFIX guards only. The mirror shape — a TRAILING `(?!...)` that binds to the last
    branch instead of all of them — exists at the `fellow`/`fellowship`/`postdoc` pattern in
    `_DENY_BUSINESS_HARD` and is NOT covered here. That one is pre-existing, its practical
    exposure is "Engineering Fellowship" (the rescue already protects "Software Engineering
    …"), and changing a shipped deny pattern's semantics needs its own ruling — recorded in
    D-294 rather than fixed in passing.
    """

    @staticmethod
    def _top_level_alternation_after_guard(pattern: str) -> bool:
        """Does a prefix-guarded pattern have a `|` outside every group?

        Character classes and escaped parens are stripped first. Counting raw `(` and `)` gets
        both wrong: `[)]` is a literal paren that would unbalance the depth counter and hide a
        real unguarded branch, and `[|]` is a literal pipe that would be reported as one.
        """
        if not pattern.startswith("^(?!"):
            return False
        body = pattern[pattern.index(").*") + 3 :]
        body = re.sub(r"\\.", "", body)  # drop escapes, so `\(` and `\|` are not read as syntax
        body = re.sub(r"\[[^]]*]", "", body)  # drop character classes wholesale
        depth = 0
        for char in body:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif char == "|" and depth == 0:
                return True
        return False

    def test_no_prefix_guarded_pattern_has_an_unguarded_alternative(self) -> None:
        offenders = [
            pattern.pattern
            for pattern in (*role_gate._DENY_HARD, *role_gate._DENY_SOFT)
            if self._top_level_alternation_after_guard(pattern.pattern)
        ]
        assert offenders == []

    def test_the_detector_catches_the_bug_it_is_looking_for(self) -> None:
        """A structural check that cannot fire is decoration. These are its known positives."""
        detect = self._top_level_alternation_after_guard
        assert detect(role_gate._NOENG + r"\bfoo\b|\bbar\b") is True
        # ...and it is not fooled by a literal paren or a literal pipe.
        assert detect(role_gate._NOENG + r"\bfoo[)]\b|\bengineer\s+bar\b") is True
        assert detect(role_gate._NOENG + r"\bfoo[|]bar\b") is False
        assert detect(role_gate._NOENG + r"\bfoo\(x\|y\)bar\b") is False
        assert detect(role_gate._NOENG + r"\b(?:foo|bar)\b") is False
        assert detect(r"\bunguarded\b|\banything\b") is False  # no prefix guard at all


class TestSeniorityRankProvenance:
    """D-412: `Vice President` (and `Head of`, `Chief ... Officer`, bare `President`) do
    EXECUTIVE/SENIORITY-PHRASE work inside the ROLE gate, not role determination -- "Java
    Developer - Vice President" is a real software req; VP is a banking GRADE stapled on top of
    it, not a business role redefining the job. The verdict stays `out_of_field` on purpose (a
    VP-ranked req is a genuine new-grad mismatch, an owner-defensible OUTCOME) but the recorded
    REASON must no longer claim "not software" -- that claim is false for a title carrying a real
    engineering signal, or for a title where the phrase is merely an ORGANIZATIONAL QUALIFIER
    ("Java Developer, Office of the President").

    Revised THREE times after review, and every revision is pinned here so none regresses:

    1. 49c4d479 (this file's first cut) split the four phrases into two buckets, keeping `chief
       ... officer`/`president` on the old "not software" wording on the theory that they "name
       the job itself ... no matter what follows". A real counterexample ("Java Developer,
       Office of the President") falsified that theory, and the two-loop split separately broke
       leftmost-match precedence between the two wordings.
    2. The fix for (1) unified all four phrases behind "not a role determination" -- the SAME
       defect pointed the other way: for a bare "Chief Technology Officer" the phrase IS the whole
       role, so calling it "not a role determination" is its own false claim.
    3. The fix for (2), "executive/seniority phrase ... not distinguishing role from qualifier,"
       still described the TITLE, and so was false for an INCIDENTAL match: `_DENY_EXEC_RANK`
       matches "Head of" in "Survey Coordinator, Head of Household Study", where "Head of" names
       the study, not a rank -- neither a role nor a qualifier. The wording now claims NOTHING
       about the title: it names the DENY PATTERN the gate matched and the substring that matched
       it. True for a bare CTO, an "Office of the CTO" qualifier, and an incidental "Head of"
       alike, because the gate reads no context and the reason says only what the regex did.

    Expected strings are pinned as LITERALS, not imported from `role_gate`'s own reason-format
    code, so a vacuous "test the constant against itself" bug cannot hide here (this repo's own
    stated trap).
    """

    def test_vice_president_reason_names_an_exec_phrase_without_distinguishing_role(self) -> None:
        verdict, reason = role_verdict("Java Developer - Vice President")
        assert verdict == "out_of_field"
        assert reason == (
            'title matched the executive/seniority deny pattern '
            '(matched "Vice President")'
        )

    def test_head_of_reason_names_an_exec_phrase_without_distinguishing_role(self) -> None:
        verdict, reason = role_verdict("Head of Sales")
        assert verdict == "out_of_field"
        assert reason == (
            'title matched the executive/seniority deny pattern '
            '(matched "Head of")'
        )

    def test_vice_president_can_beat_a_real_software_signal_and_still_says_phrase(self) -> None:
        # The exact D-412 example: a real software signal ("Machine Learning Engineer") is
        # present and the hard deny still wins the verdict (owner ruling), but the reason must
        # not assert the false claim that the title itself is non-software.
        verdict, reason = role_verdict("Machine Learning Engineer Vice President")
        assert verdict == "out_of_field"
        assert "not software" not in reason
        assert reason == (
            'title matched the executive/seniority deny pattern '
            '(matched "Vice President")'
        )

    def test_chief_officer_and_bare_president_get_the_same_honest_wording(self) -> None:
        # NOT "not software" (49c4d479's mistake), NOT "not a role determination" (the second,
        # also-wrong cut), and NOT "not distinguishing role from qualifier" (the third): a bare
        # "Chief Technology Officer" or "President" IS a role, so the reason may not claim it is
        # none. The wording now reports only that the deny pattern matched -- no claim to falsify.
        assert role_verdict("Chief Technology Officer") == (
            "out_of_field",
            'title matched the executive/seniority deny pattern '
            '(matched "Chief Technology Officer")',
        )
        assert role_verdict("President") == (
            "out_of_field",
            'title matched the executive/seniority deny pattern '
            '(matched "President")',
        )

    def test_organizational_qualifier_no_longer_asserts_the_false_not_software_claim(self) -> None:
        # The counterexample that falsified 49c4d479's "names the job itself" theory: both
        # titles carry a real software function, and the executive phrase names an org unit,
        # not the person's role. The verdict stays `out_of_field` (unchanged, and out of scope to fix
        # here -- the regex still cannot tell a qualifier from a role) but the reason may no
        # longer claim the title itself is non-software.
        for title in (
            "Java Developer, Office of the President",
            "Java Developer, Office of the Chief Technology Officer",
        ):
            verdict, reason = role_verdict(title)
            assert verdict == "out_of_field", title
            assert "not software" not in reason, title
            assert "matched the executive/seniority deny pattern" in reason, title

    def test_an_incidental_match_gets_the_literal_pattern_reason_not_a_title_claim(self) -> None:
        # The round-4 counterexample that retired the "role from qualifier" wording: `_DENY_EXEC_RANK`
        # matches "Head of" here, where it names the STUDY, not a rank -- neither a role nor a
        # qualifier. The verdict stays `out_of_field` (the gate still vetoes the match, unchanged) but
        # the reason may not call it an executive/seniority phrase or a role/qualifier of any kind;
        # it may report ONLY that the deny pattern matched, which is the one claim that stays true.
        verdict, reason = role_verdict("Survey Coordinator, Head of Household Study")
        assert verdict == "out_of_field"
        assert reason == 'title matched the executive/seniority deny pattern (matched "Head of")'
        assert "role" not in reason and "qualifier" not in reason and "phrase" not in reason

    def test_the_wording_is_identical_for_a_bare_role_and_for_a_qualifier(self) -> None:
        # The point of a reason that reports only the matched pattern, not a claim about the
        # posting: a bare "President" (the phrase IS the whole role) and the SAME phrase used only
        # as an organisational qualifier ("Office of the President") get the EXACT same reason text
        # -- same matched span, same words -- because the reason says nothing that could differ
        # between them. A wording that differed would mean one of the two was being told something
        # about its title that the gate never determined.
        _, bare = role_verdict("President")
        _, qualifier = role_verdict("Java Developer, Office of the President")
        assert bare == qualifier

    def test_bare_president_inside_vice_president_does_not_leak_a_shorter_span(self) -> None:
        # Regression guard: bare `president` is a substring of "Vice President", and both
        # alternatives are in the SAME bucket now. This does not hinge on the two alternatives
        # sharing a starting position -- they do not: "Vice President" starts at index 0 and the
        # bare "President" substring starts later, at index 5, so Python's leftmost-POSITION rule
        # prefers "Vice President" regardless of the alternatives' order in the pattern -- reordering
        # cannot change which matches first when they sit at different positions. What this guards
        # is a future edit that REMOVES OR NARROWS the `vice president` alternative and so lets the
        # bare `president` alternative match at index 5 instead.
        _, reason = role_verdict("Vice President, Enterprise Sales")
        assert 'matched "President"' not in reason
        assert 'matched "Vice President"' in reason

    def test_hyphenated_vice_president_keeps_the_old_verdict(self) -> None:
        # The pattern requires whitespace ("vice\s+president"), same as the pre-D-412 combined
        # regex did, so a hyphenated separator was ALREADY only caught by the bare `president`
        # fallback before this change -- and must still be, unchanged, after it. The reason
        # wording is the ONE thing this change is allowed to move.
        verdict, reason = role_verdict("Vice-President of Engineering")
        assert verdict == "out_of_field"
        assert reason == (
            'title matched the executive/seniority deny pattern '
            '(matched "President")'
        )

    def test_leftmost_match_precedence_is_preserved_across_both_phrasings(self) -> None:
        # The exact bug 49c4d479 shipped with (caught by review, not by this file, the first
        # time): splitting the four phrases into two SEPARATELY-LOOPED patterns made the rank
        # loop always win regardless of which phrase occurred first in the title, discarding the
        # single combined regex's leftmost-match behaviour. A bare `president`/`chief officer`
        # occurring BEFORE a `vice president`/`head of` elsewhere in the same title must still
        # win, exactly as the original pre-D-412 single-pattern regex did.
        _, reason = role_verdict("President and Vice President")
        assert 'matched "President")' in reason
        assert "Vice President" not in reason

        _, reason = role_verdict("Chief Technology Officer / Vice President")
        assert 'matched "Chief Technology Officer")' in reason
        assert "Vice President" not in reason


class TestE5SignalMisses:
    """E5: filter-passing software titles that read `uncertain` for want of one signal token.
    Each is the live title the fix was made for; the controls pin the WIDER form of each fix that
    was measured over every open posting and rejected, so a later broadening fails here."""

    @pytest.mark.parametrize("title", [
        "Deployed Engineer (Early Career-NYC)",  # LangChain
        "Forward Deployed Agent Engineer, Early Career",  # Cogent
        "ML Systems Engineer, Data Labeling Engineering - Early Career",  # GM
        "Cybersecurity Engineer",  # `security` has no word boundary inside `cybersecurity`
        "Embedded Systems Engineer, Recent Graduate",  # Blissway
        "Algorithm Engineer, Deep Learning & Vision (New Grad)",  # Bot Auto
        "Graduate Engineer - AI Agents",  # LiveFlow
        "Early Careers R&D Rotational Program - Test Automation",  # VIAVI
    ])
    def test_the_measured_misses_are_in_field(self, title: str) -> None:
        assert role_verdict(title)[0] == "in_field", title

    def test_the_new_grad_gap_is_not_widened(self) -> None:
        # A 30-char `engineer ... new grad` gap would also clear the Bot Auto title, but 4 of its
        # 5 new clears were non-software ("Environmental Engineer - Water Services", CDM Smith).
        verdict = role_verdict("Environmental Engineer - Water Services - (2027 New Grads!)")[0]
        assert verdict == "out_of_field"  # `uncertain` until T441 read the trade

    def test_deployed_takes_only_an_agent_word_before_engineer(self) -> None:
        assert role_verdict("Forward Deployed Legal Engineer")[0] == "uncertain"

    def test_ai_systems_engineering_does_not_clear_a_data_scientist(self) -> None:
        # `systems engineer` carries no `\w*`: "Engineering" here names the team, not the role.
        title = "Principal, Data Scientist, Agentic AI Systems Engineering & Model Post-Training"
        assert role_verdict(title)[0] == "out_of_field"

    @pytest.mark.parametrize("title", [
        "Consultant - AI Agent Implementation",  # bare `ai agents?` would clear this
        "Product Engineer - AI Stockbroking",  # an `engineer - ai` qualifier would clear this
    ])
    def test_ai_agent_needs_an_engineer_or_developer_head_and_the_agent_noun(
        self, title: str
    ) -> None:
        assert role_verdict(title)[0] != "in_field", title

    @pytest.mark.parametrize("title", ["HVAC Test Automation Specialist", "Test Automation Manager"])
    def test_bare_test_automation_does_not_skip_the_soft_denies(self, title: str) -> None:
        # The phrase has no head noun, so it is checked only after the soft denies.
        assert role_verdict(title)[0] == "out_of_field", title

    @pytest.mark.parametrize("title", [
        "Deployed Engineer - Oil & Gas Field Service",
        "Field Deployed Engineer",
        "Customer Deployed Engineer",
    ])
    def test_bare_deployed_engineer_stands_down_on_field_service_words(self, title: str) -> None:
        assert role_verdict(title)[0] != "in_field", title

    @pytest.mark.parametrize("title", [
        "AI Systems Engineer - Data Center Electrical",
        "Engineer, Deep Learning Hardware",
    ])
    def test_ai_systems_and_deep_learning_stand_down_on_hardware(self, title: str) -> None:
        assert role_verdict(title)[0] != "in_field", title

    @pytest.mark.parametrize("title", ["Product Engineer", "Security Architect"])
    def test_the_borderline_titles_are_left_for_a_ruling(self, title: str) -> None:
        """Deliberately untouched by E5 (open question). Update this pin with the ruling."""
        assert role_verdict(title)[0] == "uncertain"


class TestT423DenyVocabulary:
    """T423 (2026-12-15 census): plainly non-software heads that read `uncertain` on base.

    Each title below is a live census title whose base verdict was `uncertain`; the
    discriminating half asserts the new deny fires, the control half asserts the
    software-neighbour and ambiguous-family titles stay unvetoed. Swap proof: the
    discriminating titles are `uncertain` on the base code.
    """

    @pytest.mark.parametrize("title", [
        # Brief-named families (food/delivery/hospitality/retail/cleaning).
        "Delivery Expert",
        "Pizza Maker",
        "Shift Runner",
        "Room Attendant",
        "Server - Cast Member",
        "Server (DRCM)",
        "Steward",
        "Usher",
        "Doorperson",
        "Porter",
        "Teller",
        "Front Desk Agent",
        "Broista - San Antonio, TX",
        "Food Runner",
        "Kitchen/Dough Master",
        "Retail Merchandiser",
        "Reset/ Retail Merchandiser",
        "Product / Event Demonstrator",
        "Full Time - Receiver/Stocker - Day",
        "Full Time - Loader/Cart Associate - Opening",
        "Store Cleaning Associate",
        "Hotel Cleanliness Expert",
        "Warehouse Part Time Days",
        "Deli Clerk Part Time",
        "Cake Decorator",
        "Personal Trainer",
        "Certified Personal Trainer",
        # Clinical support.
        "Patient Transporter",
        "CT Technologist",
        "MRI Technologist",
        "Surgical Technologist",
        "Mammography Tech",
        "Nutrition Care Associate",
        "Dietitian",
        "Registered Dietitian",
        "Histology Assistant",
        "Histotechnician",
        "Nursing Assistant",
        "Advanced Practice Provider",
        "Clinical Laboratory Scientist I - 3rd Shift",
        "Medical Laboratory Scientist",
        "Community Health Worker",
        "Patient Navigator",
        "Chaplain Home Care",
        "Animal Care Attendant",
        # Legal/office/clerical.
        "Legal Assistant",
        "Presuit Secretary",
        "Mailroom Sorter",
        "Office Services Associate",
        "Law Clerk I",
        "Litigation Assistant",
        "Accounting Clerk",
        "Shipping & Receiving Clerk",
        # Trades/installers/drivers.
        "Operating Engineer",
        "Lead Operating Engineer",
        "Electrical Foreman",
        "Fabricator",
        "Carpenter",
        "CDL Class A Driver",
        "Store Driver (Part Time)",
        "Data collector / Driver",
        "Mapping Data Collection Driver",
        "Dispatcher",
        "Superintendent",
        "Project Engineer",
        "Civil Project Engineer",
        "Commercial Construction Project Engineer- 2027",
        "Mechanical Design Engineer",
        "Electrical Design Engineer",
        "Roadway Engineers and Designers",
        "Principal Data Center Low Voltage Engineer",
        "Mobile Building Engineer",
        # Media.
        "Reporter",
        "Photojournalist",
        "Court Reporter",
        "B2B Content Writer (Remote, Contract)",
        "Proofreader (Remote, Contract)",
        "Instructional Designer",
        # Security guards (physical) — the information-security shapes are controls below.
        "Surveillance Officer",
        # Marketers/recruiters/ambassadors and the census remainder.
        "Brand Ambassador",
        "Field Marketing Representative",
        "Field Service Representative",
        "Licensed Insurance Agent",
        "Insurance Agent Trainee",
        "Wealth Management Client Associate",
        "Retail Data Collection Associate - PT",
        "Key Carrier",
        "Retail Key Holder",
        "Store PRO",
        "Scrum Master",
        "Operations Supervisor",
        "Production Supervisor",
        "Temporary Associate",
        "Service Associate - Night",
        "Inventory Associate",
        "Production Scheduler",
        "Construction Inspector",
        "Personal Trainer",
    ])
    def test_plainly_non_software_heads_are_denied(self, title: str) -> None:
        verdict, reason = role_verdict(title)
        assert verdict == "out_of_field", (title, reason)
        assert reason  # never silent

    @pytest.mark.parametrize("title", [
        # Brief-named software twins that must keep their verdict.
        "Server Engineer",
        "Server Developer",
        "Senior Server Engineer - NBA 2K",
        "Server Systems Security Architect",
        "Senior Infrastructure Developer – Application & Web Server Platform",
        "Server-Side Developer",
        # Ambiguous technical families kept uncertain on purpose (brief).
        "Product Engineer",
        "Systems Engineer",
        "Design Engineer",
        "Field Engineer",
        "Simulation Engineer",
        "Robotics Engineer",
        "Research Engineer",
        "Data Engineer",
        "AI Engineer",
        # Bare family nouns alone are not evidence (brief).
        "Technology Associate",
        "AI Agent Engineer",
        "Programmer Analyst",
        # Security shapes that are not physical guards.
        "Security Operations Center Engineer",
        "Software Engineer, Merchandising Systems",
        "Data Warehouse Engineer",
        "Data Warehouse Developer",
        "Kernel Driver Engineer",
        "Backend Team Leader",
        "ML Platform Lead",
        "Web Designer/Developer",
        "SQL Server DBA",
        "Hive Server",
        "Server Admin",
        "Linux Server Admin",
        "Building Automation Engineer",
        "Senior Software Project Engineer",
        "Experienced Systems Project Engineer",
        "Project Engineer - Automation",
        "Distinguished Technologist - AI Model Performance Architect",
        "Computer Scientist",
    ])

    def test_software_and_ambiguous_titles_are_not_denied(self, title: str) -> None:
        assert role_verdict(title)[0] != "out_of_field", title

    def test_pre_existing_hardware_test_qa_denies_are_unchanged(self) -> None:
        # Already `out_of_field` on base (pre-existing denies, unchanged by T423):
        # "Hardware Engineer" hits the hardware deny, "Test Engineer" the
        # test-engineer deny, "QA Analyst" the analyst-family deny. Listed here so a
        # future broadening that claims to "release" them fails loudly instead.
        for title in ("Hardware Engineer", "Test Engineer", "QA Analyst"):
            assert role_verdict(title)[0] == "out_of_field", title  # unchanged from base


# T423. Expected values are the plain reading of each title, taken from the open store.
NEWLY_READ_SOFTWARE_TITLES = [
    ".Net Developer", ".NET Developer/Tester - Clearance Required", "C# Developer - II",
    "Salesforce Developer", "ServiceNow Developer", "SharePoint Developer", "Power BI Developer",
    "Informatica Developer", "SQL developer", "Tableau Developer", "Angular Developer",
    "React Native Engineer", "UI Developer", "UI/UX Developer", "Java/J2EE Developer",
    "Java ATG Developer", "DevSecOps Engineer", "MLOps Engineer", "Artificial Intelligence Engineer",
    "AI Product Engineer", "AI & Data Science Engineer II", "Analytics Engineer", "LLM Engineer",
    "Database Engineer", "Embedded Engineer", "Cloud Operations Engineer",
    "Cloud Production Systems Engineer", "Machine Learning Operations Engineer",
    "Identity & Access Management Engineer", "Cybersecurity Systems Engineer",
    "Engineer, Software", "Engineer I, Software - Autonomous Pilot Integration - New Grad - 6125",
    "Engineer II, Google Cloud", "Founding Engineer", "QA Engineer", "Quality Assurance Engineer",
    "Developer", "Junior Developer", "Entry Level Developer", "SAP ABAP Developer",
]

# A trade a software word used to clear, through a rescue or a bare signal.
TRADES_WITH_A_SOFTWARE_WORD = [
    "HVAC Mobile Engineer", "HVAC Building Controls Application Engineer",
    "CNC Programmer", "CMM Programmer Operator", "Manufacturing Automation Engineer",
    "Senior Power Systems Automation Engineer",
    "Product Development Engineer (Design Specialist - Packaging Hot Runner)",
    "Full Time - Back End Clerk - Day", "Back-End Dept Supervisor",
    "Pharmacy Technician, Back End Full Time",
]

# Must keep the reading they had: not software, or a title that does not settle it.
STILL_NOT_READ_AS_SOFTWARE = [
    "Business Developer", "Real Estate Developer", "Curriculum Developer", "Footwear Developer",
    "Agenda and Materials Developer", "Developer Relations Engineer", "Developer Advocate",
    "Sales Developer", "Product Engineer", "Systems Engineer", "Design Engineer",
    "Simulation Engineer", "Applications Engineer", "Engineer I", "Data Center Engineer",
    "AI Accelerator RTL Design Engineer", "Embedded Hardware Engineer", "Salesforce Architect",
    "Cloud Architect", "Engineering Manager", "AI Solutions Engineer", "Cloud Sales Engineer",
    "Quality Assurance Engineer - Pharmaceutical Manufacturing", "UX Designer",
    "Data Analytics Training Developer", "NX Developer", "Packaging Developer",
    "Courseware Developer", "Game Night Staff: Event Engineer (Part-Time/Seasonal)",
]

# Software titles near a new deny word. A veto hides the job, so `in_field` or `uncertain` passes.
SOFTWARE_BESIDE_A_DENY_WORD = [
    "Data Collection Engineer", "Traffic Infrastructure Engineer", "Cloud Project Engineer",
    "Software Project Engineer", "Server Engineer", "SQL Server Developer",
    "Data Warehouse Engineer", "Driver Development Engineer", "Back End Engineer",
    "Senior Back-End Developer", "Backend Team Leader", "AI Agent Engineer",
    "Project Engineer, Platform", "Blockchain Bridge Engineer", "Network Traffic Engineer",
    "Sr. Electrical Design Engineer (Linux, Firmware, Embedded, C++)",
]


class TestT423Signals:
    @pytest.mark.parametrize("title", NEWLY_READ_SOFTWARE_TITLES)
    def test_a_technology_or_a_plain_developer_head_is_software(self, title: str) -> None:
        assert role_verdict(title)[0] == "in_field"

    @pytest.mark.parametrize("title", TRADES_WITH_A_SOFTWARE_WORD)
    def test_a_trade_is_not_cleared_by_a_software_word(self, title: str) -> None:
        assert role_verdict(title)[0] == "out_of_field"

    @pytest.mark.parametrize("title", STILL_NOT_READ_AS_SOFTWARE)
    def test_an_unsettled_or_other_title_is_not_read_as_software(self, title: str) -> None:
        assert role_verdict(title)[0] != "in_field"

    @pytest.mark.parametrize("title", SOFTWARE_BESIDE_A_DENY_WORD)
    def test_a_software_title_beside_a_deny_word_is_not_vetoed(self, title: str) -> None:
        assert role_verdict(title)[0] != "out_of_field"


# T441. Expected values are the plain reading of each title, taken from the open store.
PLAIN_JOB_NOUNS = [
    "Receiving Associate", "Hospitality Associate - 3rd shift", "Room Attendants", "Crane Operator",
    "Patient Registration Representative", "Care Advocate (Shift: 8:00 AM - 5:00 PM EST)",
    "PRN Security Officers", "Estimator", "Growth Marketer", "Maintenance", "Barback",
    "Butler Service Agent", "Domino's Shift Leader - Alki, WA (7057)", "Reservations Assistant",
    "Seeking General Liability Adjusters!", "SNAP ELIGIBILITY INTERVIEWER", "CRNA", "2027 EMT",
    "Commercial Door Technicians - Hiring Experienced or Trainees!", "CNC Setup Operator I, Second Shift",
]
OTHER_ENGINEERING_TRADES = [
    "Environmental Engineer", "Power Electronics Engineer", "Construction Engineer", "Plant Engineer",
    "FPGA Design Engineer", "RTL Engineer, Die-to-Die Link Layer", "Hotel Engineer",
    "Structures Design Engineer I, Launch & Recovery (6751)",
]
# A technical word beside the noun, a title that is only the noun, or an unsettled engineering title.
NOT_VETOED_BY_A_JOB_NOUN = [
    "Associate .NET Dev", "Associate C++ Dev", "Associate Front-End Dev", "Associate Firmware Dev",
    "Associate, Node.js", "Associate Flutter Dev", "Associate, C#", "Associate, GenAI Model Fine-Tuning", "Associate, Distributed Consensus",
    "Threat Detection Associate", "Associate API Pentester", "Junior Pentester Associate",
    "Associate, Large Language Model Fine-Tuning", "Red Team Operator", "ServiceNow Operations Associate", "Sr Associate, SW Eng",
    "Part-Time Assistant / Vibe Coder", "Information Security - Summer 2027 Student Associate",
    "Security Associate", "Bioinformatics Associate, Prenatal", "Oracle DBA (Shift)",
    "Agent Post-Training, Personality", "Quality Assurance Associate", "Founder's Associate",
    "Senior Associate", "Operator I", "Associate III", "SCADA Operator", "Contingent Worker",
    "Product Engineer", "Simulation Engineer", "Systems Engineer I", "Applied Scientist",
    "Environmental Data Engineer", "Plant Automation Software Engineer",
]


class TestT441JobNouns:
    @pytest.mark.parametrize("title", PLAIN_JOB_NOUNS + OTHER_ENGINEERING_TRADES)
    def test_a_plain_non_software_job_is_read(self, title: str) -> None:
        assert role_verdict(title)[0] == "out_of_field"

    @pytest.mark.parametrize("title", NOT_VETOED_BY_A_JOB_NOUN)
    def test_a_technical_word_or_a_bare_noun_is_not_vetoed(self, title: str) -> None:
        assert role_verdict(title)[0] != "out_of_field"


@pytest.mark.parametrize(("title", "role"), [
    # T254: network work is not software, unless the title says so.
    ("Network Engineer", "uncertain"),
    ("Network Engineer I", "uncertain"),
    ("Network Software Engineer", "in_field"),
    ("Network Automation Engineer", "in_field"),
    ("Cloud Network Platform Engineer", "in_field"),
    # T266: two spellings of words the gate already knew.
    ("Systems/Software Eng - Graduates", "in_field"),
    ("Cloud/Dev-Ops Engineer", "in_field"),
    ("Dev Ops Engineer", "in_field"),
    ("DevOps Engineer", "in_field"),
    # Left as they were: about one in six is software, so the phrase is not ruled out.
    ("Application Engineer I", "in_field"),
])
def test_network_work_is_unread_and_two_spellings_are_read(title: str, role: str) -> None:
    assert role_verdict(title)[0] == role
