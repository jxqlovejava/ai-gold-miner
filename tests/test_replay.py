"""日线回测回归：事前信息、成交费用、五组合、离线 CLI。"""
from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd
import pytest

from gold_miner.backtest.engine import BacktestEngine
from gold_miner.backtest.replay import historical_signals
from gold_miner.cli.backtest import run_backtest
from gold_miner.config import settings
from gold_miner.data.macro import MacroDataFetcher
from gold_miner.data.spot_gold import SpotGoldFetcher
from gold_miner.signals.base import SignalBundle
from gold_miner.signals.fundamental import FundamentalAnalyzer


def _prices(n: int = 55) -> pd.DataFrame:
    return pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01", periods=n),
        "open": 100.0, "close": 100.0, "high": 102.0, "low": 98.0, "volume": 10,
    })


def _forbidden(*args, **kwargs):
    pytest.fail("回测意外进入实时分析或联网路径")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "private_data_dir", tmp_path / "private")
    monkeypatch.setattr(FundamentalAnalyzer, "generate_signals", _forbidden)
    monkeypatch.setattr(SpotGoldFetcher, "fetch_realtime_quote", _forbidden)
    monkeypatch.setattr(SpotGoldFetcher, "fetch", _forbidden)
    monkeypatch.setattr(MacroDataFetcher, "fetch_dxy", _forbidden)


def test_future_dxy_and_late_revision_cannot_change_earlier_signal():
    gold = _prices()
    dxy = pd.DataFrame({"timestamp": gold.timestamp, "value": 100.0})
    dxy.loc[44:48, "value"] = 90.0
    dxy["available_at"] = dxy.timestamp
    baseline = historical_signals(dxy.iloc[:49])(gold.iloc[:50])
    assert baseline.dim_scores["fundamental"] > 0
    dxy.loc[49:, "value"] = 240.0
    dxy.loc[len(dxy)] = [gold.timestamp[47], 200.0, gold.timestamp[52]]
    replay = historical_signals(dxy.iloc[::-1])
    assert replay(gold.iloc[:50]) == baseline
    assert replay(gold.iloc[:54]).dim_scores["fundamental"] < 0


@pytest.mark.parametrize("forced", [True, False])
def test_fees_on_executed_notional_and_net_trade_pnl(forced):
    gold = _prices(53)
    seen = []

    def signals(df):
        seen.append(df.timestamp.iloc[-1])
        return SignalBundle(composite_score=0.5 if forced or len(df) == 50 else -1.0)

    engine = BacktestEngine(1000, commission_pct=0.004, slippage_pct=0.01)
    result = engine.run(gold.iloc[::-1], signals)
    assert seen == list(gold.timestamp[49:52])
    buy, sell = result.trades
    assert buy["time"] == gold.timestamp[50]
    assert buy["amount"] == pytest.approx(400)
    assert sell["forced"] is forced
    assert sell["time"] == gold.timestamp[52 if forced else 51]
    gross = 400 / 101 * 99
    assert result.total_fees == pytest.approx(gross * 0.004)
    assert sell["pnl"] == pytest.approx(gross * 0.996 - 400)
    assert result.equity_curve[-1][1] == pytest.approx(600 + gross * 0.996)
    assert result.total_trades == 1
    assert result.win_rate == 0


def test_snapshot_uses_beijing_days_and_only_trades_new_decisions():
    gold = _prices(7)
    gold.loc[2:, "close"] = 120.0
    decisions = pd.DataFrame({
        "timestamp": ["2024-01-04T15:00:00+08:00", "2024-01-01T18:00:00Z",
                      "2024-01-01 18:00", "2024-01-01 09:00", "2024-01-07"],
        "target_gold_pct": [0, 0.25, 0.5, 0.2, 1],
    })
    result = BacktestEngine(1000, 0.01, 0).compare(gold, decisions=decisions)["system"]
    buy, reduce, sell = result.trades
    assert [t["time"] for t in result.trades] == list(gold.timestamp[[1, 2, 4]])
    assert buy["amount"] == 500
    # 前收 100 决定卖出 2.5 克，次日跳涨到 120 仅影响成交金额。
    assert reduce["units"] == pytest.approx(2.5)
    assert reduce["amount"] == pytest.approx(300)
    assert sell["amount"] == pytest.approx(300)
    assert result.total_fees == pytest.approx(6)
    assert result.equity_curve[-1][1] == pytest.approx(1094)
    assert sum(t.get("pnl", 0) for t in result.trades) == pytest.approx(94)


@pytest.mark.parametrize("invalid", [float("nan"), -0.1, 50.0])
def test_invalid_target_cannot_silently_change_strategy(invalid):
    decisions = pd.DataFrame({"timestamp": ["2024-01-01"], "target_gold_pct": [invalid]})
    with pytest.raises(ValueError, match="target_gold_pct"):
        BacktestEngine().compare(_prices(), decisions=decisions)


