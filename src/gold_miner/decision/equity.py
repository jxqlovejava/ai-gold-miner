"""只读账户回放。金额为元，持仓为克，收益率和回撤为小数比例。"""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from math import isfinite
from pathlib import Path
from typing import Any


def _number(value: Any) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("账本含非有限数值")
    return number


def _day(value: Any) -> date:
    return datetime.fromisoformat(str(value)).date()


@dataclass(frozen=True)
class _Event:
    day: date
    quantity: float
    price: float
    flow: float
    fee: float
    after: float | None
    realized: float | None

    @property
    def cash_delta(self) -> float:
        return self.flow - self.quantity * self.price - self.fee


def _event(row: dict[str, Any]) -> _Event:
    day = _day(row.get("date") or row.get("ts") or row.get("timestamp"))
    action = str(row.get("action") or row.get("type")).strip().lower()
    price = _number(row.get("price") or 0)
    quantity = flow = 0.0
    fee = _number(row.get("fee") or 0)
    if action in ("buy", "sell"):
        grams = _number(row["grams"])
        if grams <= 0 or price <= 0:
            raise ValueError("成交价格和克数须为正数")
        quantity = grams if action == "buy" else -grams
        if row.get("fee") is None:
            if row.get("net") is not None:
                difference = _number(row["net"]) - grams * price
                fee = round(difference if quantity > 0 else -difference, 2)
            else:
                fee = round(grams * price * _number(row.get("fee_pct") or 0) / 100, 2)
    elif action in ("deposit", "withdraw", "withdrawal", "cash_flow"):
        flow = _number(row["amount"])
        if action in ("withdraw", "withdrawal"):
            flow = -abs(flow)
    elif action == "fee":
        fee = _number(row.get("amount", fee))
    else:
        raise ValueError("未知流水类型")
    if fee < 0 or price < 0:
        raise ValueError("手续费或估值价格异常")
    return _Event(
        day, quantity, price, flow, fee,
        _number(row["grams_after"]) if row.get("grams_after") is not None else None,
        _number(row["realized_pnl"]) if row.get("realized_pnl") is not None else None,
    )


def _load_events(path: Path, as_of: date, warnings: list[str]) -> list[_Event]:
    events = []
    if path.exists():
        with path.open(encoding="utf-8-sig") as stream:
            for index, line in enumerate(stream, 1):
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError
                    event = _event(row)
                    if event.day <= as_of:
                        events.append(event)
                        if event.quantity < 0 and all(row.get(k) is None for k in ("fee", "net", "fee_pct")):
                            warnings.append(f"第 {index} 行卖出手续费未知")
                except (KeyError, TypeError, ValueError, OverflowError):
                    warnings.append(f"operations.jsonl 第 {index} 行无效，流水不完整")
    return sorted(events, key=lambda event: event.day)


def _load_prices(path: Path, as_of: date, warnings: list[str]) -> dict[date, float]:
    prices: dict[date, float] = {}
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for index, row in enumerate(csv.DictReader(stream), 2):
                if row.get("source", "jd") != "jd":
                    continue
                try:
                    day = _day(row.get("timestamp") or row.get("date"))
                    price = _number(row["close"])
                    if price <= 0:
                        raise ValueError
                    if day in prices and prices[day] != price:
                        raise ValueError
                    if day <= as_of:
                        prices[day] = price
                except (KeyError, TypeError, ValueError, OverflowError):
                    warnings.append(f"{path.name} 第 {index} 行行情无效，已跳过")
    return prices


def _opening_cost(events: list[_Event], grams: float, cost: float) -> float | None:
    """从当前持仓逆推期初成本。整仓卖出后只能用成交中已记录的净损益还原。"""
    basis = grams * cost
    for event in reversed(events):
        if event.quantity > 0:
            basis -= event.quantity * event.price
        elif event.quantity < 0:
            if event.realized is not None:
                basis += event.cash_delta - event.realized
            elif grams > 0:
                basis -= event.quantity * basis / grams
            else:
                return None
        grams = round(grams - event.quantity, 4)
    return basis / grams if grams > 0 and basis > 0 else None


