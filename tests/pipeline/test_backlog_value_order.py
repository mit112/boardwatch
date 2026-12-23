"""T367 step 1: with `gate.backlog_value_order` on, the backlog is sent in the value model's order.

Off (the default) is pinned by `test_value_shadow`'s keystone test, which still finds the gate
deciding identically with the model on and off. Expected orders come from the planted titles (the
model learns junior = good from the history) and `_set_first_seen`'s hours, never from the
module's own sort.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest
from sqlalchemy import Engine

from boardwatch.core.settings import Settings, load_settings
from boardwatch.llm.gate_judge import run_gate_backlog
from boardwatch.pipeline import value_shadow as vs
from tests.pipeline.test_gate_stage import (
    _candidates,
    _gate_row_order,
    _needs_an_executable_fake,
    _set_first_seen,
    env,
    fake_claude,
)
from tests.pipeline.test_value_shadow import (
    BAD_TITLE,
    GOOD_TITLE,
    _gate_world,
    _post,
    _read,
    _report,
    _shadow,
)

__all__ = ["env", "fake_claude"]


def _arm(env: Path, *, share: float, min_readings: int | None = None) -> Settings:
    config = load_settings(data_dir=env).config_dir / "config.toml"
    text = config.read_text(encoding="utf-8")
    if min_readings is not None:
        text = text.replace(
            "value_model_min_readings = 20", f"value_model_min_readings = {min_readings}"
        )
    config.write_text(
        text + f"backlog_value_order = true\nbacklog_exploration_share = {share}\n",
        encoding="utf-8",
    )
    return load_settings(data_dir=env)


def _backlog_world(env: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Engine, list[int], int]:
    """A trained model, budget 3, and a backlog of four senior titles that are NEWER than one
    junior title: newest first sends the four seniors' first three; the model sends the junior
    first. Returns the engine, the candidates newest first, and the junior posting."""
    engine, _ = _gate_world(env, monkeypatch)
    seniors = [_post(engine, title=f"{BAD_TITLE} n{i}") for i in range(4)]
    junior = _post(engine, title=f"{GOOD_TITLE} old")
    order = [*seniors, junior]
    # None is new (T489): the new ones go before this whole order.
    _set_first_seen(env, {p: 10 + i for i, p in enumerate(order)})
    return engine, order, junior


def _send(env: Path, engine: Engine, settings: Settings, order: list[int], tmp_path: Path) -> tuple[
    object, dict[str, object]
]:
    shadow, run_id = _shadow(settings, engine)
    result = run_gate_backlog(
        engine, settings, _candidates(env, order), run_id=run_id,
        observe=shadow.observe_backlog, observe_sent=shadow.sent_backlog,
        order=shadow.order_backlog,
    )
    return result, _report(shadow.finish(engine, tmp_path / "day"))


@_needs_an_executable_fake
def test_armed_the_backlog_sends_the_models_pick_before_newer_postings(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, order, junior = _backlog_world(env, monkeypatch)
    settings = _arm(env, share=0.0)

    result, report = _send(env, engine, settings, order, tmp_path)

    assert result.sent == 3  # type: ignore[attr-defined]
    sent = _gate_row_order(env)[60:]  # the 60 history readings come first
    assert sent[0] == junior
    assert report["backlog_order"]["applied"] is True  # type: ignore[index]
    records = {r["posting_id"]: r for r in report["candidates"] if r["pool"] == "backlog"}  # type: ignore[attr-defined]
    assert {records[p]["selection"] for p in order} == {"model"}
    by = report["realized"]["backlog"]["by_selection"]  # type: ignore[index]
    assert by["model"]["sent"] == 3
    assert "backlog by model" in str(report["summary_line"])


@_needs_an_executable_fake
def test_unarmed_the_same_backlog_sends_newest_first(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control for the test above: the junior posting, oldest, is not reached."""
    engine, order, junior = _backlog_world(env, monkeypatch)
    settings = load_settings(data_dir=env)

    result, report = _send(env, engine, settings, order, tmp_path)

    assert result.sent == 3  # type: ignore[attr-defined]
    assert _gate_row_order(env)[60:] == order[:3]
    assert "backlog_order" not in report
    assert "backlog by model" not in str(report["summary_line"])


