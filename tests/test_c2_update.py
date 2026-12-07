import json
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from experiments.c2_update import coverage_diagnostic, publish, run_update, validate_coverage
from experiments.c2_readiness import DataNotReady
from experiments.c2_rule_lock import read_c2_lock
from vcp.baostock_source import atomic_json, digest


ROOT = Path(__file__).resolve().parents[1]


class C2UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bundle = self.root / "bundle.json"
        self.actions = self.root / "actions.json"
        self.bundle.write_text('{"fixture": "prices"}', encoding="utf-8")
        self.actions.write_text('{"fixture": "actions"}', encoding="utf-8")
        self.args = SimpleNamespace(end="2026-12-04", out=str(self.root / "updates"),
                                    lock=str(ROOT / "reference_data/candidate_c1_lock.json"),
                                    supplements=str(ROOT / "reference_data/c2_action_supplements.json"),
                                    evidence=str(ROOT / "reference_data/c2_volume_evidence.json"),
                                    offline_bundle=str(self.bundle), offline_actions=str(self.actions))
        self.calls = []
        readiness = patch("experiments.c2_update.check_readiness", return_value={"status": "ready", "requested_end": self.args.end})
        self.readiness = readiness.start()
        self.addCleanup(readiness.stop)
        comparison = patch("experiments.c2_update.build_update_comparison", return_value={"status": "insufficient_previous_history"})
        self.comparison = comparison.start()
        self.addCleanup(comparison.stop)

    def fake_review(self, args):
        self.calls.append("review")
        self.assertTrue(Path(args.bundle).is_file())
        self.assertTrue(Path(args.actions).is_file())
        self.assertNotEqual(Path(args.bundle), self.bundle)
        out = Path(args.out)
        out.mkdir()
        (out / "report.html").write_text("fixture report", encoding="utf-8")
        (out / "snapshot.json").write_text('{"fixture":"snapshot"}', encoding="utf-8")
        atomic_json(out / "provenance.json", {"status": "historical_observation_complete", "actions_sha256": "fixture-actions"})
        return {"as_of": args.as_of, "counts": {"ineligible": 20}}

    def run_fixture(self):
        with patch("experiments.c2_update.validate_coverage", return_value="fixture-bundle"), patch("experiments.c2_update.run_review", side_effect=self.fake_review):
            return run_update(self.args)

    def state(self):
        return json.loads((Path(self.args.out) / "state.json").read_text(encoding="utf-8"))

    def test_offline_success_has_copied_inputs_and_never_downloads(self):
        with patch("experiments.c2_update.download") as prices, patch("experiments.c2_update.download_actions") as actions:
            result = self.run_fixture()
            prices.assert_not_called()
            actions.assert_not_called()
            self.readiness.assert_not_called()
        state = self.state()
        self.assertEqual(state["last_success"]["end"], self.args.end)
        self.assertEqual(state["latest_attempt"]["status"], "complete")
        self.assertEqual(result["mode"], "offline")
        self.assertEqual(state["last_success"]["c2_experiment_name"], "C2-20261207-v1")
        self.assertEqual(state["last_success"]["observation_period"]["kind"], "historical_replay")
        run = Path(result["report"]).parent.parent
        self.assertEqual((run / "prices/bundle.json").read_bytes(), self.bundle.read_bytes())
        self.assertTrue((run / "references/c1_lock.json").exists())
        self.assertTrue((run / "sources/c2_update.py").exists())
        self.assertFalse((Path(self.args.out) / "update.lock").exists())

    def test_failed_new_run_preserves_success_and_old_report(self):
        old = self.run_fixture()
        before = self.state()["last_success"]
        self.args.end = "2026-12-07"
        with patch("experiments.c2_update.validate_coverage", side_effect=ValueError("尚未更新")):
            with self.assertRaisesRegex(ValueError, "尚未更新"):
                run_update(self.args)
        self.assertEqual(self.state()["last_success"], before)
        self.assertEqual(self.state()["latest_attempt"]["stage"], "validate_prices")
        self.assertEqual(self.state()["latest_attempt"]["status"], "failed")
        self.assertEqual(Path(old["report"]).read_text(encoding="utf-8"), "fixture report")
        self.assertIn("本次更新未完成", (Path(self.args.out) / "report.html").read_text(encoding="utf-8"))
        self.assertFalse((Path(self.args.out) / "update.lock").exists())

    def test_replay_older_date_does_not_move_latest_success_backwards(self):
        self.run_fixture()
        before = self.state()["last_success"]
        self.args.end = "2026-12-03"
        self.run_fixture()
        self.assertEqual(self.state()["last_success"], before)
        self.assertEqual(self.state()["latest_attempt"]["end"], "2026-12-03")
        self.assertEqual(len(list((Path(self.args.out) / "runs").iterdir())), 2)

    def test_online_steps_are_sequential_and_inputs_are_fresh(self):
        self.args.offline_bundle = self.args.offline_actions = None
        def prices(symbols, start, end, out):
            self.calls.append("prices")
            self.assertFalse((out / "bundle.json").exists())
            self.assertEqual(len(symbols), 20)
            (out / "bundle.json").write_bytes(self.bundle.read_bytes())
        def coverage(*args):
            self.calls.append("validate")
            return "fixture"
        def actions(bundle, out):
            self.calls.append("actions")
            self.assertEqual(self.calls, ["prices", "validate", "actions"])
            (out / "actions.json").write_bytes(self.actions.read_bytes())
        with patch("experiments.c2_update.download", side_effect=prices), patch("experiments.c2_update.download_actions", side_effect=actions), patch("experiments.c2_update.validate_coverage", side_effect=coverage), patch("experiments.c2_update.run_review", side_effect=self.fake_review):
            self.assertEqual(run_update(self.args)["mode"], "online")
        self.assertEqual(self.calls, ["prices", "validate", "actions", "review"])

    def test_active_lock_is_not_removed_by_second_invocation(self):
        root = Path(self.args.out)
        root.mkdir()
        lock = root / "update.lock"
        lock.write_text("another process", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "已有更新锁"):
            run_update(self.args)
        self.assertEqual(lock.read_text(encoding="utf-8"), "another process")
        self.assertFalse((root / "runs").exists())

    def test_c2_lock_mismatch_blocks_before_network_and_preserves_last_success(self):
        self.run_fixture()
        before = self.state()["last_success"]
        self.args.offline_bundle = self.args.offline_actions = None
        with patch("experiments.c2_update.read_c2_lock", side_effect=ValueError("C2规则漂移")), patch("experiments.c2_update.download") as download:
            with self.assertRaisesRegex(ValueError, "C2规则漂移"):
                run_update(self.args)
            download.assert_not_called()
            self.readiness.assert_not_called()
        self.assertEqual(self.state()["last_success"], before)

    def test_c2_lock_checked_again_before_success_is_published(self):
        self.run_fixture()
        before = self.state()["last_success"]
        good = read_c2_lock(ROOT / "reference_data/candidate_c2_lock.json", self.args.lock, self.args.supplements, self.args.evidence)
        with patch("experiments.c2_update.read_c2_lock", side_effect=[good, ValueError("late C2 drift")]):
            with self.assertRaisesRegex(ValueError, "late C2 drift"):
                self.run_fixture()
        self.assertEqual(self.state()["last_success"], before)

    def test_success_links_comparison_only_if_current_snapshot_matches(self):
        def compare(args):
            out = Path(args.out)
            out.mkdir()
            (out / "report.html").write_text("fixture changes", encoding="utf-8")
            return {"status": "two_date_comparison_complete", "counts": {"state_changed": 0},
                    "after_snapshot_sha256": hashlib.sha256((out.parent / "review/snapshot.json").read_bytes()).hexdigest()}
        self.comparison.side_effect = compare
        self.run_fixture()
        success = self.state()["last_success"]
        self.assertEqual(success["changes_counts"], {"state_changed": 0})
        self.assertTrue((Path(self.args.out) / success["changes"]).exists())
        self.assertIn("与前一交易日的变化", (Path(self.args.out) / "report.html").read_text(encoding="utf-8"))

    def test_comparison_snapshot_mismatch_does_not_publish_new_success(self):
        self.run_fixture()
        before = self.state()["last_success"]
        self.comparison.return_value = {"status": "two_date_comparison_complete", "after_snapshot_sha256": "wrong"}
        with self.assertRaisesRegex(ValueError, "快照与本次主报告不一致"):
            self.run_fixture()
        self.assertEqual(self.state()["last_success"], before)

    def test_waiting_data_preserves_old_report_and_skips_all_bulk_downloads(self):
        self.run_fixture()
        before = self.state()["last_success"]
        self.args.offline_bundle = self.args.offline_actions = None
        self.args.end = "2026-12-07"
        self.readiness.return_value = {"status": "waiting_data", "benchmark_last": "2026-12-04", "missing_dates": ["2026-12-07"]}
        with patch("experiments.c2_update.download") as prices, patch("experiments.c2_update.download_actions") as actions:
            with self.assertRaises(DataNotReady):
                run_update(self.args)
            prices.assert_not_called()
            actions.assert_not_called()
        self.assertEqual(self.state()["last_success"], before)
        self.assertEqual(self.state()["latest_attempt"]["status"], "waiting_data")
        self.assertEqual(self.state()["latest_attempt"]["stage"], "readiness")
        self.assertIn("本次未查询个股", self.state()["latest_attempt"]["issues"][0])
        self.assertFalse((Path(self.args.out) / "update.lock").exists())

    def test_readiness_network_error_is_failure_not_confirmed_provider_lag(self):
        self.args.offline_bundle = self.args.offline_actions = None
        self.readiness.side_effect = ValueError("查询超时")
        with patch("experiments.c2_update.download") as download:
            with self.assertRaisesRegex(ValueError, "查询超时"):
                run_update(self.args)
            download.assert_not_called()
        self.assertEqual(self.state()["latest_attempt"]["status"], "failed")

    def test_nontrading_day_stops_before_bulk_download(self):
        self.args.offline_bundle = self.args.offline_actions = None
        self.readiness.return_value = {"status": "non_trading_day"}
        with patch("experiments.c2_update.download") as download:
            with self.assertRaisesRegex(ValueError, "不是交易日"):
                run_update(self.args)
            download.assert_not_called()

    def test_publication_failure_restores_previous_success(self):
        self.run_fixture()
        before = self.state()["last_success"]
        self.args.end = "2026-12-07"
        def interrupted(root, state):
            if state["latest_attempt"]["status"] == "complete":
                raise OSError("fixture publication failure")
            publish(root, state)
        with patch("experiments.c2_update.publish", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "publication"):
                self.run_fixture()
        self.assertEqual(self.state()["last_success"], before)
        self.assertEqual(self.state()["latest_attempt"]["status"], "failed")

    def test_network_retry_is_bounded_and_reuses_only_this_run_directory(self):
        self.args.offline_bundle = self.args.offline_actions = None
        with patch("experiments.c2_update.download", side_effect=ValueError("timeout")) as download:
            with self.assertRaisesRegex(ValueError, "timeout"):
                run_update(self.args)
        self.assertEqual(download.call_count, 2)
        self.assertEqual(download.call_args_list[0].args[-1], download.call_args_list[1].args[-1])
        self.assertEqual(self.state()["latest_attempt"]["prices_attempts"], 2)
        self.assertEqual(len(self.state()["latest_attempt"]["download_failures"]), 2)

    def test_cache_resume_rejects_traversal_and_different_request(self):
        self.args.offline_bundle = self.args.offline_actions = None
        self.args.cache_from_run = "../outside"
        with patch("experiments.c2_update.download") as download:
            with self.assertRaisesRegex(ValueError, "运行标识"):
                run_update(self.args)
            download.assert_not_called()
        record = self.state()["latest_attempt"]
        self.args.cache_from_run = record["run_id"]
        self.args.end = "2026-12-03"
        with self.assertRaisesRegex(ValueError, "续跑缓存必须"):
            run_update(self.args)

    def test_invalid_preflight_does_not_start_download(self):
        with patch("experiments.c2_update.download") as download:
            self.args.offline_actions = None
            with self.assertRaisesRegex(ValueError, "同时指定"):
                run_update(self.args)
            self.args.end = "2999-12-31"
            with self.assertRaisesRegex(ValueError, "当前日期"):
                run_update(self.args)
            download.assert_not_called()

    def test_coverage_diagnostic_exposes_shared_missing_day_and_checks_digest(self):
        data = {"schema": 1, "start": "2026-12-04", "end": "2026-12-07",
                "calendar": [{"calendar_date": d, "is_trading_day": "1"} for d in ("2026-12-04", "2026-12-07")],
                "benchmark": [{"date": "2026-12-04"}],
                "stocks": {"600000.SH": {"raw": [{"date": "2026-12-04"}], "adjusted": [{"date": "2026-12-04"}]}}}
        atomic_json(self.bundle, {"sha256": digest(data), "payload": data})
        diagnostic = coverage_diagnostic(self.bundle)
        self.assertEqual(diagnostic["benchmark_last"], "2026-12-04")
        self.assertEqual(diagnostic["benchmark_missing_dates"], ["2026-12-07"])
        self.assertEqual(diagnostic["stocks"][0]["raw_missing_dates"], ["2026-12-07"])
        atomic_json(self.bundle, {"sha256": "bad", "payload": data})
        with self.assertRaisesRegex(ValueError, "摘要"):
            coverage_diagnostic(self.bundle)

    def test_cache_resume_rejects_data_coverage_failure_even_same_day(self):
        self.args.offline_bundle = self.args.offline_actions = None
        def prices(symbols, start, end, out):
            (out / "bundle.json").write_bytes(self.bundle.read_bytes())
        with patch("experiments.c2_update.download", side_effect=prices), patch("experiments.c2_update.validate_coverage", side_effect=ValueError("coverage")):
            with self.assertRaises(ValueError):
                run_update(self.args)
        self.args.cache_from_run = self.state()["latest_attempt"]["run_id"]
        with patch("experiments.c2_update.download") as download:
            with self.assertRaisesRegex(ValueError, "校验失败不能复用"):
                run_update(self.args)
            download.assert_not_called()

    def test_coverage_rejects_stale_or_incomplete_samples(self):
        lock = {"sample": {"symbols": ["600000.SH"]}}
        data = {"start": "2025-01-01", "end": "2026-12-04", "symbols": ["600000.SH"]}
        bars = [SimpleNamespace(date="2026-12-04")] * 221
        good = (data, ["2026-12-04"], {"600000.SH": bars}, {})
        with patch("experiments.c2_update.read_bundle", return_value=good):
            self.assertTrue(validate_coverage("fixture", lock, "2025-01-01", "2026-12-04"))
            with self.assertRaisesRegex(ValueError, "精确覆盖"):
                validate_coverage("fixture", lock, "2025-01-01", "2026-12-07")
        for broken in ((data, ["2026-12-03"], good[2], {}),
                       (data, good[1], {}, {}),
                       (data, good[1], {"600000.SH": bars[:220]}, {})):
            with patch("experiments.c2_update.read_bundle", return_value=broken):
                with self.assertRaises(ValueError):
                    validate_coverage("fixture", lock, "2025-01-01", "2026-12-04")


if __name__ == "__main__":
    unittest.main()
