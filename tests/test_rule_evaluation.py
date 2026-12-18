"""离线军规事前记录与固定期限对照。"""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime

import pytest

from gold_miner.config import settings
from gold_miner.doctrine import ALL_RULES, DoctrineChecker, DoctrineStore
from gold_miner.doctrine.evaluation import (
    add_rule_eval_arguments,
    capture_rule_scan,
    evaluate_rules,
    run_rule_eval,
)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "private_data_dir", tmp_path)
    monkeypatch.setattr(settings, "demo_mode", False)


def _scan(day, *, hour=12, action="add", price=100, fee=0.4, **kwargs):
    proposed = {"action": action, "position_pct": 0.3}
    return capture_rule_scan(
        DoctrineChecker().check(proposed), proposed, price,
        timestamp=datetime(2025, 1, day, hour), sell_fee_pct=fee, **kwargs,
    )


def _history(tmp_path, *rows):
    (tmp_path / "jd_ms_gold_history.csv").write_text(
        "timestamp,close,source\n" + "\n".join(rows) + "\n", encoding="utf-8"
    )


def test_capture_actual_proposal_and_late_check_once(tmp_path):
    checker = DoctrineChecker()
    proposal = {"action": "add", "position_pct": 0.3, "private_notes": "secret"}
    dr = checker.check(proposal, {"has_decision_record": True, "etf_flow_available": True})
    assert checker.apply_doctrine(proposal, dr)["position_pct"] == 0
    dr.violations.append(checker.check_scenario_transmission(proposal, {
        "scenario_transmission_ok": False,
    }))
    record = capture_rule_scan(
        dr, proposal, 100, timestamp=datetime(2025, 1, 1, 9), sell_fee_pct=0.4,
    )
    assert record["position_pct"] == 0.3
    assert "secret" not in (tmp_path / "rule_scans.jsonl").read_text()
    assert "r015" not in record["triggered"] and "r020" not in record["triggered"]
    rows = evaluate_rules()["rules"]
    assert set(rows) == {r.id for r in ALL_RULES if r.enabled} == set(record["checked"])
    assert rows["r001"]["triggered"] == rows["r035"]["triggered"] == 1
    assert rows["r036"]["triggered"] == rows["r037"]["triggered"] == 0
    assert rows["r037"]["unsplit"]["win_rate"] is None


def test_skip_demo_disabled_and_missing_review(tmp_path, monkeypatch):
    assert _scan(1, demo=True) is None
    assert capture_rule_scan(None, {}, None, sell_fee_pct=None) is None
    monkeypatch.setattr(settings, "demo_mode", True)
    assert _scan(1) is None
    assert not (tmp_path / "rule_scans.jsonl").exists()
    monkeypatch.setattr(settings, "demo_mode", False)
    store = DoctrineStore(tmp_path)
    store.save_state({"r001": False})
    record = _scan(2)
    assert "r001" not in record["checked"] and "r001" not in record["triggered"]
    assert "r001" not in evaluate_rules()["rules"]
    store.save_state({})
    assert evaluate_rules()["rules"]["r001"]["checked"] == 0


def test_fixed_days_net_cost_purge_and_out_of_sample(tmp_path):
    for day in (1, 3, 5, 6, 7):
        _scan(day)
    _history(tmp_path, "2025-01-03,110,jd", "2025-01-05,101,jd",
             "2025-01-07,100.2,jd", "2025-01-08,90,jd", "2025-01-09,1000,jd")
    row = evaluate_rules(
        horizon=2, as_of=date(2025, 1, 8), oos_from=date(2025, 1, 5), min_samples=2,
    )["rules"]["r001"]
    assert row["triggered"] == 5
    assert row["purged"] == row["pending"] == 1
    assert row["in_sample"]["n"] == 1 and not row["in_sample"]["sufficient"]
    assert row["in_sample"]["mean_edge_pct"] == pytest.approx(-9.56)
    assert row["oos"]["n"] == 2 and row["oos"]["sufficient"]
    assert row["oos"]["win_rate"] == 1
    assert row["oos"]["mean_edge_pct"] == pytest.approx((0.2008 + 10.36) / 2)
    assert row["samples"][1]["status"] == "purged"
    assert row["samples"][1]["exit"] is None
    assert row["samples"][-1]["exit"] is None


