import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from vcp.data import load_bars, load_benchmark
from vcp.demo import create_demo
from vcp.diagnostics import analyze, funnel
from vcp.strategy import Config, generate_signals


class DiagnosticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        root = Path(cls.directory.name)
        create_demo(root)
        cls.dates, cls.series = load_bars(root / "bars.csv")
        cls.benchmark = load_benchmark(root / "benchmark.csv", cls.dates)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_instrumentation_preserves_v040_positive_signals(self):
        # Captured from the pre-diagnostics strategy, including a valid pullback.
        expected = json.loads((Path(__file__).parent / "fixtures/signals_v040.json").read_text(encoding="utf-8"))
        traces = []
        for callback in (None, traces.append):
            actual = generate_signals(self.series, self.benchmark, Config(), trace=callback)
            self.assertEqual([asdict(s) for s in actual], expected)
        self.assertEqual(len(traces), 280)

    def test_funnel_conservation_and_pullback_population(self):
        summary, traces, signals = analyze(self.series, self.benchmark, Config())
        self.assertEqual(summary["warmup_stock_days"], 440)
        self.assertEqual(summary["evaluated_stock_days"], 280)
        self.assertEqual(summary["breakout_signals"], 2)
        self.assertEqual(summary["pullback_signals"], 1)
        for name, denominator in (("breakout_funnel", 280), ("pullback_funnel", summary["pullback_candidate_stock_days"])):
            rows = summary[name]
            self.assertEqual(sum(r["first_rejected"] for r in rows) + rows[-1]["passed"], denominator)
        self.assertTrue(all(r["qualified"] and not r["breakout"] and r["pullback_checks"]
                            for r in traces if r["pullback_candidate"]))
        self.assertTrue(all(not r["pullback_checks"] for r in traces if not r["pullback_candidate"]))

    def test_future_rows_do_not_change_past_diagnostics(self):
        _, complete, _ = analyze(self.series, self.benchmark, Config())
        cutoff = self.dates[280]
        prefix = {s: [b for b in bars if b.date <= cutoff] for s, bars in self.series.items()}
        _, earlier, _ = analyze(prefix, {d: p for d, p in self.benchmark.items() if d <= cutoff}, Config())
        self.assertEqual(earlier, [r for r in complete if r["date"] <= cutoff])

    def test_warmup_has_no_eligible_diagnostics(self):
        short = {s: bars[:100] for s, bars in self.series.items()}
        summary, traces, signals = analyze(short, self.benchmark, Config())
        self.assertEqual(summary["warmup_stock_days"], 200)
        self.assertEqual((traces, signals), ([], []))
        self.assertTrue(all(r["pass_rate"] is None for r in summary["breakout_funnel"]))

    def test_independent_failures_overlap_but_first_failures_do_not(self):
        records = [{"checks": {"status": a, "liquidity": b}}
                   for a, b in ((False, False), (False, True), (True, False), (True, True))]
        rows = funnel(records, ["status", "liquidity"])
        self.assertEqual([r["first_rejected"] for r in rows], [2, 1])
        self.assertEqual([r["independent_failed"] for r in rows], [2, 2])
        self.assertEqual([r["sole_failed_condition"] for r in rows], [1, 1])


if __name__ == "__main__":
    unittest.main()
