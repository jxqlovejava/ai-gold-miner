"""聪明钱综合信号 — 整合13F/COT/投行/大户多维度机构资金流向.

覆盖维度:
1. 13F机构持仓 (季度) — 桥水/索罗斯/巴菲特等顶级基金黄金仓位
2. 投行目标价共识 — 主流投行金价预测的一致性与离散度
3. COT聪明钱 (已独立实现) — 期货非商业持仓
4. 国际ETF资金流 (已独立实现) — GLD/IAU等ETF日频流入
5. COMEX大户集中度 (新增) — 大户多空拥挤度与逼空风险

信号权重分配:
- COT趋势: 0.25 (周频,反应最快)
- 国际ETF: 0.25 (日频,流动性最好)
- 投行共识: 0.20 (定性,方向指引)
- 大户集中度: 0.15 (结构风险预警)
- 13F持仓: 0.15 (季度,长期趋势)
"""

from __future__ import annotations

from loguru import logger

from gold_miner.data.comex_large_traders import ComexLargeTraderFetcher
from gold_miner.data.institutional_13f import Institutional13FFetcher
from gold_miner.data.investment_bank_targets import InvestmentBankTargetFetcher
from gold_miner.signals.base import Signal, SignalDirection, SignalStrength


class InstitutionalSignalGenerator:
    """聪明钱综合信号生成器.

    整合多个机构资金流向维度，生成统一的聪明钱方向信号。
    """

    #: 「大举增持」所需的最少机构样本数 (2026-09-17)。
    #: 真实 EDGAR 数据下每季仅 4-6 家追踪机构持有黄金, 4/4 全票不构成「大举」。
    MIN_INSTITUTIONS_FOR_STRONG = 5

    # 权重配置
    WEIGHTS = {
        "cot": 0.25,
        "intl_etf": 0.25,
        "bank_targets": 0.20,
        "large_traders": 0.15,
        "13f": 0.15,
    }

    def __init__(self, current_spot: float | None = None) -> None:
        self.current_spot = current_spot
        self.bank_fetcher = InvestmentBankTargetFetcher()
        self.trader_fetcher = ComexLargeTraderFetcher()
        self.inst_13f_fetcher = Institutional13FFetcher()

    def generate_signals(self) -> list[Signal]:
        """生成所有聪明钱维度信号."""
        signals: list[Signal] = []
        if self.current_spot:
            signals.extend(self._bank_target_signals())
        signals.extend(self._large_trader_signals())
        signals.extend(self._institutional_13f_signals())
        signals.extend(self._composite_smart_money_signal())
        return signals

    # ------------------------------------------------------------------
    # 投行目标价信号
    # ------------------------------------------------------------------

    def _bank_target_signals(self) -> list[Signal]:
        """投行目标价共识信号."""
        signals: list[Signal] = []
        if self.current_spot is None:
            return signals
        try:
            consensus = self.bank_fetcher.fetch_consensus(self.current_spot)
            if consensus.get("status") != "ok":
                return signals

            upside = consensus.get("upside_pct", 0)
            bullish = consensus.get("bullish_count", 0)
            bearish = consensus.get("bearish_count", 0)
            consensus.get("neutral_count", 0)
            total = consensus.get("total_banks", 0)
            avg_target = consensus.get("avg_target", 0)

            if total == 0:
                return signals

            # 目标价时效保护 (2026-08-26): 目标价基准价 vs 现价偏离>15% → 目标价滞后现价,
            # upside 已被现价大幅偏离扭曲, 方向以评级为准, 不再按 upside 判多空。
            # 事故: 2026-08-25 目标价停 $3300 基准、现价 $4635, 评级全 Buy/Overweight 却被判「共识看空」。
            stale = consensus.get("stale", False)
            rating_bullish = consensus.get("rating_bullish_count", 0)
            rating_bearish = consensus.get("rating_bearish_count", 0)
            rating_neutral = consensus.get("rating_neutral_count", 0)
            as_of_avg = consensus.get("as_of_price_avg", 0)
            staleness_ratio = consensus.get("staleness_ratio", 0)

            if stale:
                if rating_bullish >= rating_bearish and rating_bullish >= rating_neutral and rating_bullish > 0:
                    signals.append(Signal(
                        name="投行目标价滞后现价(评级偏多)",
                        dimension="smart_money",
                        direction=SignalDirection.BULLISH,
                        strength=SignalStrength.WEAK,
                        score=0.15,
                        description=(
                            f"目标价基准${as_of_avg:,.0f}滞后现价${self.current_spot:,.0f}"
                            f"({staleness_ratio:+.1%}), {rating_bullish}/{total}家评级偏多"
                            f"(Buy/Overweight), 目标价未跟上金价涨幅, 非看空"
                        ),
                        metadata={"source": "bank_targets", "stale": True, "rating_bullish": rating_bullish},
                    ))
                elif rating_bearish > 0 and rating_bearish >= rating_bullish:
                    signals.append(Signal(
                        name="投行评级看空",
                        dimension="smart_money",
                        direction=SignalDirection.BEARISH,
                        strength=SignalStrength.MODERATE,
                        score=-0.5,
                        description=f"{rating_bearish}/{total}家评级看空(Sell/Underweight), 平均目标价${avg_target:,.0f}",
                        metadata={"source": "bank_targets", "rating_bearish": rating_bearish},
                    ))
                else:
                    signals.append(Signal(
                        name="投行目标价滞后现价",
                        dimension="smart_money",
                        direction=SignalDirection.NEUTRAL,
                        strength=SignalStrength.WEAK,
                        score=0.0,
                        description=(
                            f"目标价基准${as_of_avg:,.0f}滞后现价${self.current_spot:,.0f}"
                            f"({staleness_ratio:+.1%}), 评级方向不明, 建议人工核对最新投行观点"
                        ),
                        metadata={"source": "bank_targets", "stale": True},
                    ))
                return signals

            # 共识看涨信号 (数据新鲜: 目标价基准价接近现价, upside 有效)
            bullish_ratio = bullish / total
            if bullish_ratio >= 0.6 and upside > 5:
                strength = SignalStrength.STRONG if bullish_ratio >= 0.7 else SignalStrength.MODERATE
                signals.append(Signal(
                    name="投行共识强烈看涨",
                    dimension="smart_money",
                    direction=SignalDirection.BULLISH,
                    strength=strength,
                    score=min(upside / 20, 0.8),
                    description=(
                        f"{bullish}/{total}家投行看涨，"
                        f"平均目标价${avg_target:,.0f}，"
                        f"上涨空间{upside:.1f}%"
                    ),
                    metadata={
                        "source": "bank_targets",
                        "bullish_ratio": bullish_ratio,
                        "upside_pct": upside,
                        "avg_target": avg_target,
                    },
                ))
            elif bullish_ratio >= 0.5 and upside > 0:
                signals.append(Signal(
                    name="投行共识偏多",
                    dimension="smart_money",
                    direction=SignalDirection.BULLISH,
                    strength=SignalStrength.WEAK,
                    score=upside / 30,
                    description=f"{bullish}/{total}家投行看多，平均目标价${avg_target:,.0f}",
                    metadata={"source": "bank_targets", "upside_pct": upside},
                ))
            elif bearish >= 3 and upside < -3:
                signals.append(Signal(
                    name="投行共识看空",
                    dimension="smart_money",
                    direction=SignalDirection.BEARISH,
                    strength=SignalStrength.MODERATE,
                    score=max(upside / 20, -0.6),
                    description=f"{bearish}家投行看空，平均目标价低于现价",
                    metadata={"source": "bank_targets", "upside_pct": upside},
                ))

            # 目标价离散度预警
            if total >= 5:
                high = consensus.get("highest_target", avg_target)
                low = consensus.get("lowest_target", avg_target)
                if avg_target > 0:
                    dispersion = (high - low) / avg_target
                    if dispersion > 0.3:
                        signals.append(Signal(
                            name="投行目标价分歧大",
                            dimension="smart_money",
                            direction=SignalDirection.NEUTRAL,
                            strength=SignalStrength.WEAK,
                            score=0.0,
                            description=(
                                f"投行目标价分歧显著: 最高${high:,.0f} vs 最低${low:,.0f}，"
                                f"方向不确定性高"
                            ),
                            metadata={"source": "bank_targets", "dispersion": dispersion},
                        ))

        except Exception as e:
            logger.debug(f"投行目标价信号异常: {e}")

        return signals

    # ------------------------------------------------------------------
    # COMEX大户集中度信号
    # ------------------------------------------------------------------

    def _large_trader_signals(self) -> list[Signal]:
        """COMEX大户集中度信号."""
        signals: list[Signal] = []
        try:
            summary = self.trader_fetcher.fetch_concentration_summary()
            if summary.get("status") != "ok":
                return signals

            long4 = summary.get("long4_concentration_pct", 0)
            short4 = summary.get("short4_concentration_pct", 0)
            dominance = summary.get("long_dominance", 0)
            crowded_short = summary.get("crowded_short", False)
            crowded_long = summary.get("crowded_long", False)
            squeeze_risk = summary.get("squeeze_risk", False)

            # 逼空机会 — 最强烈的信号
            if squeeze_risk:
                signals.append(Signal(
                    name="COMEX大户逼空风险",
                    dimension="smart_money",
                    direction=SignalDirection.BULLISH,
                    strength=SignalStrength.STRONG,
                    score=0.6,
                    description=(
                        f"前4大空头集中度{short4:.1f}%，"
                        f"大户净空拥挤，逼空风险显著"
                    ),
                    metadata={
                        "source": "comex_large_traders",
                        "short4": short4,
                        "pattern": "short_squeeze_risk",
                    },
                ))
            elif crowded_short and not squeeze_risk:
                signals.append(Signal(
                    name="COMEX大户空头拥挤",
                    dimension="smart_money",
                    direction=SignalDirection.BULLISH,
                    strength=SignalStrength.MODERATE,
                    score=0.3,
                    description=f"前4大空头集中度{short4:.1f}%，空头仓位拥挤",
                    metadata={"source": "comex_large_traders", "short4": short4},
                ))

            # 多头拥挤警告
            if crowded_long:
                signals.append(Signal(
                    name="COMEX大户多头拥挤(警告)",
                    dimension="smart_money",
                    direction=SignalDirection.BEARISH,
                    strength=SignalStrength.MODERATE,
                    score=-0.25,
                    description=f"前4大多头集中度{long4:.1f}%，多头过于拥挤",
                    metadata={"source": "comex_large_traders", "long4": long4},
                ))

            # 多空集中度变化趋势
            if dominance > 5:
                signals.append(Signal(
                    name="COMEX大户多头占优",
                    dimension="smart_money",
                    direction=SignalDirection.BULLISH,
                    strength=SignalStrength.WEAK,
                    score=0.15,
                    description=f"大户多头集中度领先空头{dominance:.1f}个百分点",
                    metadata={"source": "comex_large_traders", "dominance": dominance},
                ))
            elif dominance < -5:
                signals.append(Signal(
                    name="COMEX大户空头占优",
                    dimension="smart_money",
                    direction=SignalDirection.BEARISH,
                    strength=SignalStrength.WEAK,
                    score=-0.15,
                    description=f"大户空头集中度领先多头{abs(dominance):.1f}个百分点",
                    metadata={"source": "comex_large_traders", "dominance": dominance},
                ))

        except Exception as e:
            logger.debug(f"大户集中度信号异常: {e}")

        return signals

    # ------------------------------------------------------------------
    # 13F机构持仓信号
    # ------------------------------------------------------------------

    def _institutional_13f_signals(self) -> list[Signal]:
        """13F机构持仓信号.

        占位数据 (``summary.is_placeholder``) 一律归零分数 + 显式披露:
        上游 ``_fetch_whalewisdom()`` 恒返回 [], 故数据全部来自
        ``_fallback_summary()`` 的常量 (2026-09-17 核查, 见该函数注释)。
        """
        signals: list[Signal] = []
        try:
            summary = self.inst_13f_fetcher.fetch_latest_quarter()
            if summary is None:
                return signals

            bullish = summary.net_gold_bullish
            bearish = summary.net_gold_bearish
            total = summary.total_institutions

            if total == 0:
                return signals

            ratio = bullish / total if total > 0 else 0.5

            # 最小样本量 (2026-09-17 接入真实 EDGAR 数据时补): `bullish >= 4`
            # 原本是照着占位数据的 total=7 定的, 真实数据下每季只有 4-6 家
            # 追踪机构持有黄金 —— 4/4 全票会让「大举增持」在极小样本上触发。
            # 样本不足时降级为弱信号「净增持」, 不丢信息也不夸大强度。
            if bullish >= 4 and ratio >= 0.6 and total >= self.MIN_INSTITUTIONS_FOR_STRONG:
                signals.append(Signal(
                    name="13F机构大举增持黄金",
                    dimension="smart_money",
                    direction=SignalDirection.BULLISH,
                    strength=SignalStrength.STRONG,
                    score=0.5,
                    description=(
                        f"{bullish}家顶级机构增持黄金资产，"
                        f"仅{bearish}家减持"
                    ),
                    metadata={
                        "source": "13f_institutional",
                        "bullish": bullish,
                        "bearish": bearish,
                    },
                ))
            elif bullish > bearish:
                signals.append(Signal(
                    name="13F机构净增持黄金",
                    dimension="smart_money",
                    direction=SignalDirection.BULLISH,
                    strength=SignalStrength.WEAK,
                    score=0.15,
                    description=f"{bullish}家增持 vs {bearish}家减持，机构方向偏多",
                    metadata={"source": "13f_institutional"},
                ))
            elif bearish > bullish:
                signals.append(Signal(
                    name="13F机构净减持黄金",
                    dimension="smart_money",
                    direction=SignalDirection.BEARISH,
                    strength=SignalStrength.WEAK,
                    score=-0.1,
                    description=f"{bearish}家减持 vs {bullish}家增持，机构方向偏空",
                    metadata={"source": "13f_institutional"},
                ))

            # 特定机构信号
            for buyer in summary.top_buyers:
                if buyer.institution in {"Bridgewater Associates", "Berkshire Hathaway"}:
                    signals.append(Signal(
                        name=f"{buyer.institution[:15]}增持{buyer.ticker}",
                        dimension="smart_money",
                        direction=SignalDirection.BULLISH,
                        strength=SignalStrength.MODERATE,
                        score=0.2,
                        description=(
                            f"{buyer.institution} {buyer.quarter} "
                            f"增持{buyer.shares:,}股{buyer.ticker}"
                        ),
                        metadata={
                            "source": "13f_institutional",
                            "institution": buyer.institution,
                            "ticker": buyer.ticker,
                            "quarter": buyer.quarter,
                        },
                    ))

        except Exception as e:
            logger.debug(f"13F信号异常: {e}")
            return signals

        return self._mark_placeholder(signals, summary.is_placeholder, summary.quarter)

    @staticmethod
    def _mark_placeholder(
        signals: list[Signal],
        is_placeholder: bool,
        quarter: str,
    ) -> list[Signal]:
        """占位数据降权 + 披露 (2026-09-17).

        占位常量不含任何机构持仓信息, 唯一诚实的分数是 0; 但保留信号本身
        (而非直接删除) 让报告显式暴露「该维度数据源缺失」, 而不是静默消失 ——
        静默消失会让人误以为机构持仓「无异常」。
        """
        for s in signals:
            s.metadata.setdefault("quarter", quarter)
            s.metadata["is_real_data"] = not is_placeholder
            if is_placeholder:
                s.score = 0.0
                s.strength = SignalStrength.WEAK
                s.description = f"[占位数据·非真实13F] {s.description}"
        return signals

    # ------------------------------------------------------------------
    # 聪明钱综合信号
    # ------------------------------------------------------------------

    def _composite_smart_money_signal(self) -> list[Signal]:
        """综合聪明钱信号 — 多维度加权汇总.

        当多个聪明钱维度方向一致时，生成综合信号。
        """
        signals: list[Signal] = []
        try:
            scores: dict[str, float] = {}

            # COT (复用已有的CotSignalGenerator逻辑)
            try:
                from gold_miner.data.cot_report import CotReportFetcher
                cot = CotReportFetcher().fetch_net_position()
                if cot.get("status") == "ok":
                    trend = cot.get("trend", "neutral")
                    position = cot.get("position_in_52w_range", 0.5)
                    if trend == "up":
                        scores["cot"] = 0.5 + position * 0.3
                    elif trend == "down":
                        scores["cot"] = -0.5 - (1 - position) * 0.3
                    else:
                        scores["cot"] = 0.0
            except Exception as exc:
                logger.warning(f"资金流 cot 缺失，跳过评分 {exc}")

            # 国际ETF
            try:
                from gold_miner.data.etf_flow import IntlGoldEtfFlowFetcher
                etf = IntlGoldEtfFlowFetcher().fetch_flow_summary()
                if etf.get("status") == "ok":
                    scores["intl_etf"] = etf.get("flow_score", 0)
            except Exception as exc:
                logger.warning(f"资金流 intl_etf 缺失，跳过评分 {exc}")

            # 投行目标价
            try:
                if self.current_spot:
                    bank = self.bank_fetcher.fetch_consensus(self.current_spot)
                    if bank.get("status") == "ok" and bank.get("total_banks"):
                        scores["bank_targets"] = (
                            bank["bullish_count"] - bank["bearish_count"]
                        ) / bank["total_banks"]
            except Exception as exc:
                logger.warning(f"资金流 bank_targets 缺失，跳过评分 {exc}")

            # 大户集中度
            try:
                lt = self.trader_fetcher.fetch_concentration_summary()
                if lt.get("status") == "ok":
                    if lt.get("squeeze_risk", False):
                        scores["large_traders"] = 0.6
                    elif lt.get("crowded_short", False):
                        scores["large_traders"] = 0.3
                    elif lt.get("crowded_long", False):
                        scores["large_traders"] = -0.3
                    else:
                        scores["large_traders"] = lt.get("long_dominance", 0) / 50
            except Exception as exc:
                logger.warning(f"资金流 large_traders 缺失，跳过评分 {exc}")

            # 13F
            try:
                inst = self.inst_13f_fetcher.fetch_latest_quarter()
                if inst is None:
                    logger.warning("资金流 13f 缺失，跳过评分")
                else:
                    total = inst.net_gold_bullish + inst.net_gold_bearish
                    if total:
                        scores["13f"] = (inst.net_gold_bullish - inst.net_gold_bearish) / total
            except Exception as exc:
                logger.warning(f"资金流 13f 缺失，跳过评分 {exc}")

            # 加权汇总
            total_score = 0.0
            total_weight = 0.0
            for key, weight in self.WEIGHTS.items():
                if key in scores:
                    total_score += scores[key] * weight
                    total_weight += weight

            composite = total_score / total_weight if total_weight > 0 else 0.0

            def display(key: str) -> str:
                return f"{scores[key]:+.2f}" if key in scores else "缺失"

            # 至少两类有效证据才能称为综合信号。
            if len(scores) >= 2 and abs(composite) >= 0.3:
                direction = (
                    SignalDirection.BULLISH if composite > 0
                    else SignalDirection.BEARISH
                )
                strength = (
                    SignalStrength.STRONG if abs(composite) >= 0.5
                    else SignalStrength.MODERATE
                )
                signals.append(Signal(
                    name="聪明钱综合信号",
                    dimension="smart_money",
                    direction=direction,
                    strength=strength,
                    score=round(composite, 2),
                    description=(
                        f"多维度聪明钱加权综合: {composite:+.2f} "
                        f"(COT:{display('cot')} "
                        f"ETF:{display('intl_etf')} "
                        f"投行:{display('bank_targets')} "
                        f"大户:{display('large_traders')} "
                        f"13F:{display('13f')})"
                    ),
                    metadata={
                        "source": "smart_money_composite",
                        "composite": round(composite, 3),
                        "components": {k: round(v, 3) for k, v in scores.items()},
                    },
                ))

        except Exception as e:
            logger.debug(f"聪明钱综合信号异常: {e}")

        return signals
