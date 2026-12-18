"""AutoResolver — 自动结算到期预测."""
from __future__ import annotations

from datetime import datetime, timedelta
from math import isfinite
from typing import Any

from loguru import logger

from gold_miner.data.jdgold_client import fetch_sge_kline
from gold_miner.events.models import EventType
from gold_miner.events.store import AUTO_SETTLEMENT_DAYS, EventStore
from gold_miner.improvement.settlement import due_quote, local_time, price_points
from gold_miner.improvement.tracker import determine_correctness as _determine_correctness


class AutoResolver:
    """自动结算器.

    规则:
    - auto_resolve + horizon <= 7天: 自动追加 prediction_settled
    - auto_resolve + horizon > 7天: 仅追加 price_observed，待人工确认
    - auto_resolve = false: 跳过
    """

    SHORT_TERM_DAYS = AUTO_SETTLEMENT_DAYS

    def __init__(
        self,
        store: EventStore | None = None,
    ) -> None:
        self.store = store or EventStore()

    def resolve_due(
        self, gold_df: Any = None, *, price_history: Any = None, now: datetime | None = None
    ) -> dict[str, Any]:
        """按到期行情结算。无参数时仅获取 SGE 日线，显式空序列不触发联网。"""
        now = local_time(now or datetime.now())
        pending_ids = self.store.pending_settlement(now)
        result: dict[str, Any] = {
            "auto_settled": [], "awaiting_verification": [], "errors": [], "missing_price": [],
        }
        points = None
        for pid in pending_ids:
            try:
                state = self.store.get_state(pid)
                if state is None or state.created_at is None:
                    continue
                if state.settled or state.invalidated or state.verified or not state.auto_resolve:
                    continue
                due = local_time(state.created_at) + timedelta(days=state.horizon_days)
                if state.observed_price is not None:
                    # 观察已落库时只补结算，沿用原行情和到期窗口。
                    observed = price_points([(state.observed_at, state.observed_price)], now)
                    quote = due_quote(observed, due)
                else:
                    if points is None:
                        history = gold_df if gold_df is not None else price_history
                        points = []  # 行情失败时本批不重试，仍可续结已有观察的预测。
                        if history is None:
                            history = fetch_sge_kline("day")
                        points = price_points(history, now)
                        if points:
                            result["current_price"] = points[-1][1]
                    quote = due_quote(points, due)
                if not quote or not isfinite(state.current_price) or state.current_price <= 0:
                    result["missing_price"].append(pid)
                    continue
                observed_at, price = quote
                if state.observed_price is None:
                    self.store.append(EventType.PRICE_OBSERVED, pid, {
                        "observed_price": price, "observed_at": observed_at.isoformat(),
                        "due_at": due.isoformat(),
                    })
                if state.horizon_days > self.SHORT_TERM_DAYS:
                    result["awaiting_verification"].append(pid)
                    continue

                actual_return = (price - state.current_price) / state.current_price
                self.store.append(EventType.PREDICTION_SETTLED, pid, {
                    "was_correct": _determine_correctness(state.direction, actual_return),
                    "actual_return": actual_return,
                    "settled_by": "auto",
                })
                result["auto_settled"].append(pid)
            except Exception as e:
                logger.error(f"结算预测 {pid[:8]}... 失败: {e}")
                result["errors"].append(str(e))
        return result

    def get_awaiting(self) -> list[dict[str, Any]]:
        """获取待人工确认的预测摘要."""
        pending_ids = self.store.pending_verification()
        result: list[dict[str, Any]] = []
        for pid in pending_ids:
            state = self.store.get_state(pid)
            if state is None:
                continue
            result.append({
                "id": pid,
                "direction": state.direction,
                "horizon_days": state.horizon_days,
                "created_at": state.created_at.isoformat() if state.created_at else "",
                "current_price": state.current_price,
                "observed_price": state.observed_price,
                "source": state.source,
                "composite_score": state.composite_score,
                "evidence_count": len(state.evidence_snapshots),
            })
        return sorted(result, key=lambda x: x["created_at"], reverse=True)
