"""Property tests for taxonomy extraction, role-family priority, and the seniority/employer parsers."""

from __future__ import annotations

import string
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from hypothesis import assume, example, given
from hypothesis import strategies as st

from boardwatch.extract.role_family import ROLE_FAMILIES, classify_role_family
from boardwatch.extract.taxonomy import Taxonomy, TaxonomyError, load_taxonomy
from boardwatch.rank.leveling import FieldTier, LevelScheme, load_leveling
from boardwatch.rank.role_taxonomy import RoleTaxonomyError, parse_role_taxonomy
from boardwatch.rank.seniority_gate import parse_seniority
from boardwatch.rank.sponsors import normalize_employer

# Chars that break naive token/whitespace handling, joined to real fragments below.
_SPECIAL = [
    "\u2028", "\u2029", "\u0085", "\u00a0", "\u200b", "\ufeff", "e\u0301",
    "\r", "\x0b", "\x0c", "\x00", "\U0001f680",
]

NEUTRAL_WORDS = (
    "quokka", "zebra", "mango", "wombat", "fjord", "lumen",
    "quartz", "velvet", "harbor", "willow", "cobble", "tundra",
)


@pytest.fixture(scope="module")
def taxonomy(tmp_path_factory: pytest.TempPathFactory) -> Taxonomy:
    return load_taxonomy(tmp_path_factory.mktemp("no-override"))


@pytest.fixture(scope="module")
def catalog(tmp_path_factory: pytest.TempPathFactory) -> Any:
    return load_leveling(tmp_path_factory.mktemp("no-override"))


@pytest.fixture(scope="module")
def tier(catalog: Any) -> FieldTier:
    return catalog.fields["software"]


# ---------------------------------------------------------------- extract basics

def test_neutral_words_hit_nothing(taxonomy: Taxonomy) -> None:
    for word in NEUTRAL_WORDS:
        assert taxonomy.extract(word) == set()
    assert taxonomy.extract(" ".join(NEUTRAL_WORDS)) == set()


@st.composite
def _token_text(draw: Callable[[Any], Any]) -> str:
    fragments = [
        "python", "Go", "Spring", "REST", "java", "sql", "React", "ML", "AI", "RAG",
        "quokka", "zebra", "mango", "Level 5", "senior", "backend", "2026", "to",
        "engineer", "staff", "Acme", "Inc", "dba", "l2", "L2", "e3",
    ]
    parts: list[str] = [draw(st.sampled_from(fragments)) for _ in range(draw(st.integers(0, 8)))]
    separators = [" ", "\n", ", ", " - ", ". ", "(", ")", "\x00", " ", "\r\n", "\t", "—", "·"]
    text = ""
    for part in parts:
        text += draw(st.sampled_from(separators)) + part
    text += draw(st.sampled_from(separators))
    return text


@given(text=_token_text())
def test_extract_never_raises_and_returns_only_catalog_names(
    taxonomy: Taxonomy, text: str
) -> None:
    hits = taxonomy.extract(text)
    assert hits <= {pattern.name for pattern in taxonomy.patterns}


_GO_FOLLOW_WORDS = (
    "to", "above", "beyond", "the", "live", "out", "deep", "further",
    "get", "getter", "from", "over", "into", "through",
)


def _appending_guards_the_last_hit(text: str, tail: str) -> bool:
    """The text ends on a guarded token and the tail opens with the word its guard rejects.

    The shipped patterns reject `Go` before a stopword and `Spring` before a year
    (taxonomy.yaml); their lookaheads use `\\s+`, which crosses the appended line break.
    """
    before = text.rstrip()
    after = tail.lstrip()
    if before.endswith("Go"):
        return any(
            after.startswith(word)
            and (len(after) == len(word) or not after[len(word)].isalnum())
            for word in _GO_FOLLOW_WORDS
        )
    if before.endswith("Spring"):
        return len(after) >= 4 and after[:4].isdigit()
    return False


@given(text=_token_text(), tail=_token_text())
@example(text=" Go ", tail=" to ")
@example(text="Spring", tail="2026")
def test_adding_text_after_a_line_break_never_removes_a_hit(
    taxonomy: Taxonomy, text: str, tail: str
) -> None:
    assume(not _appending_guards_the_last_hit(text, tail))
    assert taxonomy.extract(text) <= taxonomy.extract(text + "\n" + tail)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=r"the Go and Spring guards look past a line break (`\s+`), so a skill that ends one "
    "line is lost to the first word of the next",
)
@pytest.mark.parametrize(
    ("text", "skill"),
    [("Java, Spring\n2026 graduates welcome", "Spring"), ("Python, Go\nto be used daily", "Go")],
)
def test_a_skill_at_the_end_of_a_line_is_found(taxonomy: Taxonomy, text: str, skill: str) -> None:
    assert skill in taxonomy.extract(text)


