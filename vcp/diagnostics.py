"""Explain the existing strategy's conditions without tuning or simulating returns."""
import html
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from . import __version__
from .baostock_source import digest
from .data import write_csv
from .research import read_bundle
from .strategy import generate_signals

LABELS = {
    "history": "指标历史充足", "status": "非ST且非停牌", "listing_age": "上市时长",
    "liquidity": "20日平均成交额", "above_ma50": "收盘高于MA50", "ma_alignment": "MA50>MA120>MA200",
    "ma200_rising": "MA200向上", "relative_strength": "60日强于基准", "window_active": "35日窗口无停牌",
    "first_width": "首段振幅不超过30%", "second_contraction": "第二段收缩", "third_contraction": "第三段收缩及宽度范围",
    "volume_dry": "末段成交量萎缩", "breakout_price": "收盘突破35日阻力", "breakout_extension": "突破不超过阻力5%",
    "breakout_volume": "突破放量达到配置倍数", "support_touch": "回踩触及支撑区", "hold_support": "收盘守住支撑",
    "positive_candle": "回踩日收阳", "close_recovery": "收盘高于前日", "pullback_volume": "回踩量低于突破量70%"}
STAGES = list(LABELS)[:16]
PB_STAGES = list(LABELS)[16:]


def funnel(records, stages=STAGES, key="checks"):
    remaining = records
    output = []
    for stage in stages:
        entered = len(remaining)
        passed = [r for r in remaining if r[key][stage]]
        output.append({"stage": stage, "label": LABELS[stage], "entered": entered,
                       "passed": len(passed), "first_rejected": entered - len(passed),
                       "pass_rate": len(passed) / entered if entered else None,
                       "independent_failed": sum(not r[key][stage] for r in records),
                       "sole_failed_condition": sum(not r[key][stage] and all(v for k, v in r[key].items() if k != stage) for r in records)})
        remaining = passed
    return output


def analyze(series, benchmark, cfg):
    traces = []
    signals = generate_signals(series, benchmark, cfg, trace=traces.append)
    rows = funnel(traces)
    pb_candidates = [r for r in traces if r["pullback_candidate"]]
    pb_rows = funnel(pb_candidates, PB_STAGES, "pullback_checks")
    counts = Counter(s.strategy for s in signals)
    if (rows[-1]["passed"] if rows else 0) != counts["breakout"]:
        raise AssertionError("突破漏斗与实际信号数量不一致")
    if (pb_rows[-1]["passed"] if pb_rows else 0) != counts["pullback"]:
        raise AssertionError("回踩漏斗与实际信号数量不一致")
    return {"evaluated_stock_days": len(traces), "warmup_stock_days": sum(min(220, len(bs)) for bs in series.values()),
            "symbols": len(series), "qualified_stock_days": sum(r["qualified"] for r in traces),
            "breakout_signals": counts["breakout"], "pullback_signals": counts["pullback"],
            "pullback_candidate_stock_days": len(pb_candidates), "breakout_funnel": rows, "pullback_funnel": pb_rows}, traces, signals


