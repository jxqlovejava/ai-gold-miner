"""预测追踪器 — 记录信号预测并结算实际结果.

模式: 每次 scan 后自动保存 PredictionRecord (JSONL)，
按预测时固定的期限匹配历史行情，支持手工结算。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from math import isfinite
from pathlib import Path
from typing import Any

from loguru import logger

from gold_miner.improvement.settlement import (
    DEFAULT_HORIZON_HOURS,
    due_quote,
    local_time,
    price_points,
)
from gold_miner.storage import get_store

# Directional correctness: any positive / negative move counts (matches EventStore resolver).
_DIRECTIONAL_THRESHOLD = 0.0
# Neutral / hold: treat as correct when price stays within this band.
_NEUTRAL_BAND = 0.015

_BULLISH_ALIASES = frozenset({
    "long", "buy", "bullish", "做多", "看多", "买入", "多",
})
_BEARISH_ALIASES = frozenset({
    "short", "sell", "bearish", "做空", "看空", "卖出", "空",
})
_NEUTRAL_ALIASES = frozenset({
    "neutral", "hold", "flat", "观望", "中性", "持有", "空仓",
})

# Fixture prices often used in unit tests — excluded from accuracy_ex_test.
_TEST_PRICES = frozenset({1000.0, 2000.0})


def _json_safe(obj: Any) -> Any:
    """Recursively coerce values to JSON-serializable Python builtins."""
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, bool):
        return bool(obj)
    if isinstance(obj, int) and not isinstance(obj, bool):
        return int(obj)
    if isinstance(obj, float):
        return float(obj)
    if obj is None or isinstance(obj, str):
        return obj
    # numpy.bool_ / numpy.floating etc.
    if hasattr(obj, "item") and callable(obj.item):
        try:
            return _json_safe(obj.item())
        except Exception:
            pass
    return str(obj)


def normalize_direction(direction: str) -> str:
    """Normalize direction labels to long | short | neutral."""
    key = (direction or "").strip().lower()
    if key in _BULLISH_ALIASES:
        return "long"
    if key in _BEARISH_ALIASES:
        return "short"
    if key in _NEUTRAL_ALIASES:
        return "neutral"
    # Unknown → neutral (safe default for accuracy stats).
    return "neutral"


def determine_correctness(direction: str, actual_return: float) -> bool:
    """Judge whether a prediction direction was correct given realized return."""
    side = normalize_direction(direction)
    if side == "long":
        return actual_return > _DIRECTIONAL_THRESHOLD
    if side == "short":
        return actual_return < -_DIRECTIONAL_THRESHOLD
    return abs(actual_return) < _NEUTRAL_BAND


# 方向预测阈值 (2026-08-26): |composite_score| ≥ 阈值 且 置信度 ≥ 阈值 才押方向。
# 旧机制按持仓 action 映射 (hold→neutral) 抹平方向 → 预测 93% neutral。
# 历史重演验证: score≥0.15 组上涨率 80% vs always-long 基准 63% (+17pp)。
_DIRECTION_SCORE_THRESHOLD = 0.15
_DIRECTION_CONF_THRESHOLD = 0.5


def predict_direction(composite_score: float, confidence: float) -> str:
    """综合评分 + 置信度 → 预测方向 (long/short/neutral).

    评分显著偏多 → long, 显著偏空 → short, 否则 neutral (弱信号不押方向)。
    取代「按持仓 action 映射方向」的旧机制 (2026-08-26)。
    """
    score = float(composite_score or 0)
    conf = float(confidence or 0)
    if conf >= _DIRECTION_CONF_THRESHOLD and score >= _DIRECTION_SCORE_THRESHOLD:
        return "long"
    if conf >= _DIRECTION_CONF_THRESHOLD and score <= -_DIRECTION_SCORE_THRESHOLD:
        return "short"
    return "neutral"


@dataclass
class PredictionRecord:
    """单条预测记录."""

    id: str
    timestamp: datetime
    current_price: float
    signals: list[dict[str, Any]]
    composite_score: float
    confidence: float
    direction: str
    position_pct: float
    dimension_scores: dict[str, float] = field(default_factory=dict)
    actual_price: float | None = None
    resolved_at: datetime | None = None
    actual_return: float | None = None
    was_correct: bool | None = None
    invalidated: bool = False
    invalidation_reason: str = ""
    calibrated_confidence: float | None = None  # 历史命中率校准后的置信度 (2026-08-26)

    horizon_hours: float = DEFAULT_HORIZON_HOURS
    observed_at: datetime | None = None

    @property
    def due_at(self) -> datetime:
        return self.timestamp + timedelta(hours=self.horizon_hours)


class PredictionTracker:
    """预测追踪器 — JSONL 持久化，与 TradeJournal 模式一致."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = data_dir  # 保留参数用于兼容，但实际使用存储层
        self._store = get_store(private_data_dir=data_dir)
        self.records: list[PredictionRecord] = []
        self._load()

    def _load(self) -> None:
        raw_records = self._store.load_predictions()
        for data in raw_records:
            try:
                data["timestamp"] = datetime.fromisoformat(data["timestamp"])
                if data.get("resolved_at"):
                    data["resolved_at"] = datetime.fromisoformat(data["resolved_at"])
                if data.get("observed_at"):
                    data["observed_at"] = datetime.fromisoformat(data["observed_at"])
                self.records.append(PredictionRecord(**data))
            except (KeyError, ValueError):
                continue

    def record_prediction(self, record: PredictionRecord) -> None:
        record.direction = normalize_direction(record.direction)
        from gold_miner.improvement.calibration import historical_confidence

        if not isfinite(record.horizon_hours) or record.horizon_hours <= 0:
            raise ValueError("预测期限必须为正数")
        record.calibrated_confidence = historical_confidence(self.records, record)
        self.records.append(record)
        self._append(record)
        logger.info(
            f"预测已记录 (id: {record.id}, 方向: {record.direction}, "
            f"置信度: {record.confidence:.0%} → 校准 {record.calibrated_confidence:.0%}, "
            f"仓位: {record.position_pct:.0%})"
        )

    def _append(self, record: PredictionRecord) -> None:
        data = asdict(record)
        data["timestamp"] = record.timestamp.isoformat()
        if record.resolved_at:
            data["resolved_at"] = record.resolved_at.isoformat()
        self._store.append_prediction(_json_safe(data))

    def resolve_prediction(
        self, prediction_id: str, actual_price: float
    ) -> PredictionRecord | None:
        """用实际价格结算预测，计算正确性和收益率."""
        for record in self.records:
            if record.id == prediction_id and record.actual_price is None and not record.invalidated:
                return self._settle(record, actual_price, rewrite=True)
        return None

    def _settle(
        self,
        record: PredictionRecord,
        actual_price: float,
        *,
        rewrite: bool = True,
        observed_at: datetime | None = None,
        resolved_at: datetime | None = None,
    ) -> PredictionRecord:
        """Settle a single unresolved record in place."""
        if not all(isfinite(p) and p > 0 for p in (record.current_price, actual_price)):
            raise ValueError("起始价和结算价必须为正数")
        record.actual_price = actual_price
        record.observed_at = observed_at
        record.resolved_at = resolved_at or datetime.now()
        record.actual_return = (actual_price - record.current_price) / record.current_price
        record.was_correct = determine_correctness(
            record.direction, record.actual_return
        )
        if rewrite:
            self._rewrite()
        return record

    def auto_resolve_stale(
        self,
        current_price: float | None = None,
        min_age_hours: float | None = None,
        horizons_hours: list[float] | None = None,
        *,
        gold_df: Any = None,
        price_history: Any = None,
        now: datetime | None = None,
    ) -> list[PredictionRecord]:
        """以记录自己的期限为准。仅显式使用旧年龄参数时兼容单价调用。"""
        now = local_time(now or datetime.now())
        if gold_df is not None:
            price_history = gold_df
        points = price_points(price_history, now)
        legacy = price_history is None and (min_age_hours is not None or horizons_hours)
        newly_resolved = []
        for record in self.records:
            if record.actual_price is not None or record.invalidated:
                continue
            if not isfinite(record.current_price) or record.current_price <= 0:
                continue
            due = local_time(record.due_at)
            if now < due:
                continue
            quote = due_quote(points, due)
            if quote:
                observed_at, price = quote
            elif legacy and current_price and isfinite(current_price) and current_price > 0:
                age = now - local_time(record.timestamp)
                if age < timedelta(hours=min(horizons_hours or [min_age_hours or 0])):
                    continue
                # 单价兼容调用也不得跨过到期窗口。旧调用的年龄以秒为精度。
                at = max(due, now.replace(microsecond=0))
                if due_quote([(at, current_price)], due) is None:
                    continue
                observed_at, price = at, current_price
            else:
                continue
            self._settle(record, price, rewrite=False, observed_at=observed_at, resolved_at=now)
            newly_resolved.append(record)

        if newly_resolved:
            self._rewrite()
            logger.info(f"自动结算 {len(newly_resolved)} 条到期预测")
        return newly_resolved

    def invalidate_prediction(
        self, prediction_id: str, reason: str = ""
    ) -> PredictionRecord | None:
        """将预测标记为无效，不再参与准确率统计."""
        for record in self.records:
            if record.id == prediction_id and not record.invalidated:
                record.invalidated = True
                record.invalidation_reason = reason
                self._rewrite()
                return record
        return None

    def _rewrite(self) -> None:
        records_data = []
        for record in self.records:
            data = asdict(record)
            data["timestamp"] = record.timestamp.isoformat()
            if record.resolved_at:
                data["resolved_at"] = record.resolved_at.isoformat()
            # 确保 JSON 可序列化（numpy.bool_ / 嵌套异常类型）
            data = _json_safe(data)
            records_data.append(data)
        self._store.save_predictions(records_data)

    def load_all(self) -> list[PredictionRecord]:
        return list(self.records)

    def list_unresolved(self) -> list[PredictionRecord]:
        return [r for r in self.records if r.actual_price is None]

    def list_resolved(self) -> list[PredictionRecord]:
        return [r for r in self.records if r.actual_price is not None]

    def stats(self) -> dict[str, Any]:
        total = len(self.records)
        resolved = [r for r in self.list_resolved() if not r.invalidated]
        unresolved = [r for r in self.list_unresolved() if not r.invalidated]
        correct = sum(1 for r in resolved if r.was_correct)

        # Optional: accuracy excluding common unit-test fixtures.
        ex_test = [
            r for r in resolved
            if not r.invalidated
            and r.current_price not in _TEST_PRICES
            and not str(r.id).startswith("r")
        ]
        correct_ex = sum(1 for r in ex_test if r.was_correct)
        accuracy_ex_test = correct_ex / len(ex_test) if ex_test else 0.0

        return {
            "total": total,
            "resolved": len(resolved),
            "unresolved": len(unresolved),
            "correct": correct,
            "accuracy": correct / len(resolved) if resolved else 0.0,
            "accuracy_ex_test": accuracy_ex_test,
            "resolved_ex_test": len(ex_test),
        }

    def recent(self, n: int = 10) -> list[PredictionRecord]:
        return sorted(self.records, key=lambda r: local_time(r.timestamp), reverse=True)[:n]