def _replay(
    events: list[_Event], prices: dict[date, float], start: date,
    cash: float, grams: float, cost: float | None, mark: float,
    warnings: list[str],
) -> dict[str, Any]:
    """按日估值。出入金按当时净值申赎份额，缺少成交时点报价时使用上次估值。"""
    grouped: dict[date, list[_Event]] = defaultdict(list)
    for event in events:
        grouped[event.day].append(event)
    initial = cash + grams * mark
    opening_float = (mark - cost) * grams if cost is not None else None
    units = initial
    peak = 1.0
    max_drawdown = fees = flows = realized = 0.0
    curve = []
    for day in sorted(grouped.keys() | prices.keys() | {start}):
        if day < start:
            continue
        for event in grouped[day]:
            mark = event.price or mark
            if event.flow:
                before = cash + grams * mark
                if before > 0 and units > 0:
                    units *= (before + event.flow) / before
                elif before == 0 and units == 0:
                    units = event.flow
                else:
                    raise ValueError("出入金前净值异常，无法折算份额")
                if units < 0:
                    raise ValueError("出金超过账户净值")
                flows += event.flow
            if event.quantity > 0 and cost is not None:
                cost = (cost * grams + event.quantity * mark) / (grams + event.quantity)
            elif event.quantity < 0 and cost is not None:
                realized -= event.quantity * (mark - cost)
            grams = round(grams + event.quantity, 4)
            if grams < 0 or (event.after is not None and abs(grams - event.after) > 0.0001):
                raise ValueError("成交后克数与账本不符，流水不完整")
            cash += event.cash_delta
            if cash < -0.01:
                raise ValueError("流水导致现金透支，检查缺失的入金或成交")
            fees += event.fee
        mark = prices.get(day, mark)
        equity = cash + grams * mark
        nav = equity / units if units > 0 else None
        if nav is not None:
            peak = max(peak, nav)
            drawdown = (peak - nav) / peak
            max_drawdown = max(max_drawdown, drawdown)
        else:
            drawdown = None
        curve.append({
            "date": day.isoformat(), "price": mark or None, "grams": grams,
            "cash": round(cash, 2), "equity": round(equity, 2), "nav": nav,
            "peak_equity": round(peak * units, 2) if units > 0 else None,
            "drawdown_pct": drawdown, "net_cash_flow": round(flows, 2),
        })
    floating = (mark - cost) * grams if cost is not None else None
    return {
        **curve[-1], "curve": curve, "max_drawdown_pct": max_drawdown,
        "initial_equity": round(initial, 2), "return_pct": nav - 1 if nav is not None else None,
        "total_pnl": round(equity - initial - flows, 2), "fees": round(fees, 2),
        "realized_pnl": round(realized, 2) if cost is not None else None,
        "unrealized_pnl": round(floating, 2) if floating is not None else None,
        "unrealized_change": (round(floating - opening_float, 2)
                              if floating is not None and opening_float is not None else None),
        "warnings": warnings,
    }


