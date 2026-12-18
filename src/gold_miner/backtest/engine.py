"""历史回测。目标仓位在成交前确定，五组合共用同一成交和估值口径。"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from typing import Any

import pandas as pd

from gold_miner.signals.base import SignalBundle

WARMUP = 50


def local_times(times: pd.Series) -> pd.Series:
    """无时区按北京时间解释，带偏移的快照先换算再按交易日对齐。"""
    def local(value: Any) -> pd.Timestamp:
        ts = pd.Timestamp(value)
        if ts.tzinfo is not None:
            return ts.tz_convert("Asia/Shanghai").tz_localize(None)
        return ts

    return pd.to_datetime(times.map(local))


@dataclass
class BacktestResult:
    total_return: float = 0.0
    annual_return: float = 0.0
    sharpe_ratio: float = 0.0
    max_drawdown: float = 0.0
    win_rate: float = 0.0
    total_trades: int = 0
    profit_factor: float = 0.0
    equity_curve: list[tuple[datetime, float]] = field(default_factory=list)
    trades: list[dict[str, Any]] = field(default_factory=list)
    total_fees: float = 0.0
    turnover: float = 0.0
    sortino_ratio: float | None = None
    calmar_ratio: float | None = None
    underwater_days: int = 0
    recovered: bool = True


class BacktestEngine:
    def __init__(
        self,
        initial_capital: float = 100_000.0,
        commission_pct: float = 0.001,
        slippage_pct: float = 0.0005,
    ) -> None:
        if not isfinite(initial_capital) or initial_capital <= 0:
            raise ValueError("初始资金必须为有限正数")
        if not 0 <= commission_pct < 1 or not 0 <= slippage_pct < 1:
            raise ValueError("卖出费率和滑点必须在 [0, 1) 区间")
        self.initial_capital = initial_capital
        self.commission_pct = commission_pct
        self.slippage_pct = slippage_pct

    @staticmethod
    def _prices(df: pd.DataFrame) -> pd.DataFrame:
        df = df.copy()
        df["timestamp"] = local_times(df["timestamp"])
        df["close"] = pd.to_numeric(df["close"])
        if df["timestamp"].isna().any() or df["timestamp"].duplicated().any():
            raise ValueError("价格时间戳缺失或重复")
        if not (df["close"].gt(0) & df["close"].lt(float("inf"))).all():
            raise ValueError("收盘价必须为有限正数")
        return df.sort_values("timestamp").reset_index(drop=True)

    @staticmethod
    def _signals(
        prices: pd.DataFrame, signal_fn: Callable[[pd.DataFrame], SignalBundle],
    ) -> Iterable[float | None]:
        invested = False
        for i in range(WARMUP, len(prices)):
            score = signal_fn(prices.iloc[:i]).composite_score
            if score > 0.3 and not invested:
                invested = True
                yield min(score * 0.8, 0.8)
            elif score < -0.3 and invested:
                invested = False
                yield 0.0
            else:
                yield None

    def run(
        self,
        price_df: pd.DataFrame,
        signal_fn: Callable[[pd.DataFrame], SignalBundle],
    ) -> BacktestResult:
        prices = self._prices(price_df)
        if len(prices) <= WARMUP:
            return BacktestResult()
        return self._simulate(prices, WARMUP, self._signals(prices, signal_fn))

    def compare(
        self,
        price_df: pd.DataFrame,
        signal_fn: Callable[[pd.DataFrame], SignalBundle] | None = None,
        *,
        decisions: pd.DataFrame | None = None,
    ) -> dict[str, BacktestResult]:
        """日线对照。快照模式从首个可成交日开始，无新快照不调仓。"""
        prices = self._prices(price_df)
        dates = prices["timestamp"].dt.normalize()
        if dates.duplicated().any():
            raise ValueError("五组合对照每天仅支持一根日线")
        if decisions is not None:
            history = decisions[["timestamp", "target_gold_pct"]].copy()
            history["timestamp"] = local_times(history["timestamp"])
            targets = pd.to_numeric(history["target_gold_pct"])
            if history["timestamp"].isna().any() or not targets.between(0, 1).all():
                raise ValueError("决策时间不能为空，target_gold_pct 必须在 [0, 1] 区间")
            history["target_gold_pct"] = targets
            if history.groupby("timestamp")["target_gold_pct"].nunique().gt(1).any():
                raise ValueError("同一时间出现冲突目标仓位")
            history = history.sort_values("timestamp", kind="stable")
            # 同日收盘价未知。周末/节假日多次决策只取下个交易日前最后一条。
            idx = history["timestamp"].searchsorted(dates, side="left") - 1
            orders = {
                i: float(history["target_gold_pct"].iloc[j])
                for i, j in enumerate(idx)
                if i > 0 and j >= 0 and (i == 1 or j != idx[i - 1])
            }
            if not orders:
                raise ValueError("区间内无可在下一交易日执行的事前决策")
            start = min(orders)
            system: Iterable[float | None] = (orders.get(i) for i in range(start, len(prices)))
        else:
            if signal_fn is None or len(prices) <= WARMUP:
                raise ValueError(f"代理策略需要信号函数及至少 {WARMUP + 1} 根日线")
            start = WARMUP
            system = self._signals(prices, signal_fn)

        n = len(prices) - start
        close = prices["close"]
        trend = close > close.rolling(20, min_periods=1).mean()
        risk = (0.5 if rising else 0.0 for rising in trend.iloc[start - 1:-1])
        # 定投从已有现金分期划拨，单笔金额和期数不依赖未来样本长度。
        return {
            "cash": self._simulate(prices, start, [None] * n),
            "fixed": self._simulate(prices, start, [0.5] * n),
            "dca": self._simulate(prices, start, [None] * n, dca=True),
            "risk": self._simulate(prices, start, risk),
            "system": self._simulate(prices, start, system),
        }

    def _simulate(
        self, prices: pd.DataFrame, start: int, targets: Iterable[float | None],
        *, dca: bool = False,
    ) -> BacktestResult:
        cash = self.initial_capital
        units = avg_cost = 0.0
        curve = [(prices["timestamp"].iloc[start - 1], cash)]
        trades: list[dict[str, Any]] = []
        bars = prices[["timestamp", "close"]].iloc[start:].itertuples(index=False, name=None)
        for offset, ((ts, price), target) in enumerate(zip(bars, targets, strict=True)):
            # 上一交易日收盘后锁定买入金额或卖出克数。成交日跳空不得改变订单方向。
            reference = prices["close"].iloc[start + offset - 1]
            equity = cash + units * reference
            delta = 0.0 if target is None else target * equity - units * reference
            if dca and offset % 20 == 0 and offset < 20 * 10:
                delta = self.initial_capital * 0.05
            if delta > self.initial_capital * 1e-12:
                fill = price * (1 + self.slippage_pct)
                amount = min(cash, delta)
                bought = amount / fill
                avg_cost = (units * avg_cost + amount) / (units + bought)
                units += bought
                cash -= amount
                trades.append({"time": ts, "action": "buy", "price": fill, "size": amount / equity,
                               "units": bought, "amount": amount, "fee": 0.0})

            # 期末卖出沿用普通卖出路径，按滑点后的实际成交额收取单边费用。
            final = start + offset == len(prices) - 1
            if units > 0 and (final or delta < -self.initial_capital * 1e-12):
                sold = units if final or target == 0 else min(units, -delta / reference)
                fill = price * (1 - self.slippage_pct)
                amount = sold * fill
                fee = amount * self.commission_pct
                net = amount - fee
                cash += net
                units -= sold
                trades.append({"time": ts, "action": "sell", "price": fill, "units": sold,
                               "amount": amount, "fee": fee, "pnl": net - sold * avg_cost,
                               "forced": final})
            curve.append((ts, cash + units * price))

        return self._calculate_metrics(curve, trades)

    def _calculate_metrics(
        self,
        equity_curve: list[tuple[datetime, float]],
        trades: list[dict[str, Any]],
    ) -> BacktestResult:
        result = BacktestResult(equity_curve=equity_curve, trades=trades)
        if len(equity_curve) < 2:
            return result

        values = [e[1] for e in equity_curve]
        result.total_return = (values[-1] - values[0]) / values[0]
        result.total_fees = sum(t["fee"] for t in trades)
        result.turnover = sum(t["amount"] for t in trades) / values[0]
        days = (equity_curve[-1][0] - equity_curve[0][0]).days
        if days > 0:
            result.annual_return = (1 + result.total_return) ** (365 / days) - 1

        peak = values[0]
        peak_at = equity_curve[0][0]
        for at, value in equity_curve:
            if value < peak or not result.recovered:
                result.underwater_days = max(result.underwater_days, (at - peak_at).days)
            result.recovered = value >= peak
            if result.recovered:
                peak_at = at
            peak = max(peak, value)
            result.max_drawdown = max(result.max_drawdown, (peak - value) / peak)
        if result.max_drawdown and days > 0:
            result.calmar_ratio = result.annual_return / result.max_drawdown

        closed = [t["pnl"] for t in trades if t["action"] == "sell"]
        result.total_trades = len(closed)
        if closed:
            result.win_rate = sum(pnl > 0 for pnl in closed) / len(closed)
            profits = sum(pnl for pnl in closed if pnl > 0)
            losses = -sum(pnl for pnl in closed if pnl < 0)
            if losses:
                result.profit_factor = profits / losses
            elif profits:
                result.profit_factor = float("inf")

        returns = [(values[i] - values[i - 1]) / values[i - 1] for i in range(1, len(values))]
        if returns:
            mean_ret = sum(returns) / len(returns)
            downside = (sum(min(r, 0) ** 2 for r in returns) / len(returns)) ** 0.5
            if downside > 0:
                result.sortino_ratio = mean_ret / downside * (252 ** 0.5)
            std_ret = (sum((r - mean_ret) ** 2 for r in returns) / len(returns)) ** 0.5
            if std_ret > 0:
                result.sharpe_ratio = mean_ret / std_ret * (252 ** 0.5)

        return result
