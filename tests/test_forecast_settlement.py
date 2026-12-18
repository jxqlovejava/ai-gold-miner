"""固定预测期限、SGE 结算及滚动样本外回归。"""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from gold_miner.cli import tracking
from gold_miner.events.models import EventType
from gold_miner.events.resolver import AutoResolver
from gold_miner.events.store import EventStore
from gold_miner.improvement.calibration import walk_forward_calibration
from gold_miner.improvement.tracker import PredictionRecord, PredictionTracker

START = datetime(2026, 1, 5, 10)
DAY = timedelta(days=1)


def _record(pid="p", **kwargs):
    return replace(PredictionRecord(pid, START, 100, [], 0.2, 0.6, "buy", 0.1), **kwargs)


def test_due_close_not_latest_and_legacy_reload(tmp_path):
    legacy = asdict(_record("old"))
    legacy.pop("horizon_hours")
    legacy.pop("observed_at")
    legacy["timestamp"] = START.isoformat()
    (tmp_path / "prediction_journal.jsonl").write_text(json.dumps(legacy) + "\n")
    tracker = PredictionTracker(tmp_path)
    tracker.record_prediction(_record("two", horizon_hours=48, direction="观望"))
    tracker.record_prediction(_record("late", horizon_hours=240))
    tracker.record_prediction(_record("bad", invalidated=True))
    gold = pd.DataFrame({
        "timestamp": pd.to_datetime(["2026-01-09", "2026-01-07", "2026-01-06", "2026-01-05"]),
        "close": [150, 101.2, 98, 110],
    })
    assert not tracker.auto_resolve_stale(gold_df=gold, now=START + DAY)
    now = START + 5 * DAY
    old, two = tracker.auto_resolve_stale(999, min_age_hours=1, gold_df=gold, now=now)
    assert (old.id, old.actual_price, old.was_correct) == ("old", 98, False)
    assert (two.id, two.actual_price, two.was_correct) == ("two", 101.2, True)
    loaded = PredictionTracker(tmp_path)
    assert loaded.records[0].observed_at == datetime(2026, 1, 6, 15, 30)
    assert loaded.records[0].resolved_at == now
    assert loaded.records[1].due_at == START + 2 * DAY
    assert not loaded.auto_resolve_stale(gold_df=gold, now=now)


def test_missing_history_and_future_prices_do_not_use_spot(tmp_path):
    tracker = PredictionTracker(tmp_path)
    tracker.record_prediction(_record())
    due = START + DAY
    history = [(START, 90), (due, float("nan")), (due, -1), (due + 10 * DAY, 105)]
    assert not tracker.auto_resolve_stale(999, 24, price_history=[], now=due)
    assert not tracker.auto_resolve_stale(999, 24, price_history=history, now=due + 20 * DAY)
    assert not tracker.auto_resolve_stale(999, now=due + 20 * DAY)
    assert not tracker.auto_resolve_stale(999, min_age_hours=24, now=due + 20 * DAY)
    assert not tracker.auto_resolve_stale(price_history=[(due, 111)], now=START)
    utc_due = datetime(2026, 1, 6, 2, tzinfo=UTC)
    [record] = tracker.auto_resolve_stale(price_history=[(utc_due, 101)], now=due)
    assert record.actual_price == 101


def test_event_replay_same_rule_and_no_duplicate_observations(tmp_path):
    store = EventStore(tmp_path)
    for name, days in (("auto", 1), ("manual", 8), ("skip", 1)):
        store.append(EventType.PREDICTION_MADE, name, {
            "direction": "hold", "horizon_days": days, "current_price": 100,
            "auto_resolve": name != "skip",
        })
    due = store.replay("auto").created_at + DAY
    later = store.replay("manual").created_at + 8 * DAY
    resolver = AutoResolver(store)
    assert resolver.resolve_due(gold_df=pd.DataFrame(), now=later)["missing_price"] == [
        "auto", "manual"
    ]
    prices = [(later, 110), (due, 101.2), (later + DAY, 300)]
    result = resolver.resolve_due(price_history=prices, now=later + DAY)
    assert result["auto_settled"] == ["auto"]
    assert result["awaiting_verification"] == ["manual"]
    state = store.replay("auto")
    assert state.was_correct and state.observed_at == due
    assert state.actual_return == pytest.approx(0.012)
    assert "manual" in store.pending_verification()
    assert not resolver.resolve_due(price_history=prices, now=later + DAY)["auto_settled"]
    assert len(store.events_for("manual")) == 2


