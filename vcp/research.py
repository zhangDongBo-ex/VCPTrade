"""Screen real prices without inventing execution or corporate-action fields."""
import bisect
import csv
import html
import json
import math
import tempfile
from dataclasses import dataclass, asdict, fields
from pathlib import Path
from .baostock_source import digest, source_code, SCHEMA
from .data import Bar, load_bars, load_benchmark, validate_date, validate_header, write_csv
from .strategy import eligible, generate_signals, relative_strength, setup

EXECUTION_FIELDS = ["adj_factor", "limit_up", "limit_down", "share_multiplier", "cash_dividend", "can_buy", "can_sell"]


@dataclass(frozen=True)
class ResearchBar:
    date: str
    symbol: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float
    adj_factor: float
    listed_days: int
    is_st: bool
    suspended: bool
    adjusted_prices: dict

    def adjusted(self, field="close"):
        return self.adjusted_prices[field]


def number(value, positive=False):
    result = float(value)
    if not math.isfinite(result) or result < 0 or (positive and result == 0):
        raise ValueError(f"行情数值无效: {value}")
    return result


def keyed(rows, key):
    result = {}
    for row in rows:
        value = row[key]
        validate_date(value)
        if value in result:
            raise ValueError(f"数据日期重复: {value}")
        result[value] = row
    return result


def read_bundle(path):
    envelope = json.loads(Path(path).read_text(encoding="utf-8"))
    data = envelope["payload"]
    if envelope.get("sha256") != digest(data) or data.get("schema") != SCHEMA:
        raise ValueError("数据包校验失败或格式版本不兼容")
    calendar_rows = keyed(data["calendar"], "calendar_date")
    if any(r["is_trading_day"] not in {"0", "1"} for r in calendar_rows.values()):
        raise ValueError("交易日历状态不合法")
    calendar = sorted(d for d, r in calendar_rows.items() if r["is_trading_day"] == "1")
    dates = [d for d in calendar if data["start"] <= d <= data["end"]]
    if not dates:
        raise ValueError("数据区间内没有交易日")
    benchmark_rows = keyed(data["benchmark"], "date")
    if set(benchmark_rows) != set(dates):
        raise ValueError("基准与交易日历不一致，可能尚未更新或存在缺失")
    benchmark = {d: number(r["close"], True) for d, r in benchmark_rows.items()}
    series = {}
    for symbol, stock in data["stocks"].items():
        code = source_code(symbol)
        basics = [r for r in stock["basic"] if r["code"] == code]
        if len(basics) != 1 or basics[0]["type"] != "1":
            raise ValueError(f"{symbol}: 基本资料不唯一或非股票")
        basic = basics[0]
        validate_date(basic["ipoDate"])
        if basic["ipoDate"] < min(calendar_rows):
            raise ValueError(f"{symbol}: 上市日早于日历起点，无法计算上市交易日数")
        if basic["outDate"] and basic["outDate"] <= dates[-1]:
            raise ValueError(f"{symbol}: 样本含退市，需要专门处理，不能静默排除")
        raw, adjusted = keyed(stock["raw"], "date"), keyed(stock["adjusted"], "date")
        expected = {d for d in dates if d >= basic["ipoDate"]}
        if set(raw) != expected or set(adjusted) != expected or not expected:
            raise ValueError(f"{symbol}: 原始/复权行情与交易日历不一致")
        bars = []
        for d in sorted(raw):
            r, a = raw[d], adjusted[d]
            if r["code"] != code or a["code"] != code or r["tradestatus"] not in {"0", "1"} or r["isST"] not in {"0", "1"}:
                raise ValueError(f"{symbol} {d}: 代码或交易状态缺失/无效")
            prices = {key: number(r[key], True) for key in ("open", "high", "low", "close")}
            ap = {key: number(a[key], True) for key in prices}
            for p in (prices, ap):
                if not p["low"] <= min(p["open"], p["close"]) <= max(p["open"], p["close"]) <= p["high"]:
                    raise ValueError(f"{symbol} {d}: OHLC 无效")
            suspended = r["tradestatus"] == "0"
            volume = number(r["volume"] or ("0" if suspended else ""))
            amount = number(r["amount"] or ("0" if suspended else ""))
            if (volume == 0) != (amount == 0) or (suspended and volume != 0):
                raise ValueError(f"{symbol} {d}: 成交量/状态不一致")
            factor = ap["close"] / prices["close"]
            if any(not math.isclose(ap[k] / prices[k], factor, rel_tol=.001) for k in prices):
                raise ValueError(f"{symbol} {d}: OHLC 复权比例不一致")
            age = bisect.bisect_right(calendar, d) - bisect.bisect_left(calendar, basic["ipoDate"])
            bars.append(ResearchBar(d, symbol, **prices, volume=volume, amount=amount,
                                    adj_factor=factor, listed_days=age, is_st=r["isST"] == "1",
                                    suspended=suspended, adjusted_prices=ap))
        series[symbol] = bars
    if set(series) != set(data["symbols"]):
        raise ValueError("数据包证券清单不一致")
    return data, dates, series, benchmark


