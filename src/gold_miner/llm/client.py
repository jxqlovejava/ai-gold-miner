"""LLM 客户端 — DeepSeek API (Anthropic Messages API 兼容)."""

from __future__ import annotations

import time
from typing import Any

import httpx
from loguru import logger

from gold_miner.config import settings


def _sleep_backoff(attempt: int) -> None:
    """重试退避: 1s → 2s."""
    time.sleep(1.0 * (attempt + 1))


class LLMClient:
    """DeepSeek LLM 客户端.

    用法:
        client = LLMClient()
        result = client.chat("分析这篇文章...")
    """

    def __init__(self) -> None:
        self.api_key = settings.llm_api_key
        self.model = settings.llm_model
        self.base_url = self._resolve_messages_base(settings.llm_api_base)
        self.enabled = bool(self.api_key)

    @staticmethod
    def _resolve_messages_base(raw_base: str) -> str:
        """解析 Anthropic-compatible Messages API 的 base URL.

        DeepSeek 的 Anthropic 兼容端点为 {host}/anthropic/v1/messages。
        环境变量可能只给了裸域名 (如 api.deepseek.com), 需补 /anthropic 前缀,
        否则会拼出 {host}/v1/messages → 404。
        """
        base = (raw_base or "").strip().rstrip("/")
        if (
            base
            and "api.deepseek.com" in base
            and "/anthropic" not in base
            and not base.endswith("/v1")
        ):
            return base + "/anthropic"
        return base

    def chat(
        self,
        messages: list[dict[str, str]],
        max_tokens: int = 4096,
        temperature: float = 0.3,
        timeout: float = 60.0,
    ) -> str | None:
        """调用 DeepSeek Anthropic-compatible Messages API."""
        if not self.enabled:
            logger.warning("LLM API key 未配置")
            return None

        url = f"{self.base_url}/v1/messages"
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": messages,
            # 2026-08-22 系统性修复: 禁用扩展思考. 事故: pro/flash 扩展思考把 max_tokens
            #   (3000-4000) 全吃在 thinking 块 → chat 返回空 → 语义层静默禁用 → 突发新闻
            #   退化为规则判定, 缓和事件(协议/护航)被误判"封锁→利多". 禁 thinking 后
            #   3条批量 3.2s 出 text (vs 37s thinking-only).
            "thinking": {"type": "disabled"},
        }

        # 瞬态错误重试 (2026-08-11): DeepSeek 偶发超时/限流, 一次失败即回退关键词会让
        # 突发新闻推送退化为纯规则判定 (事故: 8/10晚 5 条推送均因 AI 层失败回退规则).
        # 401/403 (认证) 属非瞬态, 重试无意义, 直接失败.
        last_error: Exception | None = None
        retried_without_thinking = False  # 部分兼容端点不支持 thinking 参数 → 降级重试一次
        for attempt in range(3):
            try:
                resp = httpx.post(url, json=payload, headers=headers, timeout=timeout)
            except httpx.TimeoutException as e:
                last_error = e
                if attempt < 2:
                    _sleep_backoff(attempt)
                    continue
                break
            except httpx.HTTPError as e:
                last_error = e
                break

            if resp.status_code == 200:
                data = resp.json()
                # Anthropic Messages format: content is a list of blocks
                content = data.get("content", [])
                if isinstance(content, list):
                    for block in content:
                        if block.get("type") == "text":
                            text = block.get("text", "")
                            if isinstance(text, str):
                                return text
                            logger.warning("LLM 文本块不是字符串，跳过该块")
                    # 无 text 块 (扩展思考模型 max_tokens 被 thinking 吃满 → stop=max_tokens):
                    # 显式记日志并返回 None, 不静默返回空串 (事故 2026-08-22 语义层误判).
                    types = [b.get("type") for b in content]
                    logger.warning(
                        f"LLM 响应无 text 块 (types={types}, stop={data.get('stop_reason')}) — "
                        f"thinking 可能吃满 max_tokens, 调用方应回退或改用 flash"
                    )
                    return None
                elif isinstance(content, str):
                    return content
                return None

            if resp.status_code in (401, 403):
                logger.warning(f"LLM API 认证错误 ({resp.status_code}): {resp.text[:200]}")
                return None
            # 限流/服务端错误 → 瞬态, 退避重试
            if (resp.status_code in (429,) or resp.status_code >= 500) and attempt < 2:
                _sleep_backoff(attempt)
                continue
            # 兼容端点不支持 thinking 参数 (400/422, 错误含 thinking) → 去掉该字段重试一次
            if (
                resp.status_code in (400, 422)
                and "thinking" in (resp.text or "").lower()
                and not retried_without_thinking
                and "thinking" in payload
            ):
                retried_without_thinking = True
                payload.pop("thinking", None)
                logger.warning("LLM 端点不支持 thinking 参数, 已降级重试")
                continue
            logger.warning(f"LLM API 错误 ({resp.status_code}): {resp.text[:200]}")
            return None

        logger.warning(f"LLM API 请求失败: {last_error}")
        return None

    def chat_json(
        self,
        prompt: str,
        *,
        timeout: float = 30.0,
        max_tokens: int = 3000,
        temperature: float = 0.0,
    ) -> dict | None:
        """单轮对话并返回结构化 JSON (容错解析).

        失败或解析不出 JSON 时返回 None, 由调用方回退.
        """
        if not self.enabled:
            return None
        result = self.chat(
            [{"role": "user", "content": prompt}],
            max_tokens=max_tokens,
            temperature=temperature,
            timeout=timeout,
        )
        if not result:
            return None

        import json
        import re

        # 优先提取 ```json 代码块; 否则用 raw_decode 从每个 { 尝试解析
        m = re.search(r"```(?:json)?\s*([\s\S]*?)```", result)
        if m:
            result = m.group(1).strip()
            try:
                data = json.loads(result)
                return data if isinstance(data, dict) else None
            except json.JSONDecodeError:
                logger.warning(f"LLM 返回无法解析的JSON(codeblock): {result[:200]}")
                return None

        # 容错解析: LLM 可能在 JSON 后附加注释/说明/多个对象。
        # 从每个 { 开始用 raw_decode 尝试, 直到解析出合法 JSON 对象.
        decoder = json.JSONDecoder()
        idx = 0
        while True:
            idx = result.find("{", idx)
            if idx == -1:
                break
            try:
                data, end = decoder.raw_decode(result[idx:])
                if isinstance(data, dict):
                    return data
                # 非 dict JSON 值: 用 end 跳过整个已解析值, 避免内部逐字符重试
                idx += max(end, 1)
            except json.JSONDecodeError:
                idx += 1
        logger.warning("LLM 返回无法解析的 JSON")
        return None

    def analyze_article(
        self,
        text: str,
        rule_sentiment: str = "neutral",
        rule_score: float = 0.0,
        rule_claims: list[dict] | None = None,
        manipulation_flags: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """分析文章并返回结构化结果."""
        if not self.enabled:
            return None

        claims_text = ""
        if rule_claims:
            claims_text = "\n".join(
                f"- [{c.get('category', '')}] {c.get('claim', '')}"
                for c in rule_claims
            )

        flags_text = ""
        if manipulation_flags:
            flags_text = "\n".join(f"- {f}" for f in manipulation_flags)

        prompt = f"""你是一个黄金投资分析助手。请分析以下关于黄金市场的文章，从专业投资角度给出判断。

## 规则引擎预分析结果
- 情感方向: {rule_sentiment}
- 情感得分: {rule_score:+.2f} (-1看跌, +1看涨)
- 检测到的操纵话术:
{flags_text if flags_text else '  无'}
- 提取的关键主张:
{claims_text if claims_text else '  无'}

## 文章内容
{text[:6000]}

## 分析要求
请以JSON格式返回分析结果（不要包含其他文字）：
```json
{{
  "sentiment": "bullish" | "bearish" | "neutral",
  "confidence": 0.0-1.0,
  "credibility": 0.0-1.0,
  "horizon_days": 整数,
  "key_drivers": ["因素1", "因素2"],
  "target_price_high": 数字或null,
  "target_price_low": 数字或null,
  "reasoning": "推理链，控制在200字以内",
  "is_pumping": true/false,
  "is_institutional_manipulation": true/false
}}
```

其中:
- credibility: 文章可信度 (0=完全不可信, 1=非常权威)
- is_pumping: 是否在刻意唱多/唱空带节奏
- is_institutional_manipulation: 是否有机构操纵痕迹
- key_drivers: 影响金价的核心驱动因素列表
- horizon_days: 如果文章观点成立，预判有效时间窗口（天）"""

        messages = [{"role": "user", "content": prompt}]
        result = self.chat(messages, max_tokens=2048, temperature=0.3)

        if not result:
            return None

        # 解析 JSON 响应
        import json
        import re

        # 尝试提取 JSON 块
        json_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", result)
        if json_match:
            result = json_match.group(1).strip()

        try:
            parsed = json.loads(result)
        except json.JSONDecodeError:
            logger.warning("LLM 返回无法解析的 JSON")
            return {"raw_response": result, "parse_error": True}
        if not isinstance(parsed, dict):
            logger.warning("LLM 文章分析结果不是 JSON 对象")
            return {"raw_response": result, "parse_error": True}
        return parsed
