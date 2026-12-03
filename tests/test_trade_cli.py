"""`gold-miner trade` CLI 的纯函数回归测试 — 不触碰 portfolio.yaml / operations.jsonl."""
from __future__ import annotations

import pytest

from gold_miner.cli.trade import (
    _r036_status,
    _sell_math,
    _set_number,
    _set_quoted,
    _weighted_avg_cost,
)


class TestSellMath:
    def test_fee_and_realized_pnl(self):
        """25g @800，成本 950.02，费率 0.4% → 净收入减成本即实现亏损."""
        m = _sell_math(25.0, 800.0, 950.02, 0.4)
        assert m["gross"] == 20000.0
        assert m["fee"] == 80.0
        assert m["net"] == 19920.0
        assert m["cost_basis"] == 23750.5
        assert m["realized_pnl"] == pytest.approx(-3830.5, abs=0.01)
        assert m["per_gram_pnl"] == pytest.approx(-153.22, abs=0.01)

    def test_breakeven_is_cost_grossed_up_by_fee(self):
        """r032 净保本价 = 成本 ÷ (1 − 费率)."""
        m = _sell_math(1.0, 900.0, 950.02, 0.4)
        assert m["breakeven_price"] == pytest.approx(953.84, abs=0.01)

    def test_zero_fee_path(self):
        m = _sell_math(10.0, 900.0, 950.02, 0.0)
        assert m["fee"] == 0.0
        assert m["net"] == m["gross"]
        assert m["breakeven_price"] == 950.02


class TestWeightedAvgCost:
    def test_buy_below_cost_dilutes(self):
        assert _weighted_avg_cost(61.209, 950.02, 15.0, 878.0) == pytest.approx(935.82, abs=0.05)

    def test_buy_above_cost_raises(self):
        assert _weighted_avg_cost(10.0, 900.0, 10.0, 1000.0) == 950.0

    def test_empty_position_takes_trade_price(self):
        assert _weighted_avg_cost(0.0, 0.0, 10.0, 800.0) == 800.0

    def test_zero_total_returns_old_cost(self):
        assert _weighted_avg_cost(0.0, 950.02, 0.0, 800.0) == 950.02


class TestYamlFieldRewrite:
    """就地改写字段必须保留行尾注释 —— 账本注释是这些数字的出处说明."""

    YAML = (
        "positions:\n"
        "  gold_jd:\n"
        "    grams: 61.2090          # 2026-11-05 京东持仓同步(登录实查)\n"
        "    avg_cost: 950.0200     # 单一真相源\n"
        "    hard_stop: 665.01       # 成本价 -30%\n"
        "    last_reduce_at: \"2026-08-31\"   # r036 锚点\n"
        "    split:\n"
        "      core: 21.5288        # 核心池\n"
        "      tactical: 39.6802      # 机动池\n"
    )

    def test_grams_updated_comment_preserved(self):
        out = _set_number(self.YAML, "grams", 36.209, indent=4, decimals=4)
        assert "grams: 36.2090          # 2026-11-05 京东持仓同步(登录实查)" in out
        assert "61.2090" not in out

    def test_risk_line_uses_two_decimals(self):
        out = _set_number(self.YAML, "hard_stop", 665.0123, indent=4, decimals=2)
        assert "hard_stop: 665.01       # 成本价 -30%" in out

    def test_split_pool_at_six_space_indent(self):
        out = _set_number(self.YAML, "tactical", 14.6802, indent=6, decimals=4)
        assert "      tactical: 14.6802      # 机动池" in out

    def test_wrong_indent_is_noop_not_corruption(self):
        """缩进不匹配时必须原样返回，不能误改同名字段."""
        assert _set_number(self.YAML, "grams", 1.0, indent=6, decimals=4) == self.YAML

    def test_quoted_field_updated(self):
        out = _set_quoted(self.YAML, "last_reduce_at", "2026-12-03", indent=4)
        assert 'last_reduce_at: "2026-12-03"   # r036 锚点' in out


class TestR036Status:
    def test_no_record(self):
        assert "无减仓记录" in _r036_status(None, None, 800.0)

    def test_window_expired(self):
        out = _r036_status("2026-08-31", 956.95, 800.0)
        assert "护栏已失效" in out

    def test_rearmed_when_price_above_reduce_price(self):
        today = __import__("datetime").date.today().isoformat()
        assert "护栏解除" in _r036_status(today, 700.0, 800.0)

    def test_guard_active_within_window_below_price(self):
        today = __import__("datetime").date.today().isoformat()
        out = _r036_status(today, 900.0, 800.0)
        assert "护栏生效中" in out and "不再重复机械减半" in out

    def test_unparseable_date_does_not_crash(self):
        assert "无法解析" in _r036_status("不是日期", 900.0, 800.0)
