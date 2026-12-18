"""人民币黄金的市场状态、分周期约束和报价归因。仅消费传入时点可见的数据。"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime

import pandas as pd

from gold_miner.signals.base import DimensionWeights, SignalBundle


@dataclass(frozen=True)
class MarketState:
    name: str = "样本不足"
    rate_corr: float | None = None
    weights: DimensionWeights = field(default_factory=DimensionWeights)


def _history(frame: pd.DataFrame, column: str, asof: datetime) -> pd.Series:
    if not {"timestamp", column}.issubset(frame.columns):
        return pd.Series(dtype=float)
    times = pd.to_datetime(frame["timestamp"], errors="coerce")
    if times.dt.tz is not None:
        times = times.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    values = pd.to_numeric(frame[column], errors="coerce")
    series = pd.Series(values.to_numpy(), index=times)
    series = series.loc[series.index <= asof].dropna().sort_index()
    return series.groupby(series.index.normalize()).last().replace(
        [math.inf, -math.inf], float("nan")
    ).dropna()


def market_state(gold: pd.DataFrame, rates: pd.DataFrame, asof: datetime) -> MarketState:
    """以60日为慢窗口，20日为快窗口。调权幅度有限，数据不足保持原权重。"""
    prices = _history(gold, "close", asof).tail(61)
    if len(prices) < 61 or (prices <= 0).any() or (asof - prices.index[-1]).days > 5:
        return MarketState()
    changes = prices.pct_change().dropna()
    sigma = changes.std()
    fast = changes.tail(20)
    trend = prices.iloc[-1] / prices.iloc[-21] - 1
    weights = asdict(DimensionWeights())
    if fast.std() > 1.4 * sigma and sigma > 0:
        name = "高波动"
        weights["anomaly"] *= 1.25
        weights["sentiment"] *= 0.8
    elif abs(trend) > max(0.01, sigma * math.sqrt(20)):
        name = "上行趋势" if trend > 0 else "下行趋势"
        weights["technical"] *= 1.2
        weights["smart_money"] *= 1.1
    else:
        name = "震荡"
        weights["technical"] *= 0.85

    # FRED 日线按上海时间保守滞后两日，休市日仅向前取最近可用值。
    yields = _history(rates, "value", asof)
    corr = None
    if not yields.empty:
        yields.index += pd.Timedelta(days=2)
        aligned = yields.reindex(prices.index, method="ffill", tolerance=pd.Timedelta(days=5))
        pair = pd.concat([changes, aligned.diff()], axis=1).dropna()
        if len(pair) >= 40 and (pair.std() > 1e-10).all() and pair.index[-1] == prices.index[-1]:
            corr = float(pair.iloc[:, 0].corr(pair.iloc[:, 1]))
            # 传统负相关减弱时只降低宏观权重，不反转方向。
            weights["fundamental"] *= 0.8 + 0.2 * min(1.0, max(0.0, -corr / 0.4))
    total = sum(weights.values())
    return MarketState(name, corr, DimensionWeights(**{k: v / total for k, v in weights.items()}))


def horizon_plan(bundle: SignalBundle, gate: dict, state: MarketState) -> dict:
    """长期仅看结构和长期均线。事件和分时只用于短线执行。"""
    def mean(keys: tuple[str, ...]) -> float | None:
        values = [bundle.dim_scores[k] for k in keys if k in bundle.dim_scores]
        return sum(values) / len(values) if values else None

    def view(score: float | None) -> str:
        if score is None:
            return "数据不足"
        return "看多" if score >= 0.15 else "看空" if score <= -0.15 else "观望"

    gate_state = gate.get("state", "")
    core = {"bull": "允许评估配置", "bear": "暂停扩大配置"}.get(gate_state, "等待趋势确认")
    medium = mean(("fundamental", "smart_money", "technical"))
    short = mean(("event", "news", "sentiment", "anomaly", "polymarket"))
    reasons = []
    if gate_state == "bear":
        reasons.append("长期均线空头排列")
    if state.name == "高波动" or (medium is not None and medium <= -0.15):
        reasons.append("高波动或中期偏空")
    if short is not None and short <= -0.3:
        reasons.append("短线执行风险")
    return {
        "core": core, "medium": view(medium), "short": view(short),
        "medium_score": medium, "short_score": short,
        "add_blockers": reasons,
    }


def constrain_position(decision: dict, portfolio: dict, plan: dict) -> dict:
    """同步最终建议的动作、分母和克数，保护风险退出及已明确划分的核心仓。"""
    state = dict(decision.get("position_state") or {})
    if not state:
        return decision
    action = decision["action"]
    current = state["current_gold_pct"]
    grams = state["grams"]
    fraction = max(0.0, float(decision["position_pct"]))
    reason = state["reason"]
    if action in ("add", "reduce") and fraction != state["position_pct"]:
        reason = decision.get("doctrine_override") or decision.get("risk_override") or "经风控调整仓位"
    if action in ("hold", "stand_aside") and action != state["action"]:
        state.update(action_cn=decision["action_cn"], direction=decision["direction"], signal_type="无信号")
        reason = decision.get("risk_override") or decision.get("reason") or reason
    if action == "add":
        reasons = plan.get("add_blockers", [])
        if reasons:
            fraction = 0.0
            reason = "暂停加仓，" + "、".join(reasons)
        elif fraction == 0:
            reason = decision.get("doctrine_override") or decision.get("risk_override") or "风控暂停加仓"
    elif action == "reduce" and not state["near_secondary_stop"] and not state["near_hard_stop"]:
        split = portfolio.get("positions", {}).get("gold_jd", {}).get("split") or {}
        if grams and "core" in split:
            available = max(0, grams - float(split["core"]))
            if "tactical" in split:
                available = min(available, max(0, float(split["tactical"])))
            if fraction * grams > available:
                fraction = available / grams
                reason = "普通波段减仓以机动仓为限"
    if fraction == 0 and action in ("add", "reduce"):
        action = "hold" if grams else "stand_aside"
        state.update(action_cn="持有" if grams else "观望", direction="long" if grams else "neutral",
                     signal_type="弱信号")
    target, delta = current, 0.0
    if action == "add":
        target += fraction
        delta = fraction * state["total_funds"] / state["current_price"]
    elif action in ("stop", "reduce"):
        target *= 1 - fraction
        delta = -grams * fraction
    state.update(action=action, position_pct=round(fraction, 4), target_gold_pct=round(target, 4),
                 delta_grams=round(delta, 4), reason=reason)
    keys = ("action", "action_cn", "direction", "signal_type", "position_pct", "target_gold_pct", "delta_grams")
    return {**decision, **{key: state[key] for key in keys}, "position_state": state, "reason": reason}
