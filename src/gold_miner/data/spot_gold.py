"""现货黄金数据 — 上海金交所 Au99.99.

历史日线 (OHLCV): AKShare spot_hist_sge
实时报价: jinjia.com.cn (静态HTML, 3分钟更新)
国内源失效时返回空表，美元报价独立获取。
"""
from __future__ import annotations

import contextlib
import re
from datetime import datetime, timedelta
from typing import Any

import httpx
import pandas as pd
from bs4 import BeautifulSoup
from loguru import logger

from gold_miner.data.accumulation_gold import AccumulationGoldFetcher
from gold_miner.data.base import DataFetcher, DataSourceMeta
from gold_miner.data.gold_quality import (
    COLUMNS,
    domestic_history,
    matches_market,
    quote_time,
    valid_price,
)
from gold_miner.data.jd_accumulation_gold import JdAccumulationGoldFetcher

JINJIA_URL = "https://www.jinjia.com.cn/"
JINJIA_INTL_URL = "https://www.jinjia.com.cn/gjgold/"
_WEB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
}


def _parse_change_pct(change_text: str) -> float | None:
    """把页面涨跌幅文本 (``"-1.34%"`` / ``"+0.57"``) 解析为**百分数** (→ -1.34).

    单位铁律: 本项目所有 ``change_pct`` 字段一律为**百分数** (0.57 表示 0.57%),
    与 jdgold 国内口径一致。旧实现这里多除了一次 100, 导致同一份报价里
    ``domestic_change_pct`` 是百分数而 ``international[].change_pct`` 是小数,
    且 ``briefer`` 的隔夜 ±1.0% 阈值 (`intl_chg < -1.0`) 永远无法触发。
    格式化输出请用 ``:+.2f}%``, 不可用 ``:%`` (会再乘 100)。
    """
    with contextlib.suppress(ValueError):
        return float(change_text.replace("%", "").replace("+", ""))
    return None


