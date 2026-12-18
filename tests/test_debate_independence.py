"""多空独立评分、事件去重与风控联动回归。"""
from __future__ import annotations

import pytest

from gold_miner.decision.agents import BearAgent, BullAgent, PortfolioManager
from gold_miner.decision.risk import RiskManager
from gold_miner.signals.base import Signal, SignalBundle, SignalDirection, SignalStrength
from gold_miner.signals.engine import ScoringEngine


def _signal(name: str, score: float, dimension: str = "event", **metadata: str) -> Signal:
    return Signal(
        name=name,
        dimension=dimension,
        direction=SignalDirection.BULLISH if score > 0 else SignalDirection.BEARISH,
        strength=SignalStrength.MODERATE,
        score=score,
        metadata=metadata,
    )


@pytest.mark.parametrize(("agent", "sign"), [(BullAgent(), 1), (BearAgent(), -1)])
def test_confidence_depends_only_on_own_evidence(agent: BullAgent | BearAgent, sign: int) -> None:
    bundle = SignalBundle()
    assert agent.analyze(bundle).confidence == 0
    bundle.add(_signal("A", sign * 0.2))
    weak = agent.analyze(bundle)
    assert weak.confidence == pytest.approx(0.2)
    assert weak.stance == "neutral"
    bundle.add(_signal("B", -sign * 0.9))
    assert agent.analyze(bundle) == weak
    bundle.add(_signal("C", sign * 0.5))
    assert agent.analyze(bundle).confidence == pytest.approx(0.6)


def test_weak_evidence_cannot_accumulate_without_limit() -> None:
    bundle = SignalBundle(signals=[_signal(str(i), 0.2) for i in range(20)])
    assert BullAgent().analyze(bundle).confidence < 0.5


def test_calendar_and_recency_count_once_in_score_and_arguments() -> None:
    result = _signal("事件结果: CPI", 0.4, event_name="CPI")
    recent = _signal("近期事件: CPI", 0.3, scheduled_at="2026-01-01T12:00:00")
    expected = BullAgent().analyze(SignalBundle(signals=[result]))
    for signals in ([recent, result], [result, recent]):
        assert BullAgent().analyze(SignalBundle(signals=signals)) == expected


def test_event_id_deduplicates_across_dimensions_and_preserves_fund_arguments() -> None:
    flow = _signal("持仓", -0.7, "smart_money", event_id="a", source="cot_report")
    news = _signal("持仓报道", -0.5, "news", event_id="a")
    other = _signal("持仓", -0.3, "smart_money", event_id="b", source="cot_report")
    opinion = BearAgent().analyze(SignalBundle(signals=[news, flow, other]))
    assert opinion.confidence == pytest.approx(0.79)
    assert len(opinion.smart_money_arguments) == 2
    assert opinion.arguments == opinion.smart_money_arguments[:1]


def test_opposite_interpretations_of_one_event_do_not_create_conflict() -> None:
    bull = _signal("事件结果: CPI", 0.8)
    bear = _signal("近期事件: CPI", -0.8)
    for signals in ([bull, bear], [bear, bull]):
        bundle = SignalBundle(signals=signals)
        assert BullAgent().analyze(bundle).confidence == 0
        assert BearAgent().analyze(bundle).confidence == 0
        assert ScoringEngine().score(bundle).confidence == 0
        bundle.add(_signal("CPI", -0.9))
        assert BullAgent().analyze(bundle).confidence == 0
        assert BearAgent().analyze(bundle).confidence == pytest.approx(0.9)


def test_cross_dimension_repeated_event_does_not_increase_pm_confidence():
    event = _signal("CPI", -0.6, "event", event_id="release")
    duplicate = _signal("评论", -0.4, "news", event_id="release")
    score = ScoringEngine().score
    base = score(SignalBundle(signals=[event]))
    replay = score(SignalBundle(signals=[duplicate, event]))
    assert (base.confidence, base.dim_scores) == (replay.confidence, replay.dim_scores)
    assert len(replay.signals) == 2


def test_independent_strong_evidence_triggers_existing_conflict_control() -> None:
    bundle = SignalBundle(
        signals=[_signal("A", 0.8), _signal("B", -0.7)],
        composite_score=0.6,
        confidence=0.8,
    )
    bull = BullAgent().analyze(bundle)
    bear = BearAgent().analyze(bundle)
    decision = PortfolioManager().decide(bull, bear, bundle)
    assert decision["bull_confidence"] == 0.8
    assert decision["bear_confidence"] == 0.7
    assert decision["position_pct"] > 0
    risk = RiskManager()
    checks = risk.check(decision)
    assert [c.name for c in checks if not c.passed] == ["多空冲突"]
    adjusted = risk.apply_risk_controls(decision, checks)
    assert adjusted["position_pct"] == round(decision["position_pct"] * 0.7, 2)


@pytest.mark.parametrize(("score", "passed"), [(0.5, True), (0.504, False)])
def test_conflict_threshold_uses_unrounded_confidence(score: float, passed: bool) -> None:
    bundle = SignalBundle(signals=[_signal("A", score), _signal("B", -score)])
    decision = PortfolioManager().decide(
        BullAgent().analyze(bundle), BearAgent().analyze(bundle), bundle,
    )
    checks = RiskManager().check(decision)
    assert next(c for c in checks if c.name == "多空冲突").passed is passed
