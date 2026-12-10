"""积存金数据抓取 -- 上海黄金交易所 / AKShare."""
from __future__ import annotations

from datetime import datetime, timedelta
from time import sleep
from typing import Any

import pandas as pd
from loguru import logger

from gold_miner.data.base import DataFetcher, DataSourceMeta
from gold_miner.data.caching import DiskCache
from gold_miner.proxy import get_proxied_client
from gold_miner.utils.http_fallback import _is_definitive_connect_error

# 金衡盎司 → 克
_OZ_TO_GRAM = 31.1035
# USD/CNY 汇率缓存: 新鲜窗口 (汇率日内波动 <1%, 6h 内直接复用)
_FX_CACHE_TTL_SECONDS = 6 * 3600
# 全部实时源失败时允许回退的陈旧窗口
_FX_STALE_TTL_SECONDS = 7 * 24 * 3600
# 汇率合理性区间: 越界视为脏数据 (历史上 USD/CNY 未离开过 6.0-7.4)
_FX_SANITY_RANGE = (6.0, 7.4)
_YAHOO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


class AccumulationGoldFetcher(DataFetcher):
    """积存金数据获取器 -- 人民币计价.

    积存金定价紧密跟随上海黄金交易所 Au99.99 现货合约,
    同时参考国际金价 (XAU/USD) 与美元/人民币汇率计算溢价.
    """

    def __init__(self) -> None:
        super().__init__(
            DataSourceMeta(
                name="accumulation_gold",
                source="AKShare / SGE",
                frequency="hour",
                description="积存金 人民币/克",
                source_tier="T1",  # SGE 官方数据经 AKShare 封装
            )
        )

    def fetch(
        self,
        start: datetime | None = None,
        end: datetime | None = None,
        days: int = 120,
        **kwargs: Any,
    ) -> pd.DataFrame:
        """抓取积存金历史行情数据.

        积存金暂无可直接调用的专用 AKShare API,
        使用上海黄金交易所 Au99.99 现货价格作为替代,
        因为积存金定价紧密锚定 Au99.99.

        Args:
            start: 起始时间, 默认 days 天前
            end: 结束时间, 默认现在
            days: 回溯天数, 当 start 未提供时使用
        """
        end = end or datetime.now()
        start = start or (end - timedelta(days=days))

        return self._fetch_from_akshare(start, end)

    def _fetch_from_akshare(
        self, start: datetime, end: datetime
    ) -> pd.DataFrame:
        """从 AKShare 获取上海金交所 Au99.99 历史数据作为积存金价格."""
        try:
            import akshare as ak

            df = ak.spot_hist_sge(symbol="Au99.99")
            if df.empty:
                logger.warning("AKShare spot_hist_sge 返回空数据")
                return pd.DataFrame(
                    columns=["timestamp", "open", "high", "low", "close", "volume"]
                )

            # 列名标准化
            df = df.rename(
                columns={
                    "date": "timestamp",
                    "open": "open",
                    "close": "close",
                    "low": "low",
                    "high": "high",
                }
            )
            df["timestamp"] = pd.to_datetime(df["timestamp"])
            df["volume"] = 0.0  # AKShare 不提供成交量

            # 按时间过滤
            df = df[(df["timestamp"] >= start) & (df["timestamp"] <= end)]
            df = df.sort_values("timestamp").reset_index(drop=True)

            return self.validate(
                df[["timestamp", "open", "high", "low", "close", "volume"]]
            )
        except Exception as e:
            logger.warning(f"AKShare 积存金数据获取失败: {e}")
            return pd.DataFrame(
                columns=["timestamp", "open", "high", "low", "close", "volume"]
            )

    def fetch_latest(self) -> pd.DataFrame:
        """抓取最近 5 天积存金数据."""
        return self.fetch(days=5)

    def fetch_premium(
        self, spot_usd_cny: float | None = None
    ) -> dict[str, Any]:
        """计算积存金相对现货黄金等值的溢价/折价.

        积存金 (Au99.99, CNY/g) 与 国际金价 (XAU/USD, USD/oz)
        的价差可反映国内市场情绪与供需.

        Args:
            spot_usd_cny: 美元/人民币汇率, 省略时自动获取

        Returns:
            dict: premium_pct (百分数, 非小数) / spot_cny_equivalent / accumulation_price /
                  usd_cny_rate / degraded / degraded_reason / timestamp

            数据源不齐时返回 ``degraded=True`` 且 ``premium_pct=0.0`` —— 调用方须按
            「未知」处理, 不得当作「零溢价」解读。
        """
        try:
            # 获取最新 SGE Au99.99 价格
            df = self.fetch_latest()
            if df.empty:
                return self._premium_degraded(0.0, "sge_history_unavailable")

            accum_price = float(df["close"].iloc[-1])

            # 获取汇率 (不可用时降级, 绝不用硬编码汇率凑数)
            rate = spot_usd_cny if spot_usd_cny else self._fetch_usd_cny_rate()
            if not rate:
                return self._premium_degraded(accum_price, "usd_cny_unavailable")

            # 获取国际金价 (XAU/USD)
            xau_price = self._fetch_xau_usd()
            if xau_price is None:
                return self._premium_degraded(accum_price, "xau_usd_unavailable")

            # 国际金价换算为 人民币/克
            spot_cny_equivalent = xau_price * rate / _OZ_TO_GRAM

            # 溢价 = (积存金价格 - 等值国际金价) / 等值国际金价 * 100
            if spot_cny_equivalent > 0:
                premium_pct = (accum_price - spot_cny_equivalent) / spot_cny_equivalent * 100
            else:
                premium_pct = 0.0

            return {
                "premium_pct": round(premium_pct, 4),
                "spot_cny_equivalent": round(spot_cny_equivalent, 4),
                "accumulation_price": round(accum_price, 4),
                "usd_cny_rate": round(rate, 4),
                "degraded": False,
                "degraded_reason": None,
                "timestamp": datetime.now(),
            }
        except Exception as e:
            logger.warning(f"积存金溢价计算失败: {e}")
            return self._premium_degraded(0.0, f"exception: {e}")

    @staticmethod
    def _premium_degraded(accumulation_price: float, reason: str) -> dict[str, Any]:
        """溢价不可计算时的统一降级出口 (premium_pct 恒为 0, 语义是「未知」)."""
        return {
            "premium_pct": 0.0,
            "spot_cny_equivalent": 0.0,
            "accumulation_price": round(accumulation_price, 4),
            "usd_cny_rate": None,
            "degraded": True,
            "degraded_reason": reason,
            "timestamp": datetime.now(),
        }

    # 同一 key 两个 TTL: 新鲜窗口内直接复用, 实时源全挂时放宽到陈旧窗口
    _fx_cache = DiskCache(key="usd_cny", ttl_seconds=_FX_CACHE_TTL_SECONDS)
    _fx_stale_cache = DiskCache(key="usd_cny", ttl_seconds=_FX_STALE_TTL_SECONDS)

    def _fetch_usd_cny_rate(self) -> float | None:
        """获取美元/人民币汇率 (1 USD = ? CNY).

        降级链: 6h 缓存 → 中行外汇牌价(akshare) → Yahoo ``CNY=X`` → 7 天陈旧缓存 → None.

        全部源失败时返回 ``None`` 而不是硬编码回退值 —— 旧实现返回 7.2, 而 2026-12
        真实汇率约 6.67, 会把国际金价等值抬高 7.9%, 凭空造出约 -7.7% 的「沪金贴水」
        假信号 (2026-12-10 事故定位)。
        """
        cached = self._fx_cache.get()
        if cached:
            return float(cached)

        for name, source in (
            ("中行牌价", self._rate_from_boc),
            ("Yahoo CNY=X", self._rate_from_yahoo_cny),
        ):
            try:
                rate = source()
            except Exception as e:
                logger.warning(f"USD/CNY 取数失败({name}): {e}")
                continue
            if rate:
                self._fx_cache.set(rate)
                logger.info(f"USD/CNY={rate:.4f} (来源: {name})")
                return rate

        stale = self._fx_stale_cache.get()
        if stale:
            logger.warning(f"USD/CNY 实时源全部失败, 回退陈旧缓存汇率 {float(stale):.4f}")
            return float(stale)

        logger.error("USD/CNY 实时源与缓存均不可用, 溢价计算降级")
        return None

    @staticmethod
    def _rate_from_boc() -> float | None:
        """中国银行外汇牌价 (akshare ``currency_boc_safe``).

        ⚠️ 该表是「币种为列」的宽表, 值为 **100 美元兑人民币**, 例: 美元=670.53 → 6.7053.
        旧实现按 ``df["货币"] == "美元"`` 筛行, 而 ``货币`` 列根本不存在 →
        每次抛 ``KeyError: '货币'`` 静默走异常分支, 汇率取数从未成功过。

        注意: 中行牌价含银行点差, 通常比市场中间价高约 0.5%, 会令算得的境内溢价
        偏低约 0.5pp —— 解读沪金溢价时应把这 0.5pp 视为口径噪声而非真实价差。
        """
        import akshare as ak

        df = ak.currency_boc_safe()
        if df is None or df.empty or "美元" not in df.columns:
            return None
        rate = float(df["美元"].iloc[-1]) / 100.0
        if not _FX_SANITY_RANGE[0] < rate < _FX_SANITY_RANGE[1]:
            logger.warning(f"中行牌价越界, 判为脏数据: {rate}")
            return None
        return rate

    @staticmethod
    def _rate_from_yahoo_cny() -> float | None:
        """Yahoo ``CNY=X`` 市场中间价 (比中行牌价更接近无点差中间价)."""
        url = "https://query1.finance.yahoo.com/v8/finance/chart/CNY=X?interval=1d&range=1d"
        try:
            with get_proxied_client(timeout=8) as client:
                resp = client.get(url, headers=_YAHOO_HEADERS)
                resp.raise_for_status()
                result = resp.json().get("chart", {}).get("result", [None])[0]
        except Exception as e:
            if _is_definitive_connect_error(e) or "429" in str(e):
                logger.debug(f"Yahoo CNY=X 不可用 (限流/连接), 跳过: {e}")
                return None
            raise
        if not result:
            return None
        meta = result.get("meta", {})
        rate = meta.get("regularMarketPrice") or meta.get("previousClose")
        if rate is None:
            return None
        rate = float(rate)
        return rate if _FX_SANITY_RANGE[0] < rate < _FX_SANITY_RANGE[1] else None

    def _fetch_xau_usd(self) -> float | None:
        """获取国际金价 XAU/USD (美元/盎司) — Yahoo 主源 → jinjia「伦敦金」兜底.

        Yahoo 频繁 429 限流 (2026-12-10 三次重试全挂), 而 spot_gold 已在解析 jinjia
        的伦敦金实时报价 → 复用它兜底, 避免整个溢价板块因单一源不可用而降级。
        """
        price = self._fetch_xau_from_yahoo()
        if price:
            return price
        return self._fetch_xau_from_jinjia()

    def _fetch_xau_from_yahoo(self) -> float | None:
        """Yahoo Finance ``>XAUUSD``."""
        url = "https://query1.finance.yahoo.com/v8/finance/chart/%3DXAUUSD?interval=1d&range=5d"

        for attempt in range(3):
            try:
                with get_proxied_client(timeout=8) as client:
                    resp = client.get(url, headers=_YAHOO_HEADERS)
                    resp.raise_for_status()
                    data = resp.json()
                break
            except Exception as e:
                logger.warning(f"Yahoo Finance XAU/USD 请求失败 (尝试 {attempt + 1}/3): {e}")
                if _is_definitive_connect_error(e):
                    # 确定性错误 (Connection refused / 代理不可达): 重试无意义, 快速返回
                    logger.error(f"Yahoo Finance XAU/USD 确定性连接错误, 放弃重试: {e}")
                    return None
                if attempt < 2:
                    sleep(2**attempt)
                else:
                    return None

        result = data.get("chart", {}).get("result", [None])[0]
        if not result:
            return None

        meta = result.get("meta", {})
        price = meta.get("regularMarketPrice")
        if price is not None:
            return float(price)

        # 从报价数据中取最新收盘价
        quotes = result.get("indicators", {}).get("quote", [{}])[0]
        closes = quotes.get("close", [])
        if closes:
            return float(closes[-1])

        return None

    @staticmethod
    def _fetch_xau_from_jinjia() -> float | None:
        """jinjia.com.cn/gjgold/ 的「伦敦金」现货报价 (美元/盎司) — Yahoo 限流时兜底."""
        try:
            from gold_miner.data.spot_gold import SpotGoldFetcher

            rows = SpotGoldFetcher()._fetch_jinjia_international()
        except Exception as e:
            logger.warning(f"jinjia 伦敦金兜底取数失败: {e}")
            return None
        for row in rows or []:
            if "伦敦金" in str(row.get("name", "")) and row.get("price"):
                return float(row["price"])
        return None
