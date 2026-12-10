"""持仓状态决策 — 将 PortfolioManager 原始方向映射为持仓动作.

仅做多积存金场景：不做空；弱信号不新开仓；结合已有持仓给出
hold/add/reduce/stop/stand_aside。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

_ACTION_CN = {
    "hold": "持有",
    "add": "加仓",
    "reduce": "减仓",
    "stop": "止损离场",
    "stand_aside": "观望",
}

# 增量方向的中文（与 pipeline/analysis 共用一份，避免两处各写映射漂移）
DIRECTION_CN = {"long": "做多", "short": "做空", "neutral": "观望"}


def _signal_type(position_pct: float, abs_score: float, actionable: bool) -> str:
    """根据最终可执行仓位强度标注信号类型（Kelly/阈值过滤之后）."""
    if not actionable or position_pct <= 0:
        if abs_score < 0.3:
            return "无信号"
        return "弱信号" if abs_score < 0.5 else "中等信号"
    if position_pct > 0.5:
        return "强信号"
    if position_pct > 0.2:
        return "中等信号"
    if position_pct > 0:
        return "弱信号"
    return "无信号"


def _extract_positions(portfolio: dict[str, Any]) -> tuple[float, float, float | None, float | None]:
    """返回 (grams, avg_cost, hard_stop, secondary_stop).

    avg_cost 对多仓按克数加权；止损价优先取主仓（gold_jd / 含最多克数的仓位）.
    """
    positions = portfolio.get("positions") or {}
    if not isinstance(positions, dict) or not positions:
        return 0.0, 0.0, None, None

    # 主仓：优先 gold_jd，否则克数最大
    ordered: list[tuple[str, dict[str, Any]]] = []
    if "gold_jd" in positions and isinstance(positions["gold_jd"], dict):
        ordered.append(("gold_jd", positions["gold_jd"]))
    rest = sorted(
        (
            (k, v)
            for k, v in positions.items()
            if k != "gold_jd" and isinstance(v, dict)
        ),
        key=lambda kv: float(kv[1].get("grams") or 0),
        reverse=True,
    )
    ordered.extend(rest)

    total_grams = 0.0
    cost_sum = 0.0
    hard_stop: float | None = None
    secondary_stop: float | None = None
    primary_avg: float | None = None

    for i, (_key, pos) in enumerate(ordered):
        g = float(pos.get("grams") or 0)
        if g <= 0:
            continue
        ac = float(pos.get("avg_cost") or 0)
        total_grams += g
        cost_sum += g * ac
        if i == 0 or primary_avg is None:
            primary_avg = ac if ac > 0 else primary_avg
            if pos.get("hard_stop") is not None:
                hard_stop = float(pos["hard_stop"])
            if pos.get("secondary_stop") is not None:
                secondary_stop = float(pos["secondary_stop"])

    if total_grams <= 0:
        return 0.0, 0.0, hard_stop, secondary_stop

    # 未实现盈亏以主仓成本为主，无主仓时用加权均价
    avg_cost = primary_avg if primary_avg and primary_avg > 0 else (cost_sum / total_grams)
    return total_grams, avg_cost, hard_stop, secondary_stop


def _last_reduce_meta(
    portfolio: dict[str, Any],
) -> tuple[str | None, float | None]:
    """读取主仓 gold_jd 最近一次减仓元数据.

    portfolio.yaml 的 positions.gold_jd 在每次实际减仓(含 r025 ATR 移动止盈)后
    由用户/同步脚本维护 last_reduce_at(YYYY-MM-DD) 与 last_reduce_price(减仓价)。

    Returns:
        (last_reduce_at, last_reduce_price); 无字段时返回 (None, None) → r036 护栏不启用,
        行为与旧版完全一致 (兼容无该字段的存量配置).
    """
    positions = portfolio.get("positions") or {}
    pos = positions.get("gold_jd") if isinstance(positions, dict) else None
    if not isinstance(pos, dict):
        return None, None
    return pos.get("last_reduce_at"), pos.get("last_reduce_price")


def is_same_wave_reduce(
    portfolio: dict[str, Any],
    current_price: float,
    *,
    today: date | None = None,
) -> bool:
    """r036 同波二次破位判定 (2026-09-04, 9/2 教训).

    最近一次减仓 (last_reduce_at) 距今 ≤10 自然日 且 现价仍在该次减仓价下方
    (未重新武装) → 视为同一波下跌的二次破位, 应避免重复机械减半 (防波段底二次割肉)。

    供 decision/position_state.resolve_position_state 与 sentinel/engine 共用,
    保证主决策与监控推送对 r036 判定一致.

    Args:
        portfolio: portfolio.yaml 结构 (positions.gold_jd.last_reduce_at/last_reduce_price)
        current_price: 当前金价 (CNY/g)
        today: 日期基准 (默认 date.today(); 测试可注入固定日期)
    """
    reduce_at, reduce_price = _last_reduce_meta(portfolio)
    if reduce_at is None:
        return False
    try:
        reduce_d = datetime.strptime(str(reduce_at), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return False
    ref = today if today is not None else date.today()
    if (ref - reduce_d).days > 10:
        return False
    # 现价已反弹回到上次减仓价上方 → 重新武装(新波), 护栏解除
    if reduce_price and current_price > float(reduce_price):
        return False
    return True


def resolve_position_state(
    portfolio: dict[str, Any],
    current_price: float,
    raw_decision: dict[str, Any],
    *,
    long_only: bool = True,
) -> dict[str, Any]:
    """将原始 PM 决策映射为持仓感知动作.

    Args:
        portfolio: portfolio.yaml 结构（positions / limits）
        current_price: 当前金价（CNY/g）
        raw_decision: PortfolioManager 输出
            direction, position_pct, composite_score, confidence(可选)
        long_only: 仅做多时禁止 short 执行方向

    Returns:
        动作字典（action / action_cn / direction / position_pct / ...）
    """
    limits = portfolio.get("limits") or {}
    total_funds = float(limits.get("total_funds") or 0)
    max_gold_raw = limits.get("max_gold_pct", 80)
    max_gold_pct = float(max_gold_raw)
    if max_gold_pct > 1.0:
        max_gold_pct = max_gold_pct / 100.0

    grams, avg_cost, hard_stop, secondary_stop = _extract_positions(portfolio)
    has_position = grams > 0
    current_gold_value = grams * float(current_price) if current_price > 0 else 0.0
    current_gold_pct = (current_gold_value / total_funds) if total_funds > 0 else 0.0
    unrealized_pnl_pct = (
        (float(current_price) - avg_cost) / avg_cost if avg_cost > 0 else 0.0
    )

    # r036 同波二次破位护栏 (2026-09-04, 9/2 教训): 最近一次减仓(如 r025 高抛)之后
    # 10 个自然日内若现价仍在该减仓价下方(同波未重新武装)再破次级止损 → 不重复机械减半,
    # 防止把正确的减仓演变成波段底二次割肉。硬止损分支不受影响(无条件 stop)。
    same_wave_reduced = is_same_wave_reduce(portfolio, current_price)
    last_reduce_at = _last_reduce_meta(portfolio)  # (date | None, price | None) — 供 reason 展示

    direction_raw = str(raw_decision.get("direction") or "neutral")
    composite_score = float(raw_decision.get("composite_score") or 0.0)
    confidence = raw_decision.get("confidence")
    if confidence is None:
        # PM 输出常含 bull/bear confidence；取较高者作边缘置信代理
        confidence = max(
            float(raw_decision.get("bull_confidence") or 0.0),
            float(raw_decision.get("bear_confidence") or 0.0),
        )
    confidence = float(confidence or 0.0)
    position_pct_raw = float(raw_decision.get("position_pct") or 0.0)

    near_hard_stop = hard_stop is not None and current_price > 0 and current_price <= hard_stop
    near_secondary_stop = (
        secondary_stop is not None and current_price > 0 and current_price <= secondary_stop
    )

    # long_only: short / 显著偏空 → 有仓减仓；微弱负分不减仓
    # bearish_bias 仅当 PM 判定为显著空头意图时为 True
    bearish_intent = (
        direction_raw == "short"
        or composite_score <= -0.3
        or (bool(raw_decision.get("bearish_bias")) and composite_score <= -0.3)
    )
    if long_only and direction_raw == "short":
        exec_direction = "neutral"
    elif direction_raw == "short" and not long_only:
        exec_direction = "short"
    elif direction_raw == "long":
        exec_direction = "long"
    else:
        exec_direction = "neutral"

    def _delta_grams(action: str, frac: float, target_pct: float) -> float | None:
        """把「幅度」换算成带符号克数（卖出为负、买入为正）。

        必要性：`position_pct` 的**分母随 action 切换** —— reduce/stop 是「占现有持仓」，
        add 是「占总资产」。旧输出统一叫「建议变动仓位 50%」，读者既不知道是几克、
        也不知道分母是谁（2026-12-10 用户即因此把「减仓 + 观望」读成自相矛盾）。
        """
        if action in ("reduce", "stop"):
            return -round(grams * min(max(frac, 0.0), 1.0), 4)
        if action == "add":
            price = float(current_price or 0.0)
            if price <= 0 or total_funds <= 0:
                return None
            return round(max(target_pct - current_gold_pct, 0.0) * total_funds / price, 4)
        return 0.0

    def _result(
        action: str,
        *,
        direction: str,
        position_pct: float,
        target_gold_pct: float,
        reason: str,
        signal_type: str | None = None,
    ) -> dict[str, Any]:
        actionable = action in ("add", "reduce", "stop") and position_pct > 0
        st = signal_type or _signal_type(position_pct, abs(composite_score), actionable)
        return {
            "action": action,
            "action_cn": _ACTION_CN[action],
            "direction": direction if direction != "short" or not long_only else "neutral",
            "position_pct": round(float(position_pct), 4),
            "target_gold_pct": round(float(target_gold_pct), 4),
            "current_gold_pct": round(current_gold_pct, 4),
            "unrealized_pnl_pct": round(unrealized_pnl_pct, 4),
            "grams": round(grams, 4),
            "avg_cost": round(avg_cost, 4),
            "current_price": round(float(current_price or 0.0), 4),
            "delta_grams": _delta_grams(action, position_pct, target_gold_pct),
            "total_funds": round(total_funds, 2),
            "confidence": round(confidence, 4),
            "near_hard_stop": near_hard_stop,
            "near_secondary_stop": near_secondary_stop,
            "reason": reason,
            "signal_type": st,
        }

    # 1) 硬止损 / 次级止损
    if has_position and near_hard_stop:
        return _result(
            "stop",
            direction="neutral",
            position_pct=1.0,
            target_gold_pct=0.0,
            reason=f"价格 {current_price:.2f} ≤ 硬止损 {hard_stop:.2f}，止损离场",
            signal_type="强信号",
        )
    if has_position and near_secondary_stop:
        if same_wave_reduced:
            # r036: 同波二次破位 → 不重复机械减半, 转低吸/观察 (防波段底二次割肉)
            reduce_note = (
                f" @{float(last_reduce_at[1]):.2f}" if last_reduce_at[1] else ""
            )
            return _result(
                "hold",
                direction="long" if current_gold_pct > 0 else "neutral",
                position_pct=0.0,
                target_gold_pct=current_gold_pct,
                reason=(
                    f"r036 同波二次破位护栏: {last_reduce_at[0]}{reduce_note} 已减仓, "
                    f"现价 {current_price:.2f} 再破次级止损 {secondary_stop:.2f} "
                    f"→ 不再重复减半 (防底割, 9/2 教训); "
                    f"硬止损 {hard_stop:.2f} 仍为最后防线, 转低吸档评估"
                ),
                signal_type="无信号",
            )
        reduce_frac = 0.5 if not near_hard_stop else 1.0
        target = max(0.0, current_gold_pct * (1.0 - reduce_frac))
        return _result(
            "reduce" if reduce_frac < 1.0 else "stop",
            direction="neutral",
            position_pct=reduce_frac,
            target_gold_pct=target,
            reason=f"价格 {current_price:.2f} ≤ 次级止损 {secondary_stop:.2f}，减仓/止损",
            signal_type="强信号",
        )

    # 2) 弱边缘：无新仓 / 有仓持有
    weak_edge = (
        abs(composite_score) < 0.3
        or confidence < 0.4
        or position_pct_raw < 0.05
    )
    # 明确空头意图时不走弱边缘 hold 短路（有仓应减仓）
    if weak_edge and not bearish_intent:
        if has_position:
            return _result(
                "hold",
                direction="long" if current_gold_pct > 0 else "neutral",
                position_pct=0.0,
                target_gold_pct=current_gold_pct,
                reason=(
                    f"弱信号(score={composite_score:+.2f}, conf={confidence:.0%}, "
                    f"pos={position_pct_raw:.0%})，已有持仓→持有"
                ),
            )
        return _result(
            "stand_aside",
            direction="neutral",
            position_pct=0.0,
            target_gold_pct=0.0,
            reason=(
                f"弱信号(score={composite_score:+.2f}, conf={confidence:.0%}, "
                f"pos={position_pct_raw:.0%})，无持仓→观望"
            ),
        )

    # 3) 偏空：有仓减仓，无仓观望
    if bearish_intent:
        if has_position:
            # 减仓比例：用 raw position 或 |score| 映射，默认 0.3
            reduce_frac = min(max(position_pct_raw, abs(composite_score), 0.2), 1.0)
            target = max(0.0, current_gold_pct * (1.0 - reduce_frac))
            return _result(
                "reduce",
                direction="neutral" if long_only else "short",
                position_pct=reduce_frac,
                target_gold_pct=target,
                reason=(
                    f"偏空(score={composite_score:+.2f}, raw_dir={direction_raw})，"
                    f"建议减仓 {reduce_frac:.0%}"
                ),
            )
        return _result(
            "stand_aside",
            direction="neutral",
            position_pct=0.0,
            target_gold_pct=0.0,
            reason="偏空但无持仓，long_only 不新开空→观望",
        )

    # 4) 偏多
    long_edge = composite_score >= 0.3 or exec_direction == "long"
    if long_edge and not weak_edge:
        underwater_badly = unrealized_pnl_pct <= -0.15
        room = max_gold_pct - current_gold_pct

        if not has_position:
            add_pct = min(max(position_pct_raw, 0.0), max_gold_pct, 0.2)
            return _result(
                "add",
                direction="long",
                position_pct=add_pct,
                target_gold_pct=add_pct,
                reason=f"偏多且无持仓(score={composite_score:+.2f})，建议建仓 {add_pct:.0%}",
            )

        # 已有持仓：深度浮亏或空间不足 → 持有；否则可小幅加仓
        if underwater_badly:
            return _result(
                "hold",
                direction="long",
                position_pct=0.0,
                target_gold_pct=current_gold_pct,
                reason=f"偏多但浮亏 {unrealized_pnl_pct:.1%} 较深，不加仓、持有观望反弹",
            )

        if room > 0.02 and composite_score >= 0.3 and position_pct_raw >= 0.05:
            add_pct = min(position_pct_raw, room, 0.1)
            return _result(
                "add",
                direction="long",
                position_pct=add_pct,
                target_gold_pct=min(current_gold_pct + add_pct, max_gold_pct),
                reason=(
                    f"偏多且有加仓空间(room={room:.0%}, score={composite_score:+.2f})，"
                    f"建议加仓 {add_pct:.0%}"
                ),
            )

        return _result(
            "hold",
            direction="long",
            position_pct=0.0,
            target_gold_pct=current_gold_pct,
            reason=f"偏多已有持仓(score={composite_score:+.2f})，维持持有不追高",
        )

    # 5) 默认
    if has_position:
        return _result(
            "hold",
            direction="long" if current_gold_pct > 0 else "neutral",
            position_pct=0.0,
            target_gold_pct=current_gold_pct,
            reason="信号不明确，维持持有",
        )
    return _result(
        "stand_aside",
        direction="neutral",
        position_pct=0.0,
        target_gold_pct=0.0,
        reason="信号不明确且无持仓，观望",
    )


# 动作 → 幅度分母口径（reduce/stop 以「现有持仓」为分母，add 以「总资产」为分母）
_FRACTION_OF_POSITION = ("reduce", "stop")


def describe_position_action(final: dict[str, Any]) -> list[str]:
    """把持仓决策渲染成「三条轴分开读」的连续文本行（报告 §6 PortfolioManager 板块）.

    旧输出把三条互不相干的轴挤成一行：
    `→ 持仓动作: 减仓 | 执行方向=观望 | 建议变动仓位 50% | 浮盈亏 -12.5%`
    读者据此得出「又减仓又观望 = 自相矛盾」。歧义有三层，本函数逐层消除：

    1. **中文「观望」被三个不同字段复用** —— 立场 stance=neutral、增量方向
       direction=neutral、存量动作 action=stand_aside 全渲染成「观望」。
    2. **`position_pct` 的分母随 action 切换**（50% 到底是"卖一半"还是"减到五成仓"）。
    3. **只给比例不给克数**，用户无法换算到自己账户。

    Returns:
        连续非空行（首行带缩进的 `→ 一句话:`）。`scripts/assemble_report.py::_extract_block`
        在首个空行即截断板块，且遇 `=` 开头的行会终止 —— 故此处不得插入空行、
        不得输出以 `=` 开头的行，也不得出现「投资军规」字样（同为终止标记）。
    """
    action = str(final.get("action") or "")
    action_cn = str(final.get("action_cn") or _ACTION_CN.get(action, action or "—"))
    direction = str(final.get("direction") or "neutral")
    dir_cn = DIRECTION_CN.get(direction, direction)
    frac = float(final.get("position_pct") or 0.0)
    grams = float(final.get("grams") or 0.0)
    cur = float(final.get("current_gold_pct") or 0.0)
    tgt = float(final.get("target_gold_pct") or 0.0)
    pnl = float(final.get("unrealized_pnl_pct") or 0.0)
    avg_cost = float(final.get("avg_cost") or 0.0)
    delta = final.get("delta_grams")
    reason = str((final.get("position_state") or {}).get("reason") or "")
    sold_g = abs(float(delta)) if delta is not None else None
    # 优先用决策时的原始价格，缺失才由成本×(1+浮盈亏) 反推（反推会有分位舍入）
    price = float(final.get("current_price") or 0.0) or (
        avg_cost * (1.0 + pnl) if avg_cost else 0.0
    )
    cuts = action in _FRACTION_OF_POSITION
    basis_own = "占现有持仓" if cuts else "占总资产"
    basis_other = "总资产" if cuts else "现有持仓"

    # ① 人话结论：动作 + 已换算克数
    if action == "stop":
        head = f"全部清仓离场（约 {grams:.2f}g ≈ ¥{grams * price:,.0f}）—— 硬止损无条件执行，不等反弹、不分批"
    elif action == "reduce" and sold_g is not None:
        head = (
            f"卖掉现有持仓的 {frac:.0%}（约 {sold_g:.2f}g → 剩 {grams - sold_g:.2f}g）"
            " —— 由风控线触发，不代表看空程度加深"
        )
    elif action == "add" and sold_g:
        head = f"买入加仓约 {sold_g:.2f}g ≈ ¥{sold_g * price:,.0f}（黄金敞口 {cur:.1%} → {tgt:.1%}）"
    elif action == "hold":
        head = f"不动存量：保持现有 {grams:.2f}g，本轮既不加也不减"
    elif action == "stand_aside":
        head = "空仓不参与：信号不足，本轮不建仓（是「不进场」，不是「看空」）"
    else:
        head = f"持仓动作: {action_cn}"

    # ② 三条轴分开读 —— 「观望」在增量方向上的语义最容易误读，单独解释
    if direction == "neutral":
        dir_note = (
            "只表示「不做空、也不新开趋势性买仓」；它管的是增量资金，"
            "不撤销上面那个存量动作 —— 所以「减仓 + 观望」并不矛盾"
        )
    elif direction == "long":
        dir_note = "可做多（仍受加仓闸门/单档 ≤5% 约束）"
    else:
        dir_note = "做空（仅在做空画像下出现）"

    lines = [
        f"     → 一句话: {head}",
        f"     · 三条轴分开读 → ① 存量动作: {action_cn} —— 已有的 {grams:.2f}g 怎么处理",
        f"       ② 增量方向: {dir_cn} —— 新钱往哪押；此处{dir_note}",
        f"       ③ 幅度: {frac:.0%} —— 分母是{basis_own}，不是{basis_other}",
    ]

    # ③ 落到账户的绝对量
    if sold_g is not None and action in ("add", "reduce", "stop"):
        sign = "卖出" if cuts else "买入"
        lines.append(
            f"     · 换算 → {sign} {sold_g:.2f}g ≈ ¥{sold_g * price:,.0f}"
            f" | 黄金敞口 {cur:.1%} → {tgt:.1%} | 现有 {grams:.2f}g / 成本均价 {avg_cost:.2f}"
        )
        if pnl:
            lines.append(
                f"     · 盈亏 → 浮盈亏 {pnl:+.1%}（成本 {avg_cost:.2f} × 决策用价 {price:.2f}）；"
                "此价为决策时点快照，成交以当时积存金买入报价为准（本系统实测滑价约 0.5%）"
            )

    # ④ 为什么是这个动作
    if reason:
        lines.append(f"     · 触发依据: {reason}")

    # ⑤ 怎么执行（只给纪律，不给预测）
    if action == "stop":
        lines.append(
            "     · 执行方式 → 立即全部卖出，不设反弹预期；r003 硬止损为最后防线（block 级，无豁免）"
        )
    elif action == "reduce":
        lines.append(
            "     · 执行方式 → 拆成 ≤5%/档 的条件单（反弹限价卖 + 破位止损卖 OCO），"
            "不盘中市价杀跌；r017 条件单代替盯盘、r018 减仓趁反弹、r028 分批"
        )
    elif action == "add":
        lines.append(
            "     · 执行方式 → 触档才打、单档 ≤5% 总资产（r028）；"
            "`gate_smart_money` 关闸期只挂不打，档位见低吸档位板块"
        )
    else:
        lines.append("     · 执行方式 → 本轮无下单动作，仅维持既有条件单与风控线复查")

    signal_type = str(final.get("signal_type") or "")
    confidence = final.get("confidence")
    if signal_type or confidence:
        tail = f"置信度 {float(confidence):.0%}" if confidence else ""
        lines.append(
            f"     · 强度 → {signal_type or '—'}{(' / ' + tail) if tail else ''}"
            "（强度只描述信号，不改变动作幅度上限）"
        )
    return lines