def test_no_price_substitution_or_invented_actions(tmp_path):
    _scan(1)
    _scan(2, price=float("nan"))
    _scan(3, fee=None)
    _scan(4, action="stand_aside")
    _scan(5)
    _scan(6)
    _history(tmp_path, "2025-01-01,100,jd", "2025-01-02,110,sge", "2025-01-03,90,jd",
             "2025-01-04,110,jd", "2025-01-05,99,jd", "2025-01-06,0,jd",
             "2025-01-07,100,jd", "2025-01-07,101,jd")
    row = evaluate_rules(horizon=1)["rules"]["r030"]
    assert row["triggered"] == 6
    assert row["missing_price"] == 4
    assert row["missing_fee"] == row["no_action"] == 1
    assert row["scored"] == 0 and row["unsplit"]["mean_edge_pct"] is None


def test_sell_exemption_and_status_rules(tmp_path):
    sell = _scan(1, action="reduce")
    assert "r001" not in sell["checked"]
    assert {"r015", "r020", "r032"} <= sell["triggered"].keys()
    proposed = {"action": "hold", "position_pct": 0}
    dr = DoctrineChecker().check(proposed, {
        "same_wave_reduced": True, "has_position": True, "data_event_recent_48h": True,
        "data_landed_mild": True, "near_range_high": True, "smart_money_outflow": True,
        "in_profit": True,
    })
    capture_rule_scan(dr, proposed, 100, timestamp=datetime(2025, 1, 2),
                      sell_fee_pct=0.4, r037_action="add")
    _history(tmp_path, "2025-01-02,90,jd", "2025-01-03,110,jd")
    rows = evaluate_rules(horizon=1)["rules"]
    assert rows["r032"]["unsplit"]["mean_edge_pct"] == pytest.approx(-9.6)
    assert rows["r034"]["unsplit"]["mean_edge_pct"] == pytest.approx(-10.4)
    assert rows["r036"]["unsplit"]["mean_edge_pct"] == pytest.approx(10.4)
    assert rows["r037"]["unsplit"]["mean_edge_pct"] == pytest.approx(9.56)


@pytest.mark.parametrize("action", ["hold", "stand_aside", "reduce", "reduce_half", "reduce_quarter", "sell"])
def test_r034_always_compares_active_reduction_to_holding(tmp_path, action):
    proposed = {"action": action, "position_pct": 0.3}
    dr = DoctrineChecker().check(proposed, {
        "has_position": True, "data_event_recent_48h": True, "data_landed_mild": True,
        "near_range_high": True, "smart_money_outflow": True, "in_profit": True,
    })
    for day in (1, 2):
        capture_rule_scan(dr, proposed, 100, timestamp=datetime(2025, 1, day), sell_fee_pct=0.4)
    _history(tmp_path, "2025-01-02,90,jd", "2025-01-03,110,jd")
    row = evaluate_rules(horizon=1)["rules"]["r034"]
    assert [e["edge_pct"] for e in row["samples"]] == pytest.approx([9.6, -10.4])


def test_first_valid_trigger_per_rule_per_shanghai_day(tmp_path):
    _scan(1, hour=16, price=120)
    _scan(1, hour=8, price=None)
    _scan(1, hour=9, fee=None)
    _scan(1, hour=10, action="stand_aside")
    _scan(1, hour=11, action="reduce", price=105)
    _scan(1, hour=12, price=100)
    _history(tmp_path, "2025-01-02,110,jd")
    report = evaluate_rules(horizon=1, min_samples=2)
    assert report["scans"] == 6
    rows = report["rules"]
    assert rows["r030"]["samples"][0]["entry"] == 105
    row = rows["r001"]
    assert row["raw_triggered"] > row["triggered"] == row["effective_days"] == 1
    assert row["scored"] == row["unsplit"]["n"] == row["unsplit"]["effective_days"] == 1
    assert not row["unsplit"]["sufficient"]
    assert row["unsplit"]["mean_edge_pct"] == pytest.approx(-9.56)


