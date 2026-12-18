"""Backtest command handler."""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd
from loguru import logger

from gold_miner.backtest.behavior import (
    BehavioralBacktestEngine,
    print_behavioral_report,
    save_behavioral_report,
)
from gold_miner.backtest.engine import BacktestEngine, local_times
from gold_miner.backtest.replay import historical_signals
from gold_miner.config import settings
from gold_miner.data.gold_quality import matches_market, valid_price
from gold_miner.data.macro import MacroDataFetcher
from gold_miner.data.spot_gold import SpotGoldFetcher
from gold_miner.storage import get_store


def run_backtest(args: argparse.Namespace) -> None:
    """普通回测默认对照五组合。指定价格文件后完全离线。"""
    if getattr(args, "behavior", False):
        _run_behavioral_backtest(args)
        return

    prices_path = getattr(args, "prices_csv", None)
    decisions_path = getattr(args, "decisions_csv", None)
    dxy_path = getattr(args, "dxy_csv", None)
    if prices_path:
        prices = pd.read_csv(Path(prices_path))
        if not {"timestamp", "close"}.issubset(prices):
            raise ValueError("价格文件必须包含 timestamp 和 close")
        if not all(matches_market(row, domestic=True) and valid_price(row["close"], domestic=True)
                   for row in prices.to_dict("records")):
            raise ValueError("价格文件必须使用人民币/克国内黄金日线")
    else:
        prices = SpotGoldFetcher().fetch(days=args.days)
        if not prices.empty:
            today = pd.Timestamp.now(tz="Asia/Shanghai").tz_localize(None).normalize()
            prices = prices[local_times(prices["timestamp"]) < today]
    if prices.empty:
        raise ValueError("没有可用的已收盘历史日线")

    portfolio = get_store().load_portfolio()
    pos = (portfolio.get("positions") or {}).get("gold_jd") or {}
    fee = pos.get("sell_fee_pct")
    capital = float((portfolio.get("limits") or {}).get("total_funds") or 100_000) if args.capital is None else args.capital
    engine = BacktestEngine(initial_capital=capital) if fee is None else BacktestEngine(
        initial_capital=capital, commission_pct=float(fee) / 100,
    )
    if decisions_path:
        decisions = pd.read_csv(Path(decisions_path), usecols=["timestamp", "target_gold_pct"])
        results = engine.compare(prices, decisions=decisions)
        print("系统 = 事前目标仓位快照（0～1）。北京时间成交日前最后一条生效，无新决策不调仓。")
        print("只重放目标仓位，不使用决策价成交，不验证快照是否事后修改。")
    else:
        if dxy_path:
            dxy = pd.read_csv(Path(dxy_path))
        elif prices_path:
            dxy = pd.DataFrame()
        else:
            dxy = MacroDataFetcher().fetch_dxy()
        results = engine.compare(prices, historical_signals(dxy))
        print("系统 = 代理策略（技术面 + 可用历史 DXY），未重放实时新闻、央行抓取、AI 博弈或军规。")
        print("预热 50 根，空仓评分 > 0.3 买入评分 × 80%，评分 < -0.3 清仓。")
        if len(dxy) < 20:
            print("DXY 历史不足 20 条，仅使用技术面。")
        else:
            print("DXY 仅用信号日前已可用的日线，窗口不足 20 条时仅使用技术面。")

    names = {"cash": "现金", "fixed": "固定比例", "dca": "定投", "risk": "基础风控", "system": "系统"}
    curve = results["system"].equity_curve
    print(f"五组合回测结果  {curve[0][0].date()} ～ {curve[-1][0].date()}  初始资金 {capital:,.2f}")
    print("现金零息；固定比例每日调至 50%；定投每 20 根投入初始资金 5%，最多 10 次。")
    print("基础风控按前收高于 20 日均线持有 50%，否则空仓（不足 20 日用已有样本）。")
    source = "默认假设" if fee is None else "持仓配置"
    print(f"前收锁定买入金额或卖出克数，次日收盘成交，双向滑点 {engine.slippage_pct:.3%}，卖出成交额费率 {engine.commission_pct:.3%}（{source}），期末清仓。")
    print("期间按收盘价估值，夏普按 252 日、零无风险利率计算，换手为双边成交额 / 初始资金。")
    print("组合      最终权益   净值    总收益率   年化收益   最大回撤    夏普  卖出笔数  胜率  盈亏比   手续费   换手")
    for key, result in results.items():
        equity = result.equity_curve[-1][1]
        print(f"{names[key]:<5} {equity:11,.2f} {equity / capital:7.4f} "
              f"{result.total_return:+9.2%} {result.annual_return:+9.2%} "
              f"{result.max_drawdown:8.2%} {result.sharpe_ratio:7.2f} "
              f"{result.total_trades:5} {result.win_rate:7.1%} {result.profit_factor:6.2f} "
              f"{result.total_fees:9.2f} {result.turnover:7.1%}")

    print("组合     索提诺   卡玛   最长回撤天数（含未恢复）  相对固定比例超额")
    for key, result in results.items():
        sortino = "—" if result.sortino_ratio is None else f"{result.sortino_ratio:.2f}"
        calmar = "—" if result.calmar_ratio is None else f"{result.calmar_ratio:.2f}"
        status = "已恢复" if result.recovered else "未恢复"
        print(f"{names[key]:<5} {sortino:>7} {calmar:>7} {result.underwater_days:6}  {status} "
              f"{result.total_return - results['fixed'].total_return:+.2%}")

    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        # 保留原系统权益列，追加五组归一化净值。
        frame = pd.DataFrame(curve, columns=["timestamp", "equity"])
        for key, result in results.items():
            frame[f"{key}_nav"] = [eq / capital for _, eq in result.equity_curve]
        frame.to_csv(path, index=False, date_format="%Y-%m-%dT%H:%M:%S")
        logger.info(f"权益曲线已保存至: {path}")


def _run_behavioral_backtest(args: argparse.Namespace) -> None:
    """运行行为回测: AI 建议 vs 实际交易."""
    logger.info("=" * 50)
    logger.info("开始行为回测 — AI建议 vs 实际交易")
    logger.info("=" * 50)

    capital = args.capital or settings.initial_capital_usd
    engine = BehavioralBacktestEngine(initial_capital=capital)
    result = engine.run()

    print_behavioral_report(result)

    if args.output:
        save_behavioral_report(result, args.output)