def diagnose_bundle(bundle, out, cfg, baseline_bundle=None):
    cfg.validate()
    data, dates, series, benchmark = read_bundle(bundle)
    summary, traces, signals = analyze(series, benchmark, cfg)
    summary.update(engine_version=__version__, start=dates[0], end=dates[-1], sessions=len(dates),
                   bundle_sha256=digest(data), config=asdict(cfg), config_sha256=digest(asdict(cfg)),
                   sample=data.get("sample"), unit="stock-session (not unique stock)",
                   scope="signal diagnostics only; no return estimates, no parameter tuning")
    if baseline_bundle:
        base_data, base_dates, base_series, base_benchmark = read_bundle(baseline_bundle)
        if dates != base_dates or benchmark != base_benchmark:
            raise ValueError("对照样本必须使用相同交易日和基准")
        if not set(base_series).issubset(series):
            raise ValueError("对照样本必须是扩展样本的子集")
        for symbol in base_series:
            if base_series[symbol] != series[symbol]:
                raise ValueError("对照样本的股票行情快照不同，不能归因于扩大名单")
        base_summary, _, _ = analyze(base_series, base_benchmark, cfg)
        summary["baseline"] = {**base_summary, "bundle_sha256": digest(base_data)}
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    for name in ("breakout_funnel", "pullback_funnel"):
        write_csv(out / f"{name}.csv", summary[name], list(summary[name][0]))
    signal_rows = [asdict(s) for s in signals]
    write_csv(out / "signals.csv", signal_rows, ["date", "symbol", "strategy", "reference", "stop", "score", "reason"])
    flat = []
    for r in traces:
        flat.append({"date": r["date"], "symbol": r["symbol"],
                     "first_failed": next((k for k, v in r["checks"].items() if not v), ""),
                     **{k: int(v) for k, v in r["checks"].items()},
                     **{k: r["metrics"][k] for k in ("width_20", "width_10", "width_5", "resistance", "stop")},
                     "relative_return_60": r["relative_return_60"], "observed_breakout_volume_ratio": r["breakout_volume_ratio"],
                     "breakout_signal": int(r["breakout"]), "pullback_candidate": int(r["pullback_candidate"]),
                     "pullback_signal": int(r["pullback"]),
                     **{"pb_" + k: int(r["pullback_checks"][k]) if k in r["pullback_checks"] else "" for k in PB_STAGES}})
    if flat:
        write_csv(out / "daily_conditions.csv", flat, list(flat[0]))
    else:
        write_csv(out / "daily_conditions.csv", [], ["date", "symbol", "first_failed"])
    terminal_cases = [r for r in flat if r["first_failed"] == STAGES[-1]]
    case_columns = ["date", "symbol", "observed_breakout_volume_ratio", "width_20", "width_10", "width_5"]
    write_csv(out / "volume_boundary_cases.csv", [{k: r[k] for k in case_columns} for r in terminal_cases], case_columns)
    summary["volume_boundary_cases"] = [{k: r[k] for k in case_columns} for r in terminal_cases]
    groups = []
    for symbol in sorted(series):
        for year in sorted({d[:4] for d in dates}):
            group = [r for r in traces if r["symbol"] == symbol and r["date"].startswith(year)]
            groups.append({"symbol": symbol, "year": year, "evaluated_stock_days": len(group),
                           "qualified_stock_days": sum(r["qualified"] for r in group),
                           "breakout_signals": sum(r["breakout"] for r in group),
                           "pullback_signals": sum(r["pullback"] for r in group)})
    write_csv(out / "by_symbol_year.csv", groups, ["symbol", "year", "evaluated_stock_days", "qualified_stock_days", "breakout_signals", "pullback_signals"])
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    def table(rows):
        body = ""
        maximum = rows[0]["entered"] if rows else 1
        for r in rows:
            rate = "—" if r["pass_rate"] is None else f'{r["pass_rate"]:.1%}'
            width = 100 * r["passed"] / max(1, maximum)
            body += f'<tr><td>{html.escape(r["label"])}</td><td>{r["entered"]}</td><td>{r["passed"]}<div class="bar" style="width:{width:.2f}%"></div></td><td>{r["first_rejected"]}</td><td>{rate}</td><td>{r["independent_failed"]}</td><td>{r["sole_failed_condition"]}</td></tr>'
        return '<div class="scroll"><table><thead><tr><th>条件</th><th>进入</th><th>通过</th><th>本关淘汰</th><th>条件通过率</th><th>单独不满足</th><th>仅缺此条件</th></tr></thead><tbody>' + body + '</tbody></table></div>'
    base = summary.get("baseline")
    comparison = '' if not base else f'<p>相同参数和行情快照：原 {base["symbols"]} 只样本为 {base["breakout_signals"]} 个突破、{base["pullback_signals"]} 个回踩；扩展 {len(series)} 只样本为 {summary["breakout_signals"]} 个突破、{summary["pullback_signals"]} 个回踩。</p>'
    cases_table = ''.join(f'<tr><td>{r["date"]}</td><td>{html.escape(r["symbol"])}</td><td>{r["observed_breakout_volume_ratio"]:.6f}</td></tr>' for r in terminal_cases)
    document = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VCP 筛选诊断</title><style>body{{font:16px/1.7 system-ui;max-width:1200px;margin:auto;padding:28px;background:#f5f7f6;color:#183b35}}section{{padding:22px;background:white;margin:24px 0;border-radius:12px}}table{{width:100%;border-collapse:collapse;white-space:nowrap}}td,th{{padding:10px;border-bottom:1px solid #ddd;text-align:right}}td:first-child,th:first-child{{text-align:left}}.bar{{height:5px;background:#248c78;margin-top:4px;min-width:1px}}.notice{{background:#fff0cc;padding:16px}}.scroll{{overflow-x:auto}}a{{color:#176b65}}</style>
    <h1>VCP 筛选条件诊断</h1><p class="notice">保持策略参数不变。人工便利样本，存在选样和幸存者偏差；不是样本外验证，不计算收益。</p>
    <p>{dates[0]}—{dates[-1]} · {len(series)} 只股票 · {len(dates)} 个交易日</p>{comparison}
    <p>预热排除 {summary['warmup_stock_days']} 个股票日；实际评估 {summary['evaluated_stock_days']} 个股票日。一个股票日是“一只股票在一个交易日”，不是一只独立股票。</p>
    <section><h2>突破筛选漏斗</h2>{table(summary['breakout_funnel'])}<p>“本关淘汰”取决于显示顺序；“单独不满足”基于全部已评估股票日，条件间可以重叠；“仅缺此条件”表示其余突破条件全部满足，不代表取消该条件会盈利。</p></section>
    <section><h2>突破后的回踩</h2><p>仅在有效突破锚点存在、经过2–15日、当日资格通过且未优先产生新突破时，进入回踩检查。本次候选股票日 {summary['pullback_candidate_stock_days']} 个。</p>{table(summary['pullback_funnel'])}</section>
    <section><h2>仅差最后放量条件的案例</h2><p>前面所有突破条件已满足，但量比低于 {cfg.breakout_volume_ratio:g}。这些是历史诊断案例，不是买入信号。</p><table><tr><th>日期</th><th>代码</th><th>当日量/此前20日均量</th></tr>{cases_table}</table><a href="volume_boundary_cases.csv">下载边界案例</a></section>
    <section><h2>复核数据</h2><a href="daily_conditions.csv">逐日条件与数值</a> · <a href="by_symbol_year.csv">按股票和年份汇总</a> · <a href="signals.csv">实际信号</a> · <a href="summary.json">参数、样本和摘要</a><p>诊断与生成信号共用同一套判断，末级通过数已与信号数核对。收缩窗口仍是固定20/10/5日的近似。</p></section></html>'''
    (out / "report.html").write_text(document, encoding="utf-8")
    return {"report": str((out / "report.html").resolve()),
            **{k: summary[k] for k in ("symbols", "sessions", "evaluated_stock_days", "qualified_stock_days", "breakout_signals", "pullback_signals")}}
