"""同次采集的人民币黄金报价归因与事前决策留档。价格贡献单位为元/克。"""
from __future__ import annotations

import csv
import math
import os
from datetime import datetime, timedelta
from pathlib import Path

from gold_miner.config import settings

OUNCE_GRAMS = 31.1034768


def price_components(xau_usd_oz: float, usd_cny: float, sge_cny_g: float, bank_cny_g: float) -> dict:
    if not all(math.isfinite(x) and x > 0 for x in (xau_usd_oz, usd_cny, sge_cny_g, bank_cny_g)):
        raise ValueError("归因需要四项有效正数报价")
    from gold_miner.data.gold_quality import valid_price

    if not (valid_price(xau_usd_oz, domestic=False) and 6 < usd_cny < 7.4
            and valid_price(sge_cny_g, domestic=True) and valid_price(bank_cny_g, domestic=True)):
        raise ValueError("归因价格量级异常，检查美元/盎司、美元兑人民币及人民币/克")
    parity = xau_usd_oz * usd_cny / OUNCE_GRAMS
    return {"xau_usd_oz": xau_usd_oz, "usd_cny": usd_cny, "sge_cny_g": sge_cny_g,
                "bank_cny_g": bank_cny_g, "parity": parity, "premium": sge_cny_g - parity,
                "bank_basis": bank_cny_g - sge_cny_g}


def contributions(start: dict, end: dict) -> dict[str, float]:
    """中点分解精确拆分汇率交叉项，四项相加等于银行报价变化。"""
    return {
        "国际金价": (end["xau_usd_oz"] - start["xau_usd_oz"])
        * (end["usd_cny"] + start["usd_cny"]) / (2 * OUNCE_GRAMS),
        "汇率": (end["usd_cny"] - start["usd_cny"])
        * (end["xau_usd_oz"] + start["xau_usd_oz"]) / (2 * OUNCE_GRAMS),
        "境内溢价": end["premium"] - start["premium"],
        "银行基差": end["bank_basis"] - start["bank_basis"],
    }


def scan_components(result) -> dict | None:
    """休市、缺价或无近半小时分时时间戳，跳过该点，避免把隔夜波动算作溢价。"""
    points = (result.intraday_data or {}).get("points") or []
    if not points or not result.usd_cny:
        return None
    try:
        point = points[-1]
        at = datetime.fromisoformat(point["date"] + "T" + point["time"])
        if not timedelta(0) <= result.observed_at - at <= timedelta(minutes=30):
            return None
        return price_components(result.intl_price, result.usd_cny, float(point["price"]),
                                result.minsheng_accumulation_price)
    except (TypeError, KeyError, ValueError):
        return None


def _append(path: Path, row: dict) -> None:
    """并发扫描按文件加锁，单独留档，禁止跨版本错列追加。"""
    import fcntl

    with path.open("a+", encoding="utf-8", newline="") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        header = next(csv.reader(stream), None)
        writer = csv.DictWriter(stream, fieldnames=list(row))
        if header is None:
            writer.writeheader()
        elif header != list(row):
            raise ValueError(f"{path.name} 字段与当前版本不符")
        writer.writerow(row)
        stream.flush()
        os.fsync(stream.fileno())


def record_scan(result) -> None:
    if settings.demo_mode:
        return
    directory = settings.private_data_path
    timestamp = result.observed_at.isoformat()
    target = result.final_decision.get("target_gold_pct")
    if target is not None and 0 <= target <= 1 and result.current_price > 0:
        _append(directory / "decision_history.csv", {
            "timestamp": timestamp, "price_cny_g": result.current_price, "target_gold_pct": target,
            "action": result.final_decision["action"], "regime": result.market.name,
            "adaptive_score": result.bundle.composite_score, "base_score": result.base_score,
        })
    point = scan_components(result)
    if point:
        _append(directory / "cny_quotes.csv", {"timestamp": timestamp, **point})


def run_attribution(args) -> None:
    path = Path(args.quotes_csv) if args.quotes_csv else settings.private_data_path / "cny_quotes.csv"
    if not path.is_file():
        print("暂无人民币归因快照，需要两次同时具备国际金价、汇率、境内分时和银行报价的扫描")
        return
    quotes: dict[datetime, dict[str, float]] = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            at = datetime.fromisoformat(row["timestamp"])
            point = price_components(*(float(row[k]) for k in
                                       ("xau_usd_oz", "usd_cny", "sge_cny_g", "bank_cny_g")))
            if at in quotes and quotes[at] != point:
                raise ValueError("同一时点存在冲突报价")
            quotes[at] = point
    if len(quotes) < 2:
        print("可用归因时点不足两个")
        return
    last = max(quotes)
    first = min(t for t in quotes if t >= last - timedelta(days=args.days))
    if first == last:
        print("区间内只有一个时点")
        return
    start, end = quotes[first], quotes[last]
    print(f"{first} 至 {last} 人民币黄金报价变化（元/克，未计交易费用）")
    for label, value in contributions(start, end).items():
        print(f"{label} {value:+.4f}")
    print(f"合计 {end['bank_cny_g'] - start['bank_cny_g']:+.4f}")
