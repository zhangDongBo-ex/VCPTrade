"""Exploratory morphology controls; does not change trading signals."""
import html
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from statistics import mean

from . import __version__
from .baostock_source import digest
from .case_review import boundary_cases, case_chart
from .data import write_csv
from .diagnostics import analyze
from .research import read_bundle


def range_width(bars):
    high = max(b.adjusted("high") for b in bars)
    return (high - min(b.adjusted("low") for b in bars)) / high


def contracts(values, ratio):
    return len(values) == 3 and all(v > 0 for v in values) and all(b <= a * ratio for a, b in zip(values, values[1:]))


def confirmed_pivots(bars, flank=2):
    """Immutable raw confirmation log; every point records when it became knowable."""
    if isinstance(flank, bool) or not isinstance(flank, int) or flank < 1:
        raise ValueError("拐点确认跨度必须为正整数")
    points = []
    for i in range(flank, len(bars) - flank):
        window = bars[i - flank:i + flank + 1]
        if any(b.suspended for b in window):
            continue
        price = bars[i].adjusted()
        others = [b.adjusted() for j, b in enumerate(window) if j != flank]
        kind = "high" if all(price > p for p in others) else "low" if all(price < p for p in others) else None
        if kind:
            points.append({"kind": kind, "index": i, "date": bars[i].date, "price": price,
                           "confirmed_on": bars[i + flank].date})
    return points


def completed_declines(points):
    # Normalize only the current snapshot; retain the raw log for timing audits.
    alternating = []
    for point in points:
        if alternating and alternating[-1]["kind"] == point["kind"]:
            previous = alternating[-1]
            more_extreme = point["price"] >= previous["price"] if point["kind"] == "high" else point["price"] <= previous["price"]
            if more_extreme:
                alternating[-1] = point
        else:
            alternating.append(point)
    declines = []
    for high, low in zip(alternating, alternating[1:]):
        if high["kind"] == "high" and low["kind"] == "low" and high["price"] > low["price"]:
            declines.append({"high_date": high["date"], "low_date": low["date"],
                             "high_price": high["price"], "low_price": low["price"],
                             "high_confirmed_on": high["confirmed_on"], "confirmed_on": low["confirmed_on"],
                             "depth": (high["price"] - low["price"]) / high["price"]})
    return declines


def audit_history(history, ratio):
    """Input ends BEFORE the candidate day; all controls see the same information."""
    if len(history) < 35:
        raise ValueError("形态审计至少需要35个已完成交易日")
    window = history[-35:]
    phases = (window[:20], window[20:30], window[30:])
    ranges = [range_width(p) for p in phases]
    daily_ranges = [mean((b.adjusted("high") - b.adjusted("low")) / b.adjusted() for b in p) for p in phases]
    result = {"as_of": window[-1].date, "window_start": window[0].date,
              "window_active": not any(b.suspended for b in window),
              "fixed_widths": ranges, "mean_daily_ranges": daily_ranges,
              "mean_daily_range_contracts": contracts(daily_ranges, ratio)}
    for size in (5, 10):
        equal = history[-3 * size:]
        widths = [range_width(equal[i * size:(i + 1) * size]) for i in range(3)]
        result[f"equal_{size}_widths"] = widths
        result[f"equal_{size}_contracts"] = contracts(widths, ratio)
    result["phase_high_before_low"] = []
    for phase in phases:
        # For ties, use the first extremum, and expose this convention in the report.
        high_i = max(range(len(phase)), key=lambda i: phase[i].adjusted("high"))
        low_i = min(range(len(phase)), key=lambda i: phase[i].adjusted("low"))
        result["phase_high_before_low"].append(high_i < low_i)
    points = confirmed_pivots(window)
    declines = completed_declines(points)
    depths = [r["depth"] for r in declines[-3:]]
    result.update(pivots=points, declines=declines, completed_declines=len(declines),
                  last_three_depths=depths,
                  swing_contracts=contracts(depths, ratio) if len(depths) == 3 else None,
                  swing_status="insufficient" if len(depths) < 3 else "contracts" if contracts(depths, ratio) else "does_not_contract")
    return result


