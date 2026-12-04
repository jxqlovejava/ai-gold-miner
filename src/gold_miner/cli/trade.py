"""成交登记 CLI — 用户口头/实际成交 → 同步持仓账本.

解决的老问题: 每笔买卖都要人工手改 ``portfolio.yaml`` 的 grams / split /
last_reduce_* 并手算盈亏，容易漏项（split 不同步、风控线漂移、operations.jsonl
忘追加），而这几个字段之间是**派生关系**，漏一个就会让下一次 scan 的 r025/r036
判定失真。

用法:
    # 卖出（不传 --price 时自动取民生积存金实时价，并标记为待核实）
    gold-miner trade sell --grams 25 --rule "r025 ATR破位" --dry-run

    # 买入（必须给 --price，否则无法重算加权成本）
    gold-miner trade buy --grams 10 --price 750 --pool tactical

    # 当前持仓摘要 + 派生风控线 + r036 护栏状态
    gold-miner trade show

写入三处，一次完成:
  1. ``data/private/operations.jsonl`` 追加一条成交事件（含盈亏明细）
  2. ``data/private/portfolio.yaml`` 更新 grams / split.<pool> / avg_cost(仅买入) /
     last_reduce_*(仅卖出) / 三条派生风控线
  3. stdout 输出成交摘要、r032 摩擦成本、r036 护栏状态与待核实项
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from gold_miner.decision.risk_lines import derive_risk_lines, resolve_ratios

_ROOT = Path(__file__).resolve().parents[3]
_PRIVATE = _ROOT / "data" / "private"
_PORTFOLIO_PATH = _PRIVATE / "portfolio.yaml"
_OPERATIONS_PATH = _PRIVATE / "operations.jsonl"

#: r036 同波二次破位护栏窗口（自然日）
_R036_WINDOW_DAYS = 10

_POOLS = ("tactical", "core")


# ═══════════════════════════════════════════════════════════════
# portfolio.yaml 就地改写（保留行尾注释，不用 yaml.dump 以免丢注释）
# ═══════════════════════════════════════════════════════════════

def _set_number(text: str, field: str, value: float, indent: int, decimals: int) -> str:
    """替换指定缩进层级的数值字段，保留行尾注释；未匹配则原样返回."""
    pad = " " * indent
    pat = re.compile(rf"^({pad}{re.escape(field)}:)\s*-?[0-9.]+(.*)$", re.MULTILINE)
    new, n = pat.subn(lambda m: f"{m.group(1)} {value:.{decimals}f}{m.group(2)}", text, count=1)
    if n == 0:
        logger.warning(f"portfolio.yaml 未匹配到字段 {field} (缩进 {indent})，跳过")
    return new


def _set_quoted(text: str, field: str, value: str, indent: int) -> str:
    """替换指定缩进层级的带引号字符串字段，保留行尾注释."""
    pad = " " * indent
    pat = re.compile(rf'^({pad}{re.escape(field)}:)\s*"[^"]*"(.*)$', re.MULTILINE)
    new, n = pat.subn(lambda m: f'{m.group(1)} "{value}"{m.group(2)}', text, count=1)
    if n == 0:
        logger.warning(f"portfolio.yaml 未匹配到字段 {field} (缩进 {indent})，跳过")
    return new


# ═══════════════════════════════════════════════════════════════
# 读取
# ═══════════════════════════════════════════════════════════════

def _load() -> dict[str, Any]:
    if not _PORTFOLIO_PATH.exists():
        raise FileNotFoundError(f"portfolio.yaml 不存在: {_PORTFOLIO_PATH}")
    data = yaml.safe_load(_PORTFOLIO_PATH.read_text(encoding="utf-8"))
    pos = ((data.get("positions") or {}).get("gold_jd")) or {}
    if not pos:
        raise ValueError("portfolio.yaml 缺少 positions.gold_jd")
    limits = data.get("limits") or {}
    return {
        "raw": data,
        "pos": pos,
        "limits": limits,
        "total_funds": float(limits.get("total_funds") or 0.0),
        "max_gold_pct": float(limits.get("max_gold_pct") or 80.0),
        "ratios": resolve_ratios(data),
    }


def _live_price(bank: str = "MS") -> float | None:
    """民生积存金实时价（免登录 jdgold，失败返回 None）."""
    from gold_miner.data.jdgold_client import fetch_accumulation_quote

    try:
        quote = fetch_accumulation_quote(bank)
    except Exception as e:  # noqa: BLE001 — 取价失败不应中断记账
        logger.warning(f"取价异常: {e}")
        return None
    price = (quote or {}).get("price")
    return float(price) if price else None


# ═══════════════════════════════════════════════════════════════
# 盈亏 / 风控派生
# ═══════════════════════════════════════════════════════════════

def _sell_math(grams: float, price: float, avg_cost: float, fee_pct: float) -> dict[str, float]:
    """r032 摩擦成本口径的卖出盈亏."""
    gross = grams * price
    fee = gross * fee_pct / 100.0
    net = gross - fee
    cost_basis = grams * avg_cost
    breakeven = avg_cost / (1 - fee_pct / 100.0) if fee_pct < 100 else avg_cost
    return {
        "gross": round(gross, 2),
        "fee": round(fee, 2),
        "net": round(net, 2),
        "cost_basis": round(cost_basis, 2),
        "realized_pnl": round(net - cost_basis, 2),
        "per_gram_pnl": round(net / grams - avg_cost, 2) if grams else 0.0,
        "breakeven_price": round(breakeven, 2),
    }


def _weighted_avg_cost(
    old_grams: float, old_cost: float, add_grams: float, add_price: float
) -> float:
    """买入后的移动加权平均成本."""
    total = old_grams + add_grams
    if total <= 0:
        return old_cost
    return round((old_grams * old_cost + add_grams * add_price) / total, 4)


def _r036_status(last_reduce_at: str | None, last_reduce_price: float | None, price: float) -> str:
    """同波二次破位护栏状态（doctrine r036）."""
    if not last_reduce_at or last_reduce_price is None:
        return "无减仓记录 → 护栏未激活"
    try:
        since = (date.today() - datetime.fromisoformat(str(last_reduce_at)[:10]).date()).days
    except ValueError:
        return f"last_reduce_at={last_reduce_at} 无法解析，护栏状态未知"
    if since > _R036_WINDOW_DAYS:
        return (
            f"上次减仓 {last_reduce_at} @{last_reduce_price:.2f}，距今 {since} 天 > "
            f"{_R036_WINDOW_DAYS} 天窗口 → 护栏已失效，r025 可再次要求减半"
        )
    if price >= float(last_reduce_price):
        return (
            f"上次减仓 {last_reduce_at} @{last_reduce_price:.2f}，距今 {since} 天；"
            f"现价 {price:.2f} 已回到减仓价上方 → 护栏解除（重新武装）"
        )
    return (
        f"⚠️ 护栏生效中: 上次减仓 {last_reduce_at} @{last_reduce_price:.2f}（{since} 天前），"
        f"现价 {price:.2f} 仍在其下方 → 同一波内再破次级止损**不再重复机械减半**，"
        f"转观察/低吸档评估（r036 事故背景: 9/2 二次割肉恰在波段底）"
    )


# ═══════════════════════════════════════════════════════════════
# 写入
# ═══════════════════════════════════════════════════════════════

def _append_operation(row: dict[str, Any]) -> None:
    with open(_OPERATIONS_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _write_portfolio(
    grams: float,
    avg_cost: float,
    pool: str,
    pool_grams: float,
    risk_lines: dict[str, float],
    sell_at: str | None,
    sell_price: float | None,
) -> None:
    text = _PORTFOLIO_PATH.read_text(encoding="utf-8")
    new = _set_number(text, "grams", grams, indent=4, decimals=4)
    new = _set_number(new, "avg_cost", avg_cost, indent=4, decimals=4)
    new = _set_number(new, pool, pool_grams, indent=6, decimals=4)
    for name, value in risk_lines.items():
        new = _set_number(new, name, float(value), indent=4, decimals=2)
    if sell_at:
        new = _set_quoted(new, "last_reduce_at", sell_at, indent=4)
    if sell_price is not None:
        new = _set_number(new, "last_reduce_price", sell_price, indent=4, decimals=2)
    _PORTFOLIO_PATH.write_text(new, encoding="utf-8")


# ═══════════════════════════════════════════════════════════════
# 子命令
# ═══════════════════════════════════════════════════════════════

def _resolve_price(args: argparse.Namespace, action: str) -> tuple[float, str]:
    """确定成交价: --price 优先，否则取实时价（标记待核实）."""
    if args.price is not None:
        return float(args.price), "user-confirmed"
    price = _live_price(args.bank)
    if price is None:
        logger.error("未提供 --price 且实时取价失败，拒绝记账（不猜测成交价）")
        sys.exit(1)
    if action == "buy" and price is not None:
        logger.warning("买入价取自实时报价，可能与实际成交有偏差，建议用 --price 指定")
    return price, "live_auto_pending_confirm"


def _run_sell(args: argparse.Namespace) -> None:
    state = _load()
    pos, ratios = state["pos"], state["ratios"]
    grams = float(pos.get("grams") or 0.0)
    avg_cost = float(pos.get("avg_cost") or 0.0)
    fee_pct = float(pos.get("sell_fee_pct") or 0.0)
    split = pos.get("split") or {}
    pool_grams = float(split.get(args.pool) or 0.0)

    price, price_source = _resolve_price(args, "sell")

    if args.grams <= 0:
        logger.error("--grams 必须 > 0")
        sys.exit(1)
    if args.grams > grams:
        logger.error(f"卖出 {args.grams}g 超过当前持仓 {grams:.4f}g")
        sys.exit(1)
    if args.grams > pool_grams:
        logger.error(
            f"{args.pool} 池仅 {pool_grams:.4f}g，不足以卖出 {args.grams}g。"
            f"改用 --pool {'core' if args.pool == 'tactical' else 'tactical'} 或拆分多笔"
        )
        sys.exit(1)

    math = _sell_math(args.grams, price, avg_cost, fee_pct)
    new_grams = round(grams - args.grams, 4)
    new_pool = round(pool_grams - args.grams, 4)
    # 卖出不改变剩余持仓的移动加权平均成本 → avg_cost 不变 → 派生风控线不变
    risk_lines = derive_risk_lines(avg_cost, ratios)
    today = date.today().isoformat()
    exposure_pct = new_grams * price / state["total_funds"] * 100 if state["total_funds"] else 0.0

    print(f"\n📉 卖出登记 {'（DRY-RUN 未写入）' if args.dry_run else ''}")
    print(f"   成交: {args.grams:.4f}g @ ¥{price:.2f}（{args.pool} 池）"
          f"  价格来源: {price_source}")
    print(f"   r032 摩擦成本: 毛 ¥{math['gross']:,.2f} − 手续费 {fee_pct}% ¥{math['fee']:,.2f} "
          f"= 净 ¥{math['net']:,.2f}")
    print(f"   实现盈亏: {math['realized_pnl']:+,.2f} 元（{math['per_gram_pnl']:+.2f}/克）"
          f" ｜ 净保本价 ¥{math['breakeven_price']:.2f}")
    print(f"   持仓: {grams:.4f}g → {new_grams:.4f}g ｜ {args.pool}: "
          f"{pool_grams:.4f} → {new_pool:.4f}")
    print(f"   敞口: {exposure_pct:.1f}% 总资金（上限 {state['max_gold_pct']:.0f}%）"
          f" ｜ avg_cost 不变 {avg_cost:.2f}（卖出不改加权均价）")
    if risk_lines:
        print(f"   派生风控线: 硬止损 {risk_lines['hard_stop']:.2f} / 预警 "
              f"{risk_lines['warn_line']:.2f} / 次级止损 {risk_lines['secondary_stop']:.2f}")
    print(f"   {_r036_status(pos.get('last_reduce_at'), pos.get('last_reduce_price'), price)}")
    if price_source != "user-confirmed":
        print("   ⚠️ 成交价取自实时报价，非实际成交价 → 请用 --price <实际价> 重跑或事后更正")
    if args.pool == "core":
        print("   ⚠️ 卖出计入核心池：V9 规定 core_pool.high_sell=false（仅 ATR 触发才动作），请确认")

    if args.dry_run:
        return

    _append_operation({
        "date": today,
        "action": "sell",
        "grams": args.grams,
        "price": price,
        "pool": args.pool,
        "fee_pct": fee_pct,
        "gross": math["gross"],
        "fee": math["fee"],
        "net": math["net"],
        "realized_pnl": math["realized_pnl"],
        "rule": args.rule or "",
        "note": args.note or "",
        "price_source": price_source,
        "grams_after": new_grams,
    })
    _write_portfolio(new_grams, avg_cost, args.pool, new_pool, risk_lines, today, price)
    print(f"\n✅ 已写入 {_OPERATIONS_PATH.name} + {_PORTFOLIO_PATH.name}")


def _run_buy(args: argparse.Namespace) -> None:
    state = _load()
    pos, ratios = state["pos"], state["ratios"]
    grams = float(pos.get("grams") or 0.0)
    avg_cost = float(pos.get("avg_cost") or 0.0)
    split = pos.get("split") or {}
    pool_grams = float(split.get(args.pool) or 0.0)

    price, price_source = _resolve_price(args, "buy")
    if args.grams <= 0:
        logger.error("--grams 必须 > 0")
        sys.exit(1)

    new_grams = round(grams + args.grams, 4)
    new_cost = _weighted_avg_cost(grams, avg_cost, args.grams, price)
    new_pool = round(pool_grams + args.grams, 4)
    risk_lines = derive_risk_lines(new_cost, ratios)
    today = date.today().isoformat()
    exposure_pct = new_grams * price / state["total_funds"] * 100 if state["total_funds"] else 0.0

    print(f"\n📈 买入登记 {'（DRY-RUN 未写入）' if args.dry_run else ''}")
    print(f"   成交: {args.grams:.4f}g @ ¥{price:.2f}（{args.pool} 池）  价格来源: {price_source}")
    print(f"   持仓: {grams:.4f}g → {new_grams:.4f}g ｜ {args.pool}: "
          f"{pool_grams:.4f} → {new_pool:.4f}")
    print(f"   加权成本: {avg_cost:.4f} → {new_cost:.4f} 元/克")
    if risk_lines:
        print(f"   派生风控线重算: 硬止损 {risk_lines['hard_stop']:.2f} / 预警 "
              f"{risk_lines['warn_line']:.2f} / 次级止损 {risk_lines['secondary_stop']:.2f}")
    print(f"   敞口: {exposure_pct:.1f}% 总资金（上限 {state['max_gold_pct']:.0f}%）")
    if exposure_pct > state["max_gold_pct"]:
        print(f"   ❌ 超限: r002 总敞口不得 >{state['max_gold_pct']:.0f}%，请先降仓")
        sys.exit(1)
    if price_source != "user-confirmed":
        print("   ⚠️ 成交价取自实时报价，买入会污染加权成本 → 强烈建议用 --price <实际成交价>")

    if args.dry_run:
        return

    _append_operation({
        "date": today,
        "action": "buy",
        "grams": args.grams,
        "price": price,
        "pool": args.pool,
        "rule": args.rule or "",
        "note": args.note or "",
        "price_source": price_source,
        "grams_after": new_grams,
        "avg_cost_after": new_cost,
    })
    _write_portfolio(new_grams, new_cost, args.pool, new_pool, risk_lines, None, None)
    print(f"\n✅ 已写入 {_OPERATIONS_PATH.name} + {_PORTFOLIO_PATH.name}")
    print("   ℹ️ entry_date 仍需人工确认（ATR 浮盈轨锚点，新买入周期起点）")


def _run_show() -> None:
    state = _load()
    pos, ratios = state["pos"], state["ratios"]
    grams = float(pos.get("grams") or 0.0)
    avg_cost = float(pos.get("avg_cost") or 0.0)
    fee_pct = float(pos.get("sell_fee_pct") or 0.0)
    split = pos.get("split") or {}
    price = _live_price("MS")

    print(f"\n🥇 当前持仓 ({pos.get('instrument', '?')} / {pos.get('platform', '?')} / "
          f"{pos.get('bank', '?')})")
    print(f"   克数: {grams:.4f}g ｜ 成本均价 ¥{avg_cost:.2f} ｜ 卖出费率 {fee_pct}%")
    print(f"   净保本价 ¥{avg_cost / (1 - fee_pct / 100):.2f}" if fee_pct < 100 else "")
    print(f"   拆池: 核心 {float(split.get('core') or 0):.4f}g ｜ 机动 "
          f"{float(split.get('tactical') or 0):.4f}g")
    if price:
        pnl_pct = (price - avg_cost) / avg_cost * 100
        exposure = grams * price / state["total_funds"] * 100 if state["total_funds"] else 0.0
        print(f"   实时价 ¥{price:.2f} ｜ 市值 ¥{grams * price:,.0f} ｜ 敞口 {exposure:.1f}%"
              f" ｜ 浮盈亏 {pnl_pct:+.2f}%")
    else:
        print("   实时价: 取价失败（免登录 jdgold 不可用）")
    derived = derive_risk_lines(avg_cost, ratios)
    yaml_lines = {
        k: float(pos.get(k) or 0)
        for k in ("hard_stop", "warn_line", "secondary_stop")
    }
    print("   派生风控线（avg_cost 驱动，勿手改）:")
    for key in ("hard_stop", "warn_line", "secondary_stop"):
        drift = "" if abs(yaml_lines[key] - derived[key]) < 0.011 else "  ← ⚠️ YAML 已漂移"
        print(f"     {key}: {derived[key]:.2f}{drift}")
    print(f"   r036: {_r036_status(pos.get('last_reduce_at'), pos.get('last_reduce_price'), price or 0.0)}")

    if _OPERATIONS_PATH.exists():
        # 逐行容错，与 strategy.operation_pace.load_operations 同一约定:
        # 文件头是 `#` 注释行，不是 JSON
        rows: list[dict[str, Any]] = []
        for line in _OPERATIONS_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                parsed_row = json.loads(line)
            except (ValueError, TypeError):
                logger.warning("operations.jsonl 存在坏行，已跳过")
                continue
            if isinstance(parsed_row, dict):
                rows.append(parsed_row)
        print(f"   成交台账: 共 {len(rows)} 笔，最近 3 笔:")
        for r in rows[-3:]:
            pnl = r.get("realized_pnl")
            tail = f" 盈亏 {pnl:+,.0f}" if pnl is not None else ""
            print(f"     {r.get('date')} {r.get('action')} {r.get('grams')}g "
                  f"@ {r.get('price')}{tail} | {r.get('rule', '')}")


def _run_reprice(args: argparse.Namespace) -> None:
    """对账后收尾: 按 avg_cost 重算派生风控线 + 校验 split 之和是否等于 grams.

    存在的理由: `jdgold_sync.sync_holdings` 只回写 grams/avg_cost，**不动三条派生线、
    不动 split**（其 docstring 明说「保留 hard_stop/warn_line/secondary_stop/split」）。
    于是「登录对账把成本改了 950.02→928.03」之后，YAML 里的 hard_stop 仍是按旧成本
    算的 665.01 —— 与 2026-09-17 risk_lines 事故同一形态（派生值落后于真相源）。
    读路径有 apply_derived_risk_lines 兜底，但账本本身仍写着错数字，人工核对会误判。
    """
    state = _load()
    pos, ratios = state["pos"], state["ratios"]
    grams = float(pos.get("grams") or 0.0)
    avg_cost = float(pos.get("avg_cost") or 0.0)
    fee_pct = float(pos.get("sell_fee_pct") or 0.0)
    split = pos.get("split") or {}
    core = float(split.get("core") or 0.0)
    tactical = float(split.get("tactical") or 0.0)
    derived = derive_risk_lines(avg_cost, ratios)
    price = _live_price(args.bank) or 0.0

    stale = [
        f"{k}: YAML {float(pos.get(k) or 0):.2f} → 应为 {v:.2f}"
        for k, v in derived.items()
        if abs(float(pos.get(k) or 0) - v) > 0.011
    ]
    pool_sum = round(core + tactical, 4)
    drift = round(grams - pool_sum, 4)

    print(f"\n🔧 对账收尾 · 派生线与拆池校验 {'（DRY-RUN 未写入）' if args.dry_run else ''}")
    print(f"   持仓 {grams:.4f}g @ 成本 ¥{avg_cost:.2f}"
          + (f" ｜ 现价 ¥{price:.2f} ｜ 敞口 {grams * price / state['total_funds'] * 100:.1f}%" if price else ""))
    if fee_pct < 100:
        print(f"   净保本价 ¥{avg_cost / (1 - fee_pct / 100):.2f}（r032）")
    print("   派生风控线（由 avg_cost 驱动）:")
    if stale:
        for s in stale:
            print(f"     ⚠️ 漂移 {s}")
    else:
        print("     ✅ 无漂移")
    for k in ("hard_stop", "warn_line", "secondary_stop"):
        print(f"     {k}: {derived[k]:.2f}")
    print(f"   拆池: 核心 {core:.4f} + 机动 {tactical:.4f} = {pool_sum:.4f} vs grams {grams:.4f}")
    if abs(drift) > 0.0001:
        print(f"   ❌ split 之和与实际持仓差 {drift:+.4f}g —— 对账发现的成交未归池")
        if not args.fix_split:
            print("      加 --fix-split 把差额计入机动池（波段执行池），或手工指定")
            return
        tactical = round(tactical + drift, 4)
        if tactical < 0:
            logger.error(f"差额计入机动池后为负（{tactical:.4f}g），需人工指定归池")
            sys.exit(1)
        print(f"      → 机动池修正为 {tactical:.4f}g（差额来自未登记的已实现成交）")
    else:
        print("   ✅ 拆池与持仓一致")
        if stale and args.dry_run:
            return

    if not stale and abs(drift) <= 0.0001:
        print("\n✅ 无需写入")
        return
    if args.dry_run:
        return

    text = _PORTFOLIO_PATH.read_text(encoding="utf-8")
    new = text
    for name, value in derived.items():
        new = _set_number(new, name, float(value), indent=4, decimals=2)
    new = _set_number(new, "tactical", tactical, indent=6, decimals=4)
    _PORTFOLIO_PATH.write_text(new, encoding="utf-8")
    print(f"\n✅ 已写回 {_PORTFOLIO_PATH.name}（三条派生线 + split.tactical）")
    print("   ℹ️ 行尾注释仍写着旧成本，注释由人工维护；如需一并更正请说明")


def run_trade(args: argparse.Namespace) -> None:
    """`gold-miner trade <action> ...` — 用自己的 parser 解析 sys.argv."""
    parser = argparse.ArgumentParser(prog="gold-miner trade", description=__doc__)
    sub = parser.add_subparsers(dest="trade_action")

    for name, is_sell in (("sell", True), ("buy", False)):
        p = sub.add_parser(name, help="登记卖出成交" if is_sell else "登记买入成交")
        p.add_argument("--grams", type=float, required=True, help="成交克数")
        p.add_argument("--price", type=float, default=None,
                       help="成交均价（元/克）；卖出可省略走实时价，买入必填")
        p.add_argument("--pool", choices=_POOLS, default="tactical",
                       help="归属池（默认 tactical；core 仅 ATR 触发时才动）")
        p.add_argument("--bank", default="MS", help="积存金银行代码（默认 MS 民生）")
        p.add_argument("--rule", default="", help="触发的军规，如 'r025 ATR破位'")
        p.add_argument("--note", default="", help="备注")
        p.add_argument("--dry-run", action="store_true", help="只预览不写入")

    p_re = sub.add_parser(
        "reprice",
        help="对账后收尾: 按 avg_cost 重算派生风控线 + 校验/修正 split 之和",
    )
    p_re.add_argument("--bank", default="MS", help="积存金银行代码（默认 MS 民生）")
    p_re.add_argument("--fix-split", action="store_true", help="把拆池差额计入机动池")
    p_re.add_argument("--dry-run", action="store_true", help="只预览不写入")

    sub.add_parser("show", help="持仓摘要 + 派生风控线 + r036 护栏状态")

    try:
        idx = sys.argv.index("trade")
        parsed = parser.parse_args(sys.argv[idx + 1:])
    except (ValueError, SystemExit):
        parser.print_help()
        sys.exit(1)

    if parsed.trade_action == "sell":
        _run_sell(parsed)
    elif parsed.trade_action == "buy":
        _run_buy(parsed)
    elif parsed.trade_action == "reprice":
        _run_reprice(parsed)
    elif parsed.trade_action == "show":
        _run_show()
    else:
        parser.print_help()
        sys.exit(1)