def test_gap_cannot_change_order_direction():
    decisions = pd.DataFrame({"timestamp": ["2024-01-01", "2024-01-02"],
                              "target_gold_pct": [0.50, 0.51]})
    for price in (80, 120):
        prices = _prices(5)
        prices.loc[2, "close"] = price
        order = BacktestEngine(1000, 0, 0).compare(prices, decisions=decisions)["system"].trades[1]
        assert order["action"] == "buy"
        assert order["amount"] == pytest.approx(10)


def test_five_portfolios_share_dates_and_are_prefix_invariant():
    gold = _prices(100)
    gold.loc[51:60, "close"] = 110
    engine = BacktestEngine(1000, 0.004, 0)

    def signals(frame):
        return SignalBundle(composite_score=0.8 if frame.close.iloc[-1] > 100 else -0.8)

    portfolios = engine.compare(gold, signals)
    assert list(portfolios) == ["cash", "fixed", "dca", "risk", "system"]
    assert portfolios == engine.compare(gold, signals)
    assert portfolios["cash"].total_return == 0
    assert portfolios["fixed"].trades[0]["amount"] == 500
    assert portfolios["system"] == engine.run(gold, signals)
    for key in ("risk", "system"):
        assert portfolios[key].trades[0]["time"] == gold.timestamp[52]
    buys = [t for t in portfolios["dca"].trades if t["action"] == "buy"]
    assert [t["time"] for t in buys] == list(gold.timestamp[[50, 70, 90]])
    assert [t["amount"] for t in buys] == [50] * 3
    prefix = engine.compare(gold.iloc[:80], signals)
    for key, result in portfolios.items():
        assert [ts for ts, _ in result.equity_curve] == list(gold.timestamp[49:])
        assert prefix[key].equity_curve[:-1] == result.equity_curve[:30]
        assert result.total_return == pytest.approx(result.equity_curve[-1][1] / 1000 - 1)
        assert result.total_fees == pytest.approx(sum(
            t["amount"] * 0.004 for t in result.trades if t["action"] == "sell"
        ))


def test_csv_replay_with_pipeline_columns_and_config_fee(capsys):
    gold = _prices(6)
    gold[["timestamp", "close"]].to_csv("prices.csv", index=False)
    settings.private_data_dir.mkdir()
    portfolio = settings.private_data_dir / "portfolio.yaml"
    portfolio.write_text("positions:\n  gold_jd:\n    sell_fee_pct: 0.4\n")
    history = settings.private_data_dir / "decision_history.csv"
    history.write_text(
        "timestamp,price_cny_g,target_gold_pct,action,regime,adaptive_score,base_score\n"
        "2024-01-02 18:00,9999,0.5,add,abc,0.1,0.3\n"
    )
    before = {p: p.read_bytes() for p in settings.private_data_dir.iterdir()}
    args = argparse.Namespace(prices_csv="prices.csv", decisions_csv=history,
                              output="curve.csv", capital=1000)
    run_backtest(args)
    output = capsys.readouterr().out
    assert "事前目标仓位" in output and "0.400%" in output
    frame = pd.read_csv("curve.csv")
    assert list(frame) == ["timestamp", "equity", "cash_nav", "fixed_nav", "dca_nav",
                           "risk_nav", "system_nav"]
    assert len(frame) == 5
    assert frame.cash_nav.eq(1).all()
    assert frame.equity.iloc[-1] == pytest.approx(500 + 500 / 1.0005 * 0.9995 * 0.996)
    assert frame.system_nav.iloc[-1] == pytest.approx(frame.equity.iloc[-1] / 1000)
    assert {p: p.read_bytes() for p in settings.private_data_dir.iterdir()} == before


def test_normal_cli_and_offline_proxy_match(monkeypatch, capsys):
    from gold_miner.cli import core

    gold = _prices()
    dxy = pd.DataFrame({"timestamp": gold.timestamp, "value": range(100, 155)})
    with monkeypatch.context() as m:
        m.setattr(SpotGoldFetcher, "fetch", lambda self, days: gold)
        m.setattr(MacroDataFetcher, "fetch_dxy", lambda self: dxy)
        m.setattr(core, "setup_logging", lambda: None)
        m.setattr("sys.argv", ["gold-miner", "backtest", "--output", "normal.csv"])
        core.main()
    assert "代理策略" in capsys.readouterr().out
    gold.to_csv("prices.csv", index=False)
    dxy.to_csv("dxy.csv", index=False)
    run_backtest(argparse.Namespace(prices_csv="prices.csv", dxy_csv="dxy.csv",
                                    output="offline.csv", capital=None))
    assert Path("normal.csv").read_bytes() == Path("offline.csv").read_bytes()
