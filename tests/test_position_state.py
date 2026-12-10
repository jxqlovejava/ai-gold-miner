"""Tests for decision/position_state.py — 持仓感知动作映射."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from gold_miner.decision.position_state import (
    describe_position_action,
    resolve_position_state,
)


def _portfolio(
    grams: float = 50.0,
    avg_cost: float = 900.0,
    hard_stop: float = 630.0,
    secondary_stop: float = 810.0,
    total_funds: float = 200_000.0,
    max_gold_pct: float = 80,
) -> dict:
    return {
        "positions": {
            "gold_jd": {
                "instrument": "积存金",
                "grams": grams,
                "avg_cost": avg_cost,
                "hard_stop": hard_stop,
                "secondary_stop": secondary_stop,
            }
        },
        "limits": {
            "total_funds": total_funds,
            "max_gold_pct": max_gold_pct,
        },
    }


def _decision(
    direction: str = "long",
    position_pct: float = 0.15,
    composite_score: float = 0.5,
    confidence: float = 0.7,
) -> dict:
    return {
        "direction": direction,
        "position_pct": position_pct,
        "composite_score": composite_score,
        "confidence": confidence,
        "bull_confidence": confidence,
        "bear_confidence": 0.2,
    }


class TestResolvePositionState:
    def test_stand_aside_when_no_position_and_weak(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=0),
            current_price=880.0,
            raw_decision=_decision(direction="long", position_pct=0.02, composite_score=0.07),
        )
        assert state["action"] == "stand_aside"
        assert state["action_cn"] == "观望"
        assert state["direction"] == "neutral"
        assert state["position_pct"] == 0.0
        assert state["signal_type"] == "无信号"

    def test_hold_when_has_position_and_weak(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=40),
            current_price=880.0,
            raw_decision=_decision(composite_score=0.07, position_pct=0.1, confidence=0.3),
        )
        assert state["action"] == "hold"
        assert state["action_cn"] == "持有"
        assert state["position_pct"] == 0.0
        assert state["grams"] == 40.0

    def test_add_when_long_edge_and_no_position(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=0),
            current_price=880.0,
            raw_decision=_decision(direction="long", composite_score=0.55, position_pct=0.12),
        )
        assert state["action"] == "add"
        assert state["action_cn"] == "加仓"
        assert state["direction"] == "long"
        assert state["position_pct"] > 0
        assert state["target_gold_pct"] > 0

    def test_hold_when_long_edge_and_already_positioned(self) -> None:
        # 已有较大仓位，空间不足或小幅偏多 → 持有
        pf = _portfolio(grams=150, avg_cost=850.0)  # ~66% at 880
        state = resolve_position_state(
            pf,
            current_price=880.0,
            raw_decision=_decision(direction="long", composite_score=0.4, position_pct=0.1),
        )
        assert state["action"] in ("hold", "add")
        assert state["direction"] == "long"
        if state["action"] == "hold":
            assert state["position_pct"] == 0.0

    def test_reduce_when_short_raw_and_holding_long_only(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=50),
            current_price=880.0,
            raw_decision=_decision(
                direction="short",
                composite_score=-0.6,
                position_pct=0.4,
                confidence=0.8,
            ),
            long_only=True,
        )
        assert state["action"] == "reduce"
        assert state["action_cn"] == "减仓"
        assert state["direction"] == "neutral"
        assert state["position_pct"] > 0
        assert state["target_gold_pct"] < state["current_gold_pct"]

    def test_stand_aside_when_short_and_no_position_long_only(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=0),
            current_price=880.0,
            raw_decision=_decision(direction="short", composite_score=-0.6, position_pct=0.4),
            long_only=True,
        )
        assert state["action"] == "stand_aside"
        assert state["direction"] == "neutral"
        assert state["position_pct"] == 0.0

    def test_stop_at_hard_stop(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=50, hard_stop=850.0, secondary_stop=860.0),
            current_price=840.0,
            raw_decision=_decision(direction="long", composite_score=0.5),
        )
        assert state["action"] == "stop"
        assert state["action_cn"] == "止损离场"
        assert state["near_hard_stop"] is True
        assert state["position_pct"] == 1.0
        assert state["target_gold_pct"] == 0.0

    def test_reduce_at_secondary_stop(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=50, hard_stop=700.0, secondary_stop=860.0),
            current_price=850.0,
            raw_decision=_decision(direction="long", composite_score=0.5),
        )
        assert state["action"] == "reduce"
        assert state["near_secondary_stop"] is True
        assert state["near_hard_stop"] is False
        assert 0 < state["position_pct"] < 1

    def test_unrealized_pnl_pct(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=10, avg_cost=1000.0),
            current_price=900.0,
            raw_decision=_decision(composite_score=0.0, position_pct=0.0),
        )
        assert state["unrealized_pnl_pct"] == -0.1
        assert state["avg_cost"] == 1000.0

    def test_never_direction_short_when_long_only(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=20),
            current_price=880.0,
            raw_decision=_decision(direction="short", composite_score=-0.8, position_pct=0.5),
            long_only=True,
        )
        assert state["direction"] != "short"


class TestR036SameWaveReduceGuard:
    """r036 同波二次破位护栏 (2026-09-04, 9/2 教训): 减仓后 10 日内现价在减仓价下方再破次级止损
    → 不重复减半转 hold; 无元数据/超窗口/重新武装 → 恢复 reduce; 硬止损不受影响."""

    @staticmethod
    def _recent(days_ago: int) -> str:
        return (date.today() - timedelta(days=days_ago)).isoformat()

    def _pf(self, **over) -> dict:
        pf = _portfolio(grams=27.6, avg_cost=900.0, hard_stop=630.0, secondary_stop=810.0)
        pf["positions"]["gold_jd"].update(over)
        return pf

    def test_same_wave_guard_converts_reduce_to_hold(self) -> None:
        """9/2 型: 3 天前在 880 减仓, 现价 850 再破次级止损 810? 否——构造现价 800≤810."""
        state = resolve_position_state(
            self._pf(last_reduce_at=self._recent(3), last_reduce_price=880.0),
            current_price=800.0,  # ≤ secondary_stop 810
            raw_decision=_decision(direction="long", composite_score=0.5),
        )
        assert state["action"] == "hold"
        assert state["position_pct"] == 0.0
        assert "r036" in state["reason"]

    def test_no_metadata_falls_back_to_reduce(self) -> None:
        """无 last_reduce 元数据 → 与旧版一致, 仍减仓."""
        state = resolve_position_state(
            _portfolio(grams=27.6, hard_stop=630.0, secondary_stop=810.0),
            current_price=800.0,
            raw_decision=_decision(direction="long", composite_score=0.5),
        )
        assert state["action"] == "reduce"
        assert "r036" not in state["reason"]

    def test_rearm_above_last_reduce_price_lifts_guard(self) -> None:
        """现价已反弹回减仓价上方(重新武装=新波) → 护栏解除, 恢复 reduce."""
        state = resolve_position_state(
            self._pf(last_reduce_at=self._recent(3), last_reduce_price=790.0),
            current_price=800.0,  # > 790 → 新波
            raw_decision=_decision(direction="long", composite_score=0.5),
        )
        assert state["action"] == "reduce"

    def test_window_expired_lifts_guard(self) -> None:
        """超过 10 自然日 → 不再视为同波, 恢复 reduce."""
        state = resolve_position_state(
            self._pf(last_reduce_at=self._recent(20), last_reduce_price=880.0),
            current_price=800.0,
            raw_decision=_decision(direction="long", composite_score=0.5),
        )
        assert state["action"] == "reduce"

    def test_hard_stop_always_stops_even_in_same_wave(self) -> None:
        """硬止损无条件 stop, 不受 r036 护栏豁免."""
        state = resolve_position_state(
            self._pf(hard_stop=810.0, secondary_stop=850.0,
                     last_reduce_at=self._recent(3), last_reduce_price=900.0),
            current_price=800.0,  # ≤ hard_stop 810
            raw_decision=_decision(direction="long", composite_score=0.5),
        )
        assert state["action"] == "stop"
        assert state["position_pct"] == 1.0


class TestDescribePositionAction:
    """PM 建议可读性改造：三轴分开 + 换算克数 + 不破坏 assemble_report 板块提取."""

    def _text(self, state: dict) -> str:
        return "\n".join(describe_position_action(state))

    def test_reduce_explains_denominator_and_grams(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=48.4344, avg_cost=928.03, secondary_stop=881.63),
            current_price=811.99,
            raw_decision=_decision(direction="short", position_pct=0.5, composite_score=-0.08),
        )
        text = self._text(state)
        assert state["delta_grams"] == pytest.approx(-24.2172, abs=1e-3)
        assert "卖掉现有持仓的 50%" in text
        assert "24.22g" in text
        assert "② 增量方向: 观望" in text
        # 「观望」必须被解释为增量语义，否则又会读成「又减仓又观望」的矛盾
        assert "不撤销上面那个存量动作" in text
        assert "分母是占现有持仓，不是总资产" in text

    def test_add_uses_total_funds_denominator(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=48.4344, avg_cost=928.03, secondary_stop=881.63),
            current_price=940.0,
            raw_decision=_decision(direction="long", position_pct=0.1, composite_score=0.45),
        )
        text = self._text(state)
        assert state["action"] == "add"
        assert "分母是占总资产，不是现有持仓" in text
        assert "② 增量方向: 做多" in text
        assert "观望" not in text

    def test_stop_sells_all_without_rebound_wording(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=48.4344, avg_cost=928.03, hard_stop=649.62),
            current_price=640.0,
            raw_decision=_decision(direction="short", position_pct=0.5, composite_score=-0.6),
        )
        text = self._text(state)
        assert state["action"] == "stop"
        assert "全部清仓离场" in text
        assert "立即全部卖出" in text
        # 硬止损是 block 级：不得给出「趁反弹分批」这类与 r003 冲突的执行建议
        assert "r018 减仓趁反弹" not in text

    def test_no_blank_line_and_no_block_terminators(self) -> None:
        """assemble_report._extract_block 遇空行/以 = 开头的行即截断板块."""
        for price, raw in (
            (811.99, _decision(direction="short", position_pct=0.5, composite_score=-0.08)),
            (640.0, _decision(direction="short", position_pct=0.5, composite_score=-0.6)),
            (940.0, _decision()),
            (880.0, _decision(direction="neutral", position_pct=0.02, composite_score=0.05)),
        ):
            state = resolve_position_state(
                _portfolio(), current_price=price, raw_decision=raw
            )
            for ln in describe_position_action(state):
                assert ln.strip(), f"板块内出现空行会截断提取: {ln!r}"
                assert not ln.strip().startswith("=")
                assert "投资军规" not in ln

    def test_tolerates_missing_optional_keys(self) -> None:
        """老快照/降级路径缺字段时不得抛异常（只降级为简短一行）."""
        assert describe_position_action({})
        assert describe_position_action({"action": "reduce", "action_cn": "减仓"})
        partial = describe_position_action({"action": "reduce", "grams": 10.0})
        assert any("减仓" in ln for ln in partial)

    def test_zero_price_does_not_emit_money(self) -> None:
        state = resolve_position_state(
            _portfolio(grams=0),
            current_price=0.0,
            raw_decision=_decision(direction="neutral", position_pct=0.02, composite_score=0.0),
        )
        text = self._text(state)
        assert "¥nan" not in text
        assert "¥0" not in text or state["action"] in ("hold", "stand_aside")
