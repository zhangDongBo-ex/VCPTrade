import csv
import json
import tempfile
import unittest
from pathlib import Path
from vcp.baostock_source import CachedClient, atomic_json, collect, digest, source_code
from vcp.data import load_bars, load_benchmark, write_csv
from vcp.demo import create_demo
from vcp.research import EXECUTION_FIELDS, prepare_backtest, read_bundle, scan_bundle
from vcp.strategy import Config


class Result:
    error_code, error_msg, fields = "0", "", ["date", "close"]
    def __init__(self, fail=False):
        self.count, self.fail = 0, fail
    def next(self):
        self.count += 1
        if self.count == 2 and self.fail:
            self.error_code, self.error_msg = "1", "page failed"
        return self.count == 1
    def get_row_data(self):
        return ["2024-01-02", "10"]


class SDK:
    def __init__(self):
        self.calls = 0
    def login(self):
        return Result()
    def logout(self):
        pass
    def history(self, **kwargs):
        self.calls += 1
        return Result()


class ProviderTests(unittest.TestCase):
    def test_failed_page_is_not_success(self):
        with self.assertRaisesRegex(ValueError, "完整返回"):
            collect(Result(fail=True))

    def test_offline_cache_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            sdk = SDK()
            client = CachedClient(directory, sdk=sdk)
            first = client.query("history", code="sh.600000")
            client.close()
            self.assertEqual(CachedClient(directory).query("history", code="sh.600000"), first)
            self.assertEqual(sdk.calls, 1)
            file = next(Path(directory).glob("*.json"))
            data = json.loads(file.read_text(encoding="utf-8"))
            data["rows"][0]["close"] = "1000"
            atomic_json(file, data)
            with self.assertRaisesRegex(ValueError, "缓存校验失败"):
                CachedClient(directory).query("history", code="sh.600000")

    def test_only_main_board_codes(self):
        self.assertEqual(source_code("600000.SH"), "sh.600000")
        for symbol in ("../file", "300001.SZ", "688001.SH", "600000.BAD"):
            with self.assertRaises(ValueError):
                source_code(symbol)


class ResearchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        create_demo(self.root / "input")
        dates, series = load_bars(self.root / "input/bars.csv")
        benchmark = load_benchmark(self.root / "input/benchmark.csv", dates)
        self.series = series
        stocks = {}
        for symbol, bars in series.items():
            code = source_code(symbol)
            raw, adjusted = [], []
            for b in bars:
                row = {k: str(getattr(b, k)) for k in ("date", "open", "high", "low", "close", "volume", "amount")}
                row.update(code=code, tradestatus="1", isST="0")
                raw.append(row)
                adjusted.append({k: row[k] for k in ("date", "code", "open", "high", "low", "close")})
            stocks[symbol] = {"basic": [{"code": code, "ipoDate": dates[0], "outDate": "", "type": "1"}],
                              "raw": raw, "adjusted": adjusted}
        self.payload = {"schema": 1, "provider": "synthetic_test_fixture", "symbols": list(series),
                        "start": dates[0], "end": dates[-1], "stocks": stocks,
                        "calendar": [{"calendar_date": d, "is_trading_day": "1"} for d in dates],
                        "benchmark": [{"date": d, "close": str(benchmark[d])} for d in dates]}
        self.bundle = self.root / "bundle.json"
        self.save()

    def save(self):
        atomic_json(self.bundle, {"sha256": digest(self.payload), "payload": self.payload})

    def test_scan_and_empty_execution_template(self):
        out = self.root / "scan"
        summary = scan_bundle(self.bundle, out, Config())
        self.assertFalse(summary["backtest_ready"])
        self.assertGreater(summary["signal_count"], 0)
        self.assertNotIn("total_return", summary)
        with self.assertRaisesRegex(ValueError, "未填写"):
            prepare_backtest(self.bundle, out / "execution_template.csv", self.root / "prepared")
        self.assertFalse((self.root / "prepared/bars.csv").exists())

    def test_verified_supplements_create_valid_csv(self):
        rows = [{"date": b.date, "symbol": s, **{k: int(getattr(b, k)) if k in {"can_buy", "can_sell"} else getattr(b, k) for k in EXECUTION_FIELDS}}
                for s, bars in self.series.items() for b in bars]
        file = self.root / "execution.csv"
        write_csv(file, rows, ["date", "symbol"] + EXECUTION_FIELDS)
        result = prepare_backtest(self.bundle, file, self.root / "prepared")
        dates, series = load_bars(self.root / "prepared/bars.csv")
        load_benchmark(self.root / "prepared/benchmark.csv", dates)
        self.assertEqual(result["rows"], 720)
        self.assertEqual(series["600000.SH"][0].listed_days, 1)
        self.assertEqual(series["600000.SH"][-1].listed_days, 360)

    def test_partial_or_mismatched_source_never_silently_dropped(self):
        self.payload["stocks"]["600000.SH"]["raw"].pop(20)
        self.save()
        with self.assertRaisesRegex(ValueError, "交易日历不一致"):
            read_bundle(self.bundle)

    def test_unknown_status_rejected(self):
        self.payload["stocks"]["600000.SH"]["raw"][0]["isST"] = ""
        self.save()
        with self.assertRaisesRegex(ValueError, "状态缺失"):
            read_bundle(self.bundle)

    def test_bundle_checksum(self):
        envelope = json.loads(self.bundle.read_text(encoding="utf-8"))
        envelope["payload"]["stocks"]["600000.SH"]["raw"][0]["close"] = "1"
        atomic_json(self.bundle, envelope)
        with self.assertRaisesRegex(ValueError, "校验失败"):
            read_bundle(self.bundle)

    def test_delisted_sample_rejected_not_omitted(self):
        self.payload["stocks"]["600000.SH"]["basic"][0]["outDate"] = self.payload["end"]
        self.save()
        with self.assertRaisesRegex(ValueError, "退市"):
            read_bundle(self.bundle)


if __name__ == "__main__":
    unittest.main()
