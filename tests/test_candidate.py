import json
import tempfile
import unittest
from dataclasses import asdict, replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from vcp.candidate import REASON, candidate_shape, lock_candidate, read_lock, validate_period
from vcp.data import Bar
from vcp.strategy import Config, generate_signals, setup


def fixture():
    pattern = [29,29.3,29.6,30,30.5,31,32,31,30,29,28,28.5,29,30,31,32,32.5,31.8,31,30.5,30,30.5,31,32,32.8,32.2,31.8,31.5,31.8,32,32.1,32.2,32.3,32.4,32.5]
    prices = [20 + i * .04 for i in range(220)] + pattern + [33, 33.2, 32.9, 33.1]
    bars = []
    day = date(2024, 1, 2)
    for i, price in enumerate(prices):
        while day.weekday() >= 5:
            day += timedelta(days=1)
        volume = 12_000_000 if i < 240 else 8_000_000 if i < 250 else 4_000_000
        if i == 255:
            volume = 30_000_000
        if i > 255:
            volume = 5_000_000
        bars.append(Bar(day.isoformat(), "600000.SH", price - .02, price + .05, price - .05, price,
                        volume, volume * price, 1, 300 + i, False, False, True, True, price * 1.1, price * .9, 1, 0))
        day += timedelta(days=1)
    bars[-1] = replace(bars[-1], open=32.9, low=32.7)
    benchmark = {b.date: 3000 + i for i, b in enumerate(bars)}
    return bars, benchmark


class CandidateTests(unittest.TestCase):
    def test_candidate_has_positive_breakout_and_pullback_fixture(self):
        bars, benchmark = fixture()
        signals = generate_signals({bars[0].symbol: bars}, benchmark, Config(), shape_evaluator=candidate_shape, breakout_reason=REASON)
        self.assertEqual([(s.date, s.strategy) for s in signals], [(bars[255].date, "breakout"), (bars[258].date, "pullback")])
        self.assertEqual(signals[0].reason, REASON)
        self.assertAlmostEqual(signals[0].stop, min(b.low for b in bars[250:255]) * .995)

    def test_positive_shape_and_confirmation_are_known_before_breakout(self):
        bars, _ = fixture()
        metrics, checks = candidate_shape(bars[:255], Config())
        self.assertTrue(all(checks.values()))
        self.assertEqual(len(metrics["declines"]), 3)
        self.assertTrue(all(d["confirmed_on"] < bars[255].date for d in metrics["declines"]))
        self.assertAlmostEqual(metrics["declines"][0]["depth"], (32 - 28) / 32)
        self.assertAlmostEqual(metrics["declines"][1]["depth"], (32.5 - 30) / 32.5)
        self.assertAlmostEqual(metrics["declines"][2]["depth"], (32.8 - 31.5) / 32.8)

    def test_candidate_rejects_monotonic_false_positive(self):
        bars, _ = fixture()
        rising = [replace(bars[i], open=10 + i * .1, close=10 + i * .1,
                          high=10 + i * .1 + .05, low=10 + i * .1 - .05,
                          volume=12_000_000 if i < 20 else 8_000_000 if i < 30 else 4_000_000) for i in range(35)]
        self.assertIsNotNone(setup(rising, Config()))
        _, checks = candidate_shape(rising, Config())
        self.assertFalse(checks["three_declines"])
        self.assertFalse(all(checks.values()))

    def test_future_append_and_instrumentation_do_not_change_existing_signals(self):
        bars, benchmark = fixture()
        kwargs = {"shape_evaluator": candidate_shape, "breakout_reason": REASON}
        full = generate_signals({bars[0].symbol: bars}, benchmark, Config(), **kwargs)
        for n in (254, 256, 259):
            traces = []
            prefix = generate_signals({bars[0].symbol: bars[:n]}, benchmark, Config(), trace=traces.append, **kwargs)
            self.assertEqual(prefix, [s for s in full if s.date <= bars[n - 1].date])
            self.assertTrue(all(d["confirmed_on"] < r["date"] for r in traces for d in r["metrics"]["declines"]))

    def test_lock_cannot_be_overwritten_or_used_after_code_change(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "lock.json"
            sample = Path(__file__).parents[1] / "reference_data/research_sample_v1.json"
            lock_candidate(sample, "2026-12-04", out)
            before = out.read_bytes()
            payload, _ = read_lock(out)
            self.assertEqual(payload["config"], asdict(Config()))
            with self.assertRaises(FileExistsError):
                lock_candidate(sample, "2026-12-04", out)
            self.assertEqual(out.read_bytes(), before)
            with patch("vcp.candidate.source_hashes", return_value={"changed": "code"}), self.assertRaisesRegex(ValueError, "代码不一致"):
                read_lock(out)
            envelope = json.loads(out.read_text(encoding="utf-8"))
            envelope["payload"]["config"]["breakout_volume_ratio"] = 1.4
            out.write_text(json.dumps(envelope), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "校验失败"):
                read_lock(out)

    def test_validation_rejects_truncated_data_or_missing_warmup(self):
        bars, _ = fixture()
        history = [replace(b, date=(date(2025, 1, 1) + timedelta(days=i)).isoformat()) for i, b in enumerate(bars[:220])]
        validation = [replace(bars[-1], date="2026-01-05"), replace(bars[-1], date="2026-12-04")]
        series = {"600000.SH": history + validation}
        dates = [b.date for b in history + validation]
        data = {"start": "2025-01-01", "end": "2026-12-04"}
        lock = {"sample": {"symbols": ["600000.SH"]}, "validation": {"start": "2026-01-01", "end": "2026-12-04", "history_start": "2025-01-01"}}
        self.assertEqual(validate_period(data, dates, series, lock, "validation")[2], [b.date for b in validation])
        with self.assertRaisesRegex(ValueError, "完整评估"):
            validate_period(data, dates[:-1], series, lock, "validation")
        with self.assertRaisesRegex(ValueError, "220日"):
            validate_period(data, dates, {"600000.SH": history[1:] + validation}, lock, "validation")
        with self.assertRaisesRegex(ValueError, "不得删股"):
            validate_period(data, dates, {}, lock, "validation")


if __name__ == "__main__":
    unittest.main()
