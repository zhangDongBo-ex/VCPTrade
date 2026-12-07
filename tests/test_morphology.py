import json
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from vcp.data import Bar, load_bars, load_benchmark
from vcp.demo import create_demo
from vcp.morphology import audit_bundle, audit_history, completed_declines, confirmed_pivots, contracts, swing_chart
from vcp.strategy import Config, setup


def bars_for(prices):
    return [Bar((date(2024, 1, 1) + timedelta(days=i)).isoformat(), "600000.SH",
                p, p + .05, p - .05, p, 12_000_000, p * 12_000_000, 1, 300 + i,
                False, False, True, True, p * 1.1, p * .9, 1, 0)
            for i, p in enumerate(prices)]


class MorphologyTests(unittest.TestCase):
    def test_strict_pivot_requires_two_later_sessions(self):
        bars = bars_for([10, 11, 15, 12, 11, 9, 10, 11])
        self.assertEqual(confirmed_pivots(bars[:4]), [])
        points = confirmed_pivots(bars)
        self.assertEqual([(p["kind"], p["index"]) for p in points], [("high", 2), ("low", 5)])
        self.assertEqual(points[0]["confirmed_on"], bars[4].date)
        self.assertEqual(points[1]["confirmed_on"], bars[7].date)
        declines = completed_declines(points)
        self.assertEqual(declines[0]["depth"], .4)
        self.assertEqual(declines[0]["confirmed_on"], bars[7].date)

    def test_raw_confirmation_log_does_not_repaint(self):
        bars = bars_for([10, 11, 15, 12, 11, 9, 10, 11, 14, 12, 10, 9, 10, 11])
        full = confirmed_pivots(bars)
        for n in range(1, len(bars) + 1):
            self.assertEqual(confirmed_pivots(bars[:n]), [p for p in full if p["confirmed_on"] <= bars[n - 1].date])

    def test_ties_and_suspended_confirmation_window_are_excluded(self):
        self.assertEqual(confirmed_pivots(bars_for([10, 11, 15, 15, 11, 10])), [])
        bars = bars_for([10, 11, 15, 12, 11])
        bars[4] = replace(bars[4], suspended=True)
        self.assertEqual(confirmed_pivots(bars), [])

    def test_same_type_pivots_keep_more_extreme_in_snapshot(self):
        points = [{"kind": kind, "price": p, "date": str(i), "confirmed_on": str(i + 2)}
                  for i, (kind, p) in enumerate((("high", 12), ("high", 15), ("low", 11), ("low", 10), ("low", 11)))]
        declines = completed_declines(points)
        self.assertEqual(len(declines), 1)
        self.assertEqual((declines[0]["high_price"], declines[0]["low_price"]), (15, 10))
        self.assertAlmostEqual(declines[0]["depth"], 1 / 3)

    def test_monotonic_rise_can_pass_original_setup_without_a_drawdown(self):
        bars = bars_for([10 + i * .1 for i in range(35)])
        bars = [replace(b, volume=12_000_000 if i < 20 else 8_000_000 if i < 30 else 4_000_000)
                for i, b in enumerate(bars)]
        self.assertIsNotNone(setup(bars, Config()))
        audit = audit_history(bars, .8)
        self.assertTrue(contracts(audit["fixed_widths"], .8))
        self.assertEqual(audit["completed_declines"], 0)
        self.assertIsNone(audit["swing_contracts"])
        self.assertEqual(audit["phase_high_before_low"], [False, False, False])
        self.assertFalse(audit["equal_5_contracts"])
        self.assertFalse(audit["equal_10_contracts"])

    def test_short_and_flat_windows_are_not_positive_evidence(self):
        with self.assertRaises(ValueError):
            audit_history(bars_for([10] * 34), .8)
        audit = audit_history(bars_for([10] * 35), .8)
        self.assertEqual(audit["swing_status"], "insufficient")
        self.assertFalse(audit["equal_5_contracts"])
        self.assertFalse(contracts([0, 0, 0], .8))

    def test_bundle_audit_exports_consistent_population_and_confirmation_times(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            create_demo(root / "input")
            dates, series = load_bars(root / "input/bars.csv")
            benchmark = load_benchmark(root / "input/benchmark.csv", dates)
            plan = Path(__file__).parents[1] / "reference_data/morphology_audit_v1.json"
            for threshold, expected_cases in ((1.5, 0), (10, 2)):
                out = root / str(threshold)
                with patch("vcp.morphology.read_bundle", return_value=({"provider": "synthetic"}, dates, series, benchmark)):
                    audit_bundle("fixture", out, replace(Config(), breakout_volume_ratio=threshold), plan)
                summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
                counts = summary["counts"]
                self.assertEqual(sum(counts[k] for k in ("swing_contracts", "swing_does_not_contract", "swing_insufficient")), counts["fixed_setup_stock_days"])
                self.assertEqual(len(summary["cases"]), expected_cases)
                for case in summary["cases"]:
                    self.assertLess(case["as_of"], case["date"])
                    self.assertTrue(all(p["confirmed_on"] <= case["as_of"] for p in case["pivots"]))
                    history = [b for b in series[case["symbol"]] if b.date < case["date"]]
                    chart = swing_chart(history, case)
                    ET.fromstring(chart)
                    self.assertNotIn(case["date"], chart)
                for href in re.findall(r'href="([^"]+)"', (out / "report.html").read_text(encoding="utf-8")):
                    self.assertTrue((out / href).is_file())
                for chart in (out / "charts").glob("*.svg"):
                    ET.fromstring(chart.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