def scan_bundle(bundle, out, cfg):
    cfg.validate()
    data, dates, series, benchmark = read_bundle(bundle)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    signals = generate_signals(series, benchmark, cfg)
    rows = [asdict(s) for s in signals]
    columns = ["date", "symbol", "strategy", "reference", "stop", "score", "reason"]
    write_csv(out / "signals.csv", rows, columns)
    write_csv(out / "latest_signals.csv", [r for r in rows if r["date"] == dates[-1]], columns)
    write_csv(out / "benchmark.csv", [{"date": d, "close": benchmark[d]} for d in dates], ["date", "close"])
    checks = []
    for symbol, bars in sorted(series.items()):
        enough = len(bars) >= 220
        checks.append({"symbol": symbol, "date": bars[-1].date, "rows": len(bars), "close": bars[-1].close,
                       "eligible": bool(enough and eligible(bars, benchmark, cfg)),
                       "contraction_setup": bool(setup(bars, cfg)),
                       "relative_strength_60": relative_strength(bars, benchmark) if len(bars) >= 61 else None,
                       "is_st": bars[-1].is_st, "suspended": bars[-1].suspended,
                       "warmup_ready": enough})
    write_csv(out / "screening.csv", checks, list(checks[0]))
    template = [{"date": b.date, "symbol": s, **{k: "" for k in EXECUTION_FIELDS}}
                for s, bars in sorted(series.items()) for b in bars]
    # Never overwrite the user's supplemented copy during another scan.
    write_csv(out / "execution_template.csv", template, ["date", "symbol"] + EXECUTION_FIELDS + ["dividend_pay_date"])
    summary = {"mode": "historical_screening_only", "provider": data["provider"],
               "start": dates[0], "end": dates[-1], "sessions": len(dates), "symbols": len(series),
               "stock_rows": sum(map(len, series.values())), "signal_count": len(signals),
               "latest_signal_count": sum(s.date == dates[-1] for s in signals),
               "bundle_sha256": digest(data), "config": asdict(cfg), "backtest_ready": False,
               "missing_execution_fields": EXECUTION_FIELDS,
               "limitations": ["指定股票样本，不代表全市场或历史成分股池", "后复权价格仅用于筛选；没有推断分红或股数变动",
                               "缺少经过核实的执行价格边界和权益事件，未计算收益", "最后日期是样本截止日，不一定是当前交易日"]}
    (out / "screening_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    table = "".join(f'<tr><td>{html.escape(c["symbol"])}</td><td>{c["close"]:.2f}</td><td>{c["rows"]}</td><td>{"通过" if c["eligible"] else "未通过"}</td><td>{"满足" if c["contraction_setup"] else "未满足"}</td></tr>' for c in checks)
    document = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>真实行情筛选</title><style>body{{font:16px/1.8 system-ui;max-width:1000px;margin:auto;padding:30px;background:#f5f7f6;color:#183b35}}table{{width:100%;border-collapse:collapse;background:white}}td,th{{padding:14px;border-bottom:1px solid #ddd;text-align:left}}.notice{{background:#fff0cc;padding:18px}}a{{color:#176b65}}</style>
    <h1>A 股真实行情筛选</h1><p class="notice">仅筛选，不是收益回测。样本截至 {dates[-1]}，不是实时荐股。</p>
    <p>BaoStock · {dates[0]} 至 {dates[-1]} · {len(dates)} 个交易日 · {len(series)} 只指定样本股票</p>
    <table><tr><th>代码</th><th>收盘价</th><th>记录数</th><th>趋势/流动性筛选</th><th>收缩窗口</th></tr>{table}</table>
    <p>区间内历史信号 {len(signals)} 个；样本最后交易日信号 {summary['latest_signal_count']} 个。收缩窗口满足不等于出现买入信号。</p>
    <p><a href="signals.csv">历史信号</a> · <a href="latest_signals.csv">末日信号</a> · <a href="screening.csv">筛选明细</a> · <a href="screening_summary.json">数据与参数</a></p>
    <h2>回测还缺什么</h2><p>准确复权因子、实际涨跌停价格、有效股数与现金权益、开盘已知可成交状态。<a href="execution_template.csv">下载空白补充模板</a>，另存填写后再导入。未填写前不会输出收益。</p>
    <p>后复权行情用于形态分析，不能从复权因子的变化直接推断分红或送股。样本为指定代码，不能据此推断全市场有效性。</p></html>'''
    (out / "report.html").write_text(document, encoding="utf-8")
    return summary


def prepare_backtest(bundle, execution, out):
    data, dates, series, benchmark = read_bundle(bundle)
    extras = {}
    with Path(execution).open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        validate_header(reader, set(["date", "symbol"] + EXECUTION_FIELDS))
        for row in reader:
            key = (row["symbol"], row["date"])
            if key in extras or None in row or any(row.get(k) in (None, "") for k in EXECUTION_FIELDS):
                raise ValueError(f"执行补充数据存在重复、错位或未填写字段: {key}")
            extras[key] = row
    expected = {(s, b.date) for s, bars in series.items() for b in bars}
    if set(extras) != expected:
        raise ValueError("执行补充数据必须逐行覆盖数据包，不得漏行或添加未知行")
    output = []
    for symbol, bars in series.items():
        first_factor = number(extras[(symbol, bars[0].date)]["adj_factor"], True)
        for b in bars:
            supplied_factor = number(extras[(symbol, b.date)]["adj_factor"], True)
            if not math.isclose(supplied_factor / first_factor, b.adj_factor / bars[0].adj_factor, rel_tol=.001):
                raise ValueError(f"{symbol} {b.date}: 补充复权因子的相对变化与行情来源不一致")
            row = {f.name: getattr(b, f.name) for f in fields(ResearchBar) if f.name != "adjusted_prices"}
            row.update({k: extras[(symbol, b.date)][k] for k in EXECUTION_FIELDS})
            row["dividend_pay_date"] = extras[(symbol, b.date)].get("dividend_pay_date", "")
            for key in ("is_st", "suspended"):
                row[key] = int(row[key])
            output.append(row)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    # Validate in a temporary directory before replacing an existing valid dataset.
    with tempfile.TemporaryDirectory(dir=out) as temporary:
        temporary = Path(temporary)
        write_csv(temporary / "bars.csv", output, [f.name for f in fields(Bar)])
        write_csv(temporary / "benchmark.csv", [{"date": d, "close": benchmark[d]} for d in dates], ["date", "close"])
        checked_dates, _ = load_bars(temporary / "bars.csv")
        load_benchmark(temporary / "benchmark.csv", checked_dates)
        for name in ("bars.csv", "benchmark.csv"):
            (temporary / name).replace(out / name)
    import hashlib
    provenance = {"bundle_sha256": digest(data),
                  "execution_sha256": hashlib.sha256(Path(execution).read_bytes()).hexdigest(),
                  "execution_source_file": str(Path(execution).resolve()),
                  "status": "schema_validated_facts_not_independently_verified"}
    (out / "provenance.json").write_text(json.dumps(provenance, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"rows": len(output), "note": "格式校验通过；执行字段事实准确性仍取决于补充数据来源"}
