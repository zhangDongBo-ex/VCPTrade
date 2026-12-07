import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from experiments.c2_changes import build_update_comparison, compare_days, diff_snapshots, render_changes
from experiments.c2_daily_review import snapshot
from experiments.c2_volume_basis import VolumeBasisBar
from test_candidate import fixture
from vcp.baostock_source import atomic_json
from vcp.strategy import Config


class C2ChangesTests(unittest.TestCase):
    def setUp(self):
        bars, self.benchmark = fixture()
        self.bars = [VolumeBasisBar(b, 1) for b in bars]
        self.series = {bars[0].symbol: self.bars}

    def day(self, index):
        day = self.bars[index].date
        _, details, signals, _ = snapshot(self.series, self.benchmark, Config(), day)
        return {"as_of": day, "stocks": details, "signals": signals}

    def test_breakout_to_pullback_compares_daily_event_presence(self):
        rows, _, signals, counts = diff_snapshots(self.day(255), self.day(258))
        self.assertEqual(rows[0]["before_signal"], "突破")
        self.assertEqual(rows[0]["after_signal"], "回踩")
        self.assertEqual({r["strategy"]: r["occurrence"] for r in signals}, {"breakout": "only_before", "pullback": "only_after"})
        self.assertEqual(counts["signals_only_before"], 1)
        self.assertEqual(counts["signals_only_after"], 1)
        self.assertEqual(signals[0]["before_date"], self.bars[255].date)
        self.assertEqual(signals[0]["after_date"], self.bars[258].date)

    def test_no_signal_days_still_expose_condition_flips(self):
        before, after = self.day(253), self.day(254)
        after["stocks"][0]["trace"]["checks"]["volume_dry"] = not before["stocks"][0]["trace"]["checks"]["volume_dry"]
        _, conditions, signals, counts = diff_snapshots(before, after)
        self.assertEqual(signals, [])
        self.assertTrue(any(c["condition"] == "volume_dry" for c in conditions))
        self.assertEqual(counts["condition_or_state_changed"], 1)

    def test_pullback_conditions_not_falsely_compared_outside_candidate_state(self):
        rows, conditions, _, _ = diff_snapshots(self.day(255), self.day(258))
        self.assertIn("进入可评估", rows[0]["pullback_context"])
        self.assertFalse(any(c["path"] == "pullback" for c in conditions))
        _, conditions, _, _ = diff_snapshots(self.day(257), self.day(258))
        self.assertTrue(any(c["path"] == "pullback" for c in conditions))

    def test_consecutive_presence_does_not_create_false_new_or_removed_signal(self):
        before = self.day(255)
        after = copy.deepcopy(before)
        day = self.bars[256].date
        after["as_of"] = day
        after["stocks"][0]["row"]["date"] = day
        after["stocks"][0]["trace"]["date"] = day
        after["signals"][0]["date"] = day
        _, _, signals, counts = diff_snapshots(before, after)
        self.assertEqual(signals[0]["occurrence"], "both")
        self.assertEqual(counts["signals_both_days"], 1)
        self.assertEqual(counts["signals_only_after"], 0)
        self.assertEqual(counts["signals_only_before"], 0)

    def test_invalid_dates_duplicate_symbols_missing_signals_or_checks_rejected(self):
        before, after = self.day(255), self.day(258)
        for first, second in ((after, before), (before, before)):
            with self.assertRaisesRegex(ValueError, "前日早于后日"):
                diff_snapshots(first, second)
        for change in ("duplicate", "missing_signal", "missing_stock", "missing_check", "wrong_date"):
            broken = copy.deepcopy(after)
            if change == "duplicate":
                broken["stocks"].append(broken["stocks"][0])
            elif change == "missing_signal":
                broken["signals"] = []
            elif change == "missing_stock":
                broken["stocks"] = []
            elif change == "missing_check":
                del broken["stocks"][0]["trace"]["checks"]["volume_dry"]
            else:
                broken["stocks"][0]["row"]["date"] = before["as_of"]
            with self.assertRaises(ValueError):
                diff_snapshots(before, broken)

    def test_nonadjacent_dates_are_explicitly_endpoint_comparison(self):
        before, after = self.day(255), self.day(258)
        rows, conditions, signals, counts = diff_snapshots(before, after)
        page = render_changes(before["as_of"], after["as_of"], 3, rows, conditions, signals, counts)
        self.assertIn("相隔 3 个输入交易日", page)
        self.assertIn("不统计中间日期", page)
        self.assertIn("不代表卖出", page)

    def test_different_input_snapshots_block_comparison_and_clear_old_report(self):
        before, after = self.day(255), self.day(258)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "report.html").write_text("previous success", encoding="utf-8")
            args = SimpleNamespace(out=directory, bundle="fixture", actions="fixture", lock="fixture", supplements="fixture", evidence="fixture", before=before["as_of"], after=after["as_of"])
            def review(params):
                out = Path(params.out)
                out.mkdir()
                is_before = params.as_of == before["as_of"]
                atomic_json(out / "snapshot.json", before if is_before else after)
                provenance = {k: "same" for k in ("bundle_sha256", "c1_lock_sha256", "supplements_sha256", "evidence_sha256", "source_sha256", "config", "symbols")}
                provenance.update(actions_sha256="first" if is_before else "second", as_of=params.as_of, status="historical_observation_complete")
                atomic_json(out / "provenance.json", provenance)
            dates = [b.date for b in self.bars]
            with patch("experiments.c2_changes.read_bundle", return_value=({}, dates, {}, {})), patch("experiments.c2_changes.run_review", side_effect=review):
                with self.assertRaisesRegex(ValueError, "输入、规则、代码或样本不同"):
                    compare_days(args)
            self.assertNotIn("previous success", (root / "report.html").read_text(encoding="utf-8"))
            self.assertEqual(json.loads((root / "provenance.json").read_text(encoding="utf-8"))["status"], "blocked")

    def test_update_skips_comparison_when_previous_day_has_insufficient_warmup(self):
        bars = self.bars[:221]
        with patch("experiments.c2_changes.read_bundle", return_value=({}, [b.date for b in bars], {"600000.SH": bars}, {})), patch("experiments.c2_changes.compare_days") as compare:
            result = build_update_comparison(SimpleNamespace(bundle="fixture", after=bars[-1].date))
            self.assertEqual(result["status"], "insufficient_previous_history")
            compare.assert_not_called()


if __name__ == "__main__":
    unittest.main()