@given(
    text=st.text(st.characters(min_codepoint=0, max_codepoint=0x2FFF), max_size=300),
    tail=st.text(st.characters(min_codepoint=0, max_codepoint=0x2FFF), max_size=300),
)
def test_extract_never_raises_on_arbitrary_text(
    taxonomy: Taxonomy, text: str, tail: str
) -> None:
    taxonomy.extract(text + "\n" + tail)


# Hand-written term -> name pairs; each term alone must hit exactly its own name's pattern.
TERM_SAMPLES: tuple[tuple[str, str], ...] = (
    ("Python", "Python"), ("Java", "Java"), ("JavaScript", "JavaScript"),
    ("TypeScript", "TypeScript"), ("Go", "Go"), ("C++", "C++"), ("C#", "C#"),
    ("Rust", "Rust"), ("Ruby", "Ruby"), ("Kotlin", "Kotlin"), ("Swift", "Swift"),
    ("Scala", "Scala"), ("PHP", "PHP"), ("SQL", "SQL (language)"), ("bash", "Bash/Shell"),
    ("Node.js", "Node.js"), ("Express.js", "Express.js"), ("Django", "Django"),
    ("Flask", "Flask"), ("FastAPI", "FastAPI"), ("Spring", "Spring"),
    (".NET", ".NET/ASP.NET"), ("Ruby on Rails", "Ruby on Rails"), ("NestJS", "NestJS"),
    ("Next.js", "Next.js"), ("GraphQL", "GraphQL"), ("gRPC", "gRPC"), ("REST", "REST APIs"),
    ("React", "React"), ("Angular", "Angular"), ("Vue", "Vue"), ("Svelte", "Svelte"),
    ("HTML", "HTML/CSS"), ("Tailwind", "Tailwind"), ("Redux", "Redux"),
    ("AWS", "AWS"), ("GCP", "GCP"), ("Azure", "Azure"), ("lambda", "AWS Lambda"),
    ("S3", "S3"), ("EC2", "EC2"), ("serverless", "Serverless"),
    ("Docker", "Docker"), ("Kubernetes", "Kubernetes"), ("Terraform", "Terraform"),
    ("Ansible", "Ansible"), ("Helm", "Helm"), ("Jenkins", "Jenkins"), ("CI/CD", "CI/CD"),
    ("GitHub Actions", "GitHub Actions"), ("Linux", "Linux/Unix"), ("Datadog", "Datadog"),
    ("Grafana", "Grafana"), ("Prometheus", "Prometheus"), ("OpenTelemetry", "OpenTelemetry"),
    ("observability", "Observability (word)"),
    ("PostgreSQL", "PostgreSQL"), ("MySQL", "MySQL"), ("MongoDB", "MongoDB"), ("Redis", "Redis"),
    ("DynamoDB", "DynamoDB"), ("Cassandra", "Cassandra"), ("Elasticsearch", "Elasticsearch"),
    ("SQLite", "SQLite"), ("Snowflake", "Snowflake"), ("BigQuery", "BigQuery"),
    ("Redshift", "Redshift"), ("NoSQL", "NoSQL (word)"),
    ("Kafka", "Kafka"), ("RabbitMQ", "RabbitMQ"), ("Kinesis", "Kinesis"), ("SQS", "SQS/SNS"),
    ("Pub/Sub", "Pub/Sub"), ("event-driven", "Event-driven"), ("message queue", "Message queues"),
    ("Spark", "Spark"), ("Airflow", "Airflow"), ("dbt", "dbt"), ("Hadoop", "Hadoop"),
    ("Flink", "Flink"), ("pandas", "Pandas/NumPy"), ("ETL", "ETL/ELT"),
    ("data pipeline", "Data pipelines"), ("PyTorch", "PyTorch"), ("TensorFlow", "TensorFlow"),
    ("scikit-learn", "scikit-learn"), ("ML", "Machine learning"),
    ("LLM", "LLMs"), ("generative AI", "Generative AI"), ("RAG", "RAG"), ("pgvector", "Vector DBs"),
    ("embeddings", "Embeddings"), ("LangChain", "LangChain/LlamaIndex"),
    ("OpenAI", "Model APIs (OpenAI etc.)"), ("AI agents", "AI agents"), ("MCP", "MCP"),
    ("prompt engineering", "Prompt engineering"), ("fine-tuning", "Fine-tuning"), ("AI", "AI (umbrella)"),
    ("distributed systems", "Distributed systems"), ("microservices", "Microservices"),
    ("low-latency", "Low latency / high throughput"), ("high availability", "High availability"),
    ("system design", "System design"), ("WebSockets", "WebSockets"), ("caching", "Caching"),
    ("unit test", "Testing (unit/integration/TDD)"), ("code review", "Code review"),
    ("git", "Git"), ("OAuth", "OAuth/Auth"), ("security", "Security (word)"),
    ("iOS", "iOS/Swift (mobile)"), ("Android", "Android (mobile)"),
    ("React Native", "React Native"), ("Flutter", "Flutter"),
)


