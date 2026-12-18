"""军规事前日志与离线对照。仅用民生积存金，价格为元/克。

Step 4 在 apply_doctrine 前保留 proposed 和 timestamp，Step 9 补判后调用
capture_rule_scan。每条规则按上海自然日取首个有效触发。到期日优先用 jd
日线，缺行时取当天最后有效民生扫描价，两者均不保证是收盘价。
对照为每单位拟议交易相对不交易的净差，不能归因为某一条军规的独立收益。
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
from collections import Counter
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import fmean
from typing import Any
from zoneinfo import ZoneInfo

from gold_miner.config import settings
from gold_miner.doctrine.checker import SELL_ACTIONS
from gold_miner.doctrine.models import DoctrineResult
from gold_miner.doctrine.rules import ALL_RULES
from gold_miner.storage import get_store

_SH = ZoneInfo("Asia/Shanghai")
_JOURNAL = "rule_scans.jsonl"


def _local(ts: datetime) -> datetime:
    return ts.astimezone(_SH) if ts.tzinfo else ts.replace(tzinfo=_SH)


def _positive(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _enabled(directory: Path) -> dict[str, str]:
    state = get_store(directory).load_doctrine_state()
    return {r.id: r.name for r in ALL_RULES if r.enabled and state.get(r.id, True)}


def capture_rule_scan(
    doctrine_result: DoctrineResult | None,
    proposed: Mapping[str, Any],
    price: float | None,
    *,
    sell_fee_pct: float | None,
    timestamp: datetime | None = None,
    data_dir: str | Path | None = None,
    demo: bool = False,
    r037_action: str | None = None,
) -> dict[str, Any] | None:
    """记录一次真实审查。sell_fee_pct 与 portfolio.yaml 同单位，0.4 表示 0.4%。

    price 只传民生价，缺失传 None。r037_action 只在策略实际触发时传入，
    add 表示允许低吸，hold 表示关闸，单有建仓姿态不能推定成交。
    """
    if demo or settings.demo_mode or doctrine_result is None:
        return None
    if sell_fee_pct is not None and not 0 <= sell_fee_pct < 100:
        raise ValueError("sell_fee_pct 应为 [0, 100) 的百分数")
    if r037_action not in (None, "add", "hold"):
        raise ValueError("r037_action 应为 add、hold 或 None")
    directory = Path(data_dir or settings.private_data_dir)
    enabled = _enabled(directory)
    action = str(proposed.get("action") or "").lower()
    state = proposed.get("position_state") or {}
    checked: set[str] = set()
    triggered: dict[str, str] = {}
    for v in doctrine_result.violations:
        rid = v.rule.id
        if rid not in enabled or not v.rule.enabled:
            continue
        if v.message.startswith(("规则检查异常", "检查函数", "卖出类动作 (")):
            continue
        checked.add(rid)
        details = v.details or {}
        # 以下规则只披露状态，passed 恒为真。r035 补判可能与首次通过并存。
        if rid == "r036" and (
            details.get("same_wave_reduced") or str(state.get("reason", "")).startswith("r036 ")
        ):
            triggered[rid] = "reduce"  # 拦下的原动作
        elif rid == "r037" and r037_action:
            triggered[rid] = r037_action
        elif (not v.passed or (rid == "r015" and details.get("has_record") is False)
              or (rid == "r020" and details.get("etf_flow_available") is False)):
            triggered[rid] = action

    record = {
        "timestamp": _local(timestamp or datetime.now(_SH)).isoformat(),
        "price": _positive(price),
        "price_source": "bank",
        "sell_fee_pct": sell_fee_pct,
        "action": action,
        "position_pct": proposed.get("position_pct"),
        "checked": sorted(checked),
        "triggered": triggered,
    }
    line = json.dumps(record, ensure_ascii=False, allow_nan=False)
    with (directory / _JOURNAL).open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")
    return record


def _prices(directory: Path, cutoff: date) -> dict[date, float | None]:
    history = get_store(directory).load_gold_history()
    prices: dict[date, float | None] = {}
    for row in csv.DictReader(io.StringIO(history)):
        if row.get("source") != "jd":
            continue
        try:
            day = _local(datetime.fromisoformat(row["timestamp"])).date()
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if day > cutoff:
            continue
        price = _positive(row.get("close"))
        # 同日冲突不可按文件顺序挑选有利价格。
        prices[day] = price if prices.get(day, price) == price else None
    return prices


def evaluate_rules(
    *,
    data_dir: str | Path | None = None,
    horizon: int = 7,
    as_of: date | None = None,
    oos_from: date | None = None,
    min_samples: int = 20,
) -> dict[str, Any]:
    """as_of 为最后一个完整自然日。样本外按触发日划分，剔除跨界窗口。"""
    if horizon < 1 or min_samples < 1:
        raise ValueError("期限和最小样本数必须为正")
    yesterday = datetime.now(_SH).date() - timedelta(days=1)
    cutoff = as_of or yesterday
    if cutoff > yesterday:
        raise ValueError("as_of 必须是已结束的上海自然日")
    directory = Path(data_dir or settings.private_data_dir)
    enabled = _enabled(directory)
    prices = _prices(directory, cutoff)
    journal = directory / _JOURNAL
    lines = journal.read_text(encoding="utf-8").splitlines() if journal.exists() else []
    checked: Counter[str] = Counter()
    scans: dict[datetime, dict[str, Any] | None] = {}
    bank: dict[date, tuple[datetime, float | None]] = {}
    invalid = duplicates = 0
    for line in lines:
        try:
            scan = json.loads(line)
            ts = _local(datetime.fromisoformat(scan["timestamp"]))
            if (not isinstance(scan["triggered"], dict) or not isinstance(scan["checked"], list)
                    or not all(isinstance(r, str) for r in scan["checked"])
                    or not all(isinstance(a, str) for a in scan["triggered"].values())):
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            invalid += 1
            continue
        day = ts.date()
        if day > cutoff:
            continue
        # 旧版事前日志只写民生价。显式标注其他来源的价格不能用于入场或到期。
        source = scan.get("price_source", scan.get("source", "bank"))
        price = _positive(scan.get("price")) if source == "bank" else None
        scan["price"] = price
        scan["price_source"] = source
        if price is not None:
            if day not in bank or ts > bank[day][0]:
                bank[day] = (ts, price)
            elif ts == bank[day][0] and price != bank[day][1]:
                bank[day] = (ts, None)
        scan["timestamp"] = ts.isoformat()
        if ts in scans:
            duplicates += 1
            if scans[ts] != scan:
                scans[ts] = None  # 同一时点记录冲突，不能按写入顺序选提案。
            continue
        scans[ts] = scan

    daily: dict[str, dict[date, dict[str, Any]]] = {rid: {} for rid in enabled}
    triggered: Counter[str] = Counter()
    selected: set[tuple[str, date]] = set()
    for ts, scan in sorted(scans.items()):
        if scan is None:
            continue
        day = ts.date()
        checked.update(scan["checked"])
        target = day + timedelta(days=horizon)
        split = "unsplit"
        if oos_from:
            split = "oos" if day >= oos_from else "in_sample" if target < oos_from else "purged"
        entry = scan["price"]
        exit_price = exit_source = None
        if target <= cutoff and split != "purged":
            # 有 jd 行但无效或冲突时保留缺价，不能用扫描覆盖。
            if target in prices:
                exit_price = prices[target]
                exit_source = "jd" if exit_price is not None else "jd_invalid"
            elif target in bank:
                exit_price = bank[target][1]
                exit_source = "bank_scan" if exit_price is not None else "bank_conflict"
        fee = scan.get("sell_fee_pct")
        fee_rate = (
            fee / 100 if fee is not None and type(fee) in (float, int) and 0 <= fee < 100 else None
        )
        for rid, action in scan["triggered"].items():
            if rid not in enabled or rid not in scan["checked"]:
                continue
            triggered[rid] += 1
            if (rid, day) in selected:
                continue
            # 只用触发时已知的信息选样。全日无有效触发时保留首条供诊断。
            actionable = rid == "r034" or action in SELL_ACTIONS or action in ("buy", "add") or (
                rid == "r037" and action == "hold"
            )
            if entry is not None and fee_rate is not None and actionable:
                selected.add((rid, day))
            elif day in daily[rid]:
                continue
            edge = None
            if split == "purged":
                status = "purged"
            elif target > cutoff:
                status = "pending"
            elif entry is None or exit_price is None:
                status = "missing_price"
            elif fee_rate is None:
                status = "missing_fee"
            else:
                ratio = exit_price / entry
                # 买入后到期卖出 / 现在卖出相对到期持仓市值，各扣一次卖出费。
                # 正值表示遵循约束占优。r037 放行买入，r034 建议减仓。
                if rid == "r037" and action in ("add", "hold"):
                    edge = (ratio * (1 - fee_rate) - 1) * (1 if action == "add" else -1)
                elif rid == "r034":
                    edge = 1 - fee_rate - ratio
                elif action in ("buy", "add"):
                    edge = 1 - ratio * (1 - fee_rate)
                elif action in SELL_ACTIONS:
                    edge = ratio - (1 - fee_rate)
                status = "scored" if edge is not None else "no_action"
            daily[rid][day] = {
                "timestamp": scan["timestamp"], "target": target.isoformat(),
                "action": action, "entry": entry, "exit": exit_price, "exit_source": exit_source,
                "sell_fee_pct": fee,
                "split": split, "status": status, "edge_pct": edge * 100 if edge is not None else None,
            }

    rows = {}
    for rid, name in enabled.items():
        events = list(daily[rid].values())
        counts = Counter(e["status"] for e in events)
        groups = {}
        for group in ("in_sample", "oos") if oos_from else ("unsplit",):
            values = [e["edge_pct"] for e in events if e["split"] == group and e["status"] == "scored"]
            groups[group] = {
                "n": len(values), "effective_days": len(values), "sufficient": len(values) >= min_samples,
                "mean_edge_pct": fmean(values) if values else None,
                "win_rate": sum(v > 0 for v in values) / len(values) if values else None,
            }
        rows[rid] = {
            "name": name, "checked": checked[rid], "triggered": len(events),
            "raw_triggered": triggered[rid], "effective_days": counts["scored"],
            **{key: counts[key] for key in (
                "pending", "missing_price", "missing_fee", "no_action", "purged", "scored"
            )},
            **groups, "samples": events,
        }
    return {
        "as_of": cutoff.isoformat(), "horizon": horizon, "min_samples": min_samples,
        "oos_from": oos_from.isoformat() if oos_from else None,
        "scans": len(scans), "invalid": invalid, "duplicates": duplicates, "rules": rows,
    }


def add_rule_eval_arguments(parser: argparse.ArgumentParser) -> None:
    """主解析器已提供 --horizon。"""
    parser.add_argument("--oos-from", type=date.fromisoformat, help="样本外起始日 YYYY-MM-DD")
    parser.add_argument("--as-of", type=date.fromisoformat, help="最后完整观察日 YYYY-MM-DD")
    parser.add_argument("--min-samples", type=int, default=20, help="各组最少可评价触发日数")


def run_rule_eval(args: argparse.Namespace) -> dict[str, Any]:
    """rule-eval 命令，仅访问本地事前日志与民生历史。"""
    report = evaluate_rules(
        data_dir=getattr(args, "data_dir", None), horizon=args.horizon,
        as_of=args.as_of, oos_from=args.oos_from, min_samples=args.min_samples,
    )
    print(f"民生积存金 D+{args.horizon} 自然日，截至 {report['as_of']}，"
          f"扫描 {report['scans']}，重复 {report['duplicates']}，坏行 {report['invalid']}")
    print("净差为未执行拟议交易相对执行的单位收益差（扣一次卖出费），"
          "r034 比较主动减仓与持有，r037 按实际闸门。共触发不能独立归因。")
    print("每条军规每日取首个有效触发。到期日缺 jd 日线时取当日最后有效民生扫描价，均不保证为收盘价。")
    print(f"样本外起始日 {report['oos_from'] or '未指定，未做样本外验证'}，最低有效日数 {args.min_samples}")
    print("军规 审查次数/触发次数/触发日数 未到期 缺价 缺费 无动作 跨界 | 分组 有效日数 胜率 平均净差")
    for rid, row in report["rules"].items():
        parts = []
        for key, label in (("unsplit", "未分组"), ("in_sample", "样本内"), ("oos", "样本外")):
            if key in row:
                stats = row[key]
                result = (f"{stats['win_rate']:.1%} {stats['mean_edge_pct']:+.3f}%"
                          if stats["sufficient"] else "样本不足")
                parts.append(f"{label} {stats['effective_days']} {result}")
        print(f"{rid} {row['name']} {row['checked']}/{row['raw_triggered']}/{row['triggered']} {row['pending']} "
              f"{row['missing_price']} {row['missing_fee']} {row['no_action']} "
              f"{row['purged']} | {' | '.join(parts)}")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="军规逐条离线评价")
    parser.add_argument("--horizon", type=int, default=7)
    parser.add_argument("--data-dir", type=Path)
    add_rule_eval_arguments(parser)
    run_rule_eval(parser.parse_args())
