"""离线回放账户资金曲线和收益归因。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import yaml

from gold_miner.decision.equity import account_equity


def _format(value: float | None, spec: str = ",.2f") -> str:
    return format(value, spec) if value is not None else "未知"


def run_equity(args: argparse.Namespace) -> None:
    """gold-miner equity [--price 元/克] [--data-dir 目录] [--json]."""
    parser = argparse.ArgumentParser(prog="gold-miner equity", description=__doc__)
    root = getattr(args, "data_dir", None)
    if root is None:
        from gold_miner.config import settings

        root = settings.private_data_dir
    try:
        portfolio = yaml.safe_load((Path(root) / "portfolio.yaml").read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        parser.error(f"无法读取持仓配置 {exc}")
    report = account_equity(portfolio, getattr(args, "price", None), data_dir=root)
    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    else:
        for warning in report["warnings"]:
            print(f"⚠️ {warning}")
        if report["curve"]:
            print("日期          现金(元)    持仓(克)   账户净值(元)    单位净值     回撤")
            for point in report["curve"]:
                print(f"{point['date']} {point['cash']:>11,.2f} {point['grams']:>10.4f} "
                      f"{point['equity']:>13,.2f} {_format(point['nav'], '.4f'):>10} "
                      f"{_format(point['drawdown_pct'], '.2%'):>8}")
            print(f"折算峰值 {_format(report['peak_equity'])} 元  "
                  f"最大回撤 {_format(report['max_drawdown_pct'], '.2%')}  "
                  f"时间加权收益率 {_format(report['return_pct'], '.2%')}")
            print(f"净入金 {_format(report['net_cash_flow'])} 元  "
                  f"已实现毛收益 {_format(report['realized_pnl'])} 元  "
                  f"浮盈变动 {_format(report['unrealized_change'])} 元  "
                  f"手续费 {_format(report['fees'])} 元  净收益 {_format(report['total_pnl'])} 元")
    if not report["curve"]:
        raise SystemExit(1)
