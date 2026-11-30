"""T371: the replay harness clones a quiet store into isolated arms, runs offline, and diffs."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

from tools import replay
from tools.replay import Refused, Source

BOARDWATCH = Path(sys.executable).with_name("boardwatch")

# The harness is POSIX-only (`main` refuses on Windows: `os.kill(pid, 0)` terminates there).
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the replay harness is POSIX-only")

LIVE_CONFIG = """\
data_dir = "{data}"
lanes_enabled = ["hiringcafe", "linkedin", "jobapps"]
jobapps_queue_dir = "{staging}"
form_question_fetch_budget = 100

[gate]
enabled = true
model = "sonnet"

[llm]
enabled = true
"""


def _source(tmp_path: Path) -> Source:
    """A minimal operator layout: a store, a config that names it, a staging dir and a queue."""
    data, config, queue = tmp_path / "live-data", tmp_path / "live-config", tmp_path / "live-queue"
    data.mkdir()
    config.mkdir()
    (queue / "Acme_Engineer").mkdir(parents=True)
    staging = config / "jobapps-staging"
    staging.mkdir()
    db = sqlite3.connect(data / "boardwatch.db")
    db.execute("create table runs (id integer primary key, started_at text)")
    db.commit()
    db.close()
    (config / "config.toml").write_text(LIVE_CONFIG.format(data=data, staging=staging))
    return Source(data, config, queue)


def _fingerprint(*dirs: Path) -> set[tuple[str, int, int]]:
    """Every file under the dirs with its size and mtime: any write by a replay changes it."""
    out = set()
    for d in dirs:
        for path in d.rglob("*"):
            if path.is_file():
                st = path.stat()
                out.add((str(path), st.st_size, st.st_mtime_ns))
    return out


def test_clone_makes_arms_whose_settings_point_only_into_the_arm(tmp_path: Path) -> None:
    source = _source(tmp_path)
    before = _fingerprint(*source.dirs())

    arms = replay.clone(source, tmp_path / "scratch", ["base", "change"])

    assert [a.name for a in arms] == ["base", "change"]
    assert _fingerprint(*source.dirs()) == before, "cloning wrote to the source"
    for arm in arms:
        settings = replay.verify_isolation(arm, source, with_llm=False)
        assert settings.data_dir == arm / "data"
        assert settings.config_dir == arm / "config"
        assert settings.lanes_enabled == ()
        assert settings.form_question_fetch_budget == 0
        assert not settings.gate.enabled and not settings.llm.enabled
        assert settings.jobapps_queue_dir == arm / "jobapps-staging"
        assert (arm / "data" / "boardwatch.db").is_file()
        assert (arm / "queue" / "Acme_Engineer").is_dir()
        assert json.loads((arm / "replay.json").read_text())["source"]["data_dir"] == str(
            source.data_dir
        )


def test_with_llm_keeps_the_judge_and_llm_tiers_as_configured(tmp_path: Path) -> None:
    source = _source(tmp_path)
    (arm,) = replay.clone(source, tmp_path / "scratch", ["judged"], with_llm=True)
    settings = replay.verify_isolation(arm, source, with_llm=True)
    assert settings.gate.enabled and settings.llm.enabled
    assert settings.lanes_enabled == ()


def test_an_overlay_lands_before_the_isolation_rewrite(tmp_path: Path) -> None:
    """An overlay may carry its own `config.toml`; the rewrite still points it into the arm."""
    source = _source(tmp_path)
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    (overlay / "apply-routes.toml").write_text("last_hosts = []\n")
    (overlay / "config.toml").write_text(f'data_dir = "{source.data_dir}"\nslate_ceiling = 7\n')

    base, change = replay.clone(
        source, tmp_path / "scratch", ["base", "change"], overlays={"change": overlay}
    )

    assert not (base / "config" / "apply-routes.toml").exists()
    assert (change / "config" / "apply-routes.toml").read_text() == "last_hosts = []\n"
    settings = replay.verify_isolation(change, source, with_llm=False)
    assert settings.slate_ceiling == 7
    assert settings.data_dir == change / "data"


def test_the_rewrite_is_checked_through_load_settings_not_trusted(tmp_path: Path) -> None:
    source = _source(tmp_path)
    (arm,) = replay.clone(source, tmp_path / "scratch", ["base"])
    config = arm / "config" / "config.toml"
    raw = tomllib.loads(config.read_text())
    raw["data_dir"] = str(source.data_dir)
    import tomli_w

    config.write_text(tomli_w.dumps(raw))

    with pytest.raises(Refused, match="data_dir"):
        replay.verify_isolation(arm, source, with_llm=False)


def test_a_wal_left_by_a_writer_that_exited_is_copied_with_the_store(tmp_path: Path) -> None:
    """A writer that exits without a checkpoint leaves committed rows in the WAL alone. The
    main file without its WAL would be an older store, so the arm must carry both."""
    source = _source(tmp_path)
    db_path = source.data_dir / "boardwatch.db"
    writer = sqlite3.connect(db_path)
    writer.execute("pragma journal_mode=wal")
    writer.execute("pragma wal_autocheckpoint=0")
    writer.execute("insert into runs values (2922, '2026-11-28 19:36:15')")
    writer.commit()
    assert (source.data_dir / "boardwatch.db-wal").stat().st_size > 0
    try:
        (arm,) = replay.clone(source, tmp_path / "scratch", ["base"])
    finally:
        writer.close()
    copied = sqlite3.connect(arm / "data" / "boardwatch.db")
    assert copied.execute("select id from runs").fetchall() == [(2922,)]
    copied.close()
    assert not (arm / "data" / "boardwatch.db-shm").exists()


def test_clone_refuses_while_a_live_process_holds_the_scan_lock(tmp_path: Path) -> None:
    source = _source(tmp_path)
    (source.data_dir / "scan.lock.meta").write_text(json.dumps({"pid": os.getpid()}))

    with pytest.raises(Refused, match="live holder"):
        replay.clone(source, tmp_path / "scratch", ["base"])


def test_a_stale_lock_sidecar_from_a_dead_process_does_not_block(tmp_path: Path) -> None:
    source = _source(tmp_path)
    dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                          capture_output=True, text=True, check=True)
    (source.data_dir / "scan.lock.meta").write_text(json.dumps({"pid": int(dead.stdout)}))

    (arm,) = replay.clone(source, tmp_path / "scratch", ["base"])
    assert not (arm / "data" / "scan.lock.meta").exists()


def test_clone_discards_every_arm_when_the_store_moves_mid_copy(tmp_path: Path) -> None:
    source = _source(tmp_path)
    copied: list[Path] = []

    def copy_then_write(src: Path, dst: Path) -> None:
        replay._copy(src, dst)
        copied.append(dst)
        if len(copied) == 1:  # a peer commits while the first arm is being copied
            db = sqlite3.connect(source.data_dir / "boardwatch.db")
            db.execute("insert into runs (started_at) values ('2026-11-28 19:57:14')")
            db.commit()
            db.close()

    with pytest.raises(Refused, match="changed while it was copied"):
        replay.clone(source, tmp_path / "scratch", ["a", "b"], copy=copy_then_write)
    assert copied, "the copy never ran, so the refusal proves nothing"
    assert list((tmp_path / "scratch").iterdir()) == []


def test_clone_discards_its_arms_when_a_restarted_wal_is_rewritten_mid_copy(
    tmp_path: Path,
) -> None:
    """After a passive checkpoint the WAL keeps its size and the next commit rewrites it from the
    top, so neither the main file nor the WAL's size moves: only the WAL's mtime does."""
    source = _source(tmp_path)
    writer = sqlite3.connect(source.data_dir / "boardwatch.db")
    writer.execute("pragma journal_mode=wal")
    writer.execute("pragma wal_autocheckpoint=0")
    for i in range(50):
        writer.execute("insert into runs (started_at) values (?)", (f"row {i} " + "x" * 200,))
        writer.commit()
    writer.execute("pragma wal_checkpoint(PASSIVE)")
    wal = source.data_dir / "boardwatch.db-wal"
    main = source.data_dir / "boardwatch.db"
    sizes = (main.stat().st_size, main.stat().st_mtime_ns, wal.stat().st_size)
    copied: list[Path] = []

    def copy_then_commit(src: Path, dst: Path) -> None:
        replay._copy(src, dst)
        copied.append(dst)
        if len(copied) == 1:
            writer.execute("insert into runs (started_at) values ('late')")
            writer.commit()

    try:
        with pytest.raises(Refused, match="changed while it was copied"):
            replay.clone(source, tmp_path / "scratch", ["a"], copy=copy_then_commit)
        assert (main.stat().st_size, main.stat().st_mtime_ns, wal.stat().st_size) == sizes, (
            "the late commit moved the main file or the WAL size, so this is not the case"
        )
    finally:
        writer.close()


def test_a_link_into_a_source_dir_is_pointed_at_the_arms_copy(tmp_path: Path) -> None:
    """`cp -R` copies a symlink as a link: the maintainer's config keeps `tailored` as a link to
    the data dir's, so a copied link would be the live folder."""
    source = _source(tmp_path)
    (source.data_dir / "tailored").mkdir()
    (source.config_dir / "tailored").symlink_to(source.data_dir / "tailored")
    (source.queue_root / "linked").symlink_to(source.queue_root / "Acme_Engineer")

    (arm,) = replay.clone(source, tmp_path / "scratch", ["base"])

    assert (arm / "config" / "tailored").resolve() == (arm / "data" / "tailored").resolve()
    assert (arm / "queue" / "linked").resolve() == (arm / "queue" / "Acme_Engineer").resolve()
    assert replay.escaping_links(arm) == []
    assert json.loads((arm / "replay.json").read_text())["links_removed"] == []


