"""完整分析管线 — 对齐 CLAUDE.md/SKILL.md 9步流程."""

from __future__ import annotations

import contextlib
import re
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import yaml
from loguru import logger

from gold_miner.advisor.monitor_evaluator import MonitorContext, MonitorEvaluator
from gold_miner.config import settings
from gold_miner.data.jd_accumulation_gold import JdAccumulationGoldFetcher, JdGoldPrice
from gold_miner.data.macro import MacroDataFetcher
from gold_miner.data.news import NewsFetcher, NewsItem
from gold_miner.data.sentiment import SentimentDataFetcher
from gold_miner.data.spot_gold import SpotGoldFetcher
from gold_miner.decision.agents import AgentOpinion, BearAgent, BullAgent, PortfolioManager
from gold_miner.decision.attribution import record_scan, scan_components
from gold_miner.decision.equity import account_equity
from gold_miner.decision.institutional_flow import (
    apply_institutional_outflow_gate,
    assess_institutional_flow,
    signals_indicate_etf_flow_available,
    signals_indicate_institutional_selling,
)
from gold_miner.decision.market import MarketState, constrain_position, horizon_plan, market_state
from gold_miner.decision.position_state import describe_position_action, resolve_position_state
from gold_miner.decision.risk import RiskCheck, RiskManager
from gold_miner.doctrine import DoctrineChecker
from gold_miner.doctrine.evaluation import capture_rule_scan
from gold_miner.doctrine.munger_models import GOLD_MODELS, MungerModel
from gold_miner.doctrine.rules import ALL_RULES
from gold_miner.events.models import EventType
from gold_miner.events.store import EventStore
from gold_miner.execution.alert import PriceAlert
from gold_miner.execution.dashboard import DashboardFormatter, TradeDecision
from gold_miner.execution.dimensions import print_all_dimensions
from gold_miner.execution.notifier import Notifier
from gold_miner.experience import ExperienceLoader
from gold_miner.improvement.tracker import PredictionRecord, PredictionTracker, predict_direction
from gold_miner.llm.client import LLMClient
from gold_miner.signals.base import (
    FactType,
    Signal,
    SignalBundle,
    SignalDirection,
    SignalStrength,
    dimension_label,
)
from gold_miner.signals.candlestick import CandlestickPatternDetector
from gold_miner.signals.chanlun_signal import ChanlunSignalGenerator
from gold_miner.signals.cot_signal import CotSignalGenerator
from gold_miner.signals.economic_calendar import EconomicCalendarSignalGenerator
from gold_miner.signals.engine import ScoringEngine
from gold_miner.signals.etf_flow_signal import EtfFlowSignalGenerator
from gold_miner.signals.fundamental import FundamentalAnalyzer
from gold_miner.signals.institutional_signal import InstitutionalSignalGenerator
from gold_miner.signals.jd_blogger_sentiment_signal import JdBloggerSentimentSignalGenerator
from gold_miner.signals.jd_fund_bomb_signal import JdFundBombSignalGenerator
from gold_miner.signals.ma_trend_gate import MaTrendGateSignal
from gold_miner.signals.macro_pivot import MacroPivotSignalGenerator
from gold_miner.signals.monitor_signal import MonitorSignalGenerator
from gold_miner.signals.news_signal import NewsSignalGenerator
from gold_miner.signals.oil_signal import OilSignalGenerator
from gold_miner.signals.recent_events import RecentEventSignalGenerator
from gold_miner.signals.sentiment_signal import SentimentAnalyzer
from gold_miner.signals.technical import IntradayAnalyzer, TechnicalAnalyzer
from gold_miner.storage import get_store

_KEYWORD_RE = re.compile(r"[a-z]+|\d+|[一-鿿]+")
_PROJECT_DATA_DIR = Path(__file__).parents[3] / "data"


@dataclass
class AnalysisContext:
    """分析输入上下文."""

    days: int = 30
    with_news: bool = True
    with_sentiment: bool = True
    deep: bool = False
    risk_profile: str = "moderate"
    skip_tracking: bool = False
    skip_doctrine: bool = False
    skip_alerts: bool = False
    skip_dashboard: bool = False
    skip_notification: bool = False


@dataclass
class AnalysisResult:
    """分析输出结果."""

    bundle: SignalBundle = field(default_factory=SignalBundle)
    decision: dict[str, Any] = field(default_factory=dict)
    final_decision: dict[str, Any] = field(default_factory=dict)
    checks: list[RiskCheck] = field(default_factory=list)
    doctrine_ctx: dict[str, Any] = field(default_factory=dict)
    doctrine_result: Any = None
    prediction_id: str = ""
    market: MarketState = field(default_factory=MarketState)
    base_score: float = 0.0
    horizons: dict[str, Any] = field(default_factory=dict)
    before_doctrine: dict[str, Any] = field(default_factory=dict)
    equity: dict[str, Any] = field(default_factory=dict)
    r037_action: str | None = None
    usd_cny: float | None = None
    observed_at: datetime = field(default_factory=datetime.now)
    current_price: float = 0.0
    intl_price: float = 0.0  # 国际金价 (USD/oz)
    minsheng_accumulation_price: float = 0.0
    minsheng_accumulation_change_pct: str = ""
    gold_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    dxy_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    rate_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    silver_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    breakeven_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    news_raw: list[NewsItem] = field(default_factory=list)
    au_df: pd.DataFrame | None = None
    bull_opinion: AgentOpinion | None = None
    bear_opinion: AgentOpinion | None = None
    trade_decision: TradeDecision | None = None
    alerts: list[Any] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    experience_reminders: list[str] = field(default_factory=list)
    investor_profile: str = ""
    portfolio: dict[str, Any] = field(default_factory=dict)
    institutional_flow: dict[str, Any] = field(default_factory=dict)
    munger_models: list[dict[str, Any]] = field(default_factory=list)
    prepare_result: dict[str, Any] = field(default_factory=dict)
    profile_match: dict[str, Any] = field(default_factory=dict)
    conditional_order_review: list[dict[str, Any]] = field(default_factory=list)
    scenario_plan: dict[str, Any] = field(default_factory=dict)
    chanlun_summary: dict[str, Any] = field(default_factory=dict)  # 缠论结构摘要（报告板块）
    trend_gate: dict[str, Any] = field(default_factory=dict)  # MA50/100/200 长期趋势闸门状态（军规 r026 + 报告）
    intraday_data: dict[str, Any] | None = None  # SGE 1分钟分时原始数据（jdgold 免登录）
    intraday_summary: dict[str, Any] = field(default_factory=dict)  # 日内分时摘要（报告板块）