@_needs_an_executable_fake
def test_the_exploration_draw_is_sent_first_and_reported_as_the_control(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Share 1.0 of budget 3: three candidates drawn at random, all of them sent."""
    engine, order, _ = _backlog_world(env, monkeypatch)
    settings = _arm(env, share=1.0)

    result, report = _send(env, engine, settings, order, tmp_path)

    assert result.sent == 3  # type: ignore[attr-defined]
    assert report["backlog_order"]["explore_drawn"] == 3  # type: ignore[index]
    by = report["realized"]["backlog"]["by_selection"]  # type: ignore[index]
    assert by["explore"]["sent"] == 3 and by["explore"]["judged"] == 3
    assert by["model"]["sent"] == 0


@_needs_an_executable_fake
def test_an_ever_eligible_posting_is_sent_before_the_models_pick(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A senior title a judge once read `eligible` under another model: stale under the current
    key, so a backlog candidate, and sent first as the re-key recovery."""
    engine, order, junior = _backlog_world(env, monkeypatch)
    settings = _arm(env, share=0.0)
    recovered = order[3]
    _read(engine, settings, recovered, good=True, model="haiku")

    _send(env, engine, settings, order, tmp_path)

    rows = _gate_row_order(env)[60:]
    assert rows[0] == recovered  # the haiku reading planted above
    assert rows[1:3] == [recovered, junior]


@_needs_an_executable_fake
def test_armed_without_a_model_the_backlog_keeps_its_order_and_says_why(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, order, _ = _backlog_world(env, monkeypatch)
    settings = _arm(env, share=0.0, min_readings=10**6)

    _, report = _send(env, engine, settings, order, tmp_path)

    assert _gate_row_order(env)[60:] == order[:3]
    assert report["backlog_order"] == {"applied": False, "reason": "no value model"}


@_needs_an_executable_fake
def test_a_scoring_failure_keeps_the_existing_order_and_says_why(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, order, _ = _backlog_world(env, monkeypatch)
    settings = _arm(env, share=0.0)

    def broken(*_a: object, **_k: object) -> object:
        raise RuntimeError("order probe")

    monkeypatch.setattr(vs, "value_order", broken)
    result, report = _send(env, engine, settings, order, tmp_path)

    assert result.sent == 3  # type: ignore[attr-defined]
    assert _gate_row_order(env)[60:] == order[:3]
    assert report["backlog_order"] == {"applied": False, "reason": "RuntimeError: order probe"}
    assert "backlog order not applied (RuntimeError: order probe)" in str(report["summary_line"])


@_needs_an_executable_fake
@pytest.mark.parametrize("ordered", [True, False])
def test_the_first_candidates_are_sent_before_every_other_whatever_orders_the_rest(
    env: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch, ordered: bool
) -> None:
    """T473. The oldest posting is last by either order, and is never handed to the ordering."""
    engine, order, junior = _backlog_world(env, monkeypatch)
    unread = _post(engine, title=f"{BAD_TITLE} unread")
    _set_first_seen(env, {unread: 99})
    settings = _arm(env, share=0.0)
    handed: list[int] = []

    def junior_first(ids: Sequence[int], _ever: set[int], _new: set[int]) -> list[int]:
        handed.extend(ids)
        return sorted(ids, key=lambda p: p != junior)

    result = run_gate_backlog(
        engine, settings, _candidates(env, order), run_id=None,
        first=_candidates(env, [unread]), order=junior_first if ordered else None,
    )

    assert (result.candidates, result.sent) == (6, 3)
    sent = _gate_row_order(env)[60:]  # the 60 history readings come first
    assert sent == [unread, *([junior, order[0]] if ordered else order[:2])]
    assert set(handed) == (set(order) if ordered else set())


@_needs_an_executable_fake
def test_first_candidates_alone_are_a_backlog(
    env: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, junior = _backlog_world(env, monkeypatch)
    result = run_gate_backlog(
        engine, load_settings(data_dir=env), [], run_id=None, first=_candidates(env, [junior]),
    )
    assert result.sent == 1
    assert _gate_row_order(env)[60:] == [junior]


@_needs_an_executable_fake
@pytest.mark.parametrize("armed", [True, False])
def test_a_job_found_this_week_is_sent_before_a_better_and_an_ever_eligible_older_one(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch, armed: bool
) -> None:
    """T489. A senior title found six days ago, against the model's pick (the junior) and a posting
    a judge once cleared, both found over a week ago."""
    engine, order, junior = _backlog_world(env, monkeypatch)
    settings = _arm(env, share=0.0) if armed else load_settings(data_dir=env)
    recovered = order[3]
    _read(engine, settings, recovered, good=True, model="haiku")
    new = _post(engine, title=f"{BAD_TITLE} new")
    _set_first_seen(env, {new: 6})

    _, report = _send(env, engine, settings, [*order, new], tmp_path)

    # The haiku reading planted above, then the three sent.
    assert _gate_row_order(env)[60:] == [recovered, new, recovered, junior if armed else order[0]]
    if armed:
        records = {r["posting_id"]: r for r in report["candidates"] if r["pool"] == "backlog"}  # type: ignore[attr-defined]
        assert (records[new]["selection"], records[junior]["selection"]) == ("new", "model")