def audit_population(series, traces, cfg):
    positions = {s: {b.date: i for i, b in enumerate(bars)} for s, bars in series.items()}
    results = []
    for trace in traces:
        # All qualified fixed-window setups, including days without a price breakout.
        if not all(v for k, v in trace["checks"].items() if k not in {"breakout_price", "breakout_extension", "breakout_volume"}):
            continue
        symbol, date = trace["symbol"], trace["date"]
        result = audit_history(series[symbol][:positions[symbol][date]], cfg.contraction_ratio)
        result.update(symbol=symbol, date=date)
        results.append(result)
    return results


def flatten(result):
    row = {k: result[k] for k in ("date", "symbol", "as_of", "window_start", "window_active", "mean_daily_range_contracts", "equal_5_contracts", "equal_10_contracts", "completed_declines", "swing_status")}
    for name in ("fixed_widths", "mean_daily_ranges", "equal_5_widths", "equal_10_widths", "phase_high_before_low", "last_three_depths"):
        for i in range(3):
            row[f"{name}_{i + 1}"] = result[name][i] if i < len(result[name]) else ""
    return row


def swing_chart(history, audit):
    bars = history[-35:]
    scale = 100 / bars[0].adjusted()
    prices = [b.adjusted() * scale for b in bars]
    lo, hi = min(prices) * .995, max(prices) * 1.005
    x = lambda i: 65 + i / 34 * 970
    y = lambda p: 245 - (p - lo) / (hi - lo) * 185
    index = {b.date: i for i, b in enumerate(bars)}
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1100 300" role="img" aria-label="已确认收盘回撤">',
             '<rect width="1100" height="300" fill="white"/><g font-family="system-ui,Microsoft YaHei,sans-serif" font-size="12" fill="#243d38">',
             '<text x="65" y="24" font-size="16">同一35日区间：已确认的收盘高点 → 低点</text>',
             '<text x="65" y="45">只用案例日前数据；左右各2日严格极值，右侧2日结束后才确认。首日收盘=100。</text>']
    for i in range(4):
        p = lo + (hi - lo) * i / 3
        parts.append(f'<path d="M65,{y(p):.2f}H1035" stroke="#e4e9e6"/><text x="10" y="{y(p) + 4:.2f}">{p:.1f}</text>')
    polyline = ' '.join(f'{x(i):.2f},{y(p):.2f}' for i, p in enumerate(prices))
    parts.append(f'<polyline points="{polyline}" fill="none" stroke="#718b83" stroke-width="1.5"/>')
    for decline in audit["declines"]:
        a, b = index[decline["high_date"]], index[decline["low_date"]]
        tip = html.escape(f'{decline["high_date"]} → {decline["low_date"]}：回撤 {decline["depth"]:.3%}，确认于 {decline["confirmed_on"]}')
        parts.append(f'<path d="M{x(a):.2f},{y(prices[a]):.2f}L{x(b):.2f},{y(prices[b]):.2f}" stroke="#b34d40" stroke-width="3"><title>{tip}</title></path>')
    for point in audit["pivots"]:
        i = point["index"]
        color = "#b34d40" if point["kind"] == "high" else "#246b9b"
        tip = html.escape(f'{point["kind"]} {point["date"]}；确认日 {point["confirmed_on"]}')
        parts.append(f'<circle cx="{x(i):.2f}" cy="{y(prices[i]):.2f}" r="4" fill="{color}"><title>{tip}</title></circle>')
    for i in (0, 10, 20, 34):
        parts.append(f'<text x="{x(i):.2f}" y="270" text-anchor="middle">{bars[i].date}</text>')
    parts.append('<text x="65" y="292">圆点：原始确认记录；红线：同类拐点保留更极端者后配对的回撤。末端未确认波段不参与比较。</text></g></svg>')
    return ''.join(parts)