def test_last_valid_bank_scan_only_on_target_day(tmp_path):
    _scan(1)
    _scan(2, hour=18, price=90, fee=None)
    _scan(2, hour=9, price=110)
    _scan(2, hour=20, price=None)
    _scan(3, price=120)
    _scan(5, price=150)
    _history(tmp_path, "2025-01-02,800,sge_proxy", "2025-01-03,99,jd")
    row = evaluate_rules(horizon=1, as_of=date(2025, 1, 4))["rules"]["r001"]
    assert [(e["exit"], e["exit_source"]) for e in row["samples"]] == [
        (90, "bank_scan"), (99, "jd"), (None, None),
    ]
    assert row["samples"][1]["entry"] == 110
    first = evaluate_rules(horizon=1, as_of=date(2025, 1, 1))["rules"]["r001"]["samples"][0]
    assert first["status"] == "pending" and first["exit"] is None


def test_bank_fallback_respects_source_and_shanghai_midnight(tmp_path):
    _scan(1)
    # 旧版日志未标来源，上海 2 日 23:59 的有效报价可用，次日零点不可用。
    with (tmp_path / "rule_scans.jsonl").open("a", encoding="utf-8") as stream:
        for at, price, extra in [
            ("15:59:00", 95, {}),
            ("15:59:30", 800, {"price_source": "sge_proxy"}),
            ("16:00:00", 105, {"price_source": "bank"}),
        ]:
            stream.write(json.dumps({
                "timestamp": f"2025-01-02T{at}+00:00", "price": price,
                "checked": [], "triggered": {}, **extra,
            }) + "\n")
    report = evaluate_rules(horizon=1, as_of=date(2025, 1, 2))
    assert report["scans"] == 3
    assert report["rules"]["r001"]["samples"][0]["exit"] == 95


@pytest.mark.parametrize("prices", [(90, 110), (110, 90)])
def test_conflicting_prices_cannot_be_resolved_by_file_order_or_fallback(tmp_path, prices):
    _scan(1)
    _scan(2)
    _scan(3, hour=9)
    for price in prices:
        _scan(3, hour=18, price=price)
    _history(tmp_path, *(f"2025-01-02,{price},jd" for price in prices))
    row = evaluate_rules(horizon=1, as_of=date(2025, 1, 3))["rules"]["r001"]
    assert row["missing_price"] == 2 and row["scored"] == 0
    assert all(e["exit"] is None for e in row["samples"])


def test_cli_timezone_replay_and_broken_line(tmp_path, capsys):
    proposal = {"action": "add", "position_pct": 0.3}
    for _ in range(2):
        capture_rule_scan(
            DoctrineChecker().check(proposal), proposal, 100, sell_fee_pct=0,
            timestamp=datetime.fromisoformat("2025-01-01T17:00:00+00:00"),
        )
    with (tmp_path / "rule_scans.jsonl").open("a") as stream:
        stream.write("{bad\n")
    _history(tmp_path, "2025-01-03,99,jd")
    parser = argparse.ArgumentParser()
    parser.add_argument("--horizon", type=int)
    add_rule_eval_arguments(parser)
    args = parser.parse_args(["--horizon", "1", "--as-of", "2025-01-03", "--oos-from", "2025-01-02"])
    report = run_rule_eval(args)
    assert report["duplicates"] == report["invalid"] == report["scans"] == 1
    row = report["rules"]["r001"]
    assert row["samples"][0]["target"] == "2025-01-03"
    assert row["oos"]["mean_edge_pct"] == pytest.approx(1)
    output = capsys.readouterr().out
    assert "样本外 1 样本不足" in output and "r037" in output
    assert "有效日" in output and "主动减仓" in output


def test_invalid_parameters():
    with pytest.raises(ValueError):
        _scan(1, fee=100)
    with pytest.raises(ValueError):
        evaluate_rules(horizon=0)
    with pytest.raises(ValueError):
        evaluate_rules(as_of=date.max)