def test_a_link_to_anywhere_else_is_removed_and_named(tmp_path: Path) -> None:
    """Including one inside the job-apps staging dir, which the config rewrite copies late."""
    source = _source(tmp_path)
    elsewhere = tmp_path / "other-repo" / "APPLY_QUEUE"
    elsewhere.mkdir(parents=True)
    (source.config_dir / "jobapps-staging" / "aq-Ashby").symlink_to(elsewhere)

    (arm,) = replay.clone(source, tmp_path / "scratch", ["base"])

    assert not (arm / "config" / "jobapps-staging" / "aq-Ashby").exists()
    assert not (arm / "jobapps-staging" / "aq-Ashby").exists()
    assert replay.escaping_links(arm) == []
    removed = json.loads((arm / "replay.json").read_text())["links_removed"]
    assert sorted(removed) == sorted(
        f"{p}/aq-Ashby -> {elsewhere.resolve()}" for p in ("config/jobapps-staging", "jobapps-staging")
    )


def test_a_symlinked_source_root_is_resolved_and_copied(tmp_path: Path) -> None:
    source = _source(tmp_path)
    link = tmp_path / "queue-link"
    link.symlink_to(source.queue_root)

    (arm,) = replay.clone(
        Source.resolved(source.data_dir, source.config_dir, link), tmp_path / "scratch", ["base"]
    )
    assert not (arm / "queue").is_symlink()
    assert (arm / "queue" / "Acme_Engineer").is_dir()


