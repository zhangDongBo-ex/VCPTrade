import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from experiments.c2_readiness import check_readiness, evaluate_readiness, worker
from vcp.baostock_source import atomic_json, digest


class C2ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.calendar = [{"calendar_date": d, "is_trading_day": trading} for d, trading in (
            ("2026-12-04", "1"), ("2026-12-05", "0"), ("2026-12-06", "0"), ("2026-12-07", "1"))]
        self.benchmark = [{"date": d, "code": "sh.000300", "close": "4000"} for d in ("2026-12-04", "2026-12-07")]

    def evaluate(self, calendar=None, benchmark=None):
        return evaluate_readiness("2026-12-04", "2026-12-07", self.calendar if calendar is None else calendar,
                                  self.benchmark if benchmark is None else benchmark)

    def test_ready_only_certifies_recent_benchmark_dates(self):
        result = self.evaluate()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["missing_dates"], [])
        self.assertIn("不证明个股", result["scope"])

    def test_latest_or_middle_missing_session_is_waiting_data(self):
        for rows, last, missing in ((self.benchmark[:1], "2026-12-04", ["2026-12-07"]),
                                    (self.benchmark[1:], "2026-12-07", ["2026-12-04"]),
                                    ([], None, ["2026-12-04", "2026-12-07"])):
            result = self.evaluate(benchmark=rows)
            self.assertEqual(result["status"], "waiting_data")
            self.assertEqual(result["benchmark_last"], last)
            self.assertEqual(result["missing_dates"], missing)

    def test_malformed_calendar_is_not_reported_as_provider_lag(self):
        invalid = [self.calendar[:-1], self.calendar + self.calendar[:1],
                   self.calendar[:-1] + [{"calendar_date": "2026-12-07", "is_trading_day": "?"}],
                   self.calendar + [{"calendar_date": "2026-12-08", "is_trading_day": "1"}]]
        for rows in invalid:
            with self.assertRaises(ValueError):
                self.evaluate(calendar=rows)

    def test_wrong_code_duplicate_nontrading_and_invalid_price_rejected(self):
        invalid = [self.benchmark + self.benchmark[:1], [{**self.benchmark[0], "code": "sh.000001"}],
                   [{**self.benchmark[0], "date": "2026-12-05"}], [{**self.benchmark[0], "date": "2026-12-08"}]]
        invalid.extend([[{**self.benchmark[0], "close": value}] for value in ("0", "-1", "nan")])
        for rows in invalid:
            with self.assertRaises(ValueError):
                self.evaluate(benchmark=rows)

    def test_worker_queries_fresh_data_and_closes_sdk(self):
        with tempfile.TemporaryDirectory() as directory, patch("experiments.c2_readiness.CachedClient") as client_type:
            client = client_type.return_value
            client.query.side_effect = [self.calendar, self.benchmark]
            request = {"start": "2026-12-04", "end": "2026-12-07", "out": directory}
            worker(request)
            client_type.assert_called_once_with(Path(directory) / "cache", refresh=True)
            client.close.assert_called_once()
            self.assertEqual(client.query.call_count, 2)
            payload = json.loads((Path(directory) / "result.json").read_text(encoding="utf-8"))["payload"]
            self.assertEqual(payload["result"]["status"], "ready")

    def test_nontrading_worker_skips_benchmark_query(self):
        with tempfile.TemporaryDirectory() as directory, patch("experiments.c2_readiness.CachedClient") as client_type:
            client = client_type.return_value
            client.query.return_value = self.calendar[:3]
            worker({"start": "2026-12-04", "end": "2026-12-06", "out": directory})
            client.query.assert_called_once()
            payload = json.loads((Path(directory) / "result.json").read_text(encoding="utf-8"))["payload"]
            self.assertEqual(payload["result"]["status"], "non_trading_day")

    def test_parent_timeout_does_not_fall_back_to_old_ready_file(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "result.json").write_text('{"status":"ready"}', encoding="utf-8")
            with patch("experiments.c2_readiness.subprocess.run", side_effect=subprocess.TimeoutExpired("fixture", 45)):
                with self.assertRaisesRegex(ValueError, "不是确认数据未到"):
                    check_readiness("2026-12-07", directory)

    def test_parent_accepts_bound_result_and_rejects_wrong_digest_or_request(self):
        for corruption in (None, "digest", "request"):
            with self.subTest(corruption=corruption), tempfile.TemporaryDirectory() as directory:
                def response(command, **kwargs):
                    request = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
                    result = {"schema": 1, "request": copy.deepcopy(request), "result": self.evaluate()}
                    if corruption == "request":
                        result["request"]["request_id"] = "stale-result"
                    atomic_json(Path(directory) / "result.json", {"sha256": "bad" if corruption == "digest" else digest(result), "payload": result})
                with patch("experiments.c2_readiness.subprocess.run", side_effect=response):
                    if corruption:
                        with self.assertRaisesRegex(ValueError, "拒绝使用旧结果"):
                            check_readiness("2026-12-07", directory)
                    else:
                        self.assertEqual(check_readiness("2026-12-07", directory)["status"], "ready")


if __name__ == "__main__":
    unittest.main()