def test_term_samples_cover_the_catalog(taxonomy: Taxonomy) -> None:
    assert {name for _, name in TERM_SAMPLES} == {pattern.name for pattern in taxonomy.patterns}
    assert len(TERM_SAMPLES) == 115


@pytest.mark.parametrize(("term", "name"), TERM_SAMPLES)
def test_a_term_found_alone_is_found_between_neutral_words(
    taxonomy: Taxonomy, term: str, name: str
) -> None:
    assert name in taxonomy.extract(term)
    assert name in taxonomy.extract(f"quokka {term} zebra")
    assert name in taxonomy.extract(f"(quokka, {term}; zebra!)")


@given(
    index=st.integers(min_value=0, max_value=len(TERM_SAMPLES) - 1),
    left=st.sampled_from(NEUTRAL_WORDS),
    right=st.sampled_from(NEUTRAL_WORDS),
)
def test_a_term_among_sampled_neutral_words_is_still_found(
    taxonomy: Taxonomy, index: int, left: str, right: str
) -> None:
    term, name = TERM_SAMPLES[index]
    assert name in taxonomy.extract(f"{left} {term} {right}")


# ---------------------------------------------------------------- regex timing

def test_no_catastrophic_backtracking_on_adversarial_strings(taxonomy: Taxonomy) -> None:
    """One generous bound for the whole sweep: the sweep takes a few seconds here, so 20 s
    leaves room for a loaded CI box while still catching a quadratic blow-up, which on
    20,000 chars would run minutes."""
    runs = ["a" * 20000, " " * 20000, "-" * 20000, "python " * 2000]
    texts = runs + [
        next((ch for ch in pattern.pattern if ch.isalpha()), "a") * 20000
        for pattern in taxonomy.patterns
    ]
    family_texts = runs + [
        next((ch for ch in pattern.pattern if ch.isalpha()), "a") * 20000
        for _, pattern in ROLE_FAMILIES
    ]
    taxonomy.extract(texts[0])  # warm the compiled patterns before timing
    start = time.monotonic()
    for text in texts:
        taxonomy.extract(text)
    for text in family_texts:
        classify_role_family(text)
    assert time.monotonic() - start < 20.0


# ---------------------------------------------------------------- taxonomy version

_OVERRIDE_A = (
    "patterns:\n"
    "  - {name: 'Zig', category: language, pattern: '\\bzig\\b', case_sensitive: false}\n"
    "  - {name: 'Lua', category: language, pattern: '\\blua\\b', case_sensitive: true}\n"
)
_OVERRIDE_B = (
    "# a comment\n"
    "patterns:\n"
    "  - case_sensitive: false\n"
    "    pattern: '\\bzig\\b'\n"
    "    category: language\n"
    "    name: Zig\n"
    "  - {pattern: '\\blua\\b', name: Lua, case_sensitive: true, category: language}\n"
)


def _version_for(tmp_path: Path, document: str) -> str:
    (tmp_path / "taxonomy.yaml").write_text(document, encoding="utf-8")
    return load_taxonomy(tmp_path).version


def test_version_unchanged_by_key_order_comments_and_formatting(tmp_path: Path) -> None:
    assert _version_for(tmp_path, _OVERRIDE_A) == _version_for(tmp_path, _OVERRIDE_B)


def test_version_changed_by_reordering_patterns(tmp_path: Path) -> None:
    swapped = (
        "patterns:\n"
        "  - {name: 'Lua', category: language, pattern: '\\blua\\b', case_sensitive: true}\n"
        "  - {name: 'Zig', category: language, pattern: '\\bzig\\b', case_sensitive: false}\n"
    )
    assert _version_for(tmp_path, swapped) != _version_for(tmp_path, _OVERRIDE_A)


