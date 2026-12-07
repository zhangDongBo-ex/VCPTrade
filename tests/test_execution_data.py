import json
import tempfile
import unittest
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from vcp.baostock_source import atomic_json, digest
from vcp.execution_data import build_execution, price_limits
from vcp.data import load_bars


class ExecutionAdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bundle, self.actions = self.root / "bundle.json", self.root / "actions.json"
        calendar, d = [], date(2023, 1, 2)
        while d <= date(2024, 1, 4):
            calendar.append({"calendar_date": str(d), "is_trading_day": str(int(d.weekday() < 5))})
            d += timedelta(days=1)
        raw, adjusted = [], []
        for day, price, preclose, factor in [("2024-01-02", 10, 10, 1), ("2024-01-03", 9.8, 9.8, 10/9.8), ("2024-01-04", 9.8, 9.8, 10/9.8)]:
            r = {"date": day, "code": "sh.600000", "open": str(price), "close": str(price),
                 "high": str(price + .1), "low": str(price - .1), "preclose": str(preclose),
                 "volume": "1000000", "amount": str(price * 1000000), "tradestatus": "1", "isST": "0"}
            raw.append(r)
            adjusted.append({**{k: r[k] for k in ("date", "code")},
                             **{k: str(float(r[k]) * factor) for k in ("open", "high", "low", "close")}})
        self.data = {"schema": 1, "provider": "synthetic_test_fixture", "symbols": ["600000.SH"],
                     "start": "2024-01-02", "end": "2024-01-04", "calendar": calendar,
                     "benchmark": [{"date": r["date"], "close": "3000"} for r in raw],
                     "stocks": {"600000.SH": {"basic": [{"code": "sh.600000", "ipoDate": "2023-01-02", "outDate": "", "type": "1"}],
                                                 "raw": raw, "adjusted": adjusted}}}
        self.source = {"schema": 1, "stocks": {"600000.SH": {
            "factors": [{"code": "sh.600000", "dividOperateDate": "2024-01-03", "backAdjustFactor": str(10/9.8)}],
            "dividends": [{"code": "sh.600000", "dividOperateDate": "2024-01-03", "dividRegistDate": "2024-01-02",
                           "dividPayDate": "2024-01-05", "dividPlanDate": "2023-12-28", "dividCashPsBeforeTax": ".2",
                           "dividStocksPs": "0", "dividReserveToStockPs": "0"}]}}}
        self.save()

    def save(self):
        atomic_json(self.bundle, {"sha256": digest(self.data), "payload": self.data})
        self.source["bundle_sha256"] = digest(self.data)
        atomic_json(self.actions, {"sha256": digest(self.source), "payload": self.source})

    def test_decimal_limit_rounding(self):
        self.assertEqual(price_limits("10.05"), (11.06, 9.05))

    def test_cash_event_model_and_pay_date(self):
        audit = build_execution(self.bundle, self.actions, self.root / "prepared")
        self.assertEqual(audit["status"], "research_model_ready")
        self.assertEqual(audit["cash_events"], 1)
        _, series = load_bars(self.root / "prepared/bars.csv")
        b = series["600000.SH"][1]
        self.assertAlmostEqual(b.cash_dividend, .16)
        self.assertEqual(b.dividend_pay_date, "2024-01-05")
        self.assertAlmostEqual(b.adj_factor, 10/9.8)

    def test_missing_dividend_blocks_even_with_factor(self):
        self.source["stocks"]["600000.SH"]["dividends"] = []
        self.save()
        with self.assertRaisesRegex(ValueError, "不一一对应"):
            build_execution(self.bundle, self.actions, self.root / "prepared")
        self.assertFalse((self.root / "prepared/bars.csv").exists())

    def test_unsupported_stock_distribution_blocks(self):
        self.source["stocks"]["600000.SH"]["dividends"][0]["dividStocksPs"] = ".1"
        self.save()
        with self.assertRaisesRegex(ValueError, "送转股"):
            build_execution(self.bundle, self.actions, self.root / "prepared")

    def test_failed_rebuild_marks_previous_csv_blocked(self):
        out = self.root / "prepared"
        build_execution(self.bundle, self.actions, out)
        self.data["stocks"]["600000.SH"]["raw"][1]["isST"] = "1"
        self.save()
        with self.assertRaises(ValueError):
            build_execution(self.bundle, self.actions, out)
        self.assertEqual(json.loads((out / "provenance.json").read_text(encoding="utf-8"))["status"], "blocked")

    def test_reference_cash_and_actual_cash_are_distinct(self):
        self.source["stocks"]["600000.SH"]["dividends"][0]["dividCashPsBeforeTax"] = ".21"
        self.save()
        supplements = self.root / "supplements.json"
        atomic_json(supplements, {"schema": 1, "records": [], "reference_cash_adjustments": [
            {"symbol": "600000.SH", "ex_date": "2024-01-03", "reference_cash": ".2", "announcement_date": "2023-12-28",
             "source_url": "https://example.test/fixture", "source_title": "SYNTHETIC TEST FIXTURE"}]})
        build_execution(self.bundle, self.actions, self.root / "prepared", supplements)
        _, series = load_bars(self.root / "prepared/bars.csv")
        self.assertAlmostEqual(series["600000.SH"][1].cash_dividend, .21 * .8)

    def run_backtest_cli(self, out):
        return subprocess.run([sys.executable, "-X", "utf8", "-m", "vcp", "backtest",
                               "--bars", str(out / "bars.csv"), "--benchmark", str(out / "benchmark.csv"),
                               "--data-kind", "synthetic", "--out", str(self.root / "report")],
                              cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, encoding="utf-8")

    def test_cli_rejects_blocked_provenance(self):
        out = self.root / "prepared"
        build_execution(self.bundle, self.actions, out)
        atomic_json(out / "provenance.json", {"status": "blocked"})
        result = self.run_backtest_cli(out)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("构建未通过审计", result.stderr)

    def test_cli_rejects_changed_csv_after_audit(self):
        out = self.root / "prepared"
        build_execution(self.bundle, self.actions, out)
        with (out / "bars.csv").open("a", encoding="utf-8") as handle:
            handle.write("\n")
        result = self.run_backtest_cli(out)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("摘要不一致", result.stderr)


if __name__ == "__main__":
    unittest.main()