def _outcome(day, ret=0.02, **kwargs):
    issued = START + day * DAY
    return _record(str(day), timestamp=issued, actual_price=100 * (1 + ret),
                   actual_return=ret, observed_at=issued + DAY,
                   resolved_at=issued + DAY + timedelta(minutes=1), **kwargs)


def test_walk_forward_strict_cutoff_rolling_and_paired_baselines():
    # 第4日只知道第0、2日结果。第6日仅取第2、4日，丢弃第0日。
    rows = [_outcome(0), _outcome(2), _outcome(4, -0.02), _outcome(6)]
    rows.extend([
        _outcome(1, invalidated=True), _record("pending"),
        replace(_outcome(3), resolved_at=None), _outcome(1, confidence=float("nan")),
        _outcome(0, direction="short"), _outcome(0, horizon_hours=12),
    ])
    report = walk_forward_calibration([asdict(r) for r in reversed(rows)], window=2, min_samples=2)
    assert (report["n"], report["warmup"], report["excluded"]) == (2, 4, 4)
    assert report["brier"] == pytest.approx({
        "raw": 0.26, "calibrated": 0.625, "constant_50": 0.25, "base_rate": 0.25,
    })
    assert report["accuracy"] == {"model": 0.5, "long": 0.5, "short": 0.5, "neutral": 0}
    assert walk_forward_calibration(rows)["brier"]["calibrated"] is None


def test_equal_and_late_resolution_never_train_earlier_forecast(tmp_path):
    tracker = PredictionTracker(tmp_path)
    forecast = _outcome(30)
    training = [_outcome(i) for i in range(9)]
    equal = replace(_outcome(10), resolved_at=forecast.timestamp)
    late = replace(_outcome(11), resolved_at=forecast.timestamp + DAY)
    tracker.records = [*training, equal, late]
    tracker.record_prediction(forecast)
    assert forecast.calibrated_confidence == 0.6
    assert walk_forward_calibration(tracker.records)["n"] == 0
    tracker.record_prediction(_record("next", timestamp=forecast.timestamp + timedelta(seconds=1)))
    assert tracker.records[-1].calibrated_confidence == 1


def test_cli_review_and_list_are_offline(tmp_path, monkeypatch, capsys):
    tracker = PredictionTracker(tmp_path)
    tracker.records = [_outcome(i * 2) for i in range(11)]
    monkeypatch.setattr(tracking, "PredictionTracker", lambda: tracker)
    tracking.run_review(argparse.Namespace())
    tracking.run_track(argparse.Namespace(resolve_id=None, list=True))
    output = capsys.readouterr().out
    assert "有效 1" in output and "校准 0.0000" in output
    assert "始终看多" in output and "到期" in output


def test_repeat_scans_are_not_independent_and_baselines_are_exclusive():
    rows = [_outcome(0)] * 20 + [_outcome(2, ret=0.005)]
    report = walk_forward_calibration(rows, min_samples=1)
    assert (report["n"], report["excluded"]) == (1, 19)
    assert report["accuracy"] == {"model": 0, "long": 0, "short": 0, "neutral": 1}


def test_late_settlement_cannot_replace_available_same_day_sample():
    on_time = _outcome(0)
    late = replace(_outcome(0, -0.02), id="late", timestamp=START - timedelta(minutes=1),
                   resolved_at=START + 10 * DAY)
    test = _outcome(3)
    initial = walk_forward_calibration([on_time, test], min_samples=1)
    updated = walk_forward_calibration([late, on_time, test], min_samples=1)
    assert updated["n"] == initial["n"] == 1
    assert updated["brier"] == initial["brier"]
