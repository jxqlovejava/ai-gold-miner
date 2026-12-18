"""现货黄金实时报价测试."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from gold_miner.data.jd_accumulation_gold import JdGoldPrice
from gold_miner.data.spot_gold import SpotGoldFetcher


@pytest.fixture
def patch_jinjia_quote(monkeypatch):
    """屏蔽 jdgold SGE 主源 + jinjia.com.cn 网络请求，返回固定国内报价."""
    ts = datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None) - timedelta(minutes=3)
    # jdgold SGE 官方实时是 fetch_realtime_quote 主源 → 先屏蔽, 落 jinjia 兜底
    monkeypatch.setattr(
        "gold_miner.data.jdgold_client.fetch_sge_quote", lambda: None
    )
    monkeypatch.setattr(
        SpotGoldFetcher,
        "_fetch_jinjia_quote",
        staticmethod(
            lambda: {
                "timestamp": ts,
                "symbol": "AU9999 (SGE)",
                "currency": "CNY",
                "unit": "人民币/克",
                "last_price": 800.0,
                "change_pct": 0.001,
                "source": "jinjia.com.cn",
            }
        ),
    )
    monkeypatch.setattr(
        SpotGoldFetcher, "_fetch_jinjia_international", staticmethod(lambda: None)
    )
    monkeypatch.setattr(
        SpotGoldFetcher, "_fetch_from_akshare", lambda *args: pytest.fail("不应回退到收盘价")
    )
    return ts


def test_fetch_realtime_quote_includes_minsheng_accumulation(
    patch_jinjia_quote, monkeypatch
):
    """实时报价应附带民生银行积存金参考价."""

    class FakeJdFetcher:
        def __init__(self, bank: str) -> None:
            self.bank = bank

        def fetch_price(self) -> JdGoldPrice:
            return JdGoldPrice(
                timestamp=patch_jinjia_quote - timedelta(minutes=1),
                product_name="民生积存金",
                price=810.0,
                change_pct="+0.50%",
                source="jd.com",
            )

    monkeypatch.setattr(
        "gold_miner.data.spot_gold.JdAccumulationGoldFetcher", FakeJdFetcher
    )

    quote = SpotGoldFetcher().fetch_realtime_quote()

    assert quote["domestic_price"] == 800.0
    assert quote["timestamp"] == patch_jinjia_quote
    assert quote["source"] == "jinjia.com.cn" and not quote["degraded"]
    assert "accumulation_gold" in quote
    assert quote["accumulation_gold"]["bank"] == "民生银行"
    assert quote["accumulation_gold"]["timestamp"] == patch_jinjia_quote - timedelta(minutes=1)
    assert quote["accumulation_gold"]["price"] == 810.0
    assert quote["accumulation_gold"]["change_pct"] == "+0.50%"


def test_fetch_realtime_quote_accumulation_failure_graceful(
    patch_jinjia_quote, monkeypatch
):
    """积存金接口失败时不应影响现货黄金报价."""

    class FakeJdFetcher:
        def __init__(self, bank: str) -> None:
            pass

        def fetch_price(self) -> JdGoldPrice:
            raise RuntimeError("network")

    monkeypatch.setattr(
        "gold_miner.data.spot_gold.JdAccumulationGoldFetcher", FakeJdFetcher
    )

    quote = SpotGoldFetcher().fetch_realtime_quote()

    assert quote["domestic_price"] == 800.0
    assert "accumulation_gold" not in quote