def audit_bundle(bundle, out, cfg, plan_path):
    cfg.validate()
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8-sig"))
    expected = {"schema": 1, "lookback": 35, "pivot_flank": 2, "required_declines": 3, "equal_windows": [5, 10]}
    if any(plan.get(k) != v or type(plan.get(k)) is not type(v) for k, v in expected.items()):
        raise ValueError("当前审计仅支持固定35日、左右2日拐点、3次回撤及5/10日等长对照")
    data, dates, series, benchmark = read_bundle(bundle)
    baseline, traces, signals = analyze(series, benchmark, cfg)
    cases = boundary_cases(series, traces, cfg)
    population = audit_population(series, traces, cfg)
    by_key = {(r["symbol"], r["date"]): r for r in population}
    statuses = Counter(r["swing_status"] for r in population)
    counts = {"fixed_setup_stock_days": len(population),
              "equal_5_contracts": sum(r["equal_5_contracts"] for r in population),
              "equal_10_contracts": sum(r["equal_10_contracts"] for r in population),
              "mean_daily_range_contracts": sum(r["mean_daily_range_contracts"] for r in population),
              "swing_contracts": statuses["contracts"], "swing_does_not_contract": statuses["does_not_contract"],
              "swing_insufficient": statuses["insufficient"]}
    selected = [by_key[c["symbol"], c["date"]] for c in cases]
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "charts").mkdir(exist_ok=True)
    fields = list(flatten(population[0])) if population else ["date", "symbol", "swing_status"]
    write_csv(out / "setup_audit.csv", [flatten(r) for r in population], fields)
    write_csv(out / "case_audit.csv", [flatten(r) for r in selected], fields)
    pivot_rows = [{"symbol": r["symbol"], "case_date": r["date"], **p} for r in selected for p in r["pivots"]]
    decline_rows = [{"symbol": r["symbol"], "case_date": r["date"], **p} for r in selected for p in r["declines"]]
    write_csv(out / "case_pivots.csv", pivot_rows, ["symbol", "case_date", "kind", "index", "date", "price", "confirmed_on"])
    write_csv(out / "case_declines.csv", decline_rows, ["symbol", "case_date", "high_date", "low_date", "high_price", "low_price", "high_confirmed_on", "confirmed_on", "depth"])
    summary = {"engine_version": __version__, "mode": "exploratory_morphology_audit_no_strategy_changes",
               "config": asdict(cfg), "config_sha256": digest(asdict(cfg)), "bundle_sha256": digest(data),
               "plan": plan, "plan_sha256": digest(plan), "sample": data.get("sample"), "counts": counts,
               "start": dates[0], "end": dates[-1], "sessions": len(dates), "symbols": len(series),
               "baseline": baseline, "cases": selected, "signals": [asdict(s) for s in signals]}
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    status_labels = {"contracts": "满足此回撤对照", "does_not_contract": "不满足此回撤对照", "insufficient": "不足3次已确认回撤"}
    pct = lambda values: ' → '.join(f'{v:.2%}' for v in values) or '—'
    yes = lambda v: "满足" if v else "不满足"
    cards = []
    for case, audit in zip(cases, selected):
        bars = series[case["symbol"]]
        index = next(i for i, b in enumerate(bars) if b.date == case["date"])
        fixed_svg = case_chart(bars, case)
        swing_svg = swing_chart(bars[:index], audit)
        name = f'{case["symbol"]}_{case["date"]}'
        (out / "charts" / f'{name}_fixed.svg').write_text(fixed_svg, encoding="utf-8")
        (out / "charts" / f'{name}_swings.svg').write_text(swing_svg, encoding="utf-8")
        high_low = ' / '.join("先高后低" if v else "非先高后低" for v in audit["phase_high_before_low"])
        cards.append(f'''<section><h2>{case['symbol']} · {case['date']}</h2>
        <table><tr><th>对照</th><th>三段数值</th><th>判断</th></tr>
        <tr><td>原20/10/5日区间振幅</td><td>{pct(audit['fixed_widths'])}</td><td>原形态已通过</td></tr>
        <tr><td>等长5/5/5日区间振幅</td><td>{pct(audit['equal_5_widths'])}</td><td>{yes(audit['equal_5_contracts'])}</td></tr>
        <tr><td>等长10/10/10日区间振幅</td><td>{pct(audit['equal_10_widths'])}</td><td>{yes(audit['equal_10_contracts'])}</td></tr>
        <tr><td>原三段日内振幅均值</td><td>{pct(audit['mean_daily_ranges'])}</td><td>{yes(audit['mean_daily_range_contracts'])}</td></tr>
        <tr><td>最后至多3次已确认收盘回撤</td><td>{pct(audit['last_three_depths'])}</td><td>{status_labels[audit['swing_status']]}</td></tr></table>
        <p>原三段极值顺序：{high_low}。不足3次表示证据不足，不等同于“确定没有收缩”。</p>
        <div class="chart">{fixed_svg}</div><div class="chart">{swing_svg}</div>
        <p><a href="charts/{name}_fixed.svg">原窗口图</a> · <a href="charts/{name}_swings.svg">收盘回撤图</a></p></section>''')
    count_table = ''.join(f'<tr><td>{label}</td><td>{counts[key]}</td></tr>' for key, label in (
        ("fixed_setup_stock_days", "原趋势资格及完整收缩形态通过"), ("equal_5_contracts", "同时满足5/5/5日振幅收缩"),
        ("equal_10_contracts", "同时满足10/10/10日振幅收缩"), ("mean_daily_range_contracts", "同时满足三段日内振幅均值收缩"),
        ("swing_contracts", "最后3次已确认收盘回撤逐次收缩"), ("swing_does_not_contract", "已有至少3次回撤，但不满足递减幅度"),
        ("swing_insufficient", "不足3次已确认回撤")))
    page = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VCP 形态口径审计</title>
    <style>body{{font:16px/1.7 system-ui;max-width:1120px;margin:auto;padding:24px;background:#f5f7f6;color:#243d38}}section{{background:white;padding:24px;border-radius:12px;margin:24px 0}}.notice{{padding:18px;background:#fff0cc}}table{{border-collapse:collapse;width:100%}}td,th{{padding:10px;text-align:left;border-bottom:1px solid #ddd}}.chart{{overflow-x:auto}}svg{{width:100%;min-width:760px;height:auto}}a{{color:#176b65}}</style>
    <h1>VCP 形态口径审计</h1><p>{dates[0]}—{dates[-1]} · {len(series)}只股票 · 原策略和参数不变</p>
    <p class="notice">固定窗口振幅变小，不自动等于连续回撤变浅。本报告用三种独立口径检查这种差别；它们都是探索性对照，不能当成VCP真伪判定或新的买入信号。</p>
    <section><h2>全体形态通过日，而不只看6个边界案例</h2><table><tr><th>口径</th><th>股票日数量</th></tr>{count_table}</table>
    <p>前3种对照可以重叠，不能相加；最后3种回撤状态互斥，总数等于原形态通过日。一个股票可在多个交易日被计数，不是独立样本。详细展开 {len(cases)} 个仅缺放量条件的案例。</p></section>
    <section><h2>如何解释对照</h2><p>所有收缩比较均要求后段不超过前段的 {cfg.contraction_ratio:.0%}。等长窗口改变了覆盖区间，只能显示结论是否依赖原切法，不能单独证明窗口长度是原因。日内振幅均值用（高−低）÷收盘逐日计算再平均，减少区间长度和趋势漂移的直接影响。</p>
    <p>收盘拐点严格比较左右各2日，确认日为右侧第2日。全部数据截止案例前一交易日；同类连续拐点保留更极端者，最后3次高点到低点回撤用于比较。未确认的末端不参与；日内高低点不等于收盘拐点。极值顺序使用原三段内首次最高/最低值，同日极值也不推断日内先后。</p>
    <p>这些口径与原模型有分歧时，结论是“原代理不等价于该对照”，不能推出VCP无效，也不能据此直接替换策略或降低放量门槛。</p></section>
    <section><h2>控制样例：没有收盘回撤，也能通过原形态函数</h2><p>构造35个交易日：收盘从10开始，每日上涨0.1，最高/最低分别为当日收盘±0.05；20/10/5日三段日均成交量分别为1200万、800万、400万。</p>
    <p>三段区间振幅为16.74% → 7.72% → 3.72%，末段/首段均量为1/3，满足原默认配置的形态函数。然而收盘始终上涨，完全没有高点到低点的收盘回撤。该反例已加入自动测试，只检验形态函数，不声称满足全部交易资格或估计真实误判率。</p></section>
    {''.join(cards) if cards else '<section>没有仅缺放量条件的案例。</section>'}
    <section><h2>复核文件</h2><p><a href="setup_audit.csv">全体形态通过日</a> · <a href="case_audit.csv">案例对照</a> · <a href="case_pivots.csv">拐点与确认日期</a> · <a href="case_declines.csv">完整回撤记录</a> · <a href="summary.json">方案、参数与来源摘要</a></p><p>本报告不计算收益，未改变原交易信号。当前数据已参与探索；新规则须先锁定，再使用未参与选规则的数据验证。</p></section></html>'''
    (out / "report.html").write_text(page, encoding="utf-8")
    return {"report": str((out / "report.html").resolve()), "counts": counts,
            "case_statuses": [{"symbol": r["symbol"], "date": r["date"], "status": r["swing_status"]} for r in selected]}