def test_version_changed_by_any_content_edit(tmp_path: Path) -> None:
    base = _version_for(tmp_path, _OVERRIDE_A)
    edits = {
        "pattern": _OVERRIDE_A.replace("\\bzig\\b", "\\bzigg\\b"),
        "category": _OVERRIDE_A.replace("language", "scripting", 1),
        "name": _OVERRIDE_A.replace("Zig", "Zigg"),
        "flag": _OVERRIDE_A.replace("case_sensitive: false", "case_sensitive: true"),
        "top_value": "version: 2\n" + _OVERRIDE_A,
        "top_key": "extra: 1\n" + _OVERRIDE_A,
    }
    for edited in edits.values():
        assert _version_for(tmp_path, edited) != base


# ---------------------------------------------------------------- malformed overrides

MALFORMED_OVERRIDES: tuple[tuple[str, str], ...] = (
    ("invalid_yaml", "patterns: [unclosed\n"),
    ("empty_file", ""),
    ("top_level_list", "- a\n- b\n"),
    ("top_level_scalar", "hello\n"),
    ("missing_patterns", "version: 1\n"),
    ("empty_patterns", "patterns: []\n"),
    ("patterns_is_mapping", "patterns: {name: Zig}\n"),
    ("patterns_is_string", "patterns: zig\n"),
    ("entry_not_mapping", "patterns:\n  - zig\n"),
    ("missing_name", "patterns:\n  - {category: language, pattern: '\\bzig\\b'}\n"),
    ("blank_name", "patterns:\n  - {name: '  ', category: language, pattern: '\\bzig\\b'}\n"),
    ("missing_category", "patterns:\n  - {name: Zig, pattern: '\\bzig\\b'}\n"),
    ("blank_category", "patterns:\n  - {name: Zig, category: '', pattern: '\\bzig\\b'}\n"),
    ("empty_pattern", "patterns:\n  - {name: Zig, category: language, pattern: ''}\n"),
    (
        "duplicate_name",
        "patterns:\n"
        "  - {name: Zig, category: language, pattern: '\\ba\\b'}\n"
        "  - {name: Zig, category: language, pattern: '\\bb\\b'}\n",
    ),
    ("bad_regex", "patterns:\n  - {name: Zig, category: language, pattern: '([unclosed'}\n"),
    (
        "bad_field_token",
        "field: 'Bad Field'\npatterns:\n"
        "  - {name: Zig, category: language, pattern: '\\bzig\\b'}\n",
    ),
    (
        "numeric_field",
        "field: 7\npatterns:\n"
        "  - {name: Zig, category: language, pattern: '\\bzig\\b'}\n",
    ),
)


@pytest.mark.parametrize(("label", "document"), MALFORMED_OVERRIDES, ids=[label for label, _ in MALFORMED_OVERRIDES])
def test_every_malformed_override_raises_taxonomy_error(tmp_path: Path, label: str, document: str) -> None:
    (tmp_path / "taxonomy.yaml").write_text(document, encoding="utf-8")
    with pytest.raises(TaxonomyError):
        load_taxonomy(tmp_path)


# ---------------------------------------------------------------- role family priority

_FAMILY_ORDER = ("mobile", "security", "devops_sre", "data_eng", "ml_ai", "fullstack", "frontend", "backend")
_TRIGGERS: dict[str, str] = {
    "mobile": "ios",
    "security": "security",
    "devops_sre": "devops",
    "data_eng": "data engineer",
    "ml_ai": "machine learning",
    "fullstack": "fullstack",
    "frontend": "frontend",
    "backend": "backend",
}


@pytest.mark.parametrize(
    ("earlier", "later"),
    [
        (_FAMILY_ORDER[i], _FAMILY_ORDER[j])
        for i in range(len(_FAMILY_ORDER))
        for j in range(i + 1, len(_FAMILY_ORDER))
    ],
)
def test_earlier_family_wins_for_every_pair(earlier: str, later: str) -> None:
    title = f"{_TRIGGERS[earlier]} {_TRIGGERS[later]} engineer"
    assert classify_role_family(title) == earlier
    assert classify_role_family(title.upper()) == earlier
    assert classify_role_family(title.swapcase()) == earlier
    assert classify_role_family(f"{_TRIGGERS[later]} {_TRIGGERS[earlier]} engineer") == earlier


# ---------------------------------------------------------------- parse_role_taxonomy robustness

_YAML_SAFE_SCALARS: list[Any] = [
    None, False, True, 0, 1, 2, -1, 1.5, "", "x", "software", "widgetry", "Bad Token",
    "a b", "C++", ".net", "yes", "no",
]

_YAML_SAFE_VALUES: list[Any] = _YAML_SAFE_SCALARS + [
    [], {}, {1: 2}, {None: None}, [None], ["x"], [1], {"a": 1}, [[1]], [{"x": 1}],
]


