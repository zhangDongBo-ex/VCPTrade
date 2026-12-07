import json
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from vcp.case_review import boundary_cases, case_chart, review_bundle, sensitivity, validate_plan
from vcp.data import load_bars, load_benchmark
from vcp.demo import create_demo
from vcp.diagnostics import analyze
from vcp.strategy import Config


class CaseReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        create_demo(cls.root / "input")
        cls.dates, cls.series = load_bars(cls.root / "input/bars.csv")
        cls.benchmark = load_benchmark(cls.root / "input/benchmark.csv", cls.dates)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_sensitivity_rebuilds_pullback_anchors_and_preserves_config(self):
        cfg = Config()
        before = asdict(cfg)
        rows, signals = sensitivity(self.series, self.benchmark, cfg, [10])
        self.assertEqual(asdict(cfg), before)
        self.assertEqual([(r["threshold"], r["breakout_signals"], r["pullback_signals"]) for r in rows], [(1.5, 2, 1), (10, 0, 0)])
        golden = json.loads((Path(__file__).parent / "fixtures/signals_v040.json").read_text(encoding="utf-8"))
        self.assertEqual([{k: v for k, v in s.items() if k != "threshold"} for s in signals], golden)

    def test_case_volume_uses_only_preceding_twenty_sessions(self):
        cfg = replace(Config(), breakout_volume_ratio=10)
        _, traces, _ = analyze(self.series, self.benchmark, cfg)
        cases = boundary_cases(self.series, traces, cfg)
        self.assertEqual(len(cases), 2)
        # Demo fixture: prior 20 = 5*12m + 10*8m + 5*4.5m; event = 24m.
        expected_mean = (5 * 12_000_000 + 10 * 8_000_000 + 5 * 4_500_000) / 20
        for case in cases:
            self.assertAlmostEqual(case["prior_20_mean_comparable_volume"], expected_mean)
            self.assertAlmostEqual(case["volume_ratio"], 24_000_000 / expected_mean)
            self.assertAlmostEqual(case["volume_shortfall_fraction"], 10 * expected_mean / 24_000_000 - 1)
            bars = self.series[case["symbol"]]
            index = next(i for i, b in enumerate(bars) if b.date == case["date"])
            # Even a huge case-day high must not enter the 35-day resistance.
            self.assertEqual(case["resistance_adjusted"], max(b.high for b in bars[index - 35:index]))

    def test_chart_is_valid_xml_and_has_no_future_observations(self):
        cfg = replace(Config(), breakout_volume_ratio=10)
        _, traces, _ = analyze(self.series, self.benchmark, cfg)
        case = boundary_cases(self.series, traces, cfg)[0]
        bars = self.series[case["symbol"]]
        chart = case_chart(bars, case)
        ET.fromstring(chart)
        index = next(i for i, b in enumerate(bars) if b.date == case["date"])
        self.assertEqual(chart, case_chart(bars[:index + 1], case))
        for b in bars[index + 1:]:
            self.assertNotIn(b.date, chart)

    def test_invalid_threshold_plan_is_rejected(self):
        for thresholds in ([], [True], [0], [-1], [float("nan")], [float("inf")], [1, 1], "1.5"):
            with self.subTest(thresholds=thresholds), self.assertRaises(ValueError):
                validate_plan({"schema": 1, "thresholds": thresholds})

    def test_report_handles_cases_and_empty_cases_with_valid_links(self):
        plan = self.root / "plan.json"
        plan.write_text(json.dumps({"schema": 1, "thresholds": [1.5, 10]}), encoding="utf-8")
        for threshold, expected in ((1.5, 0), (10, 2)):
            out = self.root / f"review-{threshold}"
            with patch("vcp.case_review.read_bundle", return_value=({"provider": "synthetic_test_fixture"}, self.dates, self.series, self.benchmark)):
                result = review_bundle("fixture", out, replace(Config(), breakout_volume_ratio=threshold), plan)
            self.assertEqual(result["boundary_cases"], expected)
            report = (out / "report.html").read_text(encoding="utf-8")
            for href in re.findall(r'href="([^"]+)"', report):
                self.assertTrue((out / href).is_file(), href)
            summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["config"]["breakout_volume_ratio"], threshold)


if __name__ == "__main__":
    unittest.main()
