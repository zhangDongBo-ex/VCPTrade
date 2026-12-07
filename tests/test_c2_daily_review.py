import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from experiments.c2_daily_review import render_report, run_review, snapshot, truncate_series
from experiments.c2_volume_basis import VolumeBasisBar
from test_candidate import fixture
from vcp.strategy import Config


class C2DailyReviewTests(unittest.TestCase):
    def setUp(self):
        bars, self.benchmark = fixture()
        self.bars = [VolumeBasisBar(b, 1) for b in bars]
        self.symbol = bars[0].symbol
        self.series = {self.symbol: self.bars}

    def test_breakout_and_pullback_are_separate_positive_states(self):
        for index, strategy in ((255, "breakout"), (258, "pullback")):
            rows, details, signals, stages = snapshot(self.series, self.benchmark, Config(), self.bars[index].date)
            self.assertEqual(rows[0]["state"], strategy)
            self.assertEqual([s["strategy"] for s in signals], [strategy])
            self.assertEqual(stages[-1]["passed"], int(strategy == "breakout"))
            self.assertEqual(details[0]["trace"]["pullback_candidate"], strategy == "pullback")

    def test_full_snapshot_matches_truncated_input_with_future_changed(self):
        as_of = self.bars[255].date
        expected = snapshot(self.series, self.benchmark, Config(), as_of)
        prefix = {self.symbol: self.bars[:256]}
        self.assertEqual(snapshot(prefix, self.benchmark, Config(), as_of), expected)
        altered = {self.symbol: self.bars[:256] + [VolumeBasisBar(replace(b.source, close=999, volume=1), 3) for b in self.bars[256:]]}
        self.assertEqual(snapshot(altered, self.benchmark, Config(), as_of), expected)

    def test_observation_day_is_excluded_from_shape_window(self):
        as_of = self.bars[255].date
        original = snapshot(self.series, self.benchmark, Config(), as_of)
        changed = list(self.bars[:256])
        changed[-1] = VolumeBasisBar(replace(changed[-1].source, close=40, high=41, volume=900_000_000), 1)
        actual = snapshot({self.symbol: changed}, self.benchmark, Config(), as_of)
        self.assertEqual(actual[1][0]["trace"]["metrics"], original[1][0]["trace"]["metrics"])
        self.assertEqual(actual[0][0]["shape_end"], self.bars[254].date)
        self.assertEqual(actual[0][0]["shape_start"], self.bars[220].date)
        self.assertTrue(all(d["confirmed_on"] < as_of for d in actual[1][0]["trace"]["metrics"]["declines"]))

    def test_invalid_date_missing_symbol_day_and_short_history_rejected(self):
        for day in ("2099-01-01", "2024-01-06", self.bars[219].date):
            with self.assertRaises(ValueError):
                truncate_series(self.series, self.benchmark, day)
        with self.assertRaises(ValueError):
            truncate_series({self.symbol: self.bars[:-1]}, self.benchmark, self.bars[-1].date)
        with self.assertRaises(ValueError):
            truncate_series({}, self.benchmark, self.bars[-1].date)

    def test_ineligible_symbol_is_retained_and_funnel_reconciles(self):
        extra = [VolumeBasisBar(replace(b.source, symbol="000001.SZ", is_st=True), 1) for b in self.bars]
        series = {**self.series, "000001.SZ": extra}
        rows, _, signals, stages = snapshot(series, self.benchmark, Config(), self.bars[255].date)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["state"], "ineligible")
        self.assertEqual(len(signals), 1)
        self.assertEqual(sum(s["first_rejected"] for s in stages) + stages[-1]["passed"], 2)

    def test_report_distinguishes_historical_date_and_signal_price_scale(self):
        as_of = self.bars[255].date
        parts = snapshot(self.series, self.benchmark, Config(), as_of)
        page = render_report(*parts, self.series, as_of, self.bars[-1].date)
        self.assertIn(f"观察日 <b>{as_of}</b>", page)
        self.assertIn("不是实时行情", page)
        self.assertIn("不提供委托价格", page)
        self.assertIn('data-state="breakout"', page)
        self.assertIn('id="600000.SH"', page)

    def test_failed_rebuild_invalidates_previous_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "report.html").write_text("previous success", encoding="utf-8")
            with patch("experiments.c2_daily_review.read_lock", side_effect=ValueError("fixture")):
                with self.assertRaises(ValueError):
                    run_review(SimpleNamespace(out=directory, lock="missing"))
            self.assertNotIn("previous success", (root / "report.html").read_text(encoding="utf-8"))
            self.assertEqual(json.loads((root / "provenance.json").read_text(encoding="utf-8"))["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
