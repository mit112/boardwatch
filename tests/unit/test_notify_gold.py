"""`notify --gold` (T539): one desktop message for each gold job, once.

The jobs are real delivered leads in the tiers' own fixtures, so what counts as gold is decided by
`queue_payload` here as on the page. The notifier's process is a list: nothing is ever shown.
"""

from __future__ import annotations

import pytest
from sqlalchemy import update
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.notify import desktop
from boardwatch.store.db import get_engine
from boardwatch.store.tables import companies, postings
from tests.unit.test_api_job_tier import Served, _lead, _software, _top  # noqa: F401  (fixtures)
from tests.unit.test_api_sponsor_seen import served  # noqa: F401  (a fixture)
from tests.unit.test_web_server import JD_ELIGIBLE

runner = CliRunner()


class Notifier:
    def __init__(self) -> None:
        self.shown: list[str] = []
        self.code = 0

    def __call__(self, argv: list[str]) -> int:
        self.shown.append(argv[-1])
        return self.code


@pytest.fixture()
def notifier(monkeypatch: pytest.MonkeyPatch) -> Notifier:
    fake = Notifier()
    monkeypatch.setattr(desktop, "_default_runner", fake)
    monkeypatch.setattr("sys.platform", "linux")  # `notify-send <title> <body>`: the body is last
    return fake


@pytest.fixture()
def on(served: Served) -> Served:  # noqa: F811
    _, _, config_dir = served
    (config_dir / "config.toml").write_text("[notify]\ndesktop_enabled = true\n")
    _top(config_dir, "Acme one", "Acme two", "Acme three")
    return served


def _gold(served: Served, key: str, **kw: object) -> int:  # noqa: F811
    with served[0].begin() as conn:
        return _lead(conn, key, title=f"Software Engineer, New Grad ({key})", **kw)  # type: ignore[arg-type]


def _notify(*args: str) -> tuple[int, str]:
    result = runner.invoke(app, ["notify", "--gold", *args])
    return result.exit_code, result.output


def test_the_first_use_sends_nothing_and_each_new_gold_job_is_told_once(
    on: Served, notifier: Notifier
) -> None:
    _gold(on, "one")
    assert _notify()[0] == 0
    assert notifier.shown == []

    _gold(on, "two")
    _gold(on, "three", posted=20)  # silver: too old for gold
    assert _notify()[0] == 0
    assert notifier.shown == ["Software Engineer, New Grad (two) at Acme two"]

    assert _notify()[0] == 0
    assert len(notifier.shown) == 1


def test_a_job_moved_to_apply_by_hand_is_told_too(on: Served, notifier: Notifier) -> None:
    _notify()
    _gold(on, "one", mine=True)
    _notify()
    assert notifier.shown == ["Software Engineer, New Grad (one) at Acme one"]


def test_one_title_at_one_employer_is_one_message_for_both_jobs(
    on: Served, notifier: Notifier
) -> None:
    _notify()
    with on[0].begin() as conn:
        _lead(conn, "one")
        _lead(conn, "two", body=f"{JD_ELIGIBLE}\nThis opening is in Denver.")
        conn.execute(update(companies).where(companies.c.name == "Acme two").values(name="Acme one"))
    _notify()
    _notify()
    assert notifier.shown == ["Software Engineer, New Grad at Acme one"]


def test_a_job_that_leaves_gold_and_returns_is_not_told_again(
    on: Served, notifier: Notifier
) -> None:
    _notify()
    lead = _gold(on, "one")
    _notify()
    engine = get_engine(on[1].settings.data_dir)
    for status in ("closed", "open"):
        with engine.begin() as conn:
            conn.execute(update(postings).where(postings.c.id == lead).values(status=status))
        _notify()
    assert len(notifier.shown) == 1


def test_a_message_that_failed_is_sent_by_the_next_run(on: Served, notifier: Notifier) -> None:
    _notify()
    _gold(on, "one")
    notifier.code = 1
    assert _notify()[0] == 1
    notifier.code = 0
    assert _notify()[0] == 0
    assert notifier.shown == ["Software Engineer, New Grad (one) at Acme one"] * 2


def test_a_dry_run_sends_and_records_nothing(on: Served, notifier: Notifier) -> None:
    _notify()
    _gold(on, "one")
    code, output = _notify("--dry-run")
    assert (code, notifier.shown) == (0, [])
    assert "Software Engineer, New Grad (one) at Acme one" in output
    _notify()
    assert len(notifier.shown) == 1


def test_with_the_desktop_channel_off_nothing_is_taken_as_told(
    served: Served, notifier: Notifier  # noqa: F811
) -> None:
    _, _, config_dir = served
    _top(config_dir, "Acme one", "Acme two")
    _gold(served, "one")
    code, output = _notify()
    assert code == 1 and "notify.desktop_enabled" in output
    # Switched on, the first use still takes what is listed as known, and only that.
    (config_dir / "config.toml").write_text("[notify]\ndesktop_enabled = true\n")
    _notify()
    _gold(served, "two")
    _notify()
    assert notifier.shown == ["Software Engineer, New Grad (two) at Acme two"]


def test_an_unreadable_employer_list_is_said_and_nothing_is_recorded(
    on: Served, notifier: Notifier
) -> None:
    _notify()
    _gold(on, "one")
    (on[2] / "job-tiers.toml").write_text("top_employer = []\n")
    code, output = _notify()
    assert (code, notifier.shown) == (1, [])
    assert "job-tiers.toml" in output.replace("\n", "")
    _top(on[2], "Acme one")
    _notify()
    assert len(notifier.shown) == 1
