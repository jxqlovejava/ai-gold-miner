"""置信度校准 — 用历史预测-结果配对, 把 confidence 校准为经验命中概率.

背景 (2026-08-26): Brier 分解显示系统 confidence 系统性低估 —
平均预测概率 0.645 vs 平均实际命中 0.815 (低估 0.17), Reliability 0.051。
方向级校准 (用历史同方向命中率代替 confidence) 使 Brier 0.1856 → 0.1475。

策略:
  - 按方向 (long/short/neutral) 统计历史已结算命中率;
  - 某方向样本 ≥ MIN_CALIBRATION_SAMPLES 才用命中率校准, 否则保留原始 confidence
    (小样本命中率不可靠, 如 short 历史仅 2 条 0% — 校准会失真);
  - 实盘与样本外评估按同期限、同方向滚动，严格限制结算时间。

注意: neutral 命中率是「|收益|<1.5% 中性带」概率, 反映行情波动而非预测能力;
      calibrated_confidence 用于决策参考, 不代表方向预测力强弱。
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from typing import Any

from gold_miner.improvement.settlement import DEFAULT_HORIZON_HOURS, due_quote, local_time

# 某方向最少已结算样本数 — 低于此阈值不校准 (保留原始 confidence)
MIN_CALIBRATION_SAMPLES = 10
CALIBRATION_WINDOW = 100


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """兼容 dict 或 dataclass 记录对象."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _normalize(direction: str) -> str:
    """long/short/neutral 归一 (lazy import 避免与 tracker 循环依赖)."""
    from gold_miner.improvement.tracker import normalize_direction

    return normalize_direction(direction)


def _is_correct(direction: str, actual_return: float) -> bool:
    """判定是否正确 (与 tracker.determine_correctness 对齐)."""
    from gold_miner.improvement.tracker import determine_correctness

    return determine_correctness(direction, actual_return)


def build_calibration(records: list[Any]) -> dict[str, dict[str, float]]:
    """从预测记录构建方向级校准表.

    Args:
        records: 预测记录 (dict 或 dataclass), 每条含 direction/confidence/
                 actual_price/actual_return/invalidated。

    Returns:
        {direction: {"n": int, "hit_rate": float, "mean_conf": float}}
    """
    bucket: dict[str, list[Any]] = {}
    for r in records:
        if _get(r, "invalidated") or _get(r, "actual_price") is None:
            continue
        if _get(r, "actual_return") is None or not isfinite(_get(r, "actual_return")):
            continue
        d = _normalize(_get(r, "direction") or "")
        bucket.setdefault(d, []).append(r)

    table: dict[str, dict[str, float]] = {}
    for d, grp in bucket.items():
        ok = sum(1 for r in grp if _is_correct(d, _get(r, "actual_return") or 0))
        table[d] = {
            "n": float(len(grp)),
            "hit_rate": round(ok / len(grp), 3) if grp else 0.0,
            "mean_conf": round(
                sum(_get(r, "confidence") or 0 for r in grp) / len(grp), 3
            ) if grp else 0.0,
        }
    return table


def calibrate_confidence(
    direction: str,
    confidence: float,
    table: dict[str, dict[str, float]] | None = None,
    min_samples: int = MIN_CALIBRATION_SAMPLES,
) -> float:
    """方向 + 原始置信度 → 校准后置信度.

    该方向历史已结算样本 ≥ min_samples → 用命中率;
    样本不足 → 保留原始 confidence (小样本命中率不可靠)。
    """
    d = _normalize(direction)
    entry = (table or {}).get(d)
    if entry and entry.get("n", 0) >= min_samples:
        return float(entry["hit_rate"])
    return float(confidence)


@dataclass(frozen=True)
class _Sample:
    issued: datetime
    resolved: datetime
    horizon: float
    direction: str
    confidence: float
    actual_return: float
    hit: bool


def _exclusive_hit(direction: str, actual_return: float) -> bool:
    from gold_miner.improvement.tracker import _NEUTRAL_BAND

    outcome = ("long" if actual_return >= _NEUTRAL_BAND else
               "short" if actual_return <= -_NEUTRAL_BAND else "neutral")
    return direction == outcome