def account_equity(
    portfolio: dict[str, Any] | None, current_price: float | None = None, *,
    data_dir: str | Path | None = None, as_of: date | None = None,
) -> dict[str, Any]:
    """读取 operations.jsonl 和本地日线。可在 portfolio.equity 指定期初及当前份额口径峰值。

    initial_cash、initial_grams、initial_avg_cost、initial_price、start_date 为首笔前状态。
    期初缺失时只给出可核对区间的估算；坏流水不生成风控峰值。
    """
    warnings: list[str] = []
    empty = {"equity": None, "peak_equity": None, "curve": [], "warnings": warnings,
             "complete": False, "drawdown_pct": None, "max_drawdown_pct": None}
    if not portfolio:
        warnings.append("缺少账户配置")
        return empty
    if data_dir is None:
        from gold_miner.config import settings

        data_dir = settings.private_data_dir
    root = Path(data_dir)
    today = as_of or date.today()
    try:
        limits = portfolio.get("limits") or {}
        account = portfolio.get("equity") or {}
        positions = list((portfolio.get("positions") or {}).values())
        held = sum(_number(pos.get("grams", 0)) for pos in positions)
        basis = sum(_number(pos.get("grams", 0)) * _number(pos.get("avg_cost", 0))
                    for pos in positions)
        events = _load_events(root / "operations.jsonl", today, warnings)
        broken = any("流水不完整" in w for w in warnings)
        prices = _load_prices(root / "jd_ms_gold_history.csv", today, warnings)
        if current_price is not None:
            prices[today] = _number(current_price)
            if prices[today] <= 0:
                raise ValueError("当前估值价格无效")
        start = _day(account["start_date"]) if account.get("start_date") else (
            events[0].day if events else max(prices, default=today)
        )
        if start > today:
            raise ValueError("期初日期晚于估值日期")
        events = [event for event in events if event.day >= start]
        # 无明确期初时，只展示可核对的连续尾段。绝不编造断档交易或把估算用于放行加仓。
        if not account.get("start_date") and "initial_grams" not in account:
            balance = held
            for i in reversed(range(len(events))):
                event = events[i]
                if event.after is not None and abs(event.after - balance) > 0.0001:
                    if i == len(events) - 1 and abs(event.after - held) <= 0.0005:
                        warnings.append("末笔克数与持仓有尾差，按末笔余额估算")
                        balance = held = event.after
                    else:
                        if i == len(events) - 1 or "initial_cash" in account:
                            raise ValueError("成交后克数与当前持仓不符")
                        events = events[i + 1:]
                        start = events[0].day
                        warnings.append(f"历史克数断档，仅从 {start} 估算连续区间")
                        break
                balance = round(balance - event.quantity, 4)
        opening = round(held - sum(event.quantity for event in events), 4)
        if "initial_grams" in account:
            opening = _number(account["initial_grams"])
        if opening < 0:
            raise ValueError("期初克数为负，流水与持仓不符")
        cost: float | None = 0.0
        if opening:
            if "initial_avg_cost" in account:
                cost = _number(account["initial_avg_cost"])
            else:
                cost = _opening_cost(events, held, basis / held if held else 0.0)
                warnings.append("期初持仓资料不完整，按可核对流水回推，仅统计区间收益")
            if cost is None:
                warnings.append("期初成本未知，无法拆分已实现与浮动盈亏")
        current_cash = account.get("cash", portfolio.get("cash", limits.get("cash")))
        if "initial_cash" in account:
            cash = _number(account["initial_cash"])
        elif current_cash is not None:
            cash = _number(current_cash) - sum(event.cash_delta for event in events)
        elif limits.get("total_funds") and cost is not None:
            cash = _number(limits["total_funds"]) - opening * cost
            warnings.append("缺少现金余额，按 total_funds 作为期初本金估算")
        else:
            raise ValueError("缺少期初现金或可核对的当前现金")
        mark = _number(account.get("initial_price") or 0)
        if opening and not mark:
            mark = next((event.price for event in events if event.day == start and event.price),
                        prices.get(start, 0.0))
            if not mark:
                raise ValueError("缺少期初持仓估值价格")
            warnings.append("期初估值取首日首笔成交价或收盘价")
        if cash < -0.01 or mark < 0:
            raise ValueError("期初现金或估值价格异常")
        report = _replay(events, prices, start, cash, opening, cost, mark, warnings)
        if positions and abs(report["grams"] - held) > 0.0001:
            raise ValueError("回放持仓与当前持仓不符")
        if current_cash is not None and abs(report["cash"] - _number(current_cash)) > 0.01:
            raise ValueError("回放现金与当前现金不符")
        if broken:
            raise ValueError("流水存在坏行，暂停计算账户回撤")
        if held and not any(day >= start for day in prices):
            warnings.append("缺少区间银行估值行情")
        elif held and (today - max(prices)).days > 5:
            warnings.append("银行估值行情已过期")
        if any(point["grams"] > 0 and (_day(following["date"]) - _day(point["date"])).days > 7
               for point, following in zip(report["curve"], report["curve"][1:], strict=False)):
            warnings.append("持仓期间估值间隔超过七天，可能遗漏峰值")
        if not events and not account.get("start_date"):
            report.update(peak_equity=None, drawdown_pct=None, max_drawdown_pct=None)
            warnings.append("无历史流水或明确期初，仅有当前估值")
        explicit_peak = account.get("peak_equity", limits.get("peak_equity"))
        if explicit_peak is not None:
            peak = max(_number(explicit_peak), report["peak_equity"] or 0, report["equity"])
            if peak > 0:
                drawdown = (peak - report["equity"]) / peak
                report.update(peak_equity=peak, drawdown_pct=drawdown,
                              max_drawdown_pct=max(drawdown, report["max_drawdown_pct"] or 0))
        report["complete"] = not warnings
        return report
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, csv.Error) as exc:
        warnings.append(str(exc))
        return empty