@pytest.mark.parametrize("name", ["", "Base", "../x", "a/b", "-x"])
def test_clone_refuses_an_arm_name_that_is_not_a_plain_name(tmp_path: Path, name: str) -> None:
    with pytest.raises(Refused, match="arm name"):
        replay.clone(_source(tmp_path), tmp_path / "scratch", [name])


def test_clone_refuses_a_scratch_root_inside_a_source_dir(tmp_path: Path) -> None:
    source = _source(tmp_path)
    with pytest.raises(Refused, match="overlap"):
        replay.clone(source, source.data_dir / "scratch", ["base"])


def test_the_run_command_points_every_path_into_the_arm(tmp_path: Path) -> None:
    arm = tmp_path / "base"
    argv = replay.run_command(arm, ["--project", "--top", "40"], BOARDWATCH)
    assert argv == [
        str(BOARDWATCH), "--data-dir", str(arm / "data"), "run", "--project", "--top", "40",
        "--no-scan", "--no-check-liveness",
        "--queue-root", str(arm / "queue"), "--out", str(arm / "out"),
    ]


@pytest.mark.parametrize(
    "flag", ["--queue-root", "--out=/x", "--continue-scan", "--check-liveness", "--data-dir"]
)
def test_the_run_command_refuses_a_flag_that_would_leave_the_arm(tmp_path: Path, flag: str) -> None:
    with pytest.raises(Refused, match="sets this itself"):
        replay.run_command(tmp_path, [flag], BOARDWATCH)