def _samples(records: list[Any]) -> list[_Sample]:
    """旧记录无行情时间时，仅接受结算本身落在到期窗口的记录。"""
    samples = []
    for r in records:
        if _get(r, "invalidated") or not _get(r, "resolved_at"):
            continue
        try:
            issued = local_time(_get(r, "timestamp"))
            resolved = local_time(_get(r, "resolved_at"))
            observed = local_time(_get(r, "observed_at") or resolved)
            horizon = float(_get(r, "horizon_hours", DEFAULT_HORIZON_HOURS))
            price = float(_get(r, "actual_price"))
            ret = float(_get(r, "actual_return"))
            confidence = float(_get(r, "confidence"))
            if not all(map(isfinite, (horizon, price, ret, confidence))):
                continue
            if horizon <= 0 or price <= 0 or not 0 <= confidence <= 1 or observed > resolved:
                continue
            due = issued + timedelta(hours=horizon)
            if not due_quote([(observed, price)], due):
                continue
            direction = _normalize(_get(r, "direction"))
            samples.append(_Sample(
                issued, resolved, horizon, direction, confidence, ret, _exclusive_hit(direction, ret)
            ))
        except (ValueError, TypeError, OverflowError):
            continue
    # 同批结算按发出时间及方向稳定排序，文件顺序不能决定滚动窗口边界。
    # 按结算顺序锁定当时首个可用样本。晚到记录即使发出更早也不能挤掉历史训练样本。
    first: dict[tuple[date, str, float], _Sample] = {}
    for s in sorted(samples, key=lambda s: (s.resolved, s.issued, s.direction)):
        first.setdefault((s.issued.date(), s.direction, s.horizon), s)
    return list(first.values())


def historical_confidence(records: list[Any], record: Any) -> float:
    """实盘只用发出前已结算的同期限、同方向样本。"""
    issued = local_time(_get(record, "timestamp"))
    direction = _normalize(_get(record, "direction"))
    horizon = _get(record, "horizon_hours", DEFAULT_HORIZON_HOURS)
    hits = [
        s.hit for s in _samples(records)
        if s.resolved < issued and s.horizon == horizon and s.direction == direction
    ][-CALIBRATION_WINDOW:]
    if len(hits) < MIN_CALIBRATION_SAMPLES:
        return float(_get(record, "confidence"))
    return sum(hits) / len(hits)


def walk_forward_calibration(
    records: list[Any], *, window: int = CALIBRATION_WINDOW,
    min_samples: int = MIN_CALIBRATION_SAMPLES,
) -> dict[str, Any]:
    """按发出时间逐笔回放。训练窗按结算顺序滚动，预热样本不计入任何对照。

    Brier 比较同一命中事件的原始概率、校准概率、同期限历史命中率与 50%。
    固定方向命中率是另一类基准，不将观望命中等同于预测涨跌。
    """
    if not 1 <= min_samples <= window:
        raise ValueError("需要 1 <= min_samples <= window")
    samples = _samples(records)
    by_side: dict[tuple[float, str], deque[bool]] = defaultdict(lambda: deque(maxlen=window))
    by_horizon: dict[float, deque[bool]] = defaultdict(lambda: deque(maxlen=window))
    losses = dict.fromkeys(("raw", "calibrated", "base_rate", "constant_50"), 0.0)
    hits = dict.fromkeys(("model", "long", "short", "neutral"), 0)
    cursor = n = 0
    for test in sorted(samples, key=lambda s: s.issued):
        while cursor < len(samples) and samples[cursor].resolved < test.issued:
            train = samples[cursor]
            by_side[train.horizon, train.direction].append(train.hit)
            by_horizon[train.horizon].append(train.hit)
            cursor += 1
        history = by_side[test.horizon, test.direction]
        if len(history) < min_samples:
            continue
        n += 1
        base = by_horizon[test.horizon]
        probabilities = {
            "raw": test.confidence, "calibrated": sum(history) / len(history),
            "base_rate": sum(base) / len(base), "constant_50": 0.5,
        }
        for name, probability in probabilities.items():
            losses[name] += (probability - test.hit) ** 2
        hits["model"] += test.hit
        for direction in ("long", "short", "neutral"):
            hits[direction] += _exclusive_hit(direction, test.actual_return)
    return {
        "n": n, "warmup": len(samples) - n, "excluded": len(records) - len(samples),
        "window": window, "min_samples": min_samples,
        "brier": {k: v / n if n else None for k, v in losses.items()},
        "accuracy": {k: v / n if n else None for k, v in hits.items()},
    }
