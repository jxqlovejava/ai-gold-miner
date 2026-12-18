"""文章预测只使用发出时已知的人民币/克行情。"""
from argparse import Namespace
from datetime import datetime, timedelta
from unittest.mock import Mock

import pandas as pd
import pytest

from gold_miner.cli import analysis
from gold_miner.data.spot_gold import SpotGoldFetcher
from gold_miner.events.store import EventStore
from gold_miner.improvement.tracker import PredictionTracker
from gold_miner.intelligence.journal import ArticleJournal


@pytest.fixture
def market(tmp_path, monkeypatch):
    monkeypatch.setattr(analysis, "ArticleJournal", lambda: ArticleJournal(tmp_path))
    monkeypatch.setattr(analysis, "PredictionTracker", lambda: PredictionTracker(tmp_path))
    monkeypatch.setattr(analysis, "EventStore", lambda: EventStore(tmp_path))
    monkeypatch.setattr(analysis.settings, "enable_auto_tracking", True)
    llm = Mock()
    llm.analyze_article.return_value = {
        "sentiment": "bullish", "confidence": 0.7, "horizon_days": 3,
    }
    monkeypatch.setattr(analysis, "LLMClient", lambda: llm)
    fetch = Mock()
    monkeypatch.setattr(SpotGoldFetcher, "fetch", fetch)
    return fetch


def _predict(deep):
    analysis._ingest_and_analyze("黄金上涨，避险需求升温。", deep=deep)
    if not deep:
        journal = analysis.ArticleJournal()
        article = journal.list_all()[0]
        journal.update(article.id, created_at=datetime.now() - timedelta(days=10),
                       source_url="https://example.com/article")
        analysis.run_analyze(Namespace(
            list=False, show=None, update=None, predict=article.id, direction="bullish",
            confidence=0.7, horizon=2, target_pct=None, reasoning=None,
        ))
    return analysis.ArticleJournal().list_all()[0]


@pytest.mark.parametrize("deep", [False, True])
def test_article_price_frozen_in_tracker_and_events(market, deep):
    now = datetime.now()
    market.return_value = pd.DataFrame({
        "timestamp": [now + timedelta(days=1), now - timedelta(hours=1), now - timedelta(days=2)],
        "close": [950, 812.35, 790],
    })
    article = _predict(deep)
    market.assert_called_once()
    tracker = analysis.PredictionTracker()
    prediction, = tracker.load_all()
    state = analysis.EventStore().get_state(article.id)
    assert prediction.id == article.id
    assert now <= prediction.timestamp == state.created_at
    assert prediction.horizon_hours == 24 * state.horizon_days == (72 if deep else 48)
    assert prediction.current_price == state.current_price == 812.35
    assert state.evidence_snapshots[0].spot_gold == 812.35
    settled = tracker.resolve_prediction(article.id, 850)
    assert settled.current_price == 812.35
    assert settled.actual_return == pytest.approx(850 / 812.35 - 1)


def test_today_daily_close_unavailable_before_market_close(market, monkeypatch):
    clock = Mock()
    clock.now.return_value = datetime(2026, 6, 9, 15, 29)
    monkeypatch.setattr(analysis, "datetime", clock)
    market.return_value = pd.DataFrame({
        "timestamp": [datetime(2026, 6, 8), datetime(2026, 6, 9)],
        "close": [812, 845],
    })
    assert analysis._article_start_price() == 812


def test_repeated_forecast_has_independent_settlement_in_both_ledgers(market):
    market.return_value = pd.DataFrame({"timestamp": [datetime.now() - timedelta(days=1)], "close": [812]})
    article = _predict(False)
    analysis.run_analyze(Namespace(
        list=False, show=None, update=None, predict=article.id, direction="bearish",
        confidence=0.7, horizon=3, target_pct=None, reasoning=None,
    ))
    forecasts = analysis.PredictionTracker().load_all()
    assert len({r.id for r in forecasts}) == len(forecasts) == 2
    for prediction, days in zip(forecasts, [2, 3], strict=True):
        state = analysis.EventStore().replay(prediction.id)
        assert state.horizon_days == days
        assert state.created_at + timedelta(days=days) == prediction.due_at


@pytest.mark.parametrize("deep", [False, True])
@pytest.mark.parametrize("case", ["empty", "invalid", "future", "stale", "usd", "wrong_unit", "error"])
def test_missing_start_excluded_even_if_settlement_price_arrives(market, deep, case):
    now = datetime.now()
    history = pd.DataFrame({"timestamp": [now - timedelta(days=1)], "close": [810]})
    if case == "empty":
        history = history.iloc[:0]
    elif case == "invalid":
        history = pd.DataFrame({
            "timestamp": [now] * 5, "close": [0, -1, float("nan"), float("inf"), 3500],
        })
    elif case == "future":
        history["timestamp"] = now + timedelta(days=1)
    elif case == "stale":
        history["timestamp"] = now - timedelta(days=20)
    elif case == "usd":
        history.attrs.update(currency="USD", unit="USD/oz")
    elif case == "wrong_unit":
        history["unit"] = "美元/盎司"
    elif case == "error":
        market.side_effect = RuntimeError("offline")
    market.return_value = history
    article = _predict(deep)
    assert article.status == "excluded_missing_price"
    assert article.forecast_direction == "bullish"
    assert analysis.EventStore().events_for(article.id) == []
    tracker = analysis.PredictionTracker()
    assert tracker.load_all() == []
    assert tracker.resolve_prediction(article.id, 850) is None
