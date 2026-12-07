import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from experiments.c2_rule_lock import freeze_c2, observation_period, read_c2_lock, verify_report
from vcp.baostock_source import atomic_json, digest


ROOT = Path(__file__).resolve().parents[1]
C1 = ROOT / "reference_data/candidate_c1_lock.json"
C2 = ROOT / "reference_data/candidate_c2_lock.json"
SUPPLEMENTS = ROOT / "reference_data/c2_action_supplements.json"
EVIDENCE = ROOT / "reference_data/c2_volume_evidence.json"


class C2RuleLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.lock = self.root / "c2.json"
        self.lock.write_bytes(C2.read_bytes())

    def read(self):
        return read_c2_lock(self.lock, C1, SUPPLEMENTS, EVIDENCE)

    def rewrite_payload(self, mutate):
        envelope = json.loads(self.lock.read_text(encoding="utf-8"))
        mutate(envelope["payload"])
        envelope["sha256"] = digest(envelope["payload"])
        atomic_json(self.lock, envelope)

    def test_lock_creation_is_exclusive_and_records_seen_inputs(self):
        payload, _ = self.read()
        symbols = payload["symbols"]
        target = self.root / "new.json"
        fake = ({"fixture": "seen"}, ["2020-01-02", "2020-01-03"], {s: [] for s in symbols}, {})
        with patch("experiments.c2_rule_lock.read_bundle", return_value=fake):
            result = freeze_c2(C1, SUPPLEMENTS, EVIDENCE, ["fixture"], target, "C2-test")
            before = target.read_bytes()
            with self.assertRaises(FileExistsError):
                freeze_c2(C1, SUPPLEMENTS, EVIDENCE, ["fixture"], target, "C2-test")
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(result["seen_through"], "2020-01-03")
        new, _ = read_c2_lock(target, C1, SUPPLEMENTS, EVIDENCE)
        self.assertEqual(new["seen_datasets"][0]["bundle_sha256"], digest(fake[0]))

    def test_no_seen_data_or_different_sample_cannot_be_frozen(self):
        with self.assertRaisesRegex(ValueError, "必须记录"):
            freeze_c2(C1, SUPPLEMENTS, EVIDENCE, [], self.root / "empty.json", "test")
        with patch("experiments.c2_rule_lock.read_bundle", return_value=({}, ["2020-01-02"], {}, {})):
            with self.assertRaisesRegex(ValueError, "股票名单"):
                freeze_c2(C1, SUPPLEMENTS, EVIDENCE, ["fixture"], self.root / "wrong.json", "test")

    def test_changed_c2_source_rejects_original_lock(self):
        with patch("experiments.c2_rule_lock.source_hashes", return_value={"c2_volume_basis.py": "changed"}):
            with self.assertRaisesRegex(ValueError, "source_sha256"):
                self.read()

    def test_changed_reference_files_reject_original_lock(self):
        for field, source in (("supplements", SUPPLEMENTS), ("evidence", EVIDENCE)):
            changed = json.loads(source.read_text(encoding="utf-8"))
            changed["fixture_change"] = True
            file = self.root / f"{field}.json"
            atomic_json(file, changed)
            with self.assertRaisesRegex(ValueError, field + "_sha256"):
                read_c2_lock(self.lock, C1, file if field == "supplements" else SUPPLEMENTS,
                             file if field == "evidence" else EVIDENCE)

    def test_recomputed_checksum_cannot_hide_configuration_drift(self):
        self.rewrite_payload(lambda p: p["config"].update(dry_volume_ratio=.8))
        with self.assertRaisesRegex(ValueError, "config"):
            self.read()

    def test_freeze_day_is_historical_and_next_day_is_only_observation(self):
        payload, _ = self.read()
        frozen_day = datetime.fromisoformat(payload["created_at"]).date().isoformat()
        self.assertEqual(observation_period(payload, payload["seen_through"])["kind"], "historical_replay")
        self.assertEqual(observation_period(payload, frozen_day)["kind"], "historical_replay")
        self.assertEqual(observation_period(payload, payload["post_lock_dates_from"])["kind"], "post_lock_observation")
        self.assertIn("未验证收益", observation_period(payload, payload["post_lock_dates_from"])["label"])

    def test_invalid_boundary_rejected_even_if_checksum_recomputed(self):
        self.rewrite_payload(lambda p: p.update(post_lock_dates_from=datetime.fromisoformat(p["created_at"]).date().isoformat()))
        with self.assertRaisesRegex(ValueError, "日期边界无效"):
            self.read()

    def test_verification_failure_invalidates_previous_successful_page(self):
        out = self.root / "report"
        verify_report(self.lock, C1, SUPPLEMENTS, EVIDENCE, out)
        envelope = json.loads(self.lock.read_text(encoding="utf-8"))
        envelope["sha256"] = "wrong"
        atomic_json(self.lock, envelope)
        with self.assertRaisesRegex(ValueError, "摘要"):
            verify_report(self.lock, C1, SUPPLEMENTS, EVIDENCE, out)
        self.assertEqual(json.loads((out / "verification.json").read_text(encoding="utf-8"))["status"], "blocked")
        self.assertIn("尚未校验通过", (out / "report.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
