"""Fabricated prices for exercising code paths, never market evidence."""
import math
from datetime import date, timedelta
from dataclasses import asdict, fields
from pathlib import Path
from .data import Bar, write_csv


def create_demo(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    dates, d = [], date(2024, 1, 2)
    while len(dates) < 360:
        if d.weekday() < 5:
            dates.append(d.isoformat())
        d += timedelta(days=1)
    rows = []
    for k, symbol in enumerate(("600000.SH", "000001.SZ")):
        previous = 20
        for i, d in enumerate(dates):
            close = 20 + i * .03 + .08 * math.sin(i)
            op, low, high, volume = close - .04, close - .15, close + .15, 10000000
            if 240 <= i < 260:
                close = 28.3 + .65 * math.sin((i - 240) * .8)
                op, low, high, volume = close - .03, close - .35, close + .35, 12000000
            elif 260 <= i < 270:
                close = 28.9 + .12 * math.sin(i)
                op, low, high, volume = close - .02, close - .20, close + .20, 8000000
            elif 270 <= i < 275:
                close = 29.03 + .03 * math.sin(i)
                op, low, high, volume = close - .01, close - .14, close + .14, 4500000
            elif i == 275:
                op, low, close, high, volume = 29.4, 29.35, 30, 30.15, 24000000
            elif i == 276:
                op, low, close, high, volume = 30, 29.8, 30.2, 30.4, 13000000
            elif i == 277:
                op, low, close, high, volume = 30, 29.4, 29.5, 30.1, 7000000
            elif i == 278:
                op, low, close, high, volume = 29.4, 29.2, 29.8, 29.95, 6000000
            elif i > 278:
                close = 30 + (i - 279) * .055 + .10 * math.sin(i)
                op, low, high, volume = close - .03, close - .18, close + .18, 12000000
            if k == 1 and 276 <= i <= 280:
                close = 28.4 - (i - 276) * .25
                op = 30 if i == 276 else previous
                low, high = close - .2, max(op, close) + .1
            # Synthetic limit bounds are explicit; no ST or actual holiday claims.
            up, down = round(previous * 1.10, 2), round(previous * .90, 2)
            op = min(up, max(down, op))
            close = min(up, max(down, close))
            low, high = max(down, min(low, op, close)), min(up, max(high, op, close))
            bar = Bar(d, symbol, round(op, 2), round(high, 2), round(low, 2), round(close, 2),
                      volume, volume * close, 1, 300 + i, False, False, True, True, up, down, 1, 0)
            row = asdict(bar)
            for name in ("is_st", "suspended", "can_buy", "can_sell"):
                row[name] = int(row[name])
            rows.append(row)
            previous = bar.close
    write_csv(directory / "bars.csv", rows, [f.name for f in fields(Bar)])
    write_csv(directory / "benchmark.csv", [{"date": d, "close": 3000 + i} for i, d in enumerate(dates)], ["date", "close"])
    (directory / "SYNTHETIC.txt").write_text("纯合成行情，不代表这些证券的真实历史。日期仅跳过周末，未使用交易所节假日日历。\n", encoding="utf-8")