def _role_documents(value: Any) -> list[Any]:
    return [
        value,
        {"version": value},
        {"version": 1, "field": value},
        {"version": 1, "field": "f", "bundled": value},
        {"version": 1, "field": "f", "bundled": False, "role_families": value},
        {"version": 1, "field": "f", "bundled": False, "role_families": [{"id": "a", "title_words": value}]},
        {"version": 1, "field": "f", "bundled": False, "role_families": [{"id": value, "title_words": ["x"]}]},
        {
            "version": 1, "field": "f", "bundled": False,
            "role_families": [{"id": "a", "title_words": ["x"]}], "exclude_words": value,
        },
    ]


@pytest.mark.parametrize("value", _YAML_SAFE_VALUES)
def test_parse_role_taxonomy_only_raises_its_documented_error(value: Any) -> None:
    for document in _role_documents(value):
        try:
            parse_role_taxonomy(document)
        except RoleTaxonomyError:
            pass


# ---------------------------------------------------------------- seniority parsing

_SENIORITY_CASES: tuple[tuple[str, str | None, str], ...] = (
    ("Senior Software Engineer", None, "senior"),
    ("Staff Software Engineer", None, "staff_plus"),
    ("Principal Engineer", None, "staff_plus"),
    ("Distinguished Engineer", None, "staff_plus"),
    ("Vice President of Engineering", None, "staff_plus"),
    ("Chief Technology Officer", None, "staff_plus"),
    ("SR Software Engineer", None, "senior"),
    ("Software Engineer, Level 5", "ic_1_to_7", "senior"),
    ("Software Engineer, Level 2", "ic_1_to_7", "entry"),
    ("Software Engineer", None, "entry"),
)


@pytest.mark.parametrize(("title", "scheme_name", "expected"), _SENIORITY_CASES)
def test_parse_seniority_case_and_surrounding_space_do_not_matter(
    catalog: Any, tier: FieldTier, title: str, scheme_name: str | None, expected: str
) -> None:
    scheme: LevelScheme | None = catalog.schemes[scheme_name] if scheme_name else None
    for variant in (title, title.upper(), title.swapcase(), f"  \t{title}\n"):
        band, _ = parse_seniority(variant, scheme, tier, catalog)
        assert band == expected


@st.composite
def _seniority_text(draw: Callable[[Any], Any]) -> str:
    fragments = [
        "Senior", "Staff", "Principal", "Level 5", "Level 2", "Software Engineer",
        *_SPECIAL, "Backend", "II", "l2", "L2", " quokka ", "\x00", "\U0001f680",
    ]
    return "".join(draw(st.sampled_from(fragments)) for _ in range(draw(st.integers(0, 6))))


@given(title=_seniority_text(), scheme=st.sampled_from([None, "ic_1_to_7", "ic_1_to_6"]))
def test_parse_seniority_never_raises(catalog: Any, tier: FieldTier, title: str, scheme: str | None) -> None:
    parse_seniority(title, catalog.schemes[scheme] if scheme else None, tier, catalog)


# ---------------------------------------------------------------- employer normalization

_EMPLOYER_CASES: tuple[tuple[str, str], ...] = (
    ("Acme, Inc.", "acme"),
    ("ACME INC", "acme"),
    ("Nestlé USA", "nestle usa"),
    ("Kohl's", "kohls"),
    ("Johnson & Johnson", "johnson and johnson"),
    ("Acme Inc dba Roadrunner Supply", "acme"),
    ("Well-Known Labs LLC", "well known labs"),
    ("Visa Group", "visa group"),
)


@pytest.mark.parametrize(("raw", "expected"), _EMPLOYER_CASES)
def test_normalize_employer_exact_keys(raw: str, expected: str) -> None:
    assert normalize_employer(raw) == expected
    assert normalize_employer(raw.upper()) == expected
    assert normalize_employer(f"  {raw}\t") == expected
    assert normalize_employer(normalize_employer(raw)) == expected


@st.composite
def _employer_text(draw: Callable[[Any], Any]) -> str:
    fragments = [
        "acme", "Inc", "LLC", "holdings", "quokka", "&", "and",
        *(_SPECIAL + list(string.punctuation)),
        "123", "Nestlé", "Kohl's", " ", "  ", "-", ".",
    ]
    return "".join(draw(st.sampled_from(fragments)) for _ in range(draw(st.integers(0, 8))))


@given(text=_employer_text())
def test_normalize_employer_is_stable_under_case_space_and_repeats(text: str) -> None:
    once = normalize_employer(text)
    assert normalize_employer(once) == once
    assert normalize_employer(text.upper()) == once
    assert normalize_employer(f"  {text}  ") == once
