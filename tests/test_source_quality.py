"""数据源边界回归，所有行情离线构造，经济数据仅写 tmp_path。"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

from gold_miner.data import jdgold_client
from gold_miner.data.accumulation_gold import AccumulationGoldFetcher
from gold_miner.data.central_bank import CentralBankFetcher
from gold_miner.data.economic_data import EconomicDataRecorder
from gold_miner.data.gold_quality import quote_time
from gold_miner.data.jd_accumulation_gold import JdAccumulationGoldFetcher
from gold_miner.data.pboc_reserves import PbocReservesFetcher
from gold_miner.data.spot_gold import SpotGoldFetcher
from gold_miner.signals.fundamental import FundamentalAnalyzer
from gold_miner.storage.local import LocalFileStore


@pytest.fixture
def recorder(tmp_path):
    return EconomicDataRecorder(store=LocalFileStore(private_data_dir=tmp_path))


@pytest.mark.parametrize("text", [
    "Central banks were active. ETF net purchases of 310t.",
    "Central banks bought 22t. Central banks bought 42t.",
    "Central banks bought 100t or 200t.",
    "Central banks bought 80t in Q1 2024.",
    "Central banks bought 0.5 thousand tonnes.",
])
def test_no_ambiguous_wgc_observation(monkeypatch, recorder, text):
    fetcher = CentralBankFetcher(recorder=recorder)
    monkeypatch.setattr(fetcher, "_get_html", lambda url: text)
    assert fetcher.fetch() is None
    assert recorder.load() == []


@pytest.mark.parametrize(("text", "actual", "yoy"), [
    ("Central banks bought 0t.", 0, None),
    ("Central banks bought 289t, +0% y/y.", 289, 0),
    ("Central bank net purchases of 12.5 tonnes, -10% yoy.", 12.5, -0.1),
    ("Central banks sold 5t.", -5, None),
])
def test_wgc_true_zero_and_missing(monkeypatch, recorder, text, actual, yoy):
    fetcher = CentralBankFetcher(recorder=recorder)
    monkeypatch.setattr(fetcher, "_get_html", lambda url: text)
    data = fetcher.fetch()
    assert data.net_purchases_tonnes == actual
    assert data.yoy_change_pct == yoy
    point, = recorder.load()
    assert point.actual == actual and point.source_tier == "T0"
    assert ("同比" in point.notes) == (yoy is not None)


def test_wgc_fallback_cannot_score(monkeypatch, recorder):
    data = CentralBankFetcher(recorder=recorder)._fallback_data()
    assert all(p.source_tier != "T0" for p in recorder.load())
    monkeypatch.setattr(CentralBankFetcher, "__init__", lambda self: None)
    monkeypatch.setattr(CentralBankFetcher, "fetch", lambda self: data)
    assert FundamentalAnalyzer().analyze_central_bank() == []
    assert FundamentalAnalyzer()._analyze_monthly_central_bank() == []


@pytest.mark.parametrize("text", [
    None, "黄金储备7496万盎司", "2026年6月末黄金储备7496万盎司，黄金储备7500万盎司",
    "2026年6月末黄金储备7496万盎司，2026年7月末黄金储备7496万盎司",
])
def test_safe_no_fake_release(monkeypatch, recorder, text):
    fetcher = PbocReservesFetcher(recorder=recorder)
    monkeypatch.setattr(fetcher, "_fetch_safe_html", lambda: text)
    assert fetcher.fetch_latest().iloc[0]["source_tier"] != "T0"
    assert recorder.load() == []


@pytest.mark.parametrize(("month", "change"), [(6, 0), (7, None)])
def test_safe_delta_needs_previous_month(monkeypatch, recorder, month, change):
    fetcher = PbocReservesFetcher(recorder=recorder)
    monkeypatch.setattr(fetcher, "_fetch_safe_html", lambda: f"2026年{month}月末黄金储备7496万盎司")
    row = fetcher.fetch_latest().iloc[0]
    delta = row["monthly_change_oz_10k"]
    assert pd.isna(delta) if change is None else delta == change
    point, = recorder.load()
    assert ("月增" in point.notes) == (change is not None)
    assert PbocReservesFetcher.KNOWN_RESERVES[-1]["period"] == "2026-05"


def bars(ts, price=800):
    return pd.DataFrame([dict(timestamp=ts, open=price, high=price, low=price, close=price)])


@pytest.fixture
def quote_ts():
    return (pd.Timestamp.now(tz="Asia/Shanghai").floor("s") - timedelta(minutes=5)).to_pydatetime()


def test_realtime_requires_date_and_time(quote_ts):
    assert quote_time(quote_ts.date().isoformat()) is None
    assert quote_time(quote_ts.time().isoformat()) is None
    assert quote_time(quote_ts.isoformat()) == quote_ts.replace(tzinfo=None)


@pytest.mark.parametrize("bad", [
    {}, {"tradeTime": None}, {"tradeTime": "2020-01-01 10:30:00"},
    {"tradeTime": "2099-01-01 10:30:00"},
])
def test_jd_missing_or_invalid_source_time_never_writes_history(monkeypatch, tmp_path, bad):
    row = {"lastPrice": "810", "unit": "元/克", **bad}
    monkeypatch.setattr(jdgold_client, "_run_script", lambda *a, **kw: {"data": {"quotes": [row]}})
    client = MagicMock()
    client.__enter__.return_value.get.return_value.json.return_value = {
        "resultData": {"data": {"minimumPriceValue": "805", "currency": "CNY", **bad}}
    }
    monkeypatch.setattr("gold_miner.data.jd_accumulation_gold.get_proxied_client", lambda **kw: client)
    path = tmp_path / "jd.csv"
    assert JdAccumulationGoldFetcher(history_path=path).update_history() is None
    assert not path.exists()


@pytest.mark.parametrize("override", [
    {}, {"symbol": "XAUUSD"}, {"unit": "USD/oz"}, {"uniqueCode": "CZB-JCJ"},
])
def test_jd_validates_before_normalizing_and_keeps_source_time(monkeypatch, quote_ts, override):
    row = {"lastPrice": "810", "unit": "元/克", "uniqueCode": "CMBC-JCJ",
           "tradeTime": str(int(quote_ts.timestamp() * 1000)), **override}
    monkeypatch.setattr(jdgold_client, "_run_script", lambda *a, **kw: {"data": {"quotes": [row]}})
    client = MagicMock()
    fallback_ts = quote_ts - timedelta(minutes=1)
    client.__enter__.return_value.get.return_value.json.return_value = {
        "resultData": {"data": {"minimumPriceValue": "805", "unit": "元/克",
                                "updateTime": fallback_ts.isoformat()}}
    }
    monkeypatch.setattr("gold_miner.data.jd_accumulation_gold.get_proxied_client", lambda **kw: client)
    price = JdAccumulationGoldFetcher().fetch_price()
    assert price.price == (805 if override else 810)
    assert price.timestamp == (fallback_ts if override else quote_ts).replace(tzinfo=None)


@pytest.fixture
def spot(monkeypatch):
    monkeypatch.setattr(jdgold_client, "fetch_sge_quote", lambda: None)
    monkeypatch.setattr(jdgold_client, "fetch_sge_kline", lambda *args: None)
    monkeypatch.setattr(JdAccumulationGoldFetcher, "fetch_price", lambda self: None)
    monkeypatch.setattr(SpotGoldFetcher, "_fetch_jinjia_quote", lambda self: None)
    monkeypatch.setattr(SpotGoldFetcher, "_fetch_jinjia_international", lambda self: None)
    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(spot_hist_sge=lambda **kw: pd.DataFrame()))
    return SpotGoldFetcher()


@pytest.mark.parametrize("bad", [
    {"currency": "USD"}, {"unit": "美元/盎司"}, {"source": "Yahoo Finance"},
    {"symbol": "XAUUSD=X"}, {"market": "COMEX"}, {"close": float("inf")}, {"low": 820},
    {"timestamp": "bad"}, {"timestamp": "2024-10-10"}, {"timestamp": "2024-07-01"},
])
def test_bad_domestic_history_rejected(spot, monkeypatch, bad):
    end = datetime(2024, 8, 12)
    df = bars(end).assign(**bad)
    monkeypatch.setattr(spot, "_fetch_from_jdgold_kline", lambda *a: df)
    assert spot.fetch(end=end, days=60).empty


@pytest.mark.parametrize("date", [None, "now", "09:30", "2024-08-12"])
def test_daily_quotes_require_explicit_trading_date(monkeypatch, date):
    row = {"date": date, "open": 800, "high": 800, "low": 800, "close": 800}
    monkeypatch.setattr(jdgold_client, "_run_script",
                        lambda *a, **kw: {"data": {"kLineDtoList": [row]}})
    df = jdgold_client.fetch_sge_kline()
    if date == "2024-08-12":
        assert df["timestamp"].tolist() == [datetime(2024, 8, 12)]
    else:
        assert df is None


def test_domestic_history_never_uses_yahoo_or_today(spot, monkeypatch):
    end = datetime(2024, 8, 12)
    usd = bars(end, 4600)
    monkeypatch.setattr(spot, "_fetch_from_jdgold_kline", lambda *a: usd)
    monkeypatch.setattr(spot, "_fetch_from_yahoo", lambda *a: pytest.fail("美元回退"), raising=False)
    assert spot.fetch(end=end).empty
    usd.attrs.update(currency="USD")
    usd["close"] = usd["open"] = usd["low"] = usd["high"] = 800
    monkeypatch.setattr(spot, "_fetch_jinjia_quote", lambda: pytest.fail("历史回填实时价"))
    ts = end - timedelta(days=1)
    monkeypatch.setattr(sys.modules["akshare"], "spot_hist_sge", lambda **kw: bars(ts, 600))
    df = spot.fetch(end=end)
    assert df["timestamp"].tolist() == [ts] and df["close"].tolist() == [600]
    assert df.attrs["currency"] == "CNY" and df.attrs["unit"] == "元/克"


@pytest.mark.parametrize("bad", [
    {"price": 4600}, {"price": float("nan")}, {"currency": "USD"}, {"unit": "USD/oz"},
    {"timestamp": None}, {"timestamp": "2020-01-01"}, {"timestamp": "2099-01-01"},
])
def test_realtime_market_separation(spot, monkeypatch, bad, quote_ts):
    now = quote_ts
    row = {"price": 800, "timestamp": now, **bad}
    monkeypatch.setattr(jdgold_client, "fetch_sge_quote", lambda: row)
    monkeypatch.setattr(spot, "_fetch_jinjia_international", lambda: [
        {"name": "白银", "price": 1500, "timestamp": now},
        {"name": "伦敦金", "price": 1500, "timestamp": now, "symbol": "AU9999"},
        {"name": "伦敦金", "price": 1500, "timestamp": now, "market": "SGE"},
        {"name": "伦敦金", "price": 4600, "timestamp": now, "currency": "USD",
         "unit": "美元/盎司", "symbol": "XAUUSD"},
    ])
    quote = spot.fetch_realtime_quote()
    assert "domestic_price" not in quote and quote["degraded"]
    assert [row["price"] for row in quote["international"]] == [4600]


@pytest.mark.parametrize("bad", [{"symbol": "XAUUSD"}, {"stockName": "白银"}, {"source": "Yahoo"}])
def test_sge_rejects_conflicts_before_normalizing(monkeypatch, quote_ts, bad):
    row = {"currentPrice": "800", "tradeTime": quote_ts.isoformat(), **bad}
    monkeypatch.setattr(jdgold_client, "_run_script", lambda *a, **kw: {"data": row})
    assert jdgold_client.fetch_sge_quote() is None


def test_realtime_fallback_retains_source_time(spot, monkeypatch, quote_ts):
    ts = quote_ts.replace(tzinfo=None)
    monkeypatch.setattr(jdgold_client, "fetch_sge_quote", lambda: {"price": 4600, "timestamp": ts})
    monkeypatch.setattr(spot, "_fetch_jinjia_quote", lambda: {"last_price": 800, "timestamp": ts})
    quote = spot.fetch_realtime_quote()
    assert quote["domestic_price"] == 800 and quote["timestamp"] == ts
    monkeypatch.setattr(spot, "_fetch_jinjia_quote", lambda: None)
    close = ts - timedelta(days=1)
    monkeypatch.setattr(spot, "_fetch_from_akshare", lambda *a: bars(close))
    quote = spot.fetch_realtime_quote()
    assert quote["degraded_reason"] == "last_close" and quote["timestamp"] == close


def test_fx_latest_safe_per_hundred(spot, monkeypatch):
    today = datetime.now().date()
    df = pd.DataFrame({"日期": [today, today - timedelta(days=1)], "美元": [670.53, 675.0]})
    monkeypatch.setattr(sys.modules["akshare"], "currency_boc_safe", lambda: df, raising=False)
    assert spot.fetch_usd_cny_rate() == pytest.approx(6.7053)


@pytest.mark.parametrize("override", [
    {"currency": "USD"}, {"symbol": "JPY=X"}, {"regularMarketTime": 1700000000},
    {"regularMarketPrice": float("nan")}, {"regularMarketPrice": 670.53}, {},
])
def test_fx_yahoo_or_none_without_cache(spot, monkeypatch, override):
    df = pd.DataFrame({"日期": ["2020-01-01"], "美元": [720]})
    monkeypatch.setattr(sys.modules["akshare"], "currency_boc_safe", lambda: df, raising=False)
    monkeypatch.setattr(AccumulationGoldFetcher._fx_cache, "get", lambda: pytest.fail("缓存"))
    meta = dict(currency="CNY", symbol="CNY=X", regularMarketPrice=6.71,
                regularMarketTime=int(datetime.now().timestamp()))
    meta.update(override)
    client = MagicMock()
    client.__enter__.return_value.get.return_value.json.return_value = {
        "chart": {"result": [{"meta": meta}]}
    }
    monkeypatch.setattr("gold_miner.data.accumulation_gold.get_proxied_client", lambda **kw: client)
    assert spot.fetch_usd_cny_rate() == (None if override else 6.71)
