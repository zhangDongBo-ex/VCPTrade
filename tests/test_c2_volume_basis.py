import copy
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from experiments.c2_volume_basis import VolumeBasisBar, build_volume_basis, load_actions, merge_identical_events, run_comparison
from test_candidate import fixture
from vcp.baostock_source import digest
from vcp.data import Bar
from vcp.strategy import Config, generate_signals
from vcp.candidate import candidate_shape, REASON


def equity_fixture(cash=1, multiplier=1, reference_cash=None):
    ref_cash = cash if reference_cash is None else reference_cash
    after = (10 - ref_cash) / multiplier
    factor = 10 / after
    dates = ["2024-01-02", "2024-01-03", "2024-01-04"]
    bars = [Bar(d, "600000.SH", p, p, p, p, 100 * (multiplier if i else 1), 1000,
                factor if i else 1, 300 + i, False, False, True, True, p * 1.1, p * .9, 1, 0)
            for i, (d, p) in enumerate(zip(dates, [10, after, after]))]
    record = {"code": "sh.600000", "dividOperateDate": dates[1], "dividPlanDate": "2023-12-20",
              "dividRegistDate": dates[0], "dividPayDate": dates[1], "dividCashPsBeforeTax": str(cash),
              "dividStocksPs": str(multiplier - 1), "dividReserveToStockPs": "0",
              "dividStockMarketDate": dates[1] if multiplier != 1 else ""}
    data = {"symbols": ["600000.SH"], "stocks": {"600000.SH": {"raw": [{"date": b.date, "preclose": str(b.close)} for b in bars]}}}
    source = {"stocks": {"600000.SH": {"dividends": [record], "factors": [{"code": "sh.600000", "dividOperateDate": dates[1], "backAdjustFactor": str(factor)}]}}}
    return data, {"600000.SH": bars}, source, {"schema": 1, "records": [], "reference_cash_adjustments": []}, {"schema": 1, "records": []}


class C2VolumeBasisTests(unittest.TestCase):
    def test_cash_dividend_changes_price_factor_but_not_share_volume(self):
        data, series, source, supplements, evidence = equity_fixture()
        adapted, events, daily = build_volume_basis(data, series, source, supplements, evidence)
        self.assertEqual([b.share_factor for b in adapted["600000.SH"]], [1, 1, 1])
        self.assertEqual([r["c2_volume"] for r in daily], [100, 100, 100])
        self.assertAlmostEqual(daily[1]["c1_volume"], 90)
        self.assertEqual(events[0]["cash"], 1)
        for old, new in zip(series["600000.SH"], adapted["600000.SH"]):
            for field in ("open", "high", "low", "close"):
                self.assertEqual(old.adjusted(field), new.adjusted(field))

    def test_three_for_one_bonus_normalizes_only_share_units(self):
        adapted, events, daily = build_volume_basis(*equity_fixture(cash=0, multiplier=3))
        self.assertEqual([b.share_factor for b in adapted["600000.SH"]], [1, 3, 3])
        self.assertEqual([r["c2_volume"] for r in daily], [100, 100, 100])
        self.assertEqual(events[0]["multiplier"], 3)

    def test_reference_cash_does_not_replace_cash_entitlement(self):
        args = list(equity_fixture(cash=1, reference_cash=.9))
        with self.assertRaisesRegex(ValueError, "前收盘参考价"):
            build_volume_basis(*args)
        args[3]["reference_cash_adjustments"].append({"symbol": "600000.SH", "ex_date": "2024-01-03", "reference_cash": ".9",
                                                    "announcement_date": "2023-12-20", "source_url": "https://example.com/fixture"})
        _, events, _ = build_volume_basis(*args)
        self.assertEqual((events[0]["cash"], events[0]["reference_cash"]), (1, .9))

    def test_unexplained_price_factor_or_delayed_listing_blocks(self):
        args = list(equity_fixture())
        args[2]["stocks"]["600000.SH"]["dividends"] = []
        with self.assertRaisesRegex(ValueError, "缺失权益解释"):
            build_volume_basis(*args)
        args = list(equity_fixture(cash=0, multiplier=3))
        args[2]["stocks"]["600000.SH"]["dividends"][0]["dividStockMarketDate"] = "2024-01-04"
        with self.assertRaisesRegex(ValueError, "上市日"):
            build_volume_basis(*args)

    def test_duplicate_merge_requires_matching_economics_and_keeps_count(self):
        record = equity_fixture()[2]["stocks"]["600000.SH"]["dividends"][0]
        partial = {**record, "dividPlanDate": ""}
        merged = merge_identical_events([partial, record])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["merged_source_rows"], 2)
        self.assertEqual(merged[0]["dividPlanDate"], record["dividPlanDate"])
        self.assertEqual(partial["dividPlanDate"], "")
        with self.assertRaisesRegex(ValueError, "经济字段冲突"):
            merge_identical_events([record, {**record, "dividCashPsBeforeTax": "2"}])

    def test_future_equity_events_do_not_change_past_share_factors(self):
        args = list(equity_fixture(cash=0, multiplier=3))
        full, _, _ = build_volume_basis(*args)
        args[1] = {"600000.SH": args[1]["600000.SH"][:1]}
        prefix, _, _ = build_volume_basis(*args)
        self.assertEqual(prefix["600000.SH"][0].share_factor, full["600000.SH"][0].share_factor)

    def test_without_share_or_cash_changes_adapter_preserves_positive_signals(self):
        bars, benchmark = fixture()
        series = {"600000.SH": bars}
        wrapped = {"600000.SH": [VolumeBasisBar(b, 1) for b in bars]}
        kwargs = {"shape_evaluator": candidate_shape, "breakout_reason": REASON}
        expected = generate_signals(series, benchmark, Config(), **kwargs)
        self.assertEqual(len(expected), 2)
        self.assertEqual(generate_signals(wrapped, benchmark, Config(), **kwargs), expected)

    def test_actions_snapshot_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "actions.json"
            data = equity_fixture()[0]
            payload = {"schema": 1, "bundle_sha256": "wrong", "stocks": {}}
            file.write_text(json.dumps({"sha256": digest(payload), "payload": payload}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "快照"):
                load_actions(file, data)

    def test_failed_rebuild_does_not_leave_successful_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "report.html").write_text("previous success", encoding="utf-8")
            args = SimpleNamespace(out=directory, lock="missing")
            with patch("experiments.c2_volume_basis.read_lock", side_effect=ValueError("fixture failure")):
                with self.assertRaisesRegex(ValueError, "fixture failure"):
                    run_comparison(args)
            self.assertNotIn("previous success", (root / "report.html").read_text(encoding="utf-8"))
            self.assertEqual(json.loads((root / "provenance.json").read_text(encoding="utf-8"))["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
