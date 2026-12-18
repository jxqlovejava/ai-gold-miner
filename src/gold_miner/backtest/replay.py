"""仅从历史日线构造可离线重放的代理信号。"""
from __future__ import annotations

from collections.abc import Callable

import pandas as pd

from gold_miner.backtest.engine import local_times
from gold_miner.signals.base import SignalBundle
from gold_miner.signals.engine import ScoringEngine
from gold_miner.signals.fundamental import FundamentalAnalyzer
from gold_miner.signals.technical import TechnicalAnalyzer


def historical_signals(dxy: pd.DataFrame) -> Callable[[pd.DataFrame], SignalBundle]:
    """决策日收盘只使用更早日期的美元指数，避免使用尚未收盘的美国日线。"""
    dxy = dxy.copy()
    if not dxy.empty:
        dxy["timestamp"] = local_times(dxy["timestamp"])
        dxy["value"] = pd.to_numeric(dxy["value"], errors="coerce")
        dxy = dxy[dxy["value"].between(0, float("inf"), inclusive="neither")].copy()
        dxy["known"] = dxy["timestamp"]
        if "available_at" in dxy:
            known = local_times(dxy["available_at"])
            dxy["known"] = known.where(known >= dxy["timestamp"], dxy["timestamp"])
            dxy = dxy[known.notna()]
        dxy = dxy.sort_values("known", kind="stable")

    scoring = ScoringEngine()

    def signal_fn(window: pd.DataFrame) -> SignalBundle:
        cutoff = window["timestamp"].iloc[-1]
        bundle = SignalBundle()
        for sig in TechnicalAnalyzer(window).generate_signals():
            bundle.add(sig)
        if not dxy.empty:
            visible = (dxy[dxy["known"] < cutoff.normalize()]
                       .drop_duplicates("timestamp", keep="last").sort_values("timestamp"))
            # 综合分析器还读取实时央行数据和当前日期，历史回放只允许纯 DXY 分支。
            if len(visible) >= 20:
                for sig in FundamentalAnalyzer(gold_df=window, dxy_df=visible).analyze_dxy():
                    bundle.add(sig)
        for sig in bundle.signals:
            sig.timestamp = cutoff
            # 平盘可能没有有效 ADX。缺失值不能污染可比较/可序列化的快照。
            sig.metadata = {k: None if isinstance(v, float) and pd.isna(v) else v
                            for k, v in sig.metadata.items()}
        return scoring.score(bundle)

    return signal_fn
