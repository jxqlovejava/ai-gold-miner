"""账户、风险、决策与事前留档集成测试。"""
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from gold_miner.config import settings
from gold_miner.decision.attribution import (
    contributions,
    price_components,
    record_scan,
    scan_components,
)
from gold_miner.decision.equity import account_equity
from gold_miner.decision.market import constrain_position, horizon_plan, market_state
from gold_miner.decision.risk import RiskManager
from gold_miner.pipeline.analysis import AnalysisContext, AnalysisPipeline, AnalysisResult
from gold_miner.signals.base import SignalBundle


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "private_data_dir", tmp_path)
    monkeypatch.setattr(settings, "demo_mode", False)


def _account(grams=2):
    return {"positions": {"gold_jd": {"grams": grams, "avg_cost": 100}},
            "limits": {"total_funds": 1000},
            "equity": {"initial_cash": 1000, "initial_grams": 0, "start_date": "2026-01-01"}}


def _journal(root, *rows):
    (root / "operations.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_account_units_cash_flow_and_attribution(tmp_path):
    _journal(tmp_path,
             dict(date="2026-01-01", action="buy", grams=5, price=100),
             dict(date="2026-01-02", action="deposit", price=120, amount=1100),
             dict(date="2026-01-03", action="sell", grams=3, price=90, fee=2, grams_after=2))
    (tmp_path / "jd_ms_gold_history.csv").write_text(
        "timestamp,close,source\n2026-01-02,120,jd\n2026-01-02,180,sge_proxy\n2026-01-04,300,jd\n")
    report = account_equity(_account(), 80, as_of=date(2026, 1, 3))
    assert report["complete"] and report["peak_equity"] == 2200
    assert report["equity"] == 2028
    assert report["return_pct"] == pytest.approx(0.014)
    assert report["drawdown_pct"] == pytest.approx(172 / 2200)
    assert report["total_pnl"] == report["realized_pnl"] + report["unrealized_change"] - report["fees"] == -72


def test_incomplete_balance_never_silently_verifies(tmp_path):
    _journal(tmp_path, dict(date="2026-01-01", action="buy", grams=1, price=100, grams_after=9),
             dict(date="2026-01-02", action="sell", grams=1, price=110, grams_after=2, fee=1))
    assert not account_equity(_account(), 90)["curve"]
    account = _account()
    del account["equity"]
    report = account_equity(account, 90, as_of=date(2026, 1, 3))
    assert report["curve"] and not report["complete"]
    assert any("断档" in message for message in report["warnings"])
    (tmp_path / "operations.jsonl").write_text("bad row")
    assert not account_equity(account, 90)["curve"]


def test_drawdown_at_limit_blocks_only_new_risk():
    manager = RiskManager(max_drawdown_pct=0.15)
    for action in ("add", "reduce", "stop"):
        decision = dict(action=action, direction="long" if action == "add" else "neutral", position_pct=0.2)
        checked = manager.check(decision, 0.3, 850, 1000)
        result = manager.apply_risk_controls(decision, checked)
        assert result["position_pct"] == (0 if action == "add" else 0.2)


def test_pipeline_stops_survive_incomplete_account_and_bank_mark():
    pipeline = AnalysisPipeline()
    account = _account()
    result = AnalysisResult(portfolio=account, current_price=105, minsheng_accumulation_price=90,
                            bundle=SignalBundle(composite_score=0.6, confidence=0.8),
                            decision=dict(direction="long", position_pct=0.1))
    pipeline._step_risk_check(AnalysisContext(), result)
    assert result.final_decision["drawdown_blocked"]
    assert result.final_decision["action"] == "hold"
    account["positions"]["gold_jd"]["hard_stop"] = 95
    pipeline._step_risk_check(AnalysisContext(), result)
    final = constrain_position(result.final_decision, account, {"add_blockers": ["事件"]})
    assert (final["action"], final["target_gold_pct"], final["delta_grams"]) == ("stop", 0, -2)


def test_regime_future_invariance_and_core_protection():
    gold = pd.DataFrame({"timestamp": pd.date_range("2025-01-01", periods=65), "close": range(100, 165)})
    asof = gold.timestamp[60]
    state = market_state(gold, pd.DataFrame(), asof)
    assert state.name == "上行趋势"
    gold.loc[61:, "close"] = 5
    assert state == market_state(gold, pd.DataFrame(), asof)
    assert sum(vars(state.weights).values()) == pytest.approx(1)
    plan = horizon_plan(SignalBundle(dim_scores={"event": -1, "technical": 0.7}), {"state": "bull"}, state)
    assert plan["medium"] == "看多" and plan["short"] == "看空"
    account = _account()
    account["positions"]["gold_jd"]["split"] = {"core": 1.5, "tactical": 0.5}
    for action in ("reduce", "add"):
        state = dict(action=action, action_cn="减仓", position_pct=0.5, current_gold_pct=0.2,
                     grams=2, current_price=100, total_funds=1000, near_secondary_stop=False,
                     near_hard_stop=False, reason="测试", signal_type="强信号", direction="neutral")
        final = constrain_position(dict(state, position_state=state), account, plan)
        assert final["delta_grams"] == (-0.5 if action == "reduce" else 0)


def test_quote_sync_and_history(tmp_path):
    at = datetime(2026, 1, 5, 11)
    result = AnalysisResult(observed_at=at, current_price=705, minsheng_accumulation_price=708,
                            intl_price=3100, usd_cny=7, final_decision={"target_gold_pct": 0.3, "action": "add"},
                            intraday_data={"points": [{"date": "2026-01-05", "time": "10:58", "price": 705}]})
    start = scan_components(result)
    assert sum(contributions(start, price_components(3200, 6.95, 720, 721)).values()) == pytest.approx(13)
    record_scan(result)
    result.observed_at += timedelta(minutes=40)
    assert scan_components(result) is None
    record_scan(result)
    assert len(pd.read_csv(tmp_path / "cny_quotes.csv")) == 1
    assert len(pd.read_csv(tmp_path / "decision_history.csv")) == 2


def test_tracker_and_evidence_same_issue_clock(tmp_path, monkeypatch):
    from gold_miner.events.store import EventStore
    from gold_miner.improvement.tracker import PredictionTracker
    from gold_miner.pipeline import analysis

    tracker = PredictionTracker(tmp_path)
    store = EventStore(tmp_path)
    monkeypatch.setattr(analysis, "PredictionTracker", lambda: tracker)
    monkeypatch.setattr(analysis, "EventStore", lambda: store)
    pipeline = AnalysisPipeline()
    result = AnalysisResult(current_price=725.67, observed_at=datetime(2026, 1, 5, 15, 29),
                            bundle=SignalBundle(dim_scores={"technical": 0.0, "event": 0.4}))
    pipeline._auto_track(result)
    pid = pipeline._record_events(result)
    forecast = tracker.records[0]
    state = store.replay(pid)
    assert forecast.id == pid and forecast.timestamp == state.created_at == result.observed_at
    assert forecast.current_price == state.current_price
    assert forecast.due_at == state.created_at + timedelta(days=state.horizon_days)
    assert forecast.dimension_scores == {"technical": 0.0, "event": 0.4}


def test_missing_premium_is_not_flat(monkeypatch):
    from gold_miner.data.accumulation_gold import _OZ_TO_GRAM, AccumulationGoldFetcher

    feed = AccumulationGoldFetcher()
    monkeypatch.setattr(feed, "fetch_latest", lambda: pd.DataFrame({"close": [700]}))
    monkeypatch.setattr(feed, "_fetch_xau_usd", lambda: 100 * _OZ_TO_GRAM)
    assert feed.fetch_premium(7)["premium_pct"] == 0
    assert feed.fetch_premium(float("nan"))["premium_pct"] is None
    monkeypatch.setattr(feed, "_fetch_xau_usd", lambda: None)
    assert feed.fetch_premium(7)["premium_pct"] is None


def test_real_rates_are_lagged_and_monthly_values_are_not_daily():
    days = pd.date_range("2026-01-01", periods=80)
    values = pd.Series([0.01 if i % 3 else -0.01 for i in range(80)])
    gold = pd.DataFrame({"timestamp": days, "close": 100 * (1 + values).cumprod()})
    rates = pd.DataFrame({"timestamp": days, "value": values.shift(-2).fillna(0).cumsum()})
    baseline = market_state(gold, rates, days[-1])
    assert baseline.rate_corr == pytest.approx(1)
    rates.loc[78:, "value"] = 1000
    assert baseline == market_state(gold, rates, days[-1])
    assert market_state(gold, rates.iloc[::30], days[-1]).rate_corr is None


def test_blocked_ladder_shows_reason_and_hides_buy_orders(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    account = _account()
    account["long_term"] = {"low_buy_bands": [{"price": 110, "grams": 2}]}
    result = AnalysisResult(portfolio=account, current_price=100, final_decision={"action": "stop"})
    AnalysisPipeline()._inject_low_buy_ladder(result)
    output = capsys.readouterr().out
    assert "禁用（最终风控或减仓约束）" in output
    assert "建议档" not in output
    assert result.r037_action is None


def test_scan_from_debate_through_private_journals(tmp_path, monkeypatch):
    from gold_miner.data.jd_accumulation_gold import JdAccumulationGoldFetcher
    from gold_miner.events.store import EventStore
    from gold_miner.improvement.tracker import PredictionTracker

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "enable_auto_tracking", True)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monitor = Mock()
    monitor.evaluate_and_close.return_value = [(SimpleNamespace(name="测试监控"), "到达阈值")]
    monkeypatch.setattr("gold_miner.advisor.monitor_evaluator.MonitorEvaluator", lambda: monitor)
    info = Mock()
    monkeypatch.setattr("gold_miner.pipeline.analysis.logger.info", info)
    monkeypatch.setattr(JdAccumulationGoldFetcher, "fetch", lambda *a, **kw: pd.DataFrame())
    pipeline = AnalysisPipeline()

    def prepare(ctx, result):
        result.gold_df = pd.DataFrame({"timestamp": [datetime.now()], "close": [105.0]})
        result.current_price = 105
        result.minsheng_accumulation_price = 90
        result.portfolio = _account()
        result.portfolio["positions"]["gold_jd"].update(hard_stop=95, sell_fee_pct=0.4)
        result.bundle = SignalBundle(composite_score=0.6, confidence=0.8, dim_scores={"event": 0.6})

    monkeypatch.setattr(pipeline, "_step_prepare", prepare)
    monkeypatch.setattr(pipeline, "_step_generate_signals", lambda *_: None)
    monkeypatch.setattr(pipeline, "_step_source_truth", lambda *_: None)
    result = pipeline.run(AnalysisContext(skip_dashboard=True, skip_notification=True, skip_alerts=True))
    assert result.bull_opinion and result.bear_opinion and result.doctrine_result
    assert result.scenario_plan["monitors_triggered"] == 1
    assert any("测试监控，到达阈值" in str(call) for call in info.call_args_list)
    assert result.final_decision["action"] == "stop"
    assert result.final_decision["position_pct"] == 1
    assert result.final_decision["delta_grams"] == -2
    assert result.profile_match["gold_value"] == 180
    assert pd.read_csv(tmp_path / "decision_history.csv").target_gold_pct.tolist() == [0]
    assert json.loads((tmp_path / "rule_scans.jsonl").read_text())["checked"]
    assert PredictionTracker(tmp_path).load_all()[0].id == result.prediction_id
    assert EventStore(tmp_path).replay(result.prediction_id).current_price == 105
