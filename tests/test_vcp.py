import csv
import tempfile
import unittest
from dataclasses import replace, asdict, fields
from pathlib import Path
from vcp.data import Bar, load_bars, load_benchmark, write_csv
from vcp.demo import create_demo
from vcp.engine import backtest, fees
from vcp.strategy import Config, Signal, generate_signals


CFG = Config(slippage_bps=0, commission=0, min_commission=0, transfer_fee=0)


def bar(day, **changes):
    return replace(Bar(f"2024-01-{day:02}", "600000.SH", 10, 10.2, 9.8, 10, 1000000,
                       10000000, 1, 300, False, False, True, True, 11, 9, 1, 0), **changes)


def run(bars, signals=None, cfg=CFG):
    if signals is None:
        signals = [Signal(bars[0].date, bars[0].symbol, "breakout", 10, 9.5, 1, "fixture")]
    return backtest([b.date for b in bars], {"600000.SH": bars}, signals, cfg, "breakout")


class ExecutionTests(unittest.TestCase):
    def test_dividend_receivable_survives_sale_until_payment(self):
        bars = [bar(2), bar(3), bar(4, open=9.2, high=9.4, low=9.1, close=9.3,
                cash_dividend=.1, dividend_pay_date="2024-01-08", adj_factor=10 / 9.9),
                bar(5, adj_factor=10 / 9.9), bar(8, adj_factor=10 / 9.9)]
        r = run(bars)
        self.assertEqual(r["trades"][0]["exit_date"], "2024-01-04")
        self.assertEqual(r["equity"][2]["positions"], 0)
        receivable = r["equity"][2]["receivables"]
        self.assertGreater(receivable, 0)
        self.assertEqual(r["equity"][3]["receivables"], receivable)
        self.assertAlmostEqual(r["equity"][4]["cash"] - r["equity"][3]["cash"], receivable)
        self.assertEqual(r["equity"][3]["equity"], r["equity"][4]["equity"])
        self.assertEqual(r["receivables"], [])

    def test_end_of_sample_unpaid_dividend_is_asset_not_cash(self):
        r = run([bar(2), bar(3), bar(4, open=9.9, close=9.9, cash_dividend=.1,
                                     dividend_pay_date="2024-01-08", adj_factor=10 / 9.9)])
        self.assertEqual(r["equity"][1]["cash"], r["equity"][2]["cash"])
        self.assertEqual(r["equity"][1]["equity"], r["equity"][2]["equity"])
        self.assertGreater(r["summary"]["dividend_receivables"], 0)

    def test_ex_date_buyer_has_no_prior_share_entitlement(self):
        r = run([bar(2), bar(3, open=9.9, close=9.9, cash_dividend=.1,
                              dividend_pay_date="2024-01-08", adj_factor=10 / 9.9)])
        self.assertEqual(r["summary"]["dividend_receivables"], 0)
        self.assertEqual(r["positions"][0]["dividends"], 0)

    def test_opening_trade_cannot_depend_on_later_high_or_volume(self):
        cfg = replace(CFG, slippage_bps=10)
        tight = run([bar(2), bar(3, high=10, close=10, volume=1)], cfg=cfg)
        wide = run([bar(2), bar(3, high=10.8)], cfg=cfg)
        for key in ("entry_price", "shares", "invested"):
            self.assertEqual(tight["positions"][0][key], wide["positions"][0][key])
        self.assertEqual(tight["positions"][0]["entry_price"], 10)

    def test_slippage_is_an_explicit_cash_cost(self):
        cfg = replace(CFG, slippage_bps=10)
        r = run([bar(2), bar(3)], cfg=cfg)
        p = r["positions"][0]
        self.assertAlmostEqual(p["invested"], p["shares"] * 10 * 1.001)
        self.assertAlmostEqual(r["summary"]["final_equity"], cfg.initial_cash - p["shares"] * .01)

    def test_suspended_stale_price_does_not_trigger_new_stop(self):
        r = run([bar(2), bar(3), bar(4, low=9.3, suspended=True, volume=0,
                                   can_buy=False, can_sell=False), bar(5)])
        self.assertEqual(r["summary"]["closed_trades"], 0)
        self.assertEqual(r["positions"][0]["pending_exit"], "")

    def test_signal_waits_until_next_session_and_no_forced_final_sale(self):
        r = run([bar(2), bar(3), bar(4)])
        self.assertEqual(r["positions"][0]["entry_date"], "2024-01-03")
        self.assertEqual(r["summary"]["closed_trades"], 0)
        self.assertEqual(r["equity"][0]["market_value"], 0)

    def test_t1_stop_waits_then_fills_at_next_open(self):
        r = run([bar(2), bar(3, low=9.3), bar(4, open=9.4, low=9.2, high=9.6, close=9.5)])
        self.assertEqual(r["trades"][0]["exit_date"], "2024-01-04")
        self.assertEqual(r["trades"][0]["exit_price"], 9.4)
        self.assertTrue(any("T+1" in e["event"] for e in r["events"]))

    def test_gap_stop_does_not_fill_at_stale_stop(self):
        r = run([bar(2), bar(3), bar(4, open=9.2, low=9.1, high=9.4, close=9.3)])
        self.assertEqual(r["trades"][0]["exit_price"], 9.2)

    def test_limit_down_exit_stays_pending(self):
        r = run([bar(2), bar(3), bar(4, open=9, low=9, high=9, close=9),
                 bar(5, open=9.2, low=9.1, high=9.4, close=9.3)])
        self.assertEqual(r["trades"][0]["exit_date"], "2024-01-05")
        self.assertTrue(any("退出未成交" in e["event"] for e in r["events"]))

    def test_limit_up_buy_rejected_and_order_expires(self):
        r = run([bar(2), bar(3, open=11, low=11, high=11, close=11), bar(4)])
        self.assertEqual(r["summary"]["open_positions"], 0)

    def test_suspended_exit_and_entry(self):
        r = run([bar(2), bar(3, suspended=True, volume=0, can_buy=False, can_sell=False), bar(4)])
        self.assertEqual(r["summary"]["open_positions"], 0)
        r = run([bar(2), bar(3, low=9.3), bar(4, suspended=True, volume=0, can_buy=False, can_sell=False), bar(5)])
        self.assertEqual(r["trades"][0]["exit_date"], "2024-01-05")

    def test_risk_and_lot_constraints(self):
        r = run([bar(2), bar(3)])
        p = r["positions"][0]
        self.assertEqual(p["shares"] % 100, 0)
        self.assertLessEqual(p["initial_risk"], CFG.initial_cash * CFG.risk_fraction)
        self.assertGreaterEqual(r["equity"][-1]["cash"], 0)

    def test_split_preserves_equity(self):
        r = run([bar(2), bar(3), bar(4, open=5, high=5.1, low=4.9, close=5,
                 limit_up=5.5, limit_down=4.5, adj_factor=2, share_multiplier=2)])
        self.assertAlmostEqual(r["equity"][1]["equity"], r["equity"][2]["equity"])
        self.assertEqual(r["summary"]["closed_trades"], 0)

    def test_dividend_does_not_disappear(self):
        r = run([bar(2), bar(3), bar(4, open=9.9, high=10.1, low=9.8, close=9.9,
                 cash_dividend=.1, adj_factor=10 / 9.9)])
        self.assertAlmostEqual(r["equity"][1]["equity"], r["equity"][2]["equity"])

    def test_fee_schedule(self):
        self.assertAlmostEqual(fees(10000, "2023-08-25", CFG, True), 10)
        self.assertAlmostEqual(fees(10000, "2023-08-28", CFG, True), 5)
        self.assertEqual(fees(10000, "2023-08-28", CFG), 0)

    def test_no_reuse_of_intraday_stop_cash_for_open_entry(self):
        cfg = replace(CFG, max_positions=1)
        aa = [bar(2), bar(3), bar(4, low=9.3)]
        bb = [replace(b, symbol="000001.SZ", low=9.8) for b in [bar(2), bar(3), bar(4)]]
        sig = [Signal(aa[0].date, aa[0].symbol, "breakout", 10, 9.5, 1, "a"),
               Signal(bb[1].date, bb[1].symbol, "breakout", 10, 9.5, 1, "b")]
        r = backtest([b.date for b in aa], {aa[0].symbol: aa, bb[0].symbol: bb}, sig, cfg, "breakout")
        self.assertEqual(len(r["trades"]), 1)
        self.assertEqual(r["summary"]["open_positions"], 0)


class DataAndSignalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        create_demo(self.path)

    def test_both_setups_and_prefix_invariance(self):
        dates, series = load_bars(self.path / "bars.csv")
        benchmark = load_benchmark(self.path / "benchmark.csv", dates)
        signals = generate_signals(series, benchmark, Config())
        self.assertEqual({s.strategy for s in signals}, {"breakout", "pullback"})
        cutoff = dates[278]
        prefix = {s: [b for b in bs if b.date <= cutoff] for s, bs in series.items()}
        self.assertEqual(generate_signals(prefix, benchmark, Config()), [s for s in signals if s.date <= cutoff])
        future = {s: [replace(b, close=b.close * 3, high=b.high * 3) if b.date > cutoff else b for b in bs] for s, bs in series.items()}
        self.assertEqual([s for s in generate_signals(future, benchmark, Config()) if s.date <= cutoff], [s for s in signals if s.date <= cutoff])

    def test_missing_session_and_duplicate_rejected(self):
        path = self.path / "bars.csv"
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            names, rows = reader.fieldnames, list(reader)
        write_csv(path, rows[:50] + rows[51:], names)
        with self.assertRaisesRegex(ValueError, "缺失交易日"):
            load_bars(path)
        write_csv(path, rows + [rows[0]], names)
        with self.assertRaisesRegex(ValueError, "重复"):
            load_bars(path)

    def test_invalid_ohlc_and_unmatched_adjustment_rejected(self):
        rows = []
        for b in (bar(2), bar(3, adj_factor=2)):
            row = asdict(b)
            for key in ("is_st", "suspended", "can_buy", "can_sell"):
                row[key] = int(row[key])
            rows.append(row)
        path = self.path / "bad.csv"
        write_csv(path, rows, [f.name for f in fields(Bar)])
        with self.assertRaisesRegex(ValueError, "权益事件"):
            load_bars(path)
        rows[1]["low"] = 20
        write_csv(path, rows, [f.name for f in fields(Bar)])
        with self.assertRaisesRegex(ValueError, "OHLC"):
            load_bars(path)

    def test_common_missing_session_rejected_against_benchmark(self):
        dates, _ = load_bars(self.path / "bars.csv")
        with self.assertRaisesRegex(ValueError, "行情缺失基准交易日"):
            load_benchmark(self.path / "benchmark.csv", dates[:50] + dates[51:])

    def test_boolean_configuration_is_not_a_number(self):
        with self.assertRaises(ValueError):
            replace(Config(), max_positions=True).validate()

    def test_duplicate_csv_column_rejected(self):
        path = self.path / "bars.csv"
        content = path.read_text(encoding="utf-8-sig")
        lines = content.splitlines()
        lines[0] += ",close"
        for i in range(1, len(lines)):
            lines[i] += ",10"
        path.write_text("\n".join(lines), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "重复列"):
            load_bars(path)


if __name__ == "__main__":
    unittest.main()