def test_the_run_environment_carries_no_boardwatch_variable_but_the_arm_config(
    tmp_path: Path,
) -> None:
    env = replay.run_env(
        tmp_path,
        {"PATH": "/bin", "BOARDWATCH_HEARTBEAT_URL": "https://hc", "BOARDWATCH_ALERT_URL": "x",
         "BOARDWATCH_DATA_DIR": "/live", "BOARDWATCH_CONFIG_DIR": "/live-config"},
    )
    dead = dict.fromkeys(replay.PROXY_VARS, replay.DEAD_PROXY)
    assert env == {"PATH": "/bin", "BOARDWATCH_CONFIG_DIR": str(tmp_path / "config"),
                   "TMPDIR": str(tmp_path / "tmp"),
                   "TECTONIC_CACHE_DIR": str(tmp_path / "tectonic-cache"), **dead}


def test_offline_drops_no_proxy_and_with_llm_keeps_the_network(tmp_path: Path) -> None:
    environ = {"NO_PROXY": "*", "HTTPS_PROXY": "http://corp:8080"}
    offline = replay.run_env(tmp_path, environ)
    assert "NO_PROXY" not in offline and offline["HTTPS_PROXY"] == replay.DEAD_PROXY
    online = replay.run_env(tmp_path, environ, offline=False)
    assert online["NO_PROXY"] == "*" and online["HTTPS_PROXY"] == "http://corp:8080"


def _funnel(leads: list[int], dropped: list[int], *, seconds: float = 1.0) -> dict[str, Any]:
    return {
        "run_id": 7, "started_at": "2026-11-28T19:54:08.898837",
        "leads": [{"posting_id": p, "out_dir": f"/scratch/arm/out/x-{p}"} for p in leads],
        "direct_share": {"dropped_ids": dropped},
        "stage_durations": [{"name": "eligibility", "seconds": seconds}],
    }


def _arm_with(
    tmp_path: Path, name: str, funnel: dict[str, Any], *, exit_code: int = 0,
    isolation: str = "ok: the source store holds no row of this run",
    folders: tuple[str, ...] = ("Acme_Engineer", "_closed/Old_Role"),
    postings: dict[str, int] | None = None,
) -> Path:
    arm = tmp_path / name
    (arm / "out" / "2026-11-28").mkdir(parents=True)
    for folder in folders:
        (arm / "queue" / folder).mkdir(parents=True)
    for folder, posting_id in (postings or {}).items():
        (arm / "queue" / folder).mkdir(parents=True)
        (arm / "queue" / folder / "details.json").write_text(json.dumps({"posting_id": posting_id}))
    (arm / "result.json").write_text(
        json.dumps({"exit": exit_code, "isolation": isolation, "wall_seconds": 700.0})
    )
    text = json.dumps(funnel).replace("/scratch/arm", str(arm))
    (arm / "out" / "2026-11-28" / f"funnel-{funnel['run_id']}.json").write_text(text)
    return arm


