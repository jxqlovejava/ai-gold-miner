"""黄金报价边界校验。日线和无时区的源时间均按上海时间处理。"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

import pandas as pd

OHLC = ["open", "high", "low", "close"]
COLUMNS = ["timestamp", *OHLC, "volume"]
CNY_UNITS = {"元/克", "人民币/克", "人民币元/克", "CNY/G", "RMB/G", "元/G"}
USD_UNITS = {"美元/盎司", "美元/金衡盎司", "USD/OZ", "USD/TROY OZ"}
SGE_SYMBOLS = {"AU9999", "AU99.99", "SGE-AU99.99", "AU9999 (SGE)", "SGE:AU9999"}
XAU_SYMBOLS = {"XAUUSD", "XAU/USD", "XAUUSD=X", "=XAUUSD"}
MARKET_FIELDS = ("source", "market", "name", "stockName", "productName")
SOURCE_DATE = re.compile(r"\d{4}[-/]?\d{1,2}[-/]?\d{1,2}(?:$|[T ])")


def matches_market(meta: dict[str, Any], *, domestic: bool) -> bool:
    """固定品种接口可省略币种、单位，但显式元数据不能与接口约定冲突。"""
    currencies, units = ({"CNY", "RMB", "人民币"}, CNY_UNITS) if domestic else (
        {"USD", "美元"}, USD_UNITS
    )
    if "currency" in meta and str(meta["currency"]).strip().upper() not in currencies:
        return False
    if "unit" in meta and str(meta["unit"]).strip().upper() not in units:
        return False
    symbols = SGE_SYMBOLS if domestic else XAU_SYMBOLS
    for key in ("symbol", "stockCode"):
        if key in meta and str(meta[key]).strip().upper() not in symbols:
            return False
    labels = " ".join(str(meta.get(key, "")) for key in MARKET_FIELDS)
    if re.search(r"白银|silver|XAG|Ag99|期货|COMEX|GC=F", labels, re.I):
        return False
    conflict = (
        r"yahoo|xau|usd|伦敦金|美元|LBMA|international|国际金" if domestic
        else r"SGE|Au99|CNY|RMB|人民币|上金所|上海黄金交易所|积存金|domestic"
    )
    return not re.search(conflict, labels, re.I)


def valid_price(value: Any, *, domestic: bool) -> bool:
    """独立量级保护，阻止未带单位的美元盎司价混入国内日线。"""
    try:
        price = float(value)
        return 50 <= price < 2000 if domestic else 1000 <= price < 20000
    except (ValueError, TypeError, OverflowError):
        return False


def shanghai_time(value: Any) -> datetime:
    ts = pd.Timestamp(value)
    if ts.tzinfo is not None:
        ts = ts.tz_convert("Asia/Shanghai").tz_localize(None)
    result: datetime = ts.to_pydatetime()
    return result


def quote_time(value: Any, max_age: timedelta = timedelta(minutes=30)) -> datetime | None:
    """解析源时间，拒绝未来、过期以及无法定位交易日的报价。"""
    try:
        if value is None:
            return None
        raw = str(value).strip()
        if re.fullmatch(r"\d{10}|\d{13}", raw):
            value = pd.to_datetime(int(raw), unit="ms" if len(raw) == 13 else "s", utc=True)
        elif not SOURCE_DATE.match(raw) or not re.search(r"[T ]\d{1,2}:\d{2}", raw):
            return None
        ts = shanghai_time(value)
        age = shanghai_time(pd.Timestamp.now(tz="Asia/Shanghai")) - ts
        return ts if timedelta(0) <= age <= max_age else None
    except (ValueError, TypeError, OverflowError):
        return None


def domestic_history(df: pd.DataFrame, start: datetime, end: datetime, source: str) -> pd.DataFrame:
    """校验人民币/克日线，保留请求窗口内完整、无冲突的 OHLC。"""
    empty = pd.DataFrame(columns=COLUMNS)
    if df is None or df.empty or not matches_market(df.attrs, domestic=True):
        return empty
    if not {"timestamp", *OHLC}.issubset(df.columns):
        return empty
    df = df.copy()
    start, end = shanghai_time(start), shanghai_time(end)
    end = min(end, shanghai_time(pd.Timestamp.now(tz="Asia/Shanghai")))
    # 先核对交易日，避免 pandas 为纯时分或 "now" 自动补上今天。
    if not pd.api.types.is_datetime64_any_dtype(df["timestamp"]):
        dates = df["timestamp"].astype(str).str.strip()
        dates = dates.where(dates.str.match(SOURCE_DATE.pattern))
        df["timestamp"] = pd.to_datetime(dates, errors="coerce")
    if df["timestamp"].dt.tz is not None:
        df["timestamp"] = df["timestamp"].dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    df = df[df["timestamp"].between(start, end)].copy()
    fields = [k for k in ("currency", "unit", "symbol", "stockCode", *MARKET_FIELDS) if k in df]
    if fields and any(not matches_market(r, domestic=True) for r in df[fields].to_dict("records")):
        return empty
    if df.empty or df["timestamp"].dt.normalize().duplicated().any():
        return empty
    df[OHLC] = df[OHLC].apply(pd.to_numeric, errors="coerce")
    if not ((df[OHLC] >= 50) & (df[OHLC] < 2000)).all().all():
        return empty
    if (df["low"] > df[OHLC].min(axis=1)).any() or (df["high"] < df[OHLC].max(axis=1)).any():
        return empty
    if end - df["timestamp"].max() > timedelta(days=7):
        return empty
    if "volume" not in df:
        df["volume"] = 0.0
    df = df.sort_values("timestamp").reset_index(drop=True)
    df.attrs.update(source=source, currency="CNY", unit="元/克", source_tier="T1")
    return df
