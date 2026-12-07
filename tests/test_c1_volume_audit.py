import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from experiments.c1_volume_audit import inspect_phase, run_audit, summarize_events, volume_chart, volume_metrics
from test_candidate import fixture
from vcp.candidate import candidate_shape
from vcp.strategy import Config, generate_signals


class C1VolumeAuditTests(unittest.TestCase):
    def setUp(self):
        self.bars, self.benchmark = fixture()
        traces = []
        generate_signals({"600000.SH": self.bars}, self.benchmark, Config(), trace=traces.append, shape_evaluator=candidate_shape)
        self.trace = next(r for r in traces if r["date"] == self.bars[255].date)
        self.history = self.bars[:255]

    def test_volume_comparison_uses_daily_means_and_excludes_signal_day(self):
        row, waves = volume_metrics(self.history, self.trace, Config())
        self.assertAlmostEqual(row["fixed_comparable_ratio"], 1 / 3)
        self.assertAlmostEqual(row["wave_comparable_ratio"], 8 / 12)
        self.assertEqual([w["sessions"] for w in waves], [5, 5, 4])
        self.assertTrue(row["other_breakout_checks_pass"])
        self.assertTrue(row["wave_shadow_breakout"])
        self.assertEqual(row["last5_overlap_last_wave_sessions"], 0)
        with self.assertRaisesRegex(ValueError, "观察日前"):
            volume_metrics(self.bars[:256], self.trace, Config())

    def test_common_factor_rescaling_preserves_volume_ratios(self):
        original, _ = volume_metrics(self.history, self.trace, Config())
        scaled, _ = volume_metrics([replace(b, adj_factor=b.adj_factor * 7) for b in self.history], self.trace, Config())
        for key in ("fixed_comparable_ratio", "fixed_raw_ratio", "wave_comparable_ratio", "wave_raw_ratio"):
            self.assertAlmostEqual(original[key], scaled[key])
        self.assertEqual(scaled["factor_relative_span"], 0)

    def test_changing_factors_are_exposed_instead_of_hiding_disagreements(self):
        history = [replace(b, volume=100, adj_factor=1) for b in self.history]
        for i in range(len(history) - 5, len(history)):
            history[i] = replace(history[i], volume=80, adj_factor=2)
        trace = {**self.trace, "checks": {**self.trace["checks"], "volume_dry": True}}
        row, _ = volume_metrics(history, trace, Config())
        self.assertEqual(row["fixed_raw_ratio"], .8)
        self.assertEqual(row["fixed_comparable_ratio"], .4)
        self.assertFalse(row["raw_fixed_dry_pass"])
        self.assertTrue(row["fixed_dry_pass"])
        self.assertEqual(row["factor_relative_span"], 1)

    def test_event_grouping_does_not_count_repeated_observations_as_new_patterns(self):
        row, _ = volume_metrics(self.history, self.trace, Config())
        rows = [row, {**row, "date": self.bars[256].date}, {**row, "event_key": row["event_key"] + "different"}]
        groups = summarize_events(rows)
        self.assertEqual(len(groups), 2)
        self.assertEqual(sorted(g["observed_stock_days"] for g in groups), [1, 2])

    def test_removing_dry_filter_does_not_bypass_price_breakout(self):
        trace = {**self.trace, "checks": {**self.trace["checks"], "breakout_price": False}}
        row, _ = volume_metrics(self.history, trace, Config())
        self.assertFalse(row["other_breakout_checks_pass"])
        self.assertFalse(row["wave_shadow_breakout"])

    def test_chart_is_valid_and_ends_before_observation(self):
        row, waves = volume_metrics(self.history, self.trace, Config())
        svg = volume_chart(self.history, row, waves)
        ET.fromstring(svg)
        self.assertNotIn(self.trace["date"], svg)

    def test_empty_population_still_produces_report(self):
        with tempfile.TemporaryDirectory() as directory:
            empty = {"counts": {"price_shape_stock_days": 0, "distinct_pivot_groups": 0, "fixed_dry_days": 0,
                                "wave_dry_days": 0, "without_dry_breakout_days": 0,
                                "raw_vs_comparable_fixed_pass_disagreements": 0}, "events": []}
            with patch("experiments.c1_volume_audit.read_lock", return_value=({"config": {}}, "fixture")), \
                 patch("experiments.c1_volume_audit.read_bundle", return_value=({}, [], {}, {})), \
                 patch("experiments.c1_volume_audit.inspect_phase", side_effect=[({**empty, "phase": phase}, [], [], {}) for phase in ("development", "validation")]):
                run_audit("dev", "validation", "lock", directory)
            self.assertTrue((Path(directory) / "report.html").is_file())
            self.assertEqual((Path(directory) / "event_groups.csv").read_text(encoding="utf-8-sig").strip(), "phase,event_key")


if __name__ == "__main__":
    unittest.main()