def test_diff_ignores_clocks_run_ids_arm_paths_and_the_order_of_tied_ids(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a = _arm_with(tmp_path, "a", _funnel([1, 2], [5, 6, 7], seconds=130.0))
    other = _funnel([1, 2], [7, 5, 6], seconds=126.0)
    other["run_id"], other["started_at"] = 8, "2026-11-28T20:06:00.000000"
    b = _arm_with(tmp_path, "b", other)

    assert replay.diff_arms(a, b) == 0
    out = capsys.readouterr().out
    assert "0 differing paths" in out and "same leads in the same order: True" in out
    assert "130.0" in out and "126.0" in out


@pytest.mark.parametrize(
    ("leads", "dropped", "expect"),
    [
        ([2, 1], [5, 6, 7], "same leads in the same order: False"),
        ([1, 2], [5, 6, 8], "members differ"),
        ([1, 2, 3], [5, 6, 7], "2 vs 3 items"),
    ],
)
def test_diff_reports_a_changed_slate_or_a_changed_membership(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
    leads: list[int], dropped: list[int], expect: str,
) -> None:
    a = _arm_with(tmp_path, "a", _funnel([1, 2], [5, 6, 7]))
    b = _arm_with(tmp_path, "b", _funnel(leads, dropped))
    assert replay.diff_arms(a, b) == 1
    assert expect in capsys.readouterr().out


def test_the_post_run_check_sees_a_leaked_run_that_is_still_in_the_wal(tmp_path: Path) -> None:
    """A leaked run's rows sit in the WAL until a checkpoint, and `immutable=1` reads them as
    absent, so with WAL content the check reads a copy of the main file and the WAL."""
    live = tmp_path / "live"
    live.mkdir()
    writer = sqlite3.connect(live / "boardwatch.db")
    writer.execute("pragma journal_mode=wal")
    writer.execute("pragma wal_autocheckpoint=0")
    writer.execute("create table runs (id integer primary key, started_at text)")
    writer.commit()
    writer.execute("pragma wal_checkpoint(TRUNCATE)")
    writer.execute("insert into runs values (2923, '2026-11-28 19:54:08.898837')")
    writer.commit()
    assert (live / "boardwatch.db-wal").stat().st_size > 0, "the row never reached the WAL"
    listing = sorted(p.name for p in live.iterdir())
    try:
        scratch = tmp_path / "arm" / "isolation-check"
        assert replay.source_has_run(live, 2923, "2026-11-28T19:54:08.898837", scratch)
        assert not replay.source_has_run(live, 2923, "2026-11-28T20:00:00.000000", scratch)
        assert not scratch.exists()
        assert sorted(p.name for p in live.iterdir()) == listing
    finally:
        writer.close()


def test_the_post_run_check_creates_no_sidecar_beside_a_quiet_live_store(tmp_path: Path) -> None:
    """The live store between runs: WAL mode, its last connection closed, no `-wal` or `-shm`.
    `mode=ro` would create both in the live directory; the check must leave it as it was."""
    db = sqlite3.connect(tmp_path / "boardwatch.db")
    db.execute("pragma journal_mode=wal")
    db.execute("create table runs (id integer primary key, started_at text)")
    db.execute("insert into runs values (1, '2026-11-28 10:00:00')")
    db.commit()
    db.close()
    before = sorted(p.name for p in tmp_path.iterdir())
    assert before == ["boardwatch.db"], before

    assert replay.source_has_run(tmp_path, 1, "2026-11-28T10:00:00", tmp_path / "scratch")
    assert sorted(p.name for p in tmp_path.iterdir()) == before


@pytest.mark.parametrize(
    ("source_started_at", "expect_code", "expect"),
    [("2026-11-28 19:54:08.898837", 3, "BROKEN"), ("2026-11-28 19:57:14.936050", 0, "ok")],
)
def test_run_arm_fails_when_the_source_store_holds_the_arms_run_row(
    tmp_path: Path, source_started_at: str, expect_code: int, expect: str
) -> None:
    """A run id alone is not a leak: a peer's CLI row can take the same id in the live store.
    The same id AND start time is the arm's own row, written to the wrong store."""
    source = _source(tmp_path)
    (arm,) = replay.clone(source, tmp_path / "scratch", ["base"])
    with sqlite3.connect(source.data_dir / "boardwatch.db") as db:
        db.execute("insert into runs values (2925, ?)", (source_started_at,))

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        day = arm / "out" / "2026-11-28"
        day.mkdir(parents=True)
        (day / "funnel-2925.json").write_text(
            json.dumps({"run_id": 2925, "started_at": "2026-11-28T19:54:08.898837", "leads": []})
        )
        return subprocess.CompletedProcess(argv, 0)

    code = replay.run_arm(arm, ["--top", "40"], boardwatch=BOARDWATCH, runner=fake_run)

    assert code == expect_code
    assert json.loads((arm / "result.json").read_text())["isolation"].startswith(expect)


@pytest.mark.parametrize(
    ("exit_code", "isolation", "why"),
    [(1, "ok", "exited 1"), (0, "BROKEN: the source store holds this arm's run row", "BROKEN"),
     (0, "unverified: the source store kept changing", "unverified")],
)
def test_diff_refuses_an_arm_that_did_not_finish_cleanly(
    tmp_path: Path, exit_code: int, isolation: str, why: str
) -> None:
    """The funnel is written before queue sync and the morning report, so two identical funnels
    do not show that both runs finished."""
    a = _arm_with(tmp_path, "a", _funnel([1, 2], [5]))
    b = _arm_with(tmp_path, "b", _funnel([1, 2], [5]), exit_code=exit_code, isolation=isolation)
    with pytest.raises(Refused, match=why):
        replay.diff_arms(a, b)


def test_diff_reports_a_different_queue_outcome_behind_identical_funnels(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a = _arm_with(tmp_path, "a", _funnel([1, 2], [5]))
    b = _arm_with(tmp_path, "b", _funnel([1, 2], [5]), folders=("_closed/Acme_Engineer",))
    assert replay.diff_arms(a, b) == 1
    assert "queue folders" in capsys.readouterr().out


def test_diff_keys_a_lead_folder_by_its_posting_not_its_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The folder-name budget counts the queue root's bytes, so arms `base` and `k0` name the same
    lead `..._Developme_0cdd798a` and `..._Development_Program` (T380). The same posting in the
    same bucket is the same outcome; the same posting in another bucket is not."""
    a = _arm_with(tmp_path, "base", _funnel([1, 2], [5]), postings={
        "Samsung_Emerging_Engineer_Developme_0cdd798a": 246730, "_closed/Acme_Engi_1a2b3c4d": 7,
    })
    b = _arm_with(tmp_path, "k0", _funnel([1, 2], [5]), postings={
        "Samsung_Emerging_Engineer_Development_Program": 246730, "_closed/Acme_Engineer": 7,
    })
    assert replay.diff_arms(a, b) == 0
    assert "queue folders" not in capsys.readouterr().out
    moved = _arm_with(tmp_path, "k1", _funnel([1, 2], [5]), postings={
        "Samsung_Emerging_Engineer_Development_Program": 246730, "_review/Acme_Engineer": 7,
    })
    assert replay.diff_arms(a, moved) == 1
    out = capsys.readouterr().out
    assert "'_closed/posting 7'" in out and "'_review/posting 7'" in out


def test_diff_keys_survive_a_lead_subfolder_a_duplicate_and_a_malformed_details_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lead's own `notes/` belongs to the lead, a malformed `details.json` (the queue leaves it in
    place) falls back to the path, and a second folder for one posting in one bucket stays a
    difference (T380 review)."""
    def arm(name: str, lead: str, copies: int) -> Path:
        made = _arm_with(tmp_path, name, _funnel([1, 2], [5]), postings={lead: 246730})
        (made / "queue" / lead / "notes").mkdir()
        (made / "queue" / "Broken_Lead").mkdir()
        (made / "queue" / "Broken_Lead" / "details.json").write_text("{not json")
        for n in range(1, copies):
            twin = made / "queue" / f"Samsung_Twin_{n}"
            twin.mkdir()
            (twin / "details.json").write_text(json.dumps({"posting_id": 246730}))
        return made

    a = arm("base", "Samsung_Emerging_Engineer_Developme_0cdd798a", 1)
    b = arm("k0", "Samsung_Emerging_Engineer_Development_Program", 1)
    assert replay.diff_arms(a, b) == 0
    assert "queue folders" not in capsys.readouterr().out
    assert "Broken_Lead" in replay.queue_folders(a), "a malformed lead must stay in the diff by its path"
    twice = arm("k1", "Samsung_Emerging_Engineer_Development_Program", 2)
    assert replay.diff_arms(a, twice) == 1
    assert "'posting 246730 (copy 2)'" in capsys.readouterr().out


def test_a_symlinked_config_file_becomes_a_copy_and_its_target_is_never_written(
    tmp_path: Path,
) -> None:
    """A `config.toml` kept in a dotfiles repository is a link out of the config dir. The rewrite
    and an overlay must change the arm's copy, never the file the link names."""
    source = _source(tmp_path)
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    real_config = dotfiles / "config.toml"
    (source.config_dir / "config.toml").rename(real_config)
    (source.config_dir / "config.toml").symlink_to(real_config)
    real_routes = dotfiles / "apply-routes.toml"
    real_routes.write_text('last_hosts = ["indeed.com"]\n')
    (source.config_dir / "apply-routes.toml").symlink_to(real_routes)
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    (overlay / "apply-routes.toml").write_text("last_hosts = []\n")
    before = {p: p.read_bytes() for p in (real_config, real_routes)}

    (arm,) = replay.clone(source, tmp_path / "scratch", ["change"], overlays={"change": overlay})

    assert {p: p.read_bytes() for p in (real_config, real_routes)} == before
    assert not (arm / "config" / "config.toml").is_symlink()
    kept = tomllib.loads((arm / "config" / "config.toml").read_text())
    assert kept["gate"]["model"] == "sonnet", "the arm lost the operator's own config"
    assert (arm / "config" / "apply-routes.toml").read_text() == "last_hosts = []\n"
    assert replay.verify_isolation(arm, source, with_llm=False).data_dir == arm / "data"


def test_the_post_run_check_never_reads_a_copy_taken_while_the_store_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = tmp_path / "live"
    live.mkdir()
    writer = sqlite3.connect(live / "boardwatch.db")
    writer.execute("pragma journal_mode=wal")
    writer.execute("pragma wal_autocheckpoint=0")
    writer.execute("create table runs (id integer primary key, started_at text)")
    writer.commit()
    real_copy = replay._copy

    def copy_while_writing(src: Path, dst: Path) -> None:
        real_copy(src, dst)
        writer.execute("insert into runs (started_at) values ('peer')")
        writer.commit()

    monkeypatch.setattr(replay, "_copy", copy_while_writing)
    try:
        with pytest.raises(Refused, match="kept changing"):
            replay.source_has_run(live, 1, "2026-11-28T10:00:00", tmp_path / "check")
    finally:
        writer.close()


def test_run_arm_reports_an_unverifiable_isolation_as_its_own_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path)
    (arm,) = replay.clone(source, tmp_path / "scratch", ["base"])

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        (arm / "out" / "d").mkdir(parents=True)
        (arm / "out" / "d" / "funnel-9.json").write_text(
            json.dumps({"run_id": 9, "started_at": "2026-11-28T10:00:00", "leads": []})
        )
        return subprocess.CompletedProcess(argv, 0)

    def moving(*args: Any) -> bool:
        raise Refused("the source store kept changing")

    monkeypatch.setattr(replay, "source_has_run", moving)
    assert replay.run_arm(arm, [], boardwatch=BOARDWATCH, runner=fake_run) == 4
    assert json.loads((arm / "result.json").read_text())["isolation"].startswith("unverified")


def test_a_wal_that_vanishes_mid_check_is_sampled_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last writer can close between the sample and the copy and take its WAL with it."""
    live = tmp_path / "live"
    live.mkdir()
    writer = sqlite3.connect(live / "boardwatch.db")
    writer.execute("pragma journal_mode=wal")
    writer.execute("pragma wal_autocheckpoint=0")
    writer.execute("create table runs (id integer primary key, started_at text)")
    writer.execute("insert into runs values (7, '2026-11-28 10:00:00')")
    writer.commit()
    real_copy = replay._copy

    def writer_closes_first(src: Path, dst: Path) -> None:
        if src.name.endswith("-wal"):
            writer.close()  # checkpoints and deletes the WAL
        real_copy(src, dst)

    monkeypatch.setattr(replay, "_copy", writer_closes_first)
    assert replay.source_has_run(live, 7, "2026-11-28T10:00:00", tmp_path / "check")


def test_clone_gives_each_arm_a_warm_copy_of_the_operators_tectonic_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run writes into a cold Tectonic cache, so the arm renders from its own copy, and the
    run's `TECTONIC_CACHE_DIR` names it even when the operator had set one."""
    cache = tmp_path / "operator-cache"
    (cache / "formats").mkdir(parents=True)
    (cache / "formats" / "latex.fmt").write_bytes(b"fmt")
    monkeypatch.setenv("TECTONIC_CACHE_DIR", str(cache))
    before = _fingerprint(cache)

    (arm,) = replay.clone(_source(tmp_path), tmp_path / "scratch", ["base"])

    assert (arm / "tectonic-cache" / "formats" / "latex.fmt").read_bytes() == b"fmt"
    assert replay.run_env(arm, os.environ)["TECTONIC_CACHE_DIR"] == str(arm / "tectonic-cache")
    assert json.loads((arm / "replay.json").read_text())["tectonic_cache_source"] == str(cache)
    assert _fingerprint(cache) == before


def test_without_an_operator_cache_the_arm_gets_an_empty_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TECTONIC_CACHE_DIR", str(tmp_path / "absent"))
    (arm,) = replay.clone(_source(tmp_path), tmp_path / "scratch", ["base"])
    assert (arm / "tectonic-cache").is_dir() and not any((arm / "tectonic-cache").iterdir())