class SpotGoldFetcher(DataFetcher):
    """现货黄金数据 — 上海金交所 Au99.99 人民币/克.

    历史日线 (OHLCV): AKShare spot_hist_sge → SGE 官方收盘价
    实时报价: jinjia.com.cn → 静态HTML, ~3分钟延迟
    国内源失效时返回空表，美元报价独立获取。
    """

    def __init__(self) -> None:
        super().__init__(
            DataSourceMeta(
                name="spot_gold",
                source="上海黄金交易所 + jinjia.com.cn",
                frequency="daily + realtime",
                description="现货黄金 Au99.99 人民币/克",
                source_tier="T1",  # 经第三方接口获取日线
            )
        )

    # ------------------------------------------------------------------
    # 公开接口
    # ------------------------------------------------------------------

    def fetch(
        self,
        start: datetime | None = None,
        end: datetime | None = None,
        interval: str = "1d",
        days: int = 30,
        **kwargs: Any,
    ) -> pd.DataFrame:
        """仅返回 SGE Au99.99 人民币/克日线，禁止使用 XAU/USD 补缺。"""
        end = end or datetime.now()
        start = start or (end - timedelta(days=days))
        for source, fetch in (("jdgold/SGE", self._fetch_from_jdgold_kline),
                              ("AKShare/SGE", self._fetch_from_akshare)):
            try:
                df = domestic_history(fetch(start, end), start, end, source)
                if not df.empty:
                    return df[COLUMNS]
            except Exception as e:
                logger.warning(f"{source} 日线校验失败: {e}")
        logger.warning("无有效人民币/克日线，跳过美元报价")
        return pd.DataFrame(columns=COLUMNS)

    def fetch_latest(self) -> pd.DataFrame:
        return self.fetch(days=5)

    def fetch_realtime_quote(self) -> dict[str, Any]:
        """获取实时报价 — jdgold SGE 官方主源 → jinjia.com.cn 兜底 (国内+国际)."""
        from gold_miner.data.jdgold_client import fetch_sge_quote

        now = datetime.now()
        result: dict[str, Any] = {
            "symbol": "AU9999 (SGE)",
            "source": None,
            "unit_domestic": "人民币/克",
            "unit_international": "美元/盎司",
            "currency": "CNY",
            "timestamp": None,
            "fetched_at": now,
            "degraded": True,
            "degraded_reason": "domestic_unavailable",
        }
        for source, fetch, key in (
            ("jdgold/SGE官方", fetch_sge_quote, "price"),
            ("jinjia.com.cn", self._fetch_jinjia_quote, "last_price"),
        ):
            try:
                row = fetch()
                if not row or not matches_market(row, domestic=True):
                    continue
                if not valid_price(row.get(key), domestic=True):
                    continue
                ts = quote_time(row.get("update_time") or row.get("timestamp"))
                if ts is None:
                    continue
                result.update(
                    domestic_price=float(row[key]), domestic_change_pct=row.get("change_pct"),
                    source=source, timestamp=ts, degraded=False, degraded_reason=None,
                    source_tier="T1" if key == "price" else "T3",
                )
                break
            except Exception as e:
                logger.warning(f"{source} 实时报价失败: {e}")

        if "domestic_price" not in result:
            try:
                start = now - timedelta(days=4)
                df = domestic_history(self._fetch_from_akshare(start, now), start, now, "AKShare/SGE")
                if not df.empty:
                    result.update(
                        domestic_price=float(df["close"].iloc[-1]),
                        timestamp=df["timestamp"].iloc[-1].to_pydatetime(),
                        source="上海黄金交易所 (最新收盘)", source_tier="T1",
                        degraded_reason="last_close",
                    )
            except Exception as e:
                logger.warning(f"国内收盘价不可用: {e}")

        international = self.fetch_international_quote()
        if international:
            result["international"] = international

        # 同步获取民生银行积存金参考价，用于与现货价格交叉对照
        try:
            ms_price = JdAccumulationGoldFetcher(bank="MS").fetch_price()
            if ms_price and valid_price(ms_price.price, domestic=True) and quote_time(ms_price.timestamp):
                result["accumulation_gold"] = {
                    "bank": "民生银行",
                    "timestamp": ms_price.timestamp,
                    "price": ms_price.price,
                    "change_pct": ms_price.change_pct,
                    "unit": "人民币/克",
                    "source": ms_price.source,
                }
        except Exception as e:
            logger.debug(f"民生银行积存金价格获取失败: {e}")

        return result

    def fetch_international_quote(self) -> list[dict[str, Any]] | None:
        """获取国际金价实时报价."""
        # pipeline 读取第一条作为 XAU/USD，不能让白银、期货等占据首位。
        rows = self._fetch_jinjia_international() or []
        return [
            row for row in rows
            if re.fullmatch(r"伦敦金(?:现货)?|现货黄金|XAU/?USD", str(row.get("name", "")), re.I)
            and matches_market(row, domestic=False) and valid_price(row.get("price"), domestic=False)
            and quote_time(row.get("update_time") or row.get("timestamp")) is not None
        ] or None

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _fetch_from_jdgold_kline(
        self, start: datetime, end: datetime
    ) -> pd.DataFrame:
        from gold_miner.data.jdgold_client import fetch_sge_kline

        df = fetch_sge_kline("day")
        return df if df is not None else pd.DataFrame(columns=COLUMNS)

    def _fetch_from_akshare(self, start: datetime, end: datetime) -> pd.DataFrame:
        """日线只用原始交易日，禁止将当前报价回填为历史窗口末日。"""
        import akshare as ak

        return ak.spot_hist_sge(symbol="Au99.99").rename(columns={"date": "timestamp"})

    @staticmethod
    def _fetch_jinjia_quote() -> dict[str, Any] | None:
        """从 jinjia.com.cn 获取 AU9999 实时报价 (静态HTML, ~3分钟延迟)."""
        try:
            resp = httpx.get(
                JINJIA_URL, headers=_WEB_HEADERS, timeout=10, follow_redirects=True,
            )
            resp.raise_for_status()
            html = resp.text

            soup = BeautifulSoup(html, "html.parser")
            # jinjia.com.cn 使用 <li> + <div> 列表结构
            for li in soup.find_all("li"):
                name_div = li.find("div", class_="name")
                if not name_div:
                    continue
                name = name_div.get_text(strip=True)
                if name.upper() not in {"AU9999", "AU99.99"}:
                    continue

                new_div = li.find("div", class_="new")
                rise_div = li.find("div", class_="rise")
                if not new_div:
                    continue

                price_text = new_div.get_text(strip=True)
                change_text = rise_div.get_text(strip=True) if rise_div else ""
                # 找更新时间
                update_div = li.find("div", class_=lambda c: c and "update" in str(c).lower() if c else False)
                update_text = update_div.get_text(strip=True) if update_div else ""

                try:
                    price = float(price_text)
                    if valid_price(price, domestic=True):
                        change_pct = _parse_change_pct(change_text)
                        return {
                            "symbol": "AU9999 (SGE)",
                            "last_price": price,
                            "change_pct": change_pct,
                            "source": "jinjia.com.cn",
                            "unit": "人民币/克",
                            "update_time": update_text,
                            "timestamp": quote_time(update_text),
                        }
                except ValueError:
                    continue
        except Exception:
            pass
        return None

    @staticmethod
    def _fetch_jinjia_international() -> list[dict[str, Any]] | None:
        """从 jinjia.com.cn/gjgold/ 获取国际金价实时行情."""
        try:
            resp = httpx.get(
                JINJIA_INTL_URL, headers=_WEB_HEADERS, timeout=10, follow_redirects=True,
            )
            resp.raise_for_status()
            html = resp.text

            soup = BeautifulSoup(html, "html.parser")
            results: list[dict[str, Any]] = []

            for li in soup.find_all("li"):
                name_div = li.find("div", class_="name")
                if not name_div:
                    continue
                name = name_div.get_text(strip=True)
                if not name:
                    continue

                new_div = li.find("div", class_="new")
                rise_div = li.find("div", class_="rise")
                if not new_div:
                    continue

                price_text = new_div.get_text(strip=True)
                change_text = rise_div.get_text(strip=True) if rise_div else ""

                try:
                    price = float(price_text)
                    if not valid_price(price, domestic=False):
                        continue
                    change_pct = _parse_change_pct(change_text)
                    update = li.find("div", class_=re.compile("update", re.I))
                    results.append({
                        "timestamp": quote_time(update.get_text(strip=True)) if update else None,
                        "currency": "USD",
                        "name": name,
                        "price": price,
                        "change_pct": change_pct,
                        "unit": "美元/盎司",
                    })
                except ValueError:
                    continue

            return results if results else None
        except Exception:
            pass
        return None

    def fetch_usd_cny_rate(self) -> float | None:
        """归因参考汇率，每美元兑人民币元数。无可核验的新报价时返回 None。"""
        return AccumulationGoldFetcher().fetch_usd_cny_rate()