class AnalysisPipeline:
    """完整分析管线 — 对齐 CLAUDE.md/SKILL.md 9步流程.

    Steps:
        1. prepare        — 日历DOW校验 + 事件同步 + 深度新闻 + 数据采集
        2. generate_signals — 8维信号生成（含Polymarket+Anomaly）
        3. source_truth   — 来源验证 + 事实vs解释分类
        4. agent_debate   — 三方辩论产生待审查的原始建议
        5. doctrine_check — 军规 + 账户风控
        6. munger_models  — Munger思维模型选3个+仓位约束
        7. profile_match  — 投资者画像约束检查
        8. decide         — 交易建议 + 条件单审查
        9. plan           — 后续事件关注 + 情景预案 + Monitor创建
    """

    def __init__(self) -> None:
        self._steps: list[str] = [
            "prepare",
            "generate_signals",
            "source_truth",
            "agent_debate",
            "doctrine_check",
            "munger_models",
            "profile_match",
            "decide",
            "plan",
        ]

    def run(self, ctx: AnalysisContext | None = None) -> AnalysisResult:
        """执行完整分析管线 — 对齐 CLAUDE.md 9步流程."""
        import time

        ctx = ctx or AnalysisContext()
        result = AnalysisResult()
        result.messages.append(f"开始分析: days={ctx.days}, news={ctx.with_news}, sentiment={ctx.with_sentiment}")

        t0 = time.perf_counter()

        # Step 1: prepare — 日历校验 + 事件同步 + 深度新闻 + 数据采集
        self._step_prepare(ctx, result)
        t1 = time.perf_counter()
        logger.info(f"⏱ Step 1 信息准备: {t1 - t0:.1f}s")
        if result.gold_df.empty:
            result.messages.append("采集失败: 无法获取金价数据")
            return result

        # Step 2: generate_signals — 8维信号采集
        self._step_generate_signals(ctx, result)
        t2 = time.perf_counter()
        logger.info(f"⏱ Step 2 信号生成: {t2 - t1:.1f}s")

        # Step 3: source_truth — 来源验证 + 事实vs解释
        self._step_source_truth(ctx, result)
        t3 = time.perf_counter()
        logger.info(f"⏱ Step 3 来源验证: {t3 - t2:.1f}s")

        result.observed_at = datetime.now()
        self._step_agent_debate(ctx, result)
        t4 = time.perf_counter()
        logger.info(f"⏱ Step 4 Agent博弈: {t4 - t3:.1f}s")

        if not ctx.skip_doctrine:
            self._step_doctrine_check(ctx, result)
        else:
            self._step_risk_check(ctx, result)
        t5 = time.perf_counter()
        logger.info(f"⏱ Step 5 军规审查: {t5 - t4:.1f}s")

        self._step_munger_models(ctx, result)
        result.final_decision = constrain_position(result.final_decision, result.portfolio, result.horizons)
        t6 = time.perf_counter()
        logger.info(f"⏱ Step 6 Munger模型: {t6 - t5:.1f}s")

        self._step_profile_match(ctx, result)
        t7 = time.perf_counter()
        logger.info(f"⏱ Step 7 画像匹配: {t7 - t6:.1f}s")

        # Step 8: decide — 交易建议 + 条件单审查
        if not ctx.skip_dashboard:
            self._step_decide(ctx, result)
        t8 = time.perf_counter()
        logger.info(f"⏱ Step 8 交易决策: {t8 - t7:.1f}s")

        # Step 9: plan — 后续事件 + 情景预案 + Monitor
        self._step_plan(ctx, result)
        t9 = time.perf_counter()
        logger.info(f"⏱ Step 9 后续规划: {t9 - t8:.1f}s")

        logger.info(f"⏱ 管线总耗时: {t9 - t0:.1f}s")
        result.messages.append(f"⏱ 总耗时: {t9 - t0:.1f}s")

        return result

    # ------------------------------------------------------------------
    # Step 1: prepare — 日历校验 + 事件同步 + 深度新闻 + 数据采集
    # ------------------------------------------------------------------

    def _step_prepare(self, ctx: AnalysisContext, result: AnalysisResult) -> None:
        # 分析第一步前置同步 (P2, 2026-08-13): 已登录 + 超节流阈值才对账三账本, 非阻塞
        try:
            from gold_miner.data.jdgold_sync import maybe_pre_sync

            sync_report = maybe_pre_sync()
            if sync_report:
                # 对账报告 或 授权提醒 (未登录时返回提醒, 2026-08-22)
                logger.info(f"jdgold 同步:\n{sync_report}")
        except Exception:
            pass

        """Step 1: 信息准备 — 日历DOW校验 + 事件同步 + 深度新闻 + 7路数据采集 (4路并行)."""
        logger.info("[1/9] 信息准备 (4路并行: 日历校验+事件同步+深度新闻+数据采集)...")

        # 4个子步骤并行: 前3个是读操作/子进程, _collect_market_data 是HTTP采集
        # _sync_events_and_monitors 仅读取日历(无写操作), 可安全并行
        with ThreadPoolExecutor(max_workers=4) as pool:
            f_cal = pool.submit(self._validate_calendar, result)
            f_sync = pool.submit(self._sync_events_and_monitors, result)
            f_news = pool.submit(self._deep_news_queries, result)
            f_data = pool.submit(self._collect_market_data, ctx, result)

            # 等待全部完成, 收集异常
            for name, f in [("日历校验", f_cal), ("事件同步", f_sync),
                            ("深度新闻", f_news), ("数据采集", f_data)]:
                try:
                    f.result()
                except Exception as e:
                    logger.warning(f"[1/9] {name} 并行执行异常: {e}")

        logger.info("[1/9] 信息准备完成")

    # ---- Step 1 辅助方法 ----

    @staticmethod
    def _validate_calendar(result: AnalysisResult) -> None:
        """1.1 日历日期+钟点+覆盖度 + 官方 schedule 比对 (两个校验子进程并行)."""
        try:
            import subprocess
            import sys
            from concurrent.futures import ThreadPoolExecutor

            cwd = str(_PROJECT_DATA_DIR.parent)

            def _run_calendar() -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "scripts/validate_calendar_dates.py", "--ref-table", "30"],
                    capture_output=True, text=True, timeout=30, cwd=cwd,
                )

            def _run_bls() -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "scripts/validate_bls_schedule.py",
                     "--days-back", "7", "--days-ahead", "45", "--fail-on-error"],
                    capture_output=True, text=True, timeout=60, cwd=cwd,
                )

            # 两个校验子进程并行 (各自独立启动 Python + 网络, 串行会累加耗时)
            with ThreadPoolExecutor(max_workers=2) as pool:
                f_cal = pool.submit(_run_calendar)
                f_bls = pool.submit(_run_bls)
                try:
                    r = f_cal.result()
                except Exception as e:
                    logger.warning(f"[日历校验] validate_calendar_dates 执行失败: {e}")
                    r = None
                try:
                    s = f_bls.result()
                except Exception as e:
                    logger.warning(f"[官方日历比对] validate_bls_schedule 执行失败(降级跳过): {e}")
                    s = None

            if r is not None:
                output = r.stdout + r.stderr
                result.messages.append(f"[日历校验] {'✅ 通过' if r.returncode == 0 else '⚠️ 有警告/错误'}")
                logger.info(f"[日历校验] {'✅ 通过' if r.returncode == 0 else '⚠️ 有警告/错误，详见输出'}")
                if r.returncode != 0:
                    logger.warning(f"[日历校验] 警告/错误详情:\n{output[:500]}")
                result.prepare_result["calendar_validation"] = output[-800:]

            # 官方 schedule 比对 (validate_bls_schedule.py): TradingEconomics 源.
            # 拦截 "DOW 校验无法发现" 的日期偏移 (如 PPI 8/14 vs 官方 8/13).
            # 网络不可用 → 脚本内部降级 warning (exit 0); 日期不一致 → exit 1 阻断.
            if s is not None:
                s_out = s.stdout + s.stderr
                result.prepare_result["bls_schedule_validation"] = s_out[-800:]
                if s.returncode != 0:
                    result.messages.append("[官方日历比对] ❌ 发现宏观事件日期错误, 禁止继续分析")
                    logger.error(f"[官方日历比对] 宏观事件日期错误, 须先修正 calendar_events.jsonl:\n{s_out[:800]}")
                    result.prepare_result["calendar_validation_error"] = True
                else:
                    logger.info("[官方日历比对] ✅ 通过 (TE 官方日历日期一致)")
        except Exception as e:
            logger.warning(f"[日历校验] 执行失败: {e}")
            result.prepare_result["calendar_validation"] = f"执行失败: {e}"

    @staticmethod
    def _sync_events_and_monitors(result: AnalysisResult) -> None:
        """1.2 事件同步: 近期未记录结果的事件 + Monitor检查 + Staleness."""
        try:
            from gold_miner.advisor.early_warning import EarlyWarningEngine
            from gold_miner.data.calendar import EventCalendar

            cal = EventCalendar()
            ewe = EarlyWarningEngine(calendar=cal)

            recent = ewe.check_recent_results(lookback_days=7)
            monitors = ewe.get_active_monitors()
            stale = ewe.check_stale_events(lookback_days=7)

            result.prepare_result["recent_without_result"] = len(recent)
            result.prepare_result["active_monitors"] = len(monitors)
            result.prepare_result["stale_events"] = len(stale)

            logger.info(
                f"[事件同步] 未记录:{len(recent)} | 活跃Monitor:{len(monitors)} | "
                f"Stale:{len(stale)}"
            )
            for m in monitors[:20]:
                logger.debug(f"  Monitor: {m.name} | trigger={m.trigger_condition}")
        except Exception as e:
            logger.warning(f"[事件同步] 执行失败: {e}")

    @staticmethod
    def _deep_news_queries(result: AnalysisResult) -> None:
        """1.3 深度新闻搜索计划."""
        try:
            import subprocess
            import sys
            r = subprocess.run(
                [sys.executable, "-m", "src.gold_miner.sentinel", "--mode", "deep-news-queries"],
                capture_output=True, text=True, timeout=30,
                cwd=str(_PROJECT_DATA_DIR.parent),
            )
            output = r.stdout
            result.prepare_result["deep_news_queries"] = output[:2000]
            # 统计 P0/P1/P2 主题数
            import json as _json
            try:
                topics = _json.loads(output)
                p0_count = sum(1 for t in topics if t.get("priority") == "P0")
                result.prepare_result["deep_news_topic_count"] = len(topics)
                result.prepare_result["deep_news_p0_count"] = p0_count
                logger.info(f"[深度新闻] {len(topics)}个主题 ({p0_count} P0)")
            except Exception:
                logger.info("[深度新闻] 搜索计划已生成")
        except Exception as e:
            logger.warning(f"[深度新闻] 执行失败: {e}")

    def _collect_market_data(self, ctx: AnalysisContext, result: AnalysisResult) -> None:
        """1.4 9路并行数据采集 (gold/fx/intl/minsheng/dxy/rate/silver/breakeven/intraday)."""
        logger.info("[数据采集] 9路并行...")

        # 独立 fetcher 实例确保线程安全
        gold_fetcher = SpotGoldFetcher()
        intl_fetcher = SpotGoldFetcher()
        dxy_fetcher = MacroDataFetcher()
        rate_fetcher = MacroDataFetcher()
        silver_fetcher = MacroDataFetcher()
        be_fetcher = MacroDataFetcher()

        with ThreadPoolExecutor(max_workers=9) as pool:
            futures: dict[Future, str] = {
                pool.submit(gold_fetcher.fetch, days=ctx.days): "gold",
                pool.submit(SpotGoldFetcher().fetch_usd_cny_rate): "fx",
                pool.submit(intl_fetcher.fetch_international_quote): "intl",
                pool.submit(self._fetch_minsheng_accumulation_price): "minsheng",
                pool.submit(dxy_fetcher.fetch_dxy): "dxy",
                pool.submit(rate_fetcher.fetch_real_rate): "rate",
                pool.submit(silver_fetcher.fetch_silver): "silver",
                pool.submit(be_fetcher.fetch_breakeven): "breakeven",
                pool.submit(self._fetch_sge_intraday): "intraday",
            }

            raw: dict[str, Any] = {}
            for future in as_completed(futures):
                key = futures[future]
                try:
                    raw[key] = future.result()
                except Exception as e:
                    logger.debug(f"[collect] {key} 获取失败: {e}")
                    raw[key] = None

        # --- gold_df (必须成功, 失败时回退到积存金数据) ---
        gold_df = raw.get("gold")
        if gold_df is None or gold_df.empty:
            logger.warning("现货黄金数据获取失败，回退到积存金历史数据")
            from gold_miner.data.jd_accumulation_gold import JdAccumulationGoldFetcher
            try:
                jd_fetcher = JdAccumulationGoldFetcher(bank="MS")
                jd_df = jd_fetcher.fetch(days=ctx.days)
                if jd_df is not None and not jd_df.empty:
                    from gold_miner.data.gold_quality import domestic_history

                    gold_df = jd_df.copy()
                    if "open" not in gold_df.columns:
                        gold_df["open"] = gold_df["close"]
                    if "high" not in gold_df.columns:
                        gold_df["high"] = gold_df["close"]
                    if "low" not in gold_df.columns:
                        gold_df["low"] = gold_df["close"]
                    if "volume" not in gold_df.columns:
                        gold_df["volume"] = 0
                    end = datetime.now()
                    gold_df = domestic_history(gold_df, end - timedelta(days=ctx.days), end, "jd_ms")
                    if gold_df.empty:
                        logger.error("积存金回退数据不符合人民币日线校验")
                        return
                    logger.warning("使用积存金日线，暂停上金所预测记录与结算")
                else:
                    logger.error("积存金回退也失败，无法继续")
                    return
            except Exception as e:
                logger.error(f"积存金回退异常: {e}")
                return
        result.usd_cny = raw.get("fx")
        result.gold_df = gold_df
        result.current_price = gold_df["close"].iloc[-1]
        logger.info(f"国内金价: {result.current_price:.2f} 元/克")

        # --- 国际金价 ---
        try:
            intl_quote = raw.get("intl")
            if intl_quote and isinstance(intl_quote, list) and intl_quote[0].get("price"):
                result.intl_price = intl_quote[0]["price"]
                logger.info(
                    f"国际金价 XAU/USD: {result.intl_price:.2f} 美元/盎司 "
                    f"({intl_quote[0].get('name', '伦敦金')})"
                )
        except Exception as e:
            logger.debug(f"国际金价解析失败: {e}")

        # --- 积存金 ---
        ms_price = raw.get("minsheng")
        if ms_price:
            result.minsheng_accumulation_price = ms_price.price
            result.minsheng_accumulation_change_pct = ms_price.change_pct
            logger.info(
                f"民生银行积存金: {result.minsheng_accumulation_price:.2f} 元/克 "
                f"({result.minsheng_accumulation_change_pct})"
            )

        # --- 宏观数据 ---
        result.dxy_df = raw.get("dxy") if raw.get("dxy") is not None else pd.DataFrame()
        result.rate_df = raw.get("rate") if raw.get("rate") is not None else pd.DataFrame()
        result.silver_df = raw.get("silver") if raw.get("silver") is not None else pd.DataFrame()
        result.breakeven_df = raw.get("breakeven") if raw.get("breakeven") is not None else pd.DataFrame()

        # --- SGE 1分钟分时 (日内走势, 可选) ---
        intraday = raw.get("intraday")
        if intraday and intraday.get("points"):
            result.intraday_data = intraday
            last_pt = intraday["points"][-1]
            logger.info(
                f"SGE分时: {len(intraday['points'])} 点, 数据截至 "
                f"{last_pt['date']} {last_pt['time']}, 现价 {last_pt['price']:.2f}"
            )
        else:
            logger.debug("SGE分时无数据 (接口不可用), 日内板块降级跳过")

        if not result.rate_df.empty:
            logger.info(f"实际利率最新: {result.rate_df['value'].iloc[-1]:.2f}%")
        if not result.breakeven_df.empty:
            logger.info(f"通胀预期最新: {result.breakeven_df['value'].iloc[-1]:.2f}%")
        if not result.silver_df.empty:
            logger.info(f"白银最新价: {result.silver_df['value'].iloc[-1]:.2f}")

        # 价格预警 (可选)
        if not ctx.skip_alerts:
            try:
                alert_mgr = PriceAlert()
                silver_price = (
                    result.silver_df["value"].iloc[-1]
                    if not result.silver_df.empty else None
                )
                result.alerts = alert_mgr.check_all(
                    gold_df=result.gold_df,
                    dxy_df=result.dxy_df,
                    silver_price=silver_price,
                )
            except Exception as e:
                logger.debug(f"价格预警检查异常: {e}")

        logger.info("[1/9] 数据采集完成")

    def _fetch_minsheng_accumulation_price(self) -> JdGoldPrice | None:
        """抓取民生银行积存金当前价格."""
        try:
            return JdAccumulationGoldFetcher(bank="MS").fetch_price()
        except Exception as e:
            logger.debug(f"民生银行积存金价格获取失败: {e}")
            return None

    @staticmethod
    def _fetch_sge_intraday() -> dict[str, Any] | None:
        """抓取 SGE 1分钟分时走势 (jdgold 免登录, 失败返回 None 不阻断)."""
        try:
            from gold_miner.data.jdgold_client import fetch_sge_intraday

            return fetch_sge_intraday()
        except Exception as e:
            logger.debug(f"SGE分时获取失败: {e}")
            return None

    @staticmethod
    def _portfolio_gold_pct(portfolio: dict[str, Any] | None, current_price: float) -> float:
        """当前黄金市值 / total_funds."""
        if not portfolio or current_price <= 0:
            return 0.0
        limits = portfolio.get("limits") or {}
        total_funds = float(limits.get("total_funds") or 0)
        if total_funds <= 0:
            return 0.0
        grams = 0.0
        for pos in (portfolio.get("positions") or {}).values():
            if isinstance(pos, dict):
                grams += float(pos.get("grams") or 0)
        return (grams * current_price) / total_funds

    @staticmethod
    def _has_active_stop_order() -> bool:
        """是否存在 active 的 OCO/止损类条件单."""
        path = _PROJECT_DATA_DIR / "private" / "conditional_orders.jsonl"
        if not path.exists():
            return False
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                import json as _json
                row = _json.loads(line)
                if row.get("status") != "active":
                    continue
                if row.get("type") == "oco" or row.get("direction") in ("卖出", "sell"):
                    return True
                oco = row.get("oco") or {}
                if oco.get("stop_loss"):
                    return True
        except Exception as e:
            logger.debug(f"读取条件单失败: {e}")
        return False

    @staticmethod
    def _near_high_impact_event(days: int = 2) -> bool:
        """未来 days 天内是否有中高影响宏观事件（FOMC/CPI/PCE/NFP 等）."""
        try:
            from gold_miner.data.calendar import EventCalendar, EventImpact

            cal = EventCalendar()
            upcoming = cal.get_upcoming(days=days, min_impact=EventImpact.MEDIUM)
            high_types = {
                "fed_rate", "cpi", "pce", "nfp", "fomc", "ppi",
            }
            for e in upcoming:
                et = getattr(e.event_type, "value", str(e.event_type)).lower()
                if et in high_types or e.impact in (EventImpact.HIGH, EventImpact.EXTREME):
                    return True
                name = (e.name or "").upper()
                if any(k in name for k in ("FOMC", "CPI", "PCE", "非农", "利率决议")):
                    return True
        except Exception as e:
            logger.debug(f"near_data_event 检查失败: {e}")
        return False

    def _has_recent_high_impact_event(self, hours: int = 24, lookback_days: int | None = None) -> bool:
        """近 hours 小时内是否刚公布中高影响宏观事件（用于 r033/r034 数据落地判断）.

        lookback_days 覆盖 hours 换算（hours//24 向上取整，默认 24h→1 天）。
        """
        try:

            from gold_miner.data.calendar import EventCalendar, EventImpact

            if lookback_days is None:
                lookback_days = max(1, -(-hours // 24))
            cal = EventCalendar()
            recent = cal.get_recent_events_with_results(lookback_days=lookback_days)
            high_types = {"fed_rate", "cpi", "pce", "nfp", "fomc", "ppi"}
            for e in recent:
                et = getattr(e.event_type, "value", str(e.event_type)).lower()
                if et not in high_types and e.impact not in (EventImpact.HIGH, EventImpact.EXTREME):
                    continue
                if e.actual:  # 有 actual 说明已落地
                    return True
        except Exception as e:
            logger.debug(f"data_event_recent 检查失败: {e}")
        return False

    def _recent_data_landed_mild(self, lookback_days: int = 1) -> bool:
        """近 lookback_days 天公布的宏观数据结果是否温和/符合预期（市场已预先定价）.

        判定：存在带 actual 的中高影响事件，且 actual 文本包含"符合预期/温和/回落"等预先定价特征词。
        注意：这是启发式判断，供 r033/r034 提示用；方向性判定以写入时 gold_bias 为准。
        """
        try:
            from gold_miner.data.calendar import EventCalendar

            cal = EventCalendar()
            recent = cal.get_recent_events_with_results(lookback_days=lookback_days)
            mild_markers = ("符合预期", "温和", "回落", "符预期", "略低", "中性", "预期内")
            for e in recent:
                et = getattr(e.event_type, "value", str(e.event_type)).lower()
                if et not in {"fed_rate", "cpi", "pce", "nfp", "fomc", "ppi"}:
                    continue
                if not e.actual:
                    continue
                if any(m in (e.actual or "") for m in mild_markers):
                    return True
        except Exception as e:
            logger.debug(f"data_landed_mild 检查失败: {e}")
        return False

    def _repeated_buy_within(self, hours: int = 24) -> bool:
        """近 hours 小时内是否已多次连续买入（用于 r033 重复追买警示，默认 24h）."""
        try:
            import re
            from datetime import datetime, timedelta, timezone
            from pathlib import Path

            log_path = Path("data/private/trade_log.md")
            if not log_path.exists():
                return False
            # 读取 jdgold 追记的 BUY_GOLD 行（近24h内 ≥2 笔买入）
            buys = 0
            now = datetime.now(UTC)
            cst = timezone(timedelta(hours=8))  # trade_log 时间戳为北京时间 (UTC+8)
            for line in log_path.read_text().splitlines():
                if "BUY_GOLD" not in line or "| COMPLETE |" not in line:
                    continue
                # 时间列格式: YYYY-MM-DD HH:MM
                m = re.search(r"\| (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) \|", line)
                if not m:
                    continue
                try:
                    t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=cst).astimezone(UTC)
                except ValueError:
                    continue
                if (now - t).total_seconds() <= hours * 3600:
                    buys += 1
            return buys >= 2
        except Exception as e:
            logger.debug(f"repeated_buy 检查失败: {e}")
            return False

    @staticmethod
    def _near_20d_high(gold_df: Any) -> bool:
        """是否处于区间上沿：现价距 20 日高点 <3%（r034 高位震荡判定）."""
        try:
            if gold_df is None or len(gold_df) < 2:
                return False
            last = float(gold_df["close"].iloc[-1])
            high20 = float(gold_df["close"].tail(20).max())
            if high20 <= 0:
                return False
            return (high20 - last) / high20 < 0.03
        except Exception as e:
            logger.debug(f"near_range_high 检查失败: {e}")
            return False

    @staticmethod
    def _smart_money_outflow(flow_info: dict) -> bool:
        """聪明钱是否流出（r034）：机构流状态 outflow，或 COT减仓/聪明钱综合信号偏空.

        与 institutional_flow 证据标签对齐：cot_outflow(-0.85) / smart_money_composite(score偏空)。
        """
        try:
            if flow_info:
                if flow_info.get("status") == "outflow":
                    return True
                for e in flow_info.get("evidence", []) or []:
                    if e.get("label") in ("cot_outflow", "smart_money_composite"):
                        try:
                            if float(e.get("contribution", 0)) <= -0.3:
                                return True
                        except (TypeError, ValueError):
                            continue
        except Exception as e:
            logger.debug(f"smart_money_outflow 检查失败: {e}")
        return False

    # 缠论需足够 K 线才能形成笔/中枢结构：600 自然日 ≈ 400 根日线，
    # 实测短窗口(43 根)仅 0 笔、600 天可产出 4 笔 + 1 中枢 + 买卖点。
    _CHANLUN_HISTORY_DAYS = 600

    @staticmethod
    def _fetch_chanlun_history(gold_df: pd.DataFrame) -> pd.DataFrame:
        """拉取缠论专用长历史窗口；失败时回退当前 gold_df.

        背景: scan 的 gold_df 由 --days 30 控制，实际仅 ~22 根日线，
        既 <30 根触发 DATA_GAP 静默吞掉板块，也远不足以形成结构。
        """
        try:
            hist = SpotGoldFetcher().fetch(days=AnalysisPipeline._CHANLUN_HISTORY_DAYS)
            if hist is not None and not hist.empty and len(hist) >= 30:
                logger.info(f"缠论历史窗口: {len(hist)} 根日线")
                return hist
        except Exception as e:
            logger.warning(f"缠论长历史拉取失败，回退短窗口: {e}")
        return gold_df

    @staticmethod
    def _fetch_trend_gate_history(gold_df: pd.DataFrame) -> pd.DataFrame:
        """拉取长期均线闸门专用长历史窗口；失败时回退当前 gold_df.

        背景: MA200 需要 ≥200 根日线, 但 scan 的 gold_df 仅 ~22 根 (--days 30)。
        复用缠论同一长历史窗口 (600 天), 保证均线计算稳定。
        """
        try:
            hist = SpotGoldFetcher().fetch(days=AnalysisPipeline._CHANLUN_HISTORY_DAYS)
            if hist is not None and not hist.empty and len(hist) >= AnalysisPipeline._CHANLUN_HISTORY_DAYS // 3:
                logger.info(f"趋势闸门历史窗口: {len(hist)} 根日线")
                return hist
        except Exception as e:
            logger.warning(f"趋势闸门长历史拉取失败，回退短窗口: {e}")
        return gold_df

    # ------------------------------------------------------------------
    # Step 2: 信号生成 (8维)
    # ------------------------------------------------------------------

    def _step_generate_signals(self, ctx: AnalysisContext, result: AnalysisResult) -> None:
        """Step 2: 信号生成 — 全部并行 (含Monitor+新闻原文+LLM)."""
        logger.info("[2/9] 信号生成 (全并行)...")

        bundle = SignalBundle()

        with ThreadPoolExecutor(max_workers=14) as pool:
            futures: dict[Future, str] = {}

            # ---- Phase 1: 所有独立信号生成器 + Monitor + 新闻原文 全部并行 ----

            # Monitor 触发条件评估 (从串行前置改为并行)
            futures[pool.submit(self._evaluate_active_monitors, result)] = "monitor_eval"

            # 技术面
            futures[pool.submit(
                lambda: TechnicalAnalyzer(result.gold_df).generate_signals()
            )] = "technical"

            # 日内分时分析 (SGE 1分钟, 数据在 Step1 已采集; 失败/无数据输出空列表)
            def _intraday_task() -> list[Signal]:
                gen = IntradayAnalyzer(result.intraday_data)
                result.intraday_summary = gen.summary_dict()  # 供报告板块渲染
                return gen.generate_signals()

            futures[pool.submit(_intraday_task)] = "intraday"

            # K线形态识别 (独立模块, 信号归 dimension="technical")
            futures[pool.submit(
                lambda: CandlestickPatternDetector(result.gold_df).generate_signals()
            )] = "candlestick"

            # 缠论结构分析 (K线结构增强: 分型/笔/中枢/背驰/买卖点, 信号归 dimension="technical")
            def _chanlun_task() -> list[Signal]:
                # 短窗口(如 --days 30 → ~22 根日线)不足以形成笔/中枢，
                # 且 <30 根会触发 DATA_GAP 导致板块静默消失 → 独立拉长历史。
                chanlun_df = self._fetch_chanlun_history(result.gold_df)
                gen = ChanlunSignalGenerator(chanlun_df, symbol="Au99.99", name="黄金")
                result.chanlun_summary = gen.summary_dict()  # 供报告板块渲染
                return gen.generate_signals()

            futures[pool.submit(_chanlun_task)] = "chanlun"

            # 长期均线趋势闸门 (MA50/100/200, 需 ≥200 根日线 → 独立拉长历史)
            def _trend_gate_task() -> list[Signal]:
                gate_df = self._fetch_trend_gate_history(result.gold_df)
                result.market = market_state(gate_df, result.rate_df, datetime.now())
                gen = MaTrendGateSignal(gate_df)
                result.trend_gate = gen.analyze()  # 供军规 r026 ctx + 报告板块
                return gen.generate_signals()

            futures[pool.submit(_trend_gate_task)] = "trend_gate"

            # 基本面
            futures[pool.submit(
                lambda: FundamentalAnalyzer(
                    gold_df=result.gold_df,
                    dxy_df=result.dxy_df,
                    rate_df=result.rate_df,
                    silver_df=result.silver_df,
                    breakeven_df=result.breakeven_df,
                ).generate_signals()
            )] = "fundamental"

            # 消息面: 信号 + 新闻原文 (并行拉取, 消除重复)
            if ctx.with_news:
                futures[pool.submit(
                    lambda: NewsSignalGenerator().fetch_and_analyze(hours=24)
                )] = "news"
                # 新闻原文并行拉取 (原在主线程重复拉取, 现在并行)
                futures[pool.submit(self._fetch_raw_news)] = "news_raw"

            # 情绪面
            if ctx.with_sentiment:
                futures[pool.submit(self._fetch_and_generate_sentiment)] = "sentiment"

            # ETF 资金流
            futures[pool.submit(
                lambda: EtfFlowSignalGenerator().generate_signals()
            )] = "etf"

            # COT 聪明钱
            futures[pool.submit(
                lambda: CotSignalGenerator().generate_signals()
            )] = "cot"

            # jdgold 资金炸弹 (分钟级大单资金流, 补 COMEX 模拟窟窿, P3 2026-08-13)
            futures[pool.submit(
                lambda: JdFundBombSignalGenerator().generate_signals()
            )] = "jd_fund_bomb"

            # jdgold 大V加仓榜 (散户黄金情绪代理, P3 2026-08-13)
            futures[pool.submit(
                lambda: JdBloggerSentimentSignalGenerator().generate_signals()
            )] = "jd_blogger_rank"

            # 油价传导 (通胀预期→利率预期渠道)
            futures[pool.submit(
                lambda: OilSignalGenerator().generate_signals()
            )] = "oil"

            # 聪明钱合成: 13F / 投行 / COMEX 大户 / 综合
            # 投行目标价只接受美元/盎司现货，缺失时保留独立资金流数据。
            spot_for_inst = result.intl_price or None
            futures[pool.submit(
                lambda s=spot_for_inst: InstitutionalSignalGenerator(
                    current_spot=s
                ).generate_signals()
            )] = "smart_money"

            # 经济日历
            futures[pool.submit(
                lambda: EconomicCalendarSignalGenerator().generate_signals()
            )] = "economic_calendar"

            # 事件结果驱动
            futures[pool.submit(self._generate_event_driven_signals)] = "event_driven"

            # 近期事件时效性加权
            futures[pool.submit(
                lambda: RecentEventSignalGenerator().generate_signals()
            )] = "recent_events"

            # 宏观政策转向多线汇聚 (跨类别线索 → 同一剧本)
            futures[pool.submit(
                lambda: MacroPivotSignalGenerator().generate_signals()
            )] = "macro_pivot"

            # Monitor 触发结果
            futures[pool.submit(
                lambda: MonitorSignalGenerator().generate_signals()
            )] = "monitor"

            # ---- 收集 Phase 1 ----
            batch_results: dict[str, list[Signal]] = {}
            news_raw_items: list = []
            for future in as_completed(futures):
                key = futures[future]
                try:
                    result_or_sigs = future.result()
                    if key == "sentiment":
                        sigs, au_df = result_or_sigs if isinstance(result_or_sigs, tuple) else (result_or_sigs, None)
                        if au_df is not None:
                            result.au_df = au_df
                        batch_results[key] = sigs or []
                    elif key == "news_raw":
                        news_raw_items = result_or_sigs or []
                        logger.debug(f"[2/9] news_raw: {len(news_raw_items)} 条")
                    elif key == "monitor_eval":
                        pass  # side-effect only
                    else:
                        batch_results[key] = result_or_sigs or []
                    logger.debug(f"[2/9] {key}: {len(batch_results.get(key, []))} 个信号")
                except Exception as e:
                    logger.warning(f"[2/9] {key} 信号生成异常: {e}")
                    if key not in ("news_raw", "monitor_eval"):
                        batch_results[key] = []

            # ---- 注入信号 ----
            for key, sigs in batch_results.items():
                for sig in sigs:
                    bundle.add(sig)
                if key != "sentiment":
                    logger.info(f"{key}信号: {len(sigs)} 个")

            news_signals = batch_results.get("news", [])
            logger.info(f"消息面信号: {len(news_signals)} 个")
            logger.info(f"情绪面信号: {len(batch_results.get('sentiment', []))} 个")

            # 新闻原文 (pool 内已拉取, 仅需做 sentiment 分析)
            result.news_raw = []
            if ctx.with_news and news_raw_items:
                try:
                    nf = NewsFetcher()
                    result.news_raw = nf.analyze_sentiment(news_raw_items)
                except Exception:
                    result.news_raw = news_raw_items

            # ---- Phase 2: DeepSeek 与 Phase 1 信号注入并行 ----
            deepseek_future: Future | None = None
            if ctx.deep and news_signals:
                deepseek_future = pool.submit(
                    self._run_deepseek_analysis, news_signals, bundle
                )

            # 所有已接收信号共用一次最终评分。
            if deepseek_future:
                try:
                    deep_sig = deepseek_future.result()
                    if deep_sig:
                        bundle.add(deep_sig)
                        logger.info(
                            f"DeepSeek 分析完成: {deep_sig.direction.value} "
                            f"(置信度 {deep_sig.strength.value})"
                        )
                except Exception as e:
                    logger.warning(f"DeepSeek分析异常: {e}")

        result.base_score = ScoringEngine().score(bundle).composite_score
        ScoringEngine(result.market.weights).score(bundle)
        result.horizons = horizon_plan(bundle, result.trend_gate, result.market)
        logger.info(f"综合评分: {bundle.composite_score:+.2f} | 置信度: {bundle.confidence:.0%}")
        result.bundle = bundle
        logger.info("[2/9] 信号生成完成")

    # ---- 信号生成辅助方法 (线程池中执行) ----

    @staticmethod
    def _generate_event_driven_signals() -> list[Signal]:
        """事件结果驱动信号 (线程安全)."""
        from gold_miner.signals.event_driven import EventDrivenSignalGenerator

        return EventDrivenSignalGenerator().generate_post_event_signals_from_calendar(
            lookback_days=7,
        )

    @staticmethod
    def _fetch_and_generate_sentiment() -> tuple[list[Signal], pd.DataFrame | None]:
        """情绪面: AU期货 (优先) → 现货OHLCV降级 (兜底)."""
        au_df = None
        try:
            sentiment_fetcher = SentimentDataFetcher()
            au_df = sentiment_fetcher.fetch_au_futures(lookback=60)
        except Exception as e:
            logger.warning(f"AU期货数据获取失败，降级到现货OHLCV: {e}")

        # 降级: 期货数据不足时用 SpotGoldFetcher
        if au_df is None or au_df.empty or len(au_df) < 5:
            try:
                from gold_miner.data.spot_gold import SpotGoldFetcher
                au_df = SpotGoldFetcher().fetch(days=90)
                logger.info(f"情绪面降级: 现货OHLCV {len(au_df)} 条")
            except Exception as e2:
                logger.warning(f"情绪面降级也失败: {e2}")
                return [], None

        analyzer = SentimentAnalyzer(au_df=au_df)
        return analyzer.generate_signals(), au_df

    def _evaluate_active_monitors(self, result: AnalysisResult) -> None:
        """评估 active monitor 触发条件，已触发则关闭."""
        try:
            from gold_miner.data.calendar import EventCalendar

            cal = EventCalendar()
            active = cal.get_active_monitors()
            if not active:
                return

            mctx = MonitorContext(
                gold_price=result.current_price,
                minsheng_price=result.minsheng_accumulation_price,
                xauusd=result.intl_price,
            )
            evaluator = MonitorEvaluator(calendar=cal)
            closed = evaluator.evaluate_and_close(active, mctx)

            if closed:
                logger.info(
                    f"[Monitor] {len(closed)} 个触发: "
                    f"{', '.join(m.name for m, _ in closed)}"
                )
        except Exception as e:
            logger.debug(f"active monitor 评估异常: {e}")

    # ---- Step 2 并行辅助方法 ----

    @staticmethod
    def _fetch_raw_news() -> list:
        """拉取新闻原文 — 与信号生成并行, 消除主线程重复拉取.

        Returns:
            list[NewsItem]: 原始新闻列表 (不做 sentiment 分析)
        """
        try:
            nf = NewsFetcher()
            return nf.fetch_latest(max_results=6)
        except Exception:
            return []

    @staticmethod
    def _run_deepseek_analysis(
        news_signals: list[Signal], bundle: SignalBundle
    ) -> Signal | None:
        """DeepSeek LLM 深度新闻分析 — 独立 worker, 与信号生成+打分并行.

        Args:
            news_signals: 消息面信号列表
            bundle: 当前信号束 (用于计算 pre_score 方向参考)

        Returns:
            Signal | None: DeepSeek 分析信号
        """
        try:
            llm = LLMClient()
            news_text = "\n".join(
                f"- [{s.metadata.get('source', '?')}] {s.description}"
                for s in news_signals
            )[:3000]
            bullish = sum(1 for s in bundle.signals
                          if s.direction == SignalDirection.BULLISH)
            bearish = sum(1 for s in bundle.signals
                         if s.direction == SignalDirection.BEARISH)
            pre_score = (bullish - bearish) / max(len(bundle.signals), 1)
            llm_result = llm.analyze_article(
                text=news_text,
                rule_sentiment=(
                    "bullish" if pre_score > 0.1
                    else "bearish" if pre_score < -0.1
                    else "neutral"
                ),
                rule_score=pre_score,
            )
            if llm_result and not llm_result.get("parse_error"):
                direction = llm_result.get("sentiment", "neutral")
                conf = llm_result.get("confidence", 0.5)
                score_impact = conf if direction == "bullish" else -conf
                return Signal(
                    name="DeepSeek 新闻深度分析",
                    dimension="news",
                    direction=(
                        SignalDirection.BULLISH if direction == "bullish"
                        else SignalDirection.BEARISH if direction == "bearish"
                        else SignalDirection.NEUTRAL
                    ),
                    strength=(
                        SignalStrength.MODERATE if conf > 0.6
                        else SignalStrength.WEAK
                    ),
                    score=round(score_impact, 2),
                    description=llm_result.get("reasoning", "")[:150],
                )
        except Exception as e:
            logger.warning(f"DeepSeek 分析异常: {e}")
        return None

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Step 3: 来源验证 + 事实vs解释
    # ------------------------------------------------------------------

    def _step_source_truth(self, ctx: AnalysisContext, result: AnalysisResult) -> None:
        """来源验证 — 跨维度一致性检查 + source tier 覆盖审计 + 事实vs解释分类."""
        logger.info("[3/9] 来源验证...")

        bundle = result.bundle
        if not bundle.signals:
            logger.info("[3/9] 无信号，跳过来源验证")
            return

        # --- 0. 自动分类事实/解释 (程序化规则，不走 LLM) ---
        self._classify_fact_types(bundle)

        warnings: list[str] = []

        # --- 1. Source tier 覆盖审计 ---
        tier_coverage = self._audit_source_tiers(bundle)
        for dim, tiers in tier_coverage.items():
            dim_zh = dimension_label(dim)
            if not tiers:
                warnings.append(f"[source_tier] {dim_zh} 维度缺少来源标注")
            elif all(t in ("T3", "unknown") for t in tiers):
                warnings.append(f"[source_tier] {dim_zh} 维度全部为低可信源 (T3/unknown)")

        # --- 2. 跨维度方向一致性 ---
        inconsistencies = self._check_cross_dimension_consistency(bundle)
        warnings.extend(inconsistencies)

        # --- 3. 调整置信度 ---
        if inconsistencies:
            penalty = min(len(inconsistencies) * 0.05, 0.15)
            old_conf = bundle.confidence
            bundle.confidence = max(0.1, bundle.confidence - penalty)
            logger.info(
                f"[3/9] 跨维度不一致 ({len(inconsistencies)}项)，"
                f"置信度 {old_conf:.0%} → {bundle.confidence:.0%}"
            )

        for w in warnings:
            result.messages.append(f"[source_truth] {w}")
            logger.info(f"  {w}")

        if not warnings:
            logger.info("[3/9] 来源验证通过，无异常")
        else:
            logger.info(f"[3/9] 来源验证完成 ({len(warnings)} 项提醒)")

        # --- 4. 程序化维度方向总览表（防止手动计数错误） ---
        table = bundle.format_dimension_table()
        result.messages.append(table)
        logger.info(f"\n{table}")

        bull_dims, bear_dims, disp_dims, insuf_dims = bundle.dimension_direction_counts()
        disp_note = f" | {disp_dims}维分歧" if disp_dims > 0 else ""
        logger.info(
            f"  维度方向汇总: {bull_dims}维看多 | {bear_dims}维看空{disp_note} | {insuf_dims}维数据不足"
        )

        # --- 4a. 缠论结构板块 (K线结构增强: 中枢/买卖点/背驰) ---
        if result.chanlun_summary:
            chanlun_block = self._format_chanlun_structure(result.chanlun_summary)
            if chanlun_block:
                result.messages.append(chanlun_block)
                logger.info(f"\n{chanlun_block}")

        # --- 4a-2. 日内分时板块 (SGE 1分钟: 动能/位置/振幅 + 三段时段节奏) ---
        if result.intraday_summary:
            intraday_block = self._format_intraday_structure(result.intraday_summary)
            slot_lines = self._intraday_slot_lines(result.intraday_data)
            if intraday_block and slot_lines:
                intraday_block = intraday_block + "\n" + "\n".join(slot_lines)
            if intraday_block:
                result.messages.append(intraday_block)
                logger.info(f"\n{intraday_block}")

        # --- 4a-3. 三日走势板块 (国内SGE近3交易收盘+逐日涨跌, 报告开头行情回顾 §1.0.1) ---
        three_day = self._build_three_day_block(result.gold_df, result.current_price)
        if three_day:
            result.messages.append(three_day)
            logger.info(f"\n{three_day}")

        # --- 4b. 信号快照落盘 (供 adaptive_gold_monitor 理由引擎读取) ---
        try:
            from gold_miner.signals.snapshot import save_signal_snapshot
            save_signal_snapshot(bundle, getattr(result, "current_price", 0.0))
        except Exception as e:
            logger.warning(f"[3/9] 信号快照落盘失败: {e}")

        # --- 5. 事实/解释分类汇总 ---
        self._print_fact_type_summary(bundle)

    @staticmethod
    def _format_intraday_structure(summary: dict) -> str:
        """格式化日内分时板块 - 夜盘/日盘区间 + 现价位置 + 30分钟动能.

        数据缺失时仍输出一行原因，避免板块静默消失。
        """
        gap = summary.get("gap")
        if gap:
            return "⏱️ 日内分时（SGE 1分钟 · 当前交易日）\n  ⚠️ 本次跳过：" + str(gap)

        lines = ["⏱️ 日内分时（SGE 1分钟 · 当前交易日 · 技术面参考）"]
        night_range = summary.get("night_range")
        if night_range:
            lines.append(
                f"  夜盘区间: {night_range[0]:.2f} - {night_range[1]:.2f}"
                f"（{summary.get('night_points', 0)} 点）"
            )
        amplitude = summary.get("amplitude_pct")
        amp_text = f" | 振幅 {amplitude:.2f}%" if amplitude is not None else ""
        lines.append(
            f"  日内区间: 低 {summary['day_low']:.2f} | 高 {summary['day_high']:.2f}"
            f" | 现价 {summary['last_price']:.2f}（{summary['last_time']}）{amp_text}"
        )
        position = summary.get("position", 0.5)
        pos_desc = (
            "区间上沿" if position >= 0.8 else
            "区间偏上" if position >= 0.6 else
            "区间中轴" if position > 0.4 else
            "区间偏下" if position > 0.2 else "区间下沿"
        )
        momentum = summary.get("momentum_30m_pct", 0.0)
        mom_desc = "走强" if momentum > 0.05 else ("走弱" if momentum < -0.05 else "走平")
        dev = summary.get("dev_vs_vwap_pct", 0.0)
        lines.append(
            f"  现价位置: {position:.0%}（{pos_desc}）| 30分钟动能 {momentum:+.2f}%（{mom_desc}）"
            f" | 较日内均价 {'上方' if dev >= 0 else '下方'} {abs(dev):.2f}%"
        )
        up_ratio = summary.get("up_ratio", 0.5)
        lines.append(
            f"  涨跌节奏: 上涨 {summary.get('up_minutes', 0)} 分钟 / 下跌 "
            f"{summary.get('down_minutes', 0)} 分钟（上涨占比 {up_ratio:.0%}）"
        )
        if summary.get("stale"):
            lines.append(f"  ⚠️ 数据截至 {summary['last_time']}（休市/盘外，分时冻结）")
        return "\n".join(lines)

    @staticmethod
    def _build_three_day_block(gold_df: pd.DataFrame, current_price: float) -> str:
        """近3个交易日收盘/现价 + 逐日涨跌 — 报告开头「三日走势」数据（§1.0.1）.

        口径: 国内 SGE Au99.99 元/克（与民生积存金同源联动）; scan 日线末 bar 为
        当日盘中则按现价标注. 数据不足 3 根时输出可用根数, 不抛错.
        """
        from datetime import datetime

        if gold_df is None or gold_df.empty or "close" not in gold_df.columns:
            return ""
        df = gold_df.copy()
        if "timestamp" in df.columns:
            df = df.sort_values("timestamp").reset_index(drop=True)
        closes = df["close"].astype(float)
        pct = closes.pct_change() * 100.0
        n_tail = min(3, len(df))
        today = datetime.now().date()
        lines = ["📈 三日走势（国内 SGE ¥/g，与积存金同源联动）"]
        for j in range(n_tail):
            gl = len(df) - n_tail + j
            close = closes.iloc[gl]
            chg = pct.iloc[gl]
            chg_s = f"{chg:+.2f}%" if pd.notna(chg) else " —"
            is_today = False
            if "timestamp" in df.columns:
                ts = pd.Timestamp(df["timestamp"].iloc[gl])
                date_s = ts.strftime("%m-%d")
                is_today = ts.date() == today
                mark = "现" if is_today else "收"
            else:
                date_s = "-"
                mark = "收"
            row = f"  {date_s} {mark} {close:.2f}  {chg_s}"
            if is_today:
                row += "  ← 今日盘中"
            lines.append(row)
        return "\n".join(lines)

    @staticmethod
    def _intraday_slot_lines(intraday: dict | None) -> list[str]:
        """日内 SGE 三段（夜盘/早盘/午后）时段涨跌节奏 — 报告开头「日内走势」数据（§1.0.2）.

        消费与 IntradayAnalyzer 同源 points; 仅描述盘中状态, 不构成独立趋势 (r033).
        """
        points = [
            p for p in ((intraday or {}).get("points") or [])
            if p.get("price") and p.get("time") and p.get("date")
        ]
        if not points:
            return []

        def slot_of(t: str) -> str | None:
            if t >= "20:00" or t <= "02:30":
                return "夜盘"
            if "09:00" <= t <= "11:30":
                return "早盘"
            if "13:30" <= t <= "15:30":
                return "午后"
            return None

        bucket: dict[str, list[float]] = {"夜盘": [], "早盘": [], "午后": []}
        for p in points:
            s = slot_of(p["time"])
            if s:
                bucket[s].append(float(p["price"]))
        last_t = points[-1]["time"]
        lines = ["  ▶ 日内分时段节奏（SGE 三段: 夜盘/早盘/午后）"]
        for label, start_hm in (("夜盘", "20:00"), ("早盘", "09:00"), ("午后", "13:30")):
            ps = bucket[label]
            if not ps:
                if label == "夜盘":
                    note = "（无夜盘数据）"
                elif last_t < start_hm:
                    note = "（未开盘）"
                else:
                    note = "（该段无数据点）"
                lines.append(f"  {label}  {note}")
                continue
            o, c = ps[0], ps[-1]
            chg = (c - o) / o * 100 if o else 0.0
            ups = sum(1 for i in range(1, len(ps)) if ps[i] > ps[i - 1])
            downs = sum(1 for i in range(1, len(ps)) if ps[i] < ps[i - 1])
            lines.append(
                f"  {label}  {o:.2f} → {c:.2f}  {chg:+.2f}%"
                f" | 高 {max(ps):.2f}/低 {min(ps):.2f} | 涨{ups}分/跌{downs}分"
            )
        return lines

    @staticmethod
    def _format_chanlun_structure(summary: dict) -> str:
        """格式化缠论结构板块 — 中枢区间/现价位置/最近买卖点/背驰.

        数据不足（含 gap）时仍输出一行原因，避免模块静默消失
        （用户无法分辨「缠论没做」还是「缠论未接入」）。
        """
        gap = summary.get("current_state", {}).get("gap")
        if gap:
            reason = str(gap).replace("[DATA_GAP] 缠论: ", "")
            return "📊 缠论结构（日线 · K线结构增强）\n  ⚠️ 本次跳过：" + reason
        lines = ["📊 缠论结构（日线 · K线结构增强 · 技术面参考）"]
        cs = summary.get("current_state", {})
        last_zs = summary.get("last_zs")

        # 中枢 + 现价位置
        if last_zs:
            lines.append(
                f"  最近中枢: ZD {last_zs['zd']:.1f} | 中轴 {last_zs['zz']:.1f} "
                f"| ZG {last_zs['zg']:.1f}（{last_zs['state']}）"
            )
            lines.append(f"  现价位置: {cs.get('position', '未知')}")
        else:
            lines.append(f"  中枢: 未形成（当前 {summary.get('bi_count', 0)} 笔）")

        # 最近买卖点（按时间取最新 2 个）
        points = summary.get("points", [])
        if points:
            lines.append("  最近买卖点:")
            ordered = sorted(points, key=lambda p: p.get("dt", ""), reverse=True)
            for p in ordered[:2]:
                kind = p["kind"]
                role = "分批建仓锚点参考" if kind in ("一买", "二买", "三买") else "减仓/止盈参考"
                lines.append(
                    f"    · {kind} @ {p['price']:.1f}（{p['dt']}）"
                    f" 置信度 {p['confidence']:.0%} → {role}"
                )
        else:
            lines.append("  最近买卖点: 无（结构未确认）")

        lines.append(f"  * 缠论置信度 {summary.get('confidence', 0):.0%} | 仅作结构参考，不改宏观基本面主决策")
        return "\n".join(lines)

    @staticmethod
    def _classify_fact_types(bundle: SignalBundle) -> None:
        """程序化分类信号为事实/解释/预测/观点.

        基于 signal 的 dimension + name + description 做关键词匹配，
        完全不依赖 LLM。默认保守：标记为 'interpretation'。
        """
        from gold_miner.signals.base import FactType

        fact_rules: list[tuple[str, list[str], FactType]] = [
            # ⚠️ 预测市场/概率类数据 = 预测（非事实），必须优先于"金价/官方数据"等事实规则匹配
            #   (2026-08-17 事故: Polymarket/Kalshi 的「9月降息概率2%」曾被当事实引用。
            #   预测市场概率是实时变动的市场预期, 不是已发生事件)
            ("", ["预测市场", "Polymarket", "Kalshi", "FedWatch", "CME Fed",
                  "加息概率", "降息概率", "隐含概率", "概率为", "概率达"], FactType.PROJECTION),
            # 技术指标数值 = 事实
            ("technical", ["RSI(", "MACD:", "均线", "布林带", "ATR", "成交量",
                           "支撑", "阻力", "20日", "60日", "200日"], FactType.FACT),
            # 官方发布数据 = 事实
            ("economic", ["CPI", "PPI", "PCE", "非农", "GDP", "利率决议",
                          "PMI", "ZEW", "零售销售", "失业率", "初请"], FactType.FACT),
            # COT/ETF 持仓数据 = 事实
            ("smart_money", ["COT", "ETF持仓", "GLD持仓", "持仓量", "13F"], FactType.FACT),
            # 价格数据 = 事实
            ("", ["金价", "XAUUSD", "收盘", "开盘", "最高", "最低"], FactType.FACT),
            # 预测类
            ("", ["预计", "预期", "预测", "目标价", "展望", "forecast",
                  "大概率", "可能将", "或将"], FactType.PROJECTION),
            # 机构观点
            ("", ["分析师认为", "机构认为", "策略师", "研报", "投行",
                  "高盛", "摩根", "花旗", "共识", "建议"], FactType.OPINION),
            # 地缘事件 = 事实(不可争议发生了)
            ("event", ["空袭", "停火", "谈判", "封锁", "制裁", "协议",
                       "冲突", "袭击", "声明", "决议"], FactType.FACT),
        ]

        for sig in bundle.signals:
            text = f"{sig.name} {sig.description}".lower()
            for dim_prefix, keywords, fact_type in fact_rules:
                if dim_prefix and not sig.dimension.startswith(dim_prefix):
                    continue
                if any(kw.lower() in text for kw in keywords):
                    sig.fact_type = fact_type
                    break

    @staticmethod
    def _print_fact_type_summary(bundle: SignalBundle) -> None:
        """输出事实/解释分类统计."""
        from collections import Counter
        counts = Counter(s.fact_type for s in bundle.signals)
        total = len(bundle.signals)
        if total == 0:
            return
        facts = counts.get(FactType.FACT, 0)
        interps = counts.get(FactType.INTERPRETATION, 0)
        proj = counts.get(FactType.PROJECTION, 0)
        opinions = counts.get(FactType.OPINION, 0)
        logger.info(
            f"  事实/解释分类: 🔵事实 {facts} | 🟡解释 {interps} | "
            f"🔮预测 {proj} | 💬观点 {opinions} "
            f"(共{total}条, 事实占比 {facts/max(total,1):.0%})"
        )
        # 打印高置信解释信号 (可能被误当事实引用的风险点)
        high_conf_interps = [
            s for s in bundle.signals
            if s.fact_type == FactType.INTERPRETATION
            and s.strength in (SignalStrength.STRONG, SignalStrength.MODERATE)
        ]
        if high_conf_interps:
            logger.info(f"  ⚠️ 以下{len(high_conf_interps)}条是解释而非事实，引用需标注:")
            for s in high_conf_interps[:5]:
                logger.info(f"     [{s.fact_type}] {s.name}: {s.description[:60]}")

    @staticmethod
    def _audit_source_tiers(bundle: SignalBundle) -> dict[str, set[str]]:
        """审计各维度的 source_tier 覆盖.

        Returns:
            {dimension: set of source_tier values}
        """
        coverage: dict[str, set[str]] = {}
        for sig in bundle.signals:
            tier = sig.metadata.get("source_tier", "unknown")
            coverage.setdefault(sig.dimension, set()).add(tier)
        return coverage

    @staticmethod
    def _check_cross_dimension_consistency(bundle: SignalBundle) -> list[str]:
        """检查跨维度信号方向一致性.

        对比各维度的多空方向占比，发现矛盾时发出警告。
        """
        from gold_miner.signals.base import SignalDirection

        # 按维度统计方向
        dim_direction: dict[str, dict[str, int]] = {}
        for sig in bundle.signals:
            if sig.direction == SignalDirection.NEUTRAL:
                continue
            d = dim_direction.setdefault(sig.dimension, {"bullish": 0, "bearish": 0})
            if sig.direction == SignalDirection.BULLISH:
                d["bullish"] += 1
            else:
                d["bearish"] += 1

        # 计算每个维度的主导方向
        dim_stance: dict[str, tuple[str, float]] = {}
        for dim, counts in dim_direction.items():
            total = counts["bullish"] + counts["bearish"]
            if total == 0:
                continue
            bull_pct = counts["bullish"] / total
            if bull_pct >= 0.6:
                dim_stance[dim] = ("bullish", bull_pct)
            elif bull_pct <= 0.4:
                dim_stance[dim] = ("bearish", 1 - bull_pct)
            # 40-60% → 无主导方向，不参与对比

        # 对比维度对
        dims = list(dim_stance.keys())
        zh_dir = {"bullish": "看多", "bearish": "看空"}
        warnings: list[str] = []
        for i in range(len(dims)):
            for j in range(i + 1, len(dims)):
                d1, d2 = dims[i], dims[j]
                s1, s2 = dim_stance[d1], dim_stance[d2]
                if s1[0] != s2[0] and s1[1] > 0.6 and s2[1] > 0.6:
                    warnings.append(
                        f"维度矛盾: {dimension_label(d1)}({zh_dir.get(s1[0], s1[0])} {s1[1]:.0%}) vs "
                        f"{dimension_label(d2)}({zh_dir.get(s2[0], s2[0])} {s2[1]:.0%})，信号方向相反"
                    )

        return warnings

    # ------------------------------------------------------------------
    # Step 4: Agent 辩论 (生成原始决策)
    # ------------------------------------------------------------------

    def _step_agent_debate(self, ctx: AnalysisContext, result: AnalysisResult) -> None:
        """Step 4: Bull/Bear/PM 三方辩论."""
        logger.info("[4/9] Agent 辩论...")

        bull = BullAgent()
        bear = BearAgent()
        pm = PortfolioManager()

        result.bull_opinion = bull.analyze(result.bundle)
        result.bear_opinion = bear.analyze(result.bundle)
        result.decision = pm.decide(
            result.bull_opinion,
            result.bear_opinion,
            result.bundle,
            risk_profile=ctx.risk_profile or settings.risk_profile,
            long_only=True,
        )
        # 透传 bundle 置信度，供持仓状态机弱信号判定
        result.decision["confidence"] = result.bundle.confidence

        logger.info("[4/9] Agent 辩论完成")


    # ------------------------------------------------------------------
    # [Sub] 风控审查 (Step 5 内部调用)
    # ------------------------------------------------------------------

    def _step_risk_check(self, ctx: AnalysisContext, result: AnalysisResult) -> None:


        # 尽早加载持仓，供集中度检查与后续状态机
        if not result.portfolio:
            _, portfolio, _ = self._load_investor_data(result)
        else:
            portfolio = result.portfolio

        mark = result.minsheng_accumulation_price or result.current_price
        current_gold_pct = self._portfolio_gold_pct(portfolio, mark)

        limits = portfolio.get("limits") or {}
        budget = float(limits.get("max_drawdown_pct", 0.15))
        if budget > 1:
            budget /= 100
        if not 0 < budget <= 1:
            raise ValueError("账户最大回撤限制必须在 (0, 1] 或百分数 (1, 100] 内")
        result.equity = account_equity(
            portfolio, mark,
            as_of=result.observed_at.date(),
        )
        risk_mgr = RiskManager(max_position_pct=settings.max_position_pct, max_drawdown_pct=budget)
        result.checks = risk_mgr.check(
            result.decision,
            current_position_pct=current_gold_pct,
            portfolio_value=result.equity["equity"],
            peak_portfolio_value=result.equity["peak_equity"],
        )
        if portfolio and (result.equity["peak_equity"] is None or not result.equity["complete"]
                          or not result.minsheng_accumulation_price):
            result.checks.append(RiskCheck(
                name="账户净值核验", passed=False, severity="block",
                message="账户流水、期初或银行报价不完整，暂停新增风险，保留减仓和止损",
            ))
        result.final_decision = risk_mgr.apply_risk_controls(result.decision, result.checks)

        # 持仓状态机：空仓开新仓 → hold/add/reduce/stop/stand_aside
        pos_state = resolve_position_state(
            portfolio or {},
            mark,
            {
                **result.final_decision,
                "confidence": result.bundle.confidence,
                "composite_score": result.bundle.composite_score,
            },
            long_only=True,
        )
        result.final_decision["action"] = pos_state["action"]
        result.final_decision["action_cn"] = pos_state["action_cn"]
        result.final_decision["position_state"] = pos_state
        result.final_decision["unrealized_pnl_pct"] = pos_state["unrealized_pnl_pct"]
        result.final_decision["current_gold_pct"] = pos_state["current_gold_pct"]
        result.final_decision["target_gold_pct"] = pos_state["target_gold_pct"]
        # 用户可见方向：仅做多；动作优先
        result.final_decision["direction"] = pos_state["direction"]
        result.final_decision["position_pct"] = pos_state["position_pct"]
        result.final_decision["signal_type"] = pos_state["signal_type"]
        if pos_state["action"] in ("hold", "stand_aside"):
            # 禁止再展示“买入/做多开仓”
            result.final_decision["direction"] = (
                "long" if pos_state["action"] == "hold" and pos_state["grams"] > 0 else "neutral"
            )
            result.final_decision["position_pct"] = 0.0

        # 机构净流出 → 禁止加仓闸门（持有/减仓不受强制）
        pre_gate_action = str(result.final_decision.get("action") or "")
        flow = assess_institutional_flow(result.bundle.signals)
        result.institutional_flow = flow.to_dict()
        result.final_decision = apply_institutional_outflow_gate(
            result.final_decision, flow
        )
        post_gate_action = str(result.final_decision.get("action") or "")
        action_changed = post_gate_action != pre_gate_action

        if flow.block_add and (pre_gate_action == "add" or action_changed):
            result.checks.append(RiskCheck(
                name="机构净流出禁加仓",
                passed=False,
                message="；".join(flow.reasons) or "机构资金净流出",
                severity="block",
            ))
            logger.warning(
                f"机构资金闸门触发: status={flow.status} net={flow.net_score:+.2f} "
                f"action {pre_gate_action}→{post_gate_action} | "
                f"{'; '.join(flow.reasons)}"
            )
        elif flow.block_add:
            result.checks.append(RiskCheck(
                name="机构净流出禁加仓",
                passed=True,
                message=(
                    f"机构净流出(net={flow.net_score:+.2f})，当前无加仓动作；"
                    f"若后续加仓将被拦截"
                ),
                severity="warn",
            ))
            logger.info(
                f"机构资金净流出待命: status={flow.status} net={flow.net_score:+.2f} "
                f"(当前动作={post_gate_action})"
            )
        else:
            result.checks.append(RiskCheck(
                name="机构净流出禁加仓",
                passed=True,
                message=(
                    f"机构流={flow.status} net={flow.net_score:+.2f}"
                    if flow.has_real_data
                    else "机构流数据不足，闸门未触发（不禁止）"
                ),
                severity="info",
            ))
            logger.info(
                f"机构资金评估: status={flow.status} net={flow.net_score:+.2f} "
                f"block_add={flow.block_add} conf={flow.confidence:.0%}"
            )

        logger.info(
            f"持仓状态: {result.final_decision.get('action_cn', pos_state['action_cn'])} | "
            f"浮盈亏 {pos_state['unrealized_pnl_pct']:+.1%} | "
            f"现仓 {pos_state['current_gold_pct']:.0%}"
        )

        if result.final_decision.get("risk_override"):
            logger.info(f"风控干预: {result.final_decision['risk_override']}")
        else:
            logger.info(f"风控通过 ({len(result.checks)}项检查)")



    # ------------------------------------------------------------------
    # Step 5: 军规审查(r001-r033) + 风控
    # ------------------------------------------------------------------

    def _step_doctrine_check(self, ctx: AnalysisContext, result: AnalysisResult) -> None:
        """Step 5: 军规审查(r001-r033) + 风控整合."""
        logger.info("[5/9] 风控 + 军规审查...")

        # --- 4a. 风控审查 ---
        self._step_risk_check(ctx, result)

        # --- 4b. 军规审查 ---

        active_dims = [d for d in ["technical", "fundamental", "news", "sentiment"]
                       if result.bundle.by_dimension(d)]
        pos_state = result.final_decision.get("position_state") or {}
        current_gold_pct = float(
            result.final_decision.get("current_gold_pct")
            or pos_state.get("current_gold_pct")
            or 0.0
        )
        unrealized = float(
            result.final_decision.get("unrealized_pnl_pct")
            or pos_state.get("unrealized_pnl_pct")
            or 0.0
        )
        # 条件单止损：读 private conditional_orders；否则用 portfolio secondary/hard stop
        stop_loss_set = self._has_active_stop_order() or bool(
            pos_state.get("avg_cost") and (pos_state.get("near_hard_stop") is not None)
        )
        # portfolio.yaml 有 hard_stop/secondary_stop 即视为已设止损规则
        if result.portfolio:
            for pos in (result.portfolio.get("positions") or {}).values():
                if isinstance(pos, dict) and (
                    pos.get("hard_stop") is not None or pos.get("secondary_stop") is not None
                ):
                    stop_loss_set = True
                    break

        near_data = self._near_high_impact_event(days=2)
        action = result.final_decision.get("action", "")
        # 军规仓位：加仓用建议增量；持有用现仓；减仓用现仓
        if action == "add":
            exposure_for_rules = result.final_decision.get("position_pct", 0)
        else:
            exposure_for_rules = current_gold_pct

        flow_info = result.institutional_flow or result.final_decision.get("institutional_flow") or {}
        inst_selling = bool(flow_info.get("status") == "outflow" and flow_info.get("has_real_data"))
        if not flow_info and result.bundle.signals:
            # 兜底：从信号再评估一次
            _flow = assess_institutional_flow(result.bundle.signals)
            flow_info = _flow.to_dict()
            inst_selling = signals_indicate_institutional_selling(_flow)

        # 长期均线趋势闸门 (MA50/100/200) → 军规 r026 的 price_above_200ma
        # 注意 key: analyze() 返回 price_above_ma200 (现价高于MA200)
        trend_gate = result.trend_gate or {}
        _pam = trend_gate.get("price_above_ma200")
        # 数据不足(insufficient_data)时视为"未确认", 不注入 False 触发 r026 误报
        price_above_200ma = _pam if _pam is not None else True
        # r026 要求"基本面/资金流向至少一个维度确认"才允许跌破200日均线后做多
        has_fundamental_confirm = bool(
            result.bundle.by_dimension("fundamental")
            or result.bundle.by_dimension("long_term")
            or flow_info.get("status", "unknown") != "unknown"
        )

        result.doctrine_ctx = {
            "current_exposure": current_gold_pct,
            "gold_allocation_pct": current_gold_pct,
            "daily_change_pct": (
                abs(result.gold_df["close"].iloc[-1] / result.gold_df["close"].iloc[-2] - 1) * 100
                if len(result.gold_df) >= 2 else 0
            ),
            "near_data_event": near_data,
            "consecutive_stops": 0,  # 尚无自动统计 trade_log；保留字段
            "vix": 0,
            "fear_greed_index": 50,
            # 小数形式：-0.028 = -2.8%（与 checker 中 0.20/-0.10 阈值一致）
            "unrealized_pnl_pct": unrealized if abs(unrealized) <= 2 else unrealized / 100.0,
            "has_trailing_stop": stop_loss_set,
            "bullish_signal_count": result.bundle.bullish_count(),
            "bearish_signal_count": result.bundle.bearish_count(),
            "active_dimensions": active_dims,
            "bull_confidence": result.decision.get("bull_confidence", 0),
            "bear_confidence": result.decision.get("bear_confidence", 0),
            "stop_loss_set": stop_loss_set,
            "has_decision_record": True,
            "proposed_new_position_pct": exposure_for_rules,
            # 机构资金流 → 军规 r020/r021/r024
            "etf_flow_available": signals_indicate_etf_flow_available(result.bundle.signals),
            "institutional_selling": inst_selling,
            "retail_buying": action == "add",  # 建议加仓时视为散户买意
            "institutional_flow_status": flow_info.get("status", "unknown"),
            "institutional_flow_score": flow_info.get("net_score", 0.0),
            # r026 均线趋势过滤 (MA50/100/200 趋势闸门)
            "price_above_200ma": price_above_200ma,
            "has_fundamental_confirm": has_fundamental_confirm,
            "trend_gate_state": trend_gate.get("state", "insufficient_data"),
            # r033 数据落地≠趋势确认 (2026-08-13): CPI温和预先定价 → 数据落地≠加仓依据
            # 2026-08-14: 升级为"温和数据落地后 3天(72h) 内禁止任何加仓"（绝对时间盒）
            "data_event_recent": self._has_recent_high_impact_event(hours=24),
            "data_event_recent_72h": self._has_recent_high_impact_event(hours=72),
            "data_landed_mild": self._recent_data_landed_mild(),
            "trend_confirmed": bool(
                price_above_200ma and trend_gate.get("state") in ("bull", "bullish")
            ) or bool(result.chanlun_summary and result.chanlun_summary.get("buy_points")),
            "repeated_buy_24h": self._repeated_buy_within(hours=24),
            "repeated_buy_72h": self._repeated_buy_within(hours=72),
            # r034 数据温和期震荡止盈 (2026-08-14): 温和数据+高位震荡+聪明钱流出+浮盈 → 主动部分止盈
            "data_event_recent_48h": self._has_recent_high_impact_event(hours=48),
            "data_landed_mild_48h": self._recent_data_landed_mild(lookback_days=2),
            "near_range_high": self._near_20d_high(result.gold_df),
            "smart_money_outflow": self._smart_money_outflow(flow_info),
            "in_profit": unrealized > 0,  # 净口径浮盈（pipeline 已按 r032 计费）
            "has_position": current_gold_pct > 0,
            # r035 情景传导链完整性: Step 9 生成三情景矩阵后回填校验结果;
            # Step 5 尚无情景数据, 默认通过, Step 9 补判 (见 _step_plan 9.26).
            "scenario_transmission_ok": True,
            "scenario_transmission_warnings": [],
        }

        checker = DoctrineChecker()
        result.before_doctrine = dict(result.final_decision)
        doctrine_result = checker.check(result.final_decision, result.doctrine_ctx)
        result.doctrine_result = doctrine_result
        result.final_decision = checker.apply_doctrine(result.final_decision, doctrine_result)

        logger.info("[5/9] 风控 + 军规审查完成")

    # ------------------------------------------------------------------
    # Step 6: Munger 思维模型
    # ------------------------------------------------------------------

    def _step_munger_models(self, ctx: AnalysisContext, result: AnalysisResult) -> None:
        """选择与当前情景最相关的 Munger 模型并应用仓位约束.

        每个匹配模型可能触发仓位调整因子（仅缩减，不放大），
        合成因子取所有触发规则的最小值。
        """
        logger.info("[6/9] Munger 思维模型...")

        models = self._select_munger_models(result.bundle, count=3)
        adjustments: list[dict[str, Any]] = []
        composite_factor = 1.0

        current_pos = result.final_decision.get("position_pct", 0)

        for model in models:
            adj = self._model_adjustment(model, result)
            if adj:
                adjustments.append(adj)
                composite_factor = min(composite_factor, adj["factor"])

        # 存储到 result
        result.munger_models = [
            {
                "name_cn": m.name_cn,
                "name_en": m.name_en,
                "description": m.description,
                "gold_relevance_reason": m.gold_relevance_reason,
                "adjustment": next(
                    (a for a in adjustments if a["slug"] == m.slug), None
                ),
            }
            for m in models
        ]

        # 只收紧新增风险。止损和减仓比例不能因思维模型折扣而减少。
        if composite_factor < 1.0 and current_pos > 0 and result.final_decision.get("action") == "add":
            new_pos = min(current_pos, round(current_pos * composite_factor, 4))
            result.final_decision["position_pct"] = new_pos
            result.final_decision["munger_adjustment"] = {
                "factor": composite_factor,
                "adjustments": adjustments,
                "original_position": current_pos,
                "adjusted_position": new_pos,
            }

        logger.info(
            f"[6/9] Munger 模型: {len(models)}个选中, "
            f"合成因子 {composite_factor:.2f}"
        )

    @staticmethod
    def _model_adjustment(model: MungerModel, result: AnalysisResult) -> dict[str, Any] | None:
        """基于模型 slug 匹配仓位约束规则.

        返回 {"slug": ..., "model_name": ..., "factor": ..., "reason": ...} 或 None.
        """
        rules: dict[str, Callable[[AnalysisResult], dict[str, Any] | None]] = {
            "margin-of-safety": lambda r: {
                "factor": 0.80,
                "reason": "安全边际：降低仓位为判断错误留缓冲",
            }
            if r.final_decision.get("position_pct", 0) > 0.3
            else None,
            "overoptimism-tendency": lambda r: {
                "factor": 0.85,
                "reason": "过度乐观倾向：系统性高估好结果概率，降低仓位防范",
            }
            if r.final_decision.get("bull_confidence", 0.5) > 0.7
            else None,
            "social-proof": lambda r: {
                "factor": 0.80,
                "reason": "羊群行为：单方向信号过度集中，社会认同驱动时主动降仓",
            }
            if (
                r.bundle.bullish_count() / max(len(r.bundle.signals), 1) > 0.8
                or r.bundle.bearish_count() / max(len(r.bundle.signals), 1) > 0.8
            )
            else None,
            "inversion": lambda r: {
                "factor": 0.85,
                "reason": "逆向思维：先搞清楚什么会导致失败，主动降低仓位留余地",
            }
            if abs(r.bundle.composite_score) > 0.5
            else None,
            "circle-of-competence": lambda r: {
                "factor": 0.70,
                "reason": "能力圈：置信度不足时缩小操作规模，不在模糊区域下重注",
            }
            if r.bundle.confidence < 0.4
            else None,
            "incentive-cause-bias": lambda r: {
                "factor": 0.75,
                "reason": "激励偏见：检测到机构带节奏信号，主动降低仓位防被误导",
            }
            if any(
                s.metadata.get("heuristic") and s.score < -0.2
                for s in r.bundle.signals
            )
            else None,
        }

        rule = rules.get(model.slug)
        if rule:
            adj = rule(result)
            if adj:
                adj["slug"] = model.slug
                adj["model_name"] = model.name_cn
                return adj
        return None

    # ------------------------------------------------------------------
    # Step 8: 交易建议 + 条件单审查
    # ------------------------------------------------------------------

    def _step_decide(self, ctx: AnalysisContext, result: AnalysisResult) -> None:
        logger.info("[8/9] 决策输出...")

        state = result.market
        corr = "样本不足" if state.rate_corr is None else f"{state.rate_corr:+.2f}"
        print(f"市场环境 {state.name} | 金价与实际利率变化相关性 {corr} | "
              f"固定权重 {result.base_score:+.3f} → 动态权重 {result.bundle.composite_score:+.3f}")
        if result.horizons:
            plan = result.horizons
            print(f"核心仓（长期）{plan['core']} | 机动仓（中期）{plan['medium']} | 短线执行 {plan['short']}")
            if plan["add_blockers"]:
                print("新增仓位限制 " + "、".join(plan["add_blockers"]))
        point = scan_components(result)
        if point:
            print(f"人民币黄金参考分解（元/克） 国际折算 {point['parity']:.2f} "
                  f"境内溢价 {point['premium']:+.2f} 银行基差 {point['bank_basis']:+.2f}")
        else:
            print("人民币归因缺少同期报价，跳过该时点")
        for warning in result.equity.get("warnings", []):
            print(f"账户核验 {warning}")
        for check in result.checks:
            if check.name in ("最大回撤", "账户净值核验"):
                print(check.message)

        # 四维度详细输出
        print_all_dimensions(
            gold_df=result.gold_df,
            dxy_df=result.dxy_df,
            rate_df=result.rate_df,
            breakeven_df=result.breakeven_df,
            silver_df=result.silver_df,
            news_items=result.news_raw if ctx.with_news else [],
            au_df=result.au_df if ctx.with_sentiment else None,
            bundle=result.bundle,
            trend_gate=result.trend_gate or None,
        )

        # Agent 辩论输出
        self._print_agent_debate(result)

        # 风控输出
        self._print_risk_check(result)

        # 军规输出
        if not ctx.skip_doctrine:
            self._print_doctrine_check(result)
            self._print_doctrine_checklist(result)

        # Munger 模型
        self._print_munger_models(result)

        # 画像匹配
        profile, portfolio, _warnings = self._load_investor_data(result)
        self._print_profile_match(result, profile, portfolio)

        # 经验提醒
        self._load_and_print_experience(result)

        # 仪表盘
        instrument_label = "民生积存金 (元/克)" if result.minsheng_accumulation_price else "国内参考价 (元/克)"
        if result.intl_price > 0:
            instrument_label += f" | 国际 ${result.intl_price:,.0f}/oz"

        result.trade_decision = DashboardFormatter.from_analysis(
            signal_bundle=result.bundle,
            portfolio_decision=result.final_decision,
            instrument=instrument_label,
            current_price=result.minsheng_accumulation_price or result.current_price,
        )

        # ATR 移动止盈 (r025) — 用积存金实时数据动态计算，覆盖固定百分比止损位
        self._inject_atr_trailing_stop(result)
        # r037 低吸档位表 — 基于 portfolio.long_term.low_buy_bands 真相源, 仓位感知 stance
        self._inject_low_buy_ladder(result)
        print()
        print(DashboardFormatter.format(result.trade_decision))

        # 推送通知
        if not ctx.skip_notification:
            notifier = Notifier()
            if notifier.enabled and result.final_decision.get("position_pct", 0) > 0:
                notifier.send(
                    f"黄金信号: {result.trade_decision.signal.upper()} | "
                    f"仓位{result.trade_decision.position_pct:.0%}"
                )

        logger.info("[8/9] 决策输出完成")

    # ------------------------------------------------------------------
    # Step 9: 后续事件 + 情景预案 + Monitor 创建
    # ------------------------------------------------------------------

    # _step_track removed — tracking merged into _step_plan (Step 9)

    # ------------------------------------------------------------------
    # 辅助方法
    # ------------------------------------------------------------------

    def _inject_atr_trailing_stop(self, result: AnalysisResult) -> None:
        """用积存金实时数据动态计算 ATR 移动止盈位 (r025), 覆盖固定百分比止损.

        之前 dashboard 的止损位是 current_price × 0.97 的固定百分比,
        不随新高上移。这里调用 ATRTrailingStop 用积存金历史计算:
          止损位 = max(持仓期最高价 - 2.5×14日ATR, 分档锁利底线)
        分档锁利底线 (r025): 最高浮盈≥2×ATR -> 保本价+1×ATR; ≥1×ATR -> 保本价+0.5×ATR; 否则保本价.
        使 scan 决策输出真正体现 ATR 动态止损。

        失败时静默降级为原固定百分比止损 (不阻断分析).
        """
        try:
            from gold_miner.data.jd_accumulation_gold import JdAccumulationGoldFetcher
            from gold_miner.strategy.trailing_stop import ATRTrailingStop

            # 1. 积存金历史 (用户实际交易品种)
            jd = JdAccumulationGoldFetcher(bank="MS")
            df = jd.fetch(days=90)
            if df is None or len(df) < 14:
                return

            # 2. 持仓参数 (portfolio.yaml)
            #   注意: portfolio.yaml 的 sell_fee_pct 是百分比数值 (0.4 = 0.4%),
            #   需除以 100 转为小数 (0.004) 才符合 ATRTrailingStop 的契约 (参考 agent/portfolio.py:103).
            cost_basis = None
            hard_stop = None
            sell_fee_pct = 0.0
            entry_date = None
            portfolio = result.portfolio or {}
            for pos in (portfolio.get("positions") or {}).values():
                if isinstance(pos, dict):
                    cost_basis = pos.get("avg_cost") or cost_basis
                    hard_stop = pos.get("hard_stop") or hard_stop
                    sell_fee_pct = float(pos.get("sell_fee_pct") or sell_fee_pct) / 100
                    entry_date = pos.get("entry_date") or entry_date

            # 3. 计算 ATR 信号
            ts = ATRTrailingStop(
                atr_period=14,
                profit_multiplier=2.5,
                loss_multiplier=3.0,
                cost_basis=cost_basis,
                hard_stop_price=hard_stop,
                profit_action="reduce_half",
                loss_action="reduce_half",
                sell_fee_pct=sell_fee_pct,
                entry_date=entry_date,
            )
            signal = ts.calculate(df)
            stop_price = getattr(signal, "stop_price", None) or 0.0
            atr_val = getattr(signal, "atr", None) or 0.0
            triggered = getattr(signal, "triggered", False)

            # 4. 覆盖 dashboard 止损位 + 标注移动止损
            if stop_price > 0 and result.trade_decision is not None:
                result.trade_decision.stop_loss = stop_price
                result.trade_decision.trailing_stop = True
                result.trade_decision.action_list.append(
                    f"ATR 移动止盈: 止损位 {stop_price:.2f}"
                    f"{' (⚠️已触发→减仓一半)' if triggered else ' (未触发, 持有)'}"
                )
                print(
                    f"\n  📐 ATR 移动止盈 (r025): 止损位 {stop_price:.2f} | "
                    f"14日ATR {atr_val:.2f} | "
                    f"{'⚠️ 已触发 → 建议减仓一半' if triggered else '未触发, 持有'}"
                )
        except Exception as e:
            logger.warning(f"ATR 移动止盈计算失败, 使用固定百分比止损: {e}")

    def _inject_low_buy_ladder(self, result: AnalysisResult) -> None:
        """r037 低吸档位表 (2026-09-04): 基于 portfolio.long_term.low_buy_bands 真相源,
        结合当前仓位/阶段目标(V9 ramp)算 stance, 调用 LowBuyHighSellAdvisor 输出可执行档位
        并追加到决策 action_list + 打印进 scan 日志. 仅提示/披露, 不触发真实下单.
        失败静默降级 (不阻断 scan, 与 _inject_atr_trailing_stop 同风格).
        """
        try:
            from gold_miner.strategy.low_buy_high_sell import LowBuyHighSellAdvisor

            portfolio = result.portfolio or {}
            lt = portfolio.get("long_term") or {}
            bands = lt.get("low_buy_bands") or []
            if not bands:
                return
            pools = {
                k: float(v)
                for k, v in (lt.get("pools") or {}).items()
                if k in ("core", "tactical", "opportunity")
            }
            lbhs_cfg = lt.get("low_buy_high_sell") or {}
            ramp = lt.get("ramp") or []
            try:
                target_pct = float(ramp[0].get("target_pct") or 20) if ramp else 20.0
            except (TypeError, ValueError):
                target_pct = 20.0
            limits = portfolio.get("limits") or {}
            try:
                max_raw = float(limits.get("max_gold_pct", 80))
            except (TypeError, ValueError):
                max_raw = 80.0
            max_exposure = max_raw if max_raw > 1.0 else max_raw * 100.0
            fd = result.final_decision or {}
            try:
                current_exposure_pct = float(fd.get("current_gold_pct") or 0.0) * 100.0
            except (TypeError, ValueError):
                current_exposure_pct = 0.0
            current_price = float(result.minsheng_accumulation_price or result.current_price or 0.0)
            if current_price <= 0:
                return

            # 现价是否落入低吸带: 未破硬止损 且 ≤ bands 最高档 (含 925 首档)
            hard_stop: float | None = None
            for pos in (portfolio.get("positions") or {}).values():
                if isinstance(pos, dict) and pos.get("hard_stop"):
                    with contextlib.suppress(TypeError, ValueError):
                        hard_stop = float(pos["hard_stop"]) or hard_stop
            band_prices = [
                float(b.get("price") or 0)
                for b in bands
                if isinstance(b, dict) and b.get("price")
            ]
            price_in_low_band = bool(band_prices) and current_price <= max(band_prices)
            if hard_stop is not None and current_price <= hard_stop:
                price_in_low_band = False  # 已破硬止损 → 不谈低吸

            # 综合聪明钱流向: 复用 analysis 已算的 institutional_flow (净流出→outflow)
            flow = getattr(result, "institutional_flow", None) or {}
            try:
                net = flow.get("net_score")
                smart_money_flow = (
                    None if net is None else ("outflow" if float(net) < 0 else "inflow")
                )
            except (TypeError, ValueError):
                smart_money_flow = None

            # 操作节奏 (近10日操作序列 + 同向密集冷却): 读私有成交事件账本; 失败静默 None
            pace = None
            try:
                from gold_miner.strategy.operation_pace import analyze_pace, load_operations
                _ops = load_operations("data/private/operations.jsonl")
                if _ops:
                    pace = analyze_pace(_ops)
            except Exception:
                pace = None

            advisor = LowBuyHighSellAdvisor(config=lbhs_cfg or None)
            sig = advisor.evaluate(
                current_price=current_price,
                pools=pools or {"core": 40, "tactical": 20, "opportunity": 20},
                current_exposure_pct=current_exposure_pct,
                target_exposure_pct=target_pct,
                max_exposure_pct=max_exposure,
                price_in_low_band=price_in_low_band,
                smart_money_flow=smart_money_flow,
                low_band_suggestions=[dict(b) for b in bands if isinstance(b, dict)],
                low_buy_cooldown=bool(pace and pace.buy_cooldown),
            )
            blocked = (
                any(c.severity == "block" and not c.passed for c in result.checks)
                or result.horizons.get("add_blockers")
                or getattr(result.doctrine_result, "has_blocks", False)
                or fd.get("action") in ("reduce", "stop")
            )
            if blocked:
                sig = replace(sig, low_buy_suggestion="禁用（最终风控或减仓约束）", low_buy_bands=[])
            elif price_in_low_band and sig.stance == "build":
                if sig.low_buy_suggestion.startswith("低吸触发"):
                    result.r037_action = "add"
                elif sig.low_buy_suggestion.startswith(("禁用", "低吸冷却")):
                    result.r037_action = "hold"
            stance_cn = {
                "build": "建仓优先",
                "balance": "常规",
                "defend": "防守",
            }.get(sig.stance, sig.stance)
            seg_lines = [
                f"📉 低吸档位表 (r037 · {stance_cn}): {sig.low_buy_suggestion}"
                f" | 现仓 {current_exposure_pct:.1f}% / 阶段目标 {target_pct:.0f}%"
                f" | 闸门{'关' if '禁用' in sig.low_buy_suggestion else '开'}"
            ]
            if pace is not None and pace.recent:
                seg_lines.append(f"   · {pace.summary()}")
            if sig.stance_reason:
                seg_lines.append(f"   · {sig.stance_reason}")
            for b in sig.low_buy_bands:
                tag = "已有条件单" if b.get("existing") else "建议档"
                note = f" — {b.get('note')}" if b.get("note") else ""
                seg_lines.append(
                    f"   · {float(b.get('price') or 0):.0f} 元 @ {b.get('grams', '?')}g [{tag}]{note}"
                )
            if sig.low_buy_bands:
                seg_lines.append("   ⚠ 触发才执行, 勿手痒抢跑 (纪律): 触档按条件单/手动分批, 单档≤5%总资金 (r028)")
            # 军规命中与状态
            if sig.rule_ids:
                seg_lines.append(f"   · 军规: {','.join(sorted(set(sig.rule_ids)))}")
            action_list = getattr(result.trade_decision, "action_list", None)
            if isinstance(action_list, list):
                action_list.extend(seg_lines)
            print("\n".join(seg_lines))
        except Exception as e:
            logger.warning(f"低吸档位表计算失败, 跳过 (不阻断): {e}")

    def _print_agent_debate(self, result: AnalysisResult) -> None:
        bull = result.bull_opinion
        bear = result.bear_opinion
        if bull is None or bear is None:
            return

        direction_cn = {"long": "做多", "short": "做空", "neutral": "观望"}
        stance_cn = {"bullish": "看多", "bearish": "看空", "neutral": "观望"}
        print(f"\n  🐂 {bull.agent_name} (信心 {bull.confidence:.0%})")
        print(f"     立场: {stance_cn.get(bull.stance, bull.stance)}  建议仓位: {bull.suggested_position_pct:.0%}")
        if bull.arguments:
            print("     论据:")
            for arg in bull.arguments:
                print(f"       ✓  {arg}")
        else:
            print("      (无强看涨信号)")

        print(f"\n  🐻 {bear.agent_name} (信心 {bear.confidence:.0%})")
        print(f"     立场: {stance_cn.get(bear.stance, bear.stance)}  建议仓位: {bear.suggested_position_pct:.0%}")
        if bear.arguments:
            print("     论据:")
            for arg in bear.arguments:
                print(f"       ✗  {arg}")
        else:
            print("      (无强看跌信号)")

        pm_name = "投资经理"
        raw_dir = direction_cn.get(result.decision.get("direction", "neutral"), "观望")
        final = result.final_decision or {}
        action_cn = final.get("action_cn") or ""
        print(
            f"\n  🏛️ {pm_name}: 原始 {raw_dir} | 仓位 {result.decision.get('position_pct', 0):.0%} "
            f"| {result.decision.get('signal_type', '')}"
        )
        if action_cn:
            for ln in describe_position_action(final):
                print(ln)

        # 程序化决策理由 (无需 LLM 生成)
        rationale = result.decision.get("rationale") or result.final_decision.get("rationale")
        if rationale:
            print(f"\n  📋 决策理由: {rationale}")

        # 散户情绪温度计 (市场先生模型, 2026-08-05 新增)
        # 散户行为是反指非跟随: 用信号代理指标判断散户当前倾向
        retail_gauge = self._assess_retail_thermometer(result)
        if retail_gauge:
            print(f"\n  🌡️ 散户情绪温度计: {retail_gauge}")

    def _assess_retail_thermometer(self, result: AnalysisResult) -> str:
        """市场先生·散户情绪温度计 — 散户行为是反指非跟随.

        用信号代理指标推断散户当前倾向，作为决策的「情绪温度」读数。
        结合 CLAUDE.md 纪律: 散户落袋/恐高 → 中继(别跟随卖);
        散户追高/抢筹 → 顶部特征(警惕); 散户恐慌割肉 → 接近底部(关注加仓).

        Returns:
            温度计读数描述; 数据不足时返回空字符串(不强制输出).
        """
        bundle = result.bundle
        if bundle is None:
            return ""

        # 代理指标: 情绪面方向、聪明钱(COT)方向、投行共识
        def _score_dim(name: str) -> float | None:
            sigs = bundle.by_dimension(name) if hasattr(bundle, "by_dimension") else []
            if not sigs:
                return None
            return sum(s.score for s in sigs) / len(sigs)

        sentiment = _score_dim("sentiment")
        smart = _score_dim("smart_money")

        if sentiment is None:
            return "数据不足，本次跳过"

        # 散户追高信号: 情绪面强(>0.15) + 聪明钱偏空(<-0.1) + 消息面热 → 过热
        if sentiment > 0.15 and (smart is not None and smart < -0.1):
            return (
                f"散户偏热 🔥 (情绪面 {sentiment:+.2f} vs 聪明钱 {smart:+.2f}) — "
                f"情绪面热但管理基金在减仓，警惕追高；配合投行看空(7家)属顶部特征，"
                f"如持有可考虑纪律线减仓，不建议新追"
            )
        # 散户落袋/恐高: 情绪面偏弱 + 聪明钱偏多 + 价格新高 → 中继
        if sentiment < 0 and (smart is not None and smart > 0.1):
            return (
                f"散户落袋/恐高 ❄️ (情绪面 {sentiment:+.2f} vs 聪明钱 {smart:+.2f}) — "
                f"散户犹豫但机构资金流入，上涨驱动仍在，别跟随卖，让 ATR 线决定"
            )
        # 中间态
        return (
            f"中性 (情绪面 {sentiment:+.2f}" +
            (f" vs 聪明钱 {smart:+.2f}" if smart is not None else "") +
            ") — 散户行为分歧，信号弱，以驱动链+纪律线为准"
        )

    def _print_risk_check(self, result: AnalysisResult) -> None:
        if result.final_decision.get("risk_override"):
            print(f"\n  ⚠️ 风控干预: {result.final_decision['risk_override']}")
        else:
            print(f"\n  ✅ 风控通过 ({len(result.checks)}项检查)")

        flow = result.institutional_flow or result.final_decision.get("institutional_flow") or {}
        if flow:
            status = flow.get("status", "unknown")
            net = flow.get("net_score", 0.0)
            block = flow.get("block_add", False)
            flag = "🚫 禁止加仓" if block else "✅ 允许加仓评估"
            print(f"\n  🏦 机构资金流: {status} | net={net:+.2f} | {flag}")
            for r in (flow.get("reasons") or [])[:3]:
                print(f"     · {r}")
            if result.final_decision.get("institutional_gate"):
                print(f"     → {result.final_decision['institutional_gate']}")

    def _print_doctrine_check(self, result: AnalysisResult) -> None:
        if result.doctrine_result is None:
            return

        dr = result.doctrine_result
        print(f"\n{'='*60}")
        print("  投资军规审查")
        print(f"{'='*60}")
        action_cn = result.final_decision.get("action_cn", "")
        print(
            f"  决策: 动作={action_cn or result.final_decision.get('action', '?')} | "
            f"方向={result.final_decision.get('direction', '?')} | "
            f"仓位={result.final_decision.get('position_pct', 0):.0%}"
        )
        print(f"  通过: {dr.passed_count}/{len(dr.violations)}")

        if dr.blocks:
            print(f"\n  ■ 阻断 ({len(dr.blocks)}项):")
            for v in dr.blocks:
                print(f"    ✗  {v.rule.name}: {v.message}")

        if dr.warnings:
            print(f"\n  ◆ 警告 ({len(dr.warnings)}项):")
            for v in dr.warnings:
                print(f"    !  {v.rule.name}: {v.message}")

        if dr.infos:
            print(f"\n  ○ 提示 ({len(dr.infos)}项):")
            for v in dr.infos:
                print(f"    i  {v.rule.name}: {v.message}")

        if dr.all_passed:
            print("\n  ✅ 全部军规通过")

        if result.final_decision.get("doctrine_override"):
            print(f"\n  ⚡ 军规调整: {result.final_decision['doctrine_override']}")

    def _load_and_print_experience(self, result: AnalysisResult) -> None:
        """加载并打印相关经验提醒."""
        try:
            loader = ExperienceLoader()
            active_dims = [
                d for d in ["technical", "fundamental", "news", "sentiment"]
                if result.bundle.by_dimension(d)
            ]
            context = {
                "active_dimensions": active_dims,
                "direction": result.final_decision.get("direction", "neutral"),
                "bundle": result.bundle,
                "news_raw": result.news_raw,
            }
            reminders = loader.load_relevant(context, max_items=3)
            result.experience_reminders = reminders
            if reminders:
                print(f"\n{'='*60}")
                print("  📚 经验提醒")
                print(f"{'='*60}")
                for i, r in enumerate(reminders, 1):
                    print(f"  {i}. {r}")
        except Exception as e:
            logger.debug(f"经验提醒加载异常: {e}")
            print(f"     调整后仓位: {result.final_decision.get('position_pct', 0):.0%}")

        print(f"{'='*60}")

    def _load_investor_data(
        self, result: AnalysisResult
    ) -> tuple[str, dict[str, Any], list[str]]:
        """加载投资者画像与持仓，缺失时回退到 example 文件."""
        store = get_store()
        warnings: list[str] = []

        profile = store.load_investor_profile()
        if not profile:
            example_path = _PROJECT_DATA_DIR / "investor_profile.example.md"
            if example_path.exists():
                profile = example_path.read_text(encoding="utf-8")
                warnings.append("使用示例投资者画像，请填写 data/private/investor_profile.md")
        result.investor_profile = profile

        portfolio = result.portfolio or store.load_portfolio()
        if not portfolio:
            example_portfolio_path = _PROJECT_DATA_DIR / "portfolio.example.yaml"
            if example_portfolio_path.exists():
                try:
                    portfolio = yaml.safe_load(
                        example_portfolio_path.read_text(encoding="utf-8")
                    ) or {}
                    warnings.append("使用示例持仓数据，请填写 data/private/portfolio.yaml")
                except yaml.YAMLError:
                    portfolio = {}
        result.portfolio = portfolio

        return profile, portfolio, warnings

    def _select_munger_models(
        self, bundle: SignalBundle, count: int = 3
    ) -> list[MungerModel]:
        """根据信号 bundle 关键词从 GOLD_MODELS 中选择最相关模型."""
        if not GOLD_MODELS:
            return []

        # 无信号时直接返回通用经典模型
        if not bundle.signals:
            return self._fallback_classic_models(count)

        keywords: set[str] = set()
        for sig in bundle.signals:
            keywords.update(self._extract_keywords(sig.dimension))
            keywords.update(self._extract_keywords(sig.name))
            keywords.update(self._extract_keywords(sig.direction.value))
            if sig.dimension == "sentiment":
                keywords.update(["情绪", "恐惧", "贪婪", "极端", "心理"])
            elif sig.dimension == "technical":
                keywords.update(["技术", "趋势", "反转", "突破", "波动"])
            elif sig.dimension == "fundamental":
                keywords.update(["基本面", "利率", "通胀", "美元", "央行"])
            elif sig.dimension == "news":
                keywords.update(["消息", "新闻", "媒体", "舆论", "信息"])

        # 通用兜底关键词
        keywords.update(["黄金", "投资", "风险", "不确定"])

        def score(model: MungerModel) -> int:
            text = " ".join(
                [
                    model.name_cn,
                    model.name_en,
                    model.description,
                    model.gold_relevance_reason,
                    model.discipline,
                ]
            ).lower()
            return sum(1 for kw in keywords if kw in text)

        scored = [(m, score(m)) for m in GOLD_MODELS]
        scored.sort(key=lambda x: x[1], reverse=True)
        selected = [m for m, s in scored if s > 0][:count]

        # 兜底：安全边际、市场先生、能力圈（优先完全匹配）
        if len(selected) < count:
            selected.extend(self._fallback_classic_models(count - len(selected)))

        return selected[:count]

    def _fallback_classic_models(self, count: int) -> list[MungerModel]:
        """返回 Munger 通用经典模型作为兜底."""
        fallback_names = ["安全边际", "市场先生", "能力圈"]
        selected: list[MungerModel] = []
        # 优先完全匹配
        for name in fallback_names:
            exact = next((m for m in GOLD_MODELS if m.name_cn == name), None)
            if exact and exact not in selected:
                selected.append(exact)
            if len(selected) >= count:
                return selected[:count]
        # 完全匹配不足时再用子串匹配补齐
        for name in fallback_names:
            for m in GOLD_MODELS:
                if m.name_cn != name and name in m.name_cn and m not in selected:
                    selected.append(m)
                    if len(selected) >= count:
                        return selected[:count]
        return selected[:count]

    @staticmethod
    def _extract_keywords(text: str) -> set[str]:
        """从信号文本中提取关键词，支持中英文分词."""
        keywords: set[str] = set()
        text_lower = text.lower()
        keywords.add(text_lower)

        # 拆分英文单词、数字、连续中文字符
        tokens = _KEYWORD_RE.findall(text_lower)
        for token in tokens:
            keywords.add(token)
            # 对长中文词生成 2-gram，提高命中概率
            if len(token) >= 4 and all("一" <= c <= "鿿" for c in token):
                for i in range(len(token) - 1):
                    keywords.add(token[i : i + 2])
        return keywords

    def _print_doctrine_checklist(self, result: AnalysisResult) -> None:
        """逐条输出 r001-r033 军规自查清单."""
        print(f"\n{'='*60}")
        print("  投资军规自查 (r001-r033)")
        print(f"{'='*60}")

        doctrine = result.doctrine_result
        if not doctrine:
            print("  军规检查未执行")
            return

        violations = {v.rule.id: v for v in doctrine.violations}
        checked_count = 0
        for rule in ALL_RULES:
            if not rule.enabled:
                print(f"  ⏸️  {rule.id} {rule.name}: 已禁用")
                continue
            checked_count += 1
            v = violations.get(rule.id)
            if v is None or v.passed:
                icon = "✅"
            elif rule.severity == "block":
                icon = "❌"
            else:
                icon = "⚠️"
            print(f"  {icon} {rule.id} {rule.name}: {rule.description[:40]}")

        print(f"\n  通过: {doctrine.passed_count}/{checked_count}")

    def _print_munger_models(self, result: AnalysisResult) -> None:
        """输出与当前决策最相关的 Munger 思维模型 (从 result 读取)."""
        models = result.munger_models
        if not models:
            return

        print(f"\n{'='*60}")
        print("  Munger 思维模型 (Step 6)")
        print(f"{'='*60}")

        for m in models:
            reason = f" | {m['gold_relevance_reason']}" if m.get("gold_relevance_reason") else ""
            print(f"  • {m['name_cn']} / {m['name_en']}{reason}")
            adj = m.get("adjustment")
            if adj:
                print(f"    ⚙️ 仓位约束: ×{adj['factor']:.0%} — {adj['reason']}")
            else:
                print(f"    📖 {m['description'][:80]}...")
            print()

    def _print_profile_match(
        self, result: AnalysisResult, profile: str, portfolio: dict[str, Any]
    ) -> None:
        """输出投资者画像与建议仓位的匹配情况."""
        print(f"\n{'='*60}")
        print("  画像匹配")
        print(f"{'='*60}")

        if not portfolio:
            print("  未找到投资者持仓数据")
            return

        limits = portfolio.get("limits", {})
        total_funds = float(limits.get("total_funds", 200_000))
        max_single_pct = float(limits.get("max_single_pct", 20)) / 100
        max_gold_pct = float(limits.get("max_gold_pct", 80)) / 100
        risk_profile = limits.get("risk_profile", "balanced")
        investment_horizon = limits.get("investment_horizon", "1-3年")

        current_price = result.minsheng_accumulation_price or result.current_price
        positions = portfolio.get("positions", {})
        current_gold_value = sum(
            float(pos.get("grams", 0)) * current_price
            for pos in positions.values()
        )
        current_gold_pct = current_gold_value / total_funds if total_funds else 0.0

        action = result.final_decision.get("action", "")
        suggested_pct = result.final_decision.get("position_pct", 0)
        # add = 新增敞口；hold/stand_aside = 0；reduce = 不增加
        add_pct = suggested_pct if action == "add" else 0.0
        new_total_gold_pct = float(
            result.final_decision.get("target_gold_pct")
            or (current_gold_pct + add_pct)
        )
        unrealized = float(result.final_decision.get("unrealized_pnl_pct") or 0)

        print(f"  风险画像: {risk_profile}")
        print(f"  持仓周期: {investment_horizon}")
        print(f"  当前黄金占比: {current_gold_pct:.0%} (上限 {max_gold_pct:.0%})")
        print(f"  浮盈亏: {unrealized:+.1%}")
        print(f"  建议动作: {result.final_decision.get('action_cn', action or '—')}")

        single_ok = add_pct <= max_single_pct
        total_ok = new_total_gold_pct <= max_gold_pct

        print(
            f"  建议新开/加仓: {add_pct:.0%} vs 单品种上限 {max_single_pct:.0%} "
            f"— {'兼容 ✅' if single_ok else '超出 ⚠️'}"
        )
        print(
            f"  目标总敞口: {new_total_gold_pct:.0%} "
            f"(现 {current_gold_pct:.0%}"
            f"{f'+{add_pct:.0%}' if add_pct else ''}) "
            f"vs 上限 {max_gold_pct:.0%} "
            f"— {'兼容 ✅' if total_ok else '超出 ⚠️'}"
        )

        if single_ok and total_ok:
            print("\n  综合: 建议符合画像约束 ✅")
        else:
            print("\n  综合: 建议部分超出画像约束 ⚠️")

    def _auto_track(self, result: AnalysisResult) -> None:
        """自动记录预测到预测追踪器，并结算过期未决预测."""
        # 与实际加权评分一致。缺维度不入账，真正的零分保留。
        dim_scores = dict(result.bundle.dim_scores)

        serialized_signals: list[dict[str, Any]] = []
        for s in result.bundle.signals:
            sd = asdict(s)
            sd["timestamp"] = sd["timestamp"].isoformat()
            serialized_signals.append(sd)

        # 方向：基于综合评分符号 + 置信度阈值 (2026-08-26 优化)
        # 旧逻辑按 action 映射 (hold→neutral) 把「持有」全部抹成观望 → 预测 93% neutral。
        # 新逻辑 (tracker.predict_direction): |composite_score| ≥ 0.15 且置信度 ≥ 0.5 才押方向。
        # 历史重演: score≥0.15 组上涨率 80% vs always-long 基准 63% (+17pp 增量), 样本独立。
        track_direction = predict_direction(
            result.bundle.composite_score, result.bundle.confidence
        )

        tracker = PredictionTracker()
        if result.current_price > 0:
            resolved = tracker.auto_resolve_stale(gold_df=result.gold_df)
            if resolved:
                stats = tracker.stats()
                logger.info(
                    f"自动结算 {len(resolved)} 条过期预测 | "
                    f"ex_test准确率 {stats.get('accuracy_ex_test', 0):.0%} "
                    f"({stats.get('resolved_ex_test', 0)}条)"
                )

        result.prediction_id = result.prediction_id or uuid.uuid4().hex[:12]
        record = PredictionRecord(
            id=result.prediction_id,
            timestamp=result.observed_at,
            current_price=result.current_price,
            signals=serialized_signals,
            composite_score=result.bundle.composite_score,
            confidence=result.bundle.confidence,
            direction=track_direction,
            position_pct=result.final_decision.get("position_pct", 0),
            dimension_scores=dim_scores,
        )
        tracker.record_prediction(record)

    def _record_events(self, result: AnalysisResult) -> str:
        """向 EventStore 写入 prediction_made + evidence_attached."""
        prediction_id = result.prediction_id or uuid.uuid4().hex[:12]
        store = EventStore()
        direction = predict_direction(result.bundle.composite_score, result.bundle.confidence)

        # prediction_made
        store.append(
            EventType.PREDICTION_MADE,
            prediction_id,
            {
                "direction": direction,
                "composite_score": round(result.bundle.composite_score, 4),
                "confidence": round(result.bundle.confidence, 4),
                "position_pct": result.final_decision.get("position_pct", 0),
                "horizon_days": 1,
                "issued_at": result.observed_at.isoformat(),
                "source": "scan",
                "auto_resolve": True,
                "current_price": float(result.current_price),
            },
        )

        # 提取价格快照
        dxy_val = float(result.dxy_df["value"].iloc[-1]) if not result.dxy_df.empty else None
        silver_val = float(result.silver_df["value"].iloc[-1]) if not result.silver_df.empty else None
        rate_val = float(result.rate_df["value"].iloc[-1]) if not result.rate_df.empty else None
        breakeven_val = float(result.breakeven_df["value"].iloc[-1]) if not result.breakeven_df.empty else None

        gsr: float | None = None
        if result.current_price > 0 and silver_val and silver_val > 0:
            gsr = round(result.current_price / silver_val, 1)

        # 与实际加权评分一致。缺维度不入账，真正的零分保留。
        dim_scores = dict(result.bundle.dim_scores)

        serialized_signals: list[dict[str, Any]] = []
        for s in result.bundle.signals:
            sd = asdict(s)
            sd["timestamp"] = sd["timestamp"].isoformat()
            serialized_signals.append(sd)

        from gold_miner.events.models import EvidenceSnapshot
        snapshot = EvidenceSnapshot.from_price_data(
            prediction_id=prediction_id,
            spot_gold=round(result.current_price, 2),
            dxy=round(dxy_val, 2) if dxy_val is not None else None,
            silver=round(silver_val, 2) if silver_val is not None else None,
            real_rate=round(rate_val, 2) if rate_val is not None else None,
            breakeven=round(breakeven_val, 2) if breakeven_val is not None else None,
            gold_silver_ratio=gsr,
            signals=serialized_signals,
            dimension_scores=dim_scores,
            composite_score=round(result.bundle.composite_score, 4),
            confidence=round(result.bundle.confidence, 4),
            source_type="scan",
        )
        store.append(
            EventType.EVIDENCE_ATTACHED,
            prediction_id,
            {"snapshot": snapshot},
        )

        logger.debug(f"EventStore 已记录: {prediction_id[:8]}... (scan, {direction})")
        return prediction_id

    # ------------------------------------------------------------------
    # 配置控制
    # ------------------------------------------------------------------

    def _review_conditional_orders(self, result: AnalysisResult) -> None:
        """审查所有 active 条件单并输出保留/撤销/修改建议表."""
        try:
            import json as _json
            orders_path = _PROJECT_DATA_DIR / "private" / "conditional_orders.jsonl"
            if not orders_path.exists():
                result.conditional_order_review = []
                logger.info("[8/9] 无条件单文件")
                return

            reviews = []
            for line in orders_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                order = _json.loads(line)
                if order.get("status") != "active":
                    continue

                action = "保留"
                reason = ""
                order_type = order.get("type", "")

                # 限价买单：检查触发价是否仍合理
                if order_type == "limit_buy":
                    trigger = float(order.get("trigger_price", 0))
                    current = result.minsheng_accumulation_price or result.current_price
                    if trigger > current:
                        reason = f"触发价{trigger}在现价{current:.0f}上方，距现价{(trigger/current-1)*100:+.1f}%"
                        action = "保留"
                    elif trigger < current:
                        gap_pct = (current/trigger - 1) * 100
                        if gap_pct > 5:
                            action = "修改" if gap_pct < 10 else "修改"
                            reason = f"触发价{trigger}距现价{current:.0f}已{gap_pct:.0f}%，需评估是否下调触发价"
                        else:
                            action = "保留"
                            reason = f"接近触发区间，距现价{gap_pct:.0f}%"

                # OCO：检查止盈/止损价
                elif order_type == "oco":
                    oco = order.get("oco", {})
                    tp = float(oco.get("take_profit", {}).get("price", 0))
                    sl = float(oco.get("stop_loss", {}).get("price", 0))
                    current = result.minsheng_accumulation_price or result.current_price
                    if tp and current >= tp * 0.97:
                        reason = f"接近止盈价{tp}，距现价{current:.0f}仅{(tp/current-1)*100:+.1f}%"
                        action = "保留"
                    elif sl and current <= sl * 1.03:
                        reason = f"接近止损价{sl}，注意风险"
                        action = "保留"
                    else:
                        action = "保留"
                        reason = f"价格区间合理 (止盈{tp}/止损{sl})"

                r = {
                    "id": order.get("id", ""),
                    "type": order_type,
                    "direction": order.get("direction", ""),
                    "trigger": str(order.get("trigger_price", order.get("oco", {}))),
                    "quantity_g": order.get("quantity_g", ""),
                    "status": "active",
                    "suggested_action": action,
                    "reason": reason,
                }
                reviews.append(r)
                logger.info(f"  条件单 {r['id'][-8:]}: {r['type']} {r['direction']} → {action} ({reason[:60]})")

            result.conditional_order_review = reviews
            logger.info(f"[8/9] 条件单审查: {len(reviews)}个active")
        except Exception as e:
            logger.warning(f"[8/9] 条件单审查失败: {e}")

    def enable(self, step_name: str) -> None:
        """启用指定步骤 (当前仅用于文档/测试)."""
        logger.debug(f"启用步骤: {step_name}")

    def disable(self, step_name: str) -> None:
        """禁用指定步骤 (当前仅用于文档/测试)."""
        logger.debug(f"禁用步骤: {step_name}")

    # ------------------------------------------------------------------
    # Step 7: 画像匹配
    # ------------------------------------------------------------------

    def _step_profile_match(self, ctx: AnalysisContext, result: AnalysisResult) -> None:
        """Step 7: 投资者画像约束检查."""
        logger.info("[7/9] 画像匹配...")

        profile, portfolio, _ = self._load_investor_data(result)
        result.investor_profile = profile
        result.portfolio = portfolio

        current_price = result.minsheng_accumulation_price or result.current_price or 0
        gold_pct = self._portfolio_gold_pct(portfolio, current_price)
        total_funds = float((portfolio.get("limits") or {}).get("total_funds") or 200000)
        max_gold = float((portfolio.get("limits") or {}).get("max_gold_pct") or 80)
        if 0 < max_gold <= 1:
            max_gold *= 100
        positions = list((portfolio.get("positions") or {}).values())
        gold_value = sum(float(p.get("grams", 0)) for p in positions) * current_price

        result.profile_match = {
            "gold_pct": gold_pct,
            "gold_value": gold_value,
            "total_funds": total_funds,
            "max_gold_pct": max_gold,
            "within_limits": gold_pct <= max_gold / 100,
            "hard_stop_valid": all(float(p.get("hard_stop") or 0) > 0
                                   for p in positions if float(p.get("grams", 0)) > 0),
        }

        logger.info(
            f"[7/9] 画像匹配: 黄金占比 {gold_pct:.1%} | " +
            ("✅ 在限额内" if gold_pct <= max_gold / 100 else "⚠️ 接近/超出限额")
        )

    # ------------------------------------------------------------------
    # Step 9: 后续事件 + 情景预案 + Monitor 创建
    # ------------------------------------------------------------------

    def _step_plan(self, ctx: AnalysisContext, result: AnalysisResult) -> None:
        """Step 9: 后续事件关注 + 情景预案 + Monitor 创建 + 自动追踪."""
        logger.info("[9/9] 后续事件 + 情景预案...")

        # 9.1 未来事件扫描
        try:
            from gold_miner.data.calendar import EventCalendar, EventImpact
            cal = EventCalendar()
            upcoming = cal.get_upcoming(days=14, min_impact=EventImpact.MEDIUM)
            result.scenario_plan["upcoming_events"] = [
                {"name": e.name, "time": e.beijing_time_str, "impact": e.impact.value}
                for e in upcoming[:15]
            ]
            logger.info(f"[9/9] 未来14天: {len(upcoming)}个中高影响事件")
            # 落盘 scan_report: 供 assemble_report.py §8「后续关注」提取未来事件前瞻
            # (此前只进内存+日志计数, 报告 §8 只能误提取 dashboard 的事件结果回顾, 2026-08-24 修复)
            print(f"\n  未来关注事件(未来14天, 中高影响 {len(upcoming)}个):")
            for e in upcoming[:15]:
                print(f"    - {e.name} | {e.beijing_time_str} | 影响:{e.impact.value}")
            if not upcoming:
                print("    (本期无中高影响未来事件)")
        except Exception as e:
            logger.warning(f"[9/9] 未来事件扫描失败: {e}")

        # 9.2 Monitor 检查
        try:
            from gold_miner.advisor.monitor_evaluator import MonitorContext, MonitorEvaluator
            evaluator = MonitorEvaluator()
            ctx_obj = MonitorContext(
                gold_price=result.current_price,
                minsheng_price=result.minsheng_accumulation_price or result.current_price,
                xauusd=result.intl_price if result.intl_price > 0 else None,
            )
            active_monitors = evaluator.calendar.get_active_monitors()
            triggered = evaluator.evaluate_and_close(active_monitors, ctx_obj)
            result.scenario_plan["monitors_triggered"] = len(triggered)
            if triggered:
                logger.info(f"[9/9] Monitor 触发: {len(triggered)}个")
                for monitor, reason in triggered[:5]:
                    logger.info(f"  触发: {monitor.name}，{reason}")
        except Exception as e:
            logger.warning(f"[9/9] Monitor 检查失败: {e}")

        # 9.25 情景预案结构化触发条件 (关键价+时间窗+证伪点) + 条件单建议
        try:
            from gold_miner.strategy.scenario_triggers import (
                build_scenario_triggers,
                conditional_order_suggestions_from_triggers,
            )

            decision = result.final_decision or result.decision or {}
            direction = str(decision.get("direction", "neutral"))
            position_pct = float(decision.get("position_pct", 0) or 0)
            ref_price = (
                result.minsheng_accumulation_price
                or result.current_price
            )
            if ref_price > 0:
                triggers = build_scenario_triggers(
                    direction=direction,
                    position_pct=position_pct,
                    current_spot=float(ref_price),
                )
                result.scenario_plan["triggers"] = [t.to_dict() for t in triggers]
                result.scenario_plan["order_suggestions"] = (
                    conditional_order_suggestions_from_triggers(triggers)
                )
        except Exception as e:
            logger.warning(f"[9/9] 情景触发条件生成失败: {e}")

        # 9.26 三情景目标区间矩阵 + 传导链完整性校验 (2026-08-14 事故修复)
        #   事故: 「停火破裂→地缘避险→冲965」只写单层利多, 漏「油价→通胀→联储→利率压制」二阶效应.
        #   此处结构化生成三情景矩阵, 并用 validate_scenario_transmissions 强制校验:
        #   地缘/油价驱动情景必须同时有利多+利空传导 + 时间尺度分化.
        try:
            from gold_miner.scenarios.price_target import (
                build_price_target_matrix,
                validate_scenario_transmissions,
            )

            ref_price = float(
                result.minsheng_accumulation_price
                or result.current_price
                or 0
            )
            # ATR: 与 _inject_atr_trailing_stop 相同数据源重算 (失败 fallback 0)
            atr_val = 0.0
            if ref_price > 0:
                try:
                    from gold_miner.data.jd_accumulation_gold import (
                        JdAccumulationGoldFetcher,
                    )
                    from gold_miner.strategy.trailing_stop import ATRTrailingStop

                    jd = JdAccumulationGoldFetcher(bank="MS")
                    df = jd.fetch(days=90)
                    if df is not None and len(df) >= 14:
                        sig = ATRTrailingStop(atr_period=14).calculate(df)
                        atr_val = float(getattr(sig, "atr", 0) or 0)
                except Exception as e:
                    logger.warning(f"[9/9] ATR 重算失败, 目标区间用默认波动: {e}")

            # 通用三情景规格 (骨架, 分析报告在此基础填充细节).
            # delta 相对现价 %: 看多=短期脉冲冲高; 震荡=中枢区间; 回调=跌破 ATR 下沿.
            base_xauusd = float(result.intl_price or 0)
            scenario_specs = [
                {
                    "name": "看多突破(先冲后落)",
                    "direction": "bullish",
                    "probability_pct": 25,
                    "gold_delta_pct_low": 0.5,
                    "gold_delta_pct_high": 1.5,
                    "trigger_conditions": "停火破裂/地缘升级 + 央行购金延续 + 技术突破",
                    "transmission_channels": [
                        "利多: 地缘避险溢价 → 短期冲高 (short-term)",
                        "利空: 油价↑→通胀↑→联储鹰派→实际利率↑ → 中期回落 (medium-term, 先冲后落)",
                    ],
                    "falsification": "停火续约/协议签署 → 溢价回吐, 脉冲证伪",
                    "reasoning": f"基于现价 {ref_price:.2f}, ATR {atr_val:.2f}; 上沿参考整数关口/前高",
                },
                {
                    "name": "高位震荡",
                    "direction": "neutral",
                    "probability_pct": 50,
                    "gold_delta_pct_low": -2.0,
                    "gold_delta_pct_high": 0.5,
                    "trigger_conditions": "停火拖延模糊 + 数据温和 + 聪明钱流出",
                    "transmission_channels": [
                        "中性: 多空博弈, 冲高乏力+回落有撑 (medium-term)",
                    ],
                    "falsification": "单日波动>3% 突破区间上下沿 → 震荡证伪",
                    "reasoning": f"现价 {ref_price:.2f} 上方一档与 ATR 下沿之间",
                },
                {
                    "name": "回调修正",
                    "direction": "bearish",
                    "probability_pct": 25,
                    "gold_delta_pct_low": -5.0,
                    "gold_delta_pct_high": -2.0,
                    "trigger_conditions": "停火续约/签署→溢价回吐 或 9月加息概率回升",
                    "transmission_channels": [
                        "利空: 溢价回吐 → 回落 (short-term)",
                        "利多: 深跌后央行购金/避险承接 → 跌深有撑 (medium-term)",
                    ],
                    "falsification": "地缘再升级 → 回调证伪, 反转向上",
                    "reasoning": f"下沿参考承接档/净保本价下方; ATR {atr_val:.2f}",
                },
            ]
            matrix = build_price_target_matrix(
                current_price=ref_price,
                atr=atr_val,
                base_xauusd=base_xauusd,
                scenarios=scenario_specs,
            )
            if matrix:
                result.scenario_plan["price_targets"] = [s.__dict__ for s in matrix]
                warnings = validate_scenario_transmissions(matrix)
                result.scenario_plan["transmission_warnings"] = warnings

                # r035 回填: 情景数据在 Step 9 才就绪, 补判军规并追加到 doctrine_result
                result.doctrine_ctx["scenario_transmission_warnings"] = warnings
                result.doctrine_ctx["scenario_transmission_ok"] = not warnings
                if warnings and result.doctrine_result is not None:
                    try:
                        from gold_miner.doctrine.models import RuleViolation
                        from gold_miner.doctrine.rules import get_rule_by_id

                        rule = get_rule_by_id("r035")
                        if rule is None:
                            raise LookupError("未注册军规 r035")
                        violation = RuleViolation(
                            rule=rule,
                            passed=False,
                            message=(
                                "⚠️ 情景预案传导链不完整：地缘/油价驱动情景须同时评估利多+利空传导"
                                "（油价→通胀→联储→实际利率）并标注时间尺度（短期脉冲 vs 中期回落）"
                                f"（r035）；{'; '.join(warnings[:2])}"
                            ),
                            details={"warnings": warnings},
                        )
                        result.doctrine_result.warnings.append(violation)
                        result.doctrine_result.violations.append(violation)
                        result.doctrine_result.failed_count += 1
                    except Exception as e:
                        logger.warning(f"[9/9] r035 回填失败: {e}")

                for w in warnings:
                    logger.warning(f"[9/9] 传导链校验: {w}")
        except Exception as e:
            logger.warning(f"[9/9] 目标区间矩阵生成失败: {e}")

        # 9.3 自动追踪 (原 _step_track)
        if not ctx.skip_tracking and not settings.demo_mode and settings.enable_auto_tracking:
            try:
                record_scan(result)
            except (OSError, ValueError) as exc:
                logger.warning(f"决策快照写入失败: {exc}")
            try:
                position = (result.portfolio.get("positions") or {}).get("gold_jd") or {}
                capture_rule_scan(
                    result.doctrine_result, result.before_doctrine,
                    result.minsheng_accumulation_price or None,
                    timestamp=result.observed_at, sell_fee_pct=position.get("sell_fee_pct"),
                    r037_action=result.r037_action,
                )
            except (OSError, TypeError, ValueError) as exc:
                logger.warning(f"军规快照写入失败: {exc}")
            try:
                if result.gold_df.attrs.get("source") != "jd_ms":
                    self._auto_track(result)
                    result.prediction_id = self._record_events(result)
            except Exception as e:
                logger.warning(f"[9/9] 自动追踪失败: {e}")

        logger.info("[9/9] 后续事件 + 情景预案完成")


    def _make_result(self) -> AnalysisResult:
        """创建空结果对象（供 prepare 等单步骤调用）."""
        return AnalysisResult()
