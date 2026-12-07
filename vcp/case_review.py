"""Offline boundary-case charts and exploratory one-parameter signal sensitivity."""
import html
import json
import math
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path
from statistics import mean

from . import __version__
from .baostock_source import digest
from .data import write_csv
from .diagnostics import analyze
from .research import read_bundle
from .strategy import generate_signals


def validate_plan(plan):
    values = plan.get("thresholds")
    if plan.get("schema") != 1 or not isinstance(values, list) or not values:
        raise ValueError("敏感性方案需要 schema=1 和非空 thresholds 数组")
    if any(isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(v) or v <= 0 for v in values):
        raise ValueError("放量阈值必须为正有限数值")
    if len(values) != len(set(values)):
        raise ValueError("敏感性阈值不能重复")
    return sorted(values)


def sensitivity(series, benchmark, cfg, thresholds):
    """Rerun the entire stateful strategy; pullbacks cannot be inferred from a funnel."""
    rows, signals = [], []
    for threshold in sorted(set(thresholds) | {cfg.breakout_volume_ratio}):
        experiment_cfg = replace(cfg, breakout_volume_ratio=threshold)
        experiment_cfg.validate()
        generated = generate_signals(series, benchmark, experiment_cfg)
        counts = Counter(s.strategy for s in generated)
        rows.append({"threshold": threshold, "is_baseline": threshold == cfg.breakout_volume_ratio,
                     "breakout_signals": counts["breakout"], "pullback_signals": counts["pullback"],
                     "unique_symbols": len({s.symbol for s in generated}), "config_sha256": digest(asdict(experiment_cfg))})
        signals.extend({"threshold": threshold, **asdict(s)} for s in generated)
    return rows, signals


def boundary_cases(series, traces, cfg):
    cases = []
    for trace in traces:
        checks = trace["checks"]
        if checks["breakout_volume"] or not all(v for k, v in checks.items() if k != "breakout_volume"):
            continue
        bars = series[trace["symbol"]]
        index = next(i for i, b in enumerate(bars) if b.date == trace["date"])
        b = bars[index]
        average_volume = mean(x.volume / x.adj_factor for x in bars[index - 20:index])
        actual = b.volume / b.adj_factor
        required = average_volume * cfg.breakout_volume_ratio
        metrics = trace["metrics"]
        cases.append({"date": b.date, "symbol": b.symbol, "volume_ratio": actual / average_volume,
                      "threshold": cfg.breakout_volume_ratio, "volume_shortfall_fraction": required / actual - 1,
                      "reference_raw_volume_shares": b.volume, "comparable_volume": actual,
                      "prior_20_mean_comparable_volume": average_volume,
                      "required_comparable_volume": required,
                      "price_above_resistance_fraction": b.adjusted() / metrics["resistance"] - 1,
                      "width_20": metrics["width_20"], "width_10": metrics["width_10"], "width_5": metrics["width_5"],
                      "dry_volume_ratio": metrics["volume_5"] / metrics["volume_20"],
                      "resistance_adjusted": metrics["resistance"], "stop_adjusted": metrics["stop"],
                      "relative_return_60": trace["relative_return_60"]})
    return sorted(cases, key=lambda r: (r["date"], r["symbol"]))


def case_chart(bars, case):
    """Standalone SVG with point tooltips; never includes a post-case observation."""
    end = next(i for i, b in enumerate(bars) if b.date == case["date"])
    sample = bars[max(0, end - 59):end + 1]
    n = len(sample)
    left, right, top, bottom = 70, 1040, 62, 305
    volume_top, volume_bottom = 360, 490
    x = lambda i: left + (right - left) * i / (n - 1)
    step = (right - left) / (n - 1)
    scale = 100 / sample[0].adjusted()
    values = [b.adjusted(k) * scale for b in sample for k in ("low", "high")]
    stop = case["stop_adjusted"] * scale
    resistance = case["resistance_adjusted"] * scale
    low, high = min(min(values), stop) * .995, max(values) * 1.005
    y = lambda value: bottom - (value - low) / (high - low) * (bottom - top)
    volumes = [b.volume / b.adj_factor / case["prior_20_mean_comparable_volume"] for b in sample]
    vmax = max(max(volumes), case["threshold"]) * 1.15
    vy = lambda value: volume_bottom - value / vmax * (volume_bottom - volume_top)
    title = html.escape(f'{case["symbol"]} · {case["date"]} · 量比 {case["volume_ratio"]:.6f}')
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1100 550" role="img" aria-label="{title}">',
             f'<title>{title}</title><rect width="1100" height="550" fill="white"/>',
             '<g font-family="system-ui,Microsoft YaHei,sans-serif" font-size="12" fill="#243d38">',
             f'<text x="70" y="24" font-size="18">{title}</text>',
             '<text x="70" y="46">复权价格指数：图中首日收盘=100；仅展示截至案例日的60个交易日</text>']
    for start, length, color, label in ((n - 36, 20, "#e7f0fa", "第一段20日"), (n - 16, 10, "#e5f3eb", "第二段10日"), (n - 6, 5, "#fff1d6", "第三段5日")):
        a = x(start) - step / 2
        parts.append(f'<rect x="{a:.2f}" y="{top}" width="{step * length:.2f}" height="{bottom - top}" fill="{color}"/>')
        parts.append(f'<text x="{a + 5:.2f}" y="{top + 16}">{label}</text>')
    for i in range(5):
        value = low + (high - low) * i / 4
        yy = y(value)
        parts.append(f'<path d="M{left},{yy:.2f}H{right}" stroke="#e0e5e3"/><text x="10" y="{yy + 4:.2f}">{value:.1f}</text>')
    for value, color, label in ((resistance, "#2563a5", "35日阻力"), (stop, "#b07c32", "结构止损参考")):
        yy = y(value)
        parts.append(f'<path d="M{left},{yy:.2f}H{right}" stroke="{color}" stroke-dasharray="5 4"/><text x="{left + 5}" y="{yy - 4:.2f}" fill="{color}">{label}</text>')
    for i, b in enumerate(sample):
        xx = x(i)
        color = "#bb433c" if b.close >= b.open else "#22846e"
        o, h, l, c = [b.adjusted(k) * scale for k in ("open", "high", "low", "close")]
        tip = html.escape(f'{b.date} 复权指数 O={o:.3f} H={h:.3f} L={l:.3f} C={c:.3f}；量/案例日前20日均量={volumes[i]:.6f}')
        parts.append(f'<g><title>{tip}</title><path d="M{xx:.2f},{y(h):.2f}V{y(l):.2f}" stroke="{color}"/><rect x="{xx - step * .3:.2f}" y="{min(y(o), y(c)):.2f}" width="{step * .6:.2f}" height="{max(1, abs(y(o) - y(c))):.2f}" fill="{color}"/><rect x="{xx - step * .3:.2f}" y="{vy(volumes[i]):.2f}" width="{step * .6:.2f}" height="{volume_bottom - vy(volumes[i]):.2f}" fill="{color}"/></g>')
    for value, label, color in ((1, "此前20日均量=1", "#708078"), (case["threshold"], f'门槛={case["threshold"]:g}', "#805099")):
        parts.append(f'<path d="M{left},{vy(value):.2f}H{right}" stroke="{color}" stroke-dasharray="5 4"/><text x="{left + 5}" y="{vy(value) - 4:.2f}" fill="{color}">{label}</text>')
    parts.append('<text x="70" y="338">可比成交量 ÷ 案例日前20日均量（整张图共用该分母；量按 volume/adj_factor 近似统一尺度）</text>')
    parts.append(f'<path d="M{right},{top}V{volume_bottom}" stroke="#805099" stroke-dasharray="3 4"/>')
    for i in sorted(set([0, n - 36, n - 16, n - 6, n - 1])):
        parts.append(f'<text x="{x(i):.2f}" y="515" text-anchor="middle">{sample[i].date}</text>')
    parts.append('<text x="70" y="542">红色收阳，绿色收阴。鼠标悬停查看精确数值。案例未满足原策略全部条件。</text></g></svg>')
    return "".join(parts)


def review_bundle(bundle, out, cfg, plan_path):
    cfg.validate()
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8-sig"))
    thresholds = validate_plan(plan)
    data, dates, series, benchmark = read_bundle(bundle)
    baseline, traces, original = analyze(series, benchmark, cfg)
    cases = boundary_cases(series, traces, cfg)
    rows, signals = sensitivity(series, benchmark, cfg, thresholds)
    baseline_signals = [{k: v for k, v in s.items() if k != "threshold"} for s in signals if s["threshold"] == cfg.breakout_volume_ratio]
    if baseline_signals != [asdict(s) for s in original]:
        raise AssertionError("敏感性实验改变了基线信号")
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    chart_dir = out / "charts"
    chart_dir.mkdir(exist_ok=True)
    write_csv(out / "sensitivity.csv", rows, list(rows[0]))
    write_csv(out / "experiment_signals.csv", signals, ["threshold", "date", "symbol", "strategy", "reference", "stop", "score", "reason"])
    write_csv(out / "boundary_cases.csv", cases, list(cases[0]) if cases else ["date", "symbol", "volume_ratio", "threshold"])
    summary = {"engine_version": __version__, "mode": "exploratory_signal_sensitivity_no_returns",
               "bundle_sha256": digest(data), "config": asdict(cfg), "config_sha256": digest(asdict(cfg)),
               "plan": plan, "plan_sha256": digest(plan), "sample": data.get("sample"),
               "start": dates[0], "end": dates[-1], "symbols": len(series),
               "baseline": baseline, "cases": cases, "sensitivity": rows}
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    cards = []
    for case in cases:
        name = f'{case["symbol"]}_{case["date"]}.svg'
        svg = case_chart(series[case["symbol"]], case)
        (chart_dir / name).write_text(svg, encoding="utf-8")
        cards.append(f'''<section><h2>{case['symbol']} · {case['date']}</h2>
        <p>量比 <strong>{case['volume_ratio']:.6f}</strong>，距门槛所需量增幅 <strong>{case['volume_shortfall_fraction']:.3%}</strong>；收盘高于阻力 {case['price_above_resistance_fraction']:.3%}。</p>
        <p>三段振幅：{case['width_20']:.2%} → {case['width_10']:.2%} → {case['width_5']:.2%}；末段/首段均量 {case['dry_volume_ratio']:.3f}。</p>
        <div class="chart">{svg}</div><a href="charts/{name}">打开独立图表</a></section>''')
    table = ''.join(f'<tr><td>{r["threshold"]:g}{"（原配置）" if r["is_baseline"] else ""}</td><td>{r["breakout_signals"]}</td><td>{r["pullback_signals"]}</td><td>{r["unique_symbols"]}</td></tr>' for r in rows)
    page = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VCP 边界案例复核</title>
    <style>body{{font:16px/1.7 system-ui;max-width:1120px;margin:auto;padding:24px;background:#f5f7f6;color:#243d38}}section{{background:white;border-radius:12px;padding:24px;margin:24px 0}}.notice{{padding:18px;background:#fff0cc}}table{{border-collapse:collapse;width:100%}}td,th{{text-align:left;padding:10px;border-bottom:1px solid #ddd}}.chart{{overflow-x:auto}}svg{{width:100%;min-width:760px;height:auto}}a{{color:#176b65}}h1{{line-height:1.3}}</style>
    <h1>VCP 边界案例复核</h1><p>{dates[0]}—{dates[-1]} · {len(series)}只便利样本 · 原放量阈值 {cfg.breakout_volume_ratio:g}</p>
    <p class="notice">这是看过样本后的探索性检查，不是样本外检验。只统计信号，不计算收益、不选最优阈值、不修改默认参数。以下案例都未满足原策略全部条件。</p>
    <section><h2>仅改变放量阈值，会增加多少信号？</h2><table><tr><th>放量倍数</th><th>突破数</th><th>回踩数</th><th>涉及股票数</th></tr>{table}</table>
    <p>每档都完整重跑原策略；改变突破条件会改变回踩锚点，不能只从原漏斗倒推回踩数量。计数是信号事件，同一股票可能重复出现；更多信号不等于更好收益。</p>
    <p>原策略仅缺放量条件的案例共 {len(cases)} 个。图表截在案例当天，不用之后的涨跌替代当时的判断；“距门槛所需量增幅”=门槛量÷实际量−1。</p></section>
    {''.join(cards) if cards else '<section>当前配置没有仅缺放量条件的案例。</section>'}
    <section><h2>复核与复现</h2><p><a href="boundary_cases.csv">案例精确数值</a> · <a href="sensitivity.csv">敏感性计数</a> · <a href="experiment_signals.csv">各档全部信号</a> · <a href="summary.json">参数与来源摘要</a></p>
    <p>价格图按复权价格归一化到首日100；阴影仅覆盖信号日前20/10/5个交易日，案例日不参与收缩窗口及均量分母。35日阻力与止损线是该案例当时的计算值，复权尺度不能直接用来下单。</p>
    <p>下一步应先复核固定窗口是否合理表达目标形态，再锁定规则与未用于选参的新数据。当前20只股票及2023—2025年均已用于探索，不能再称为未见验证集。</p></section></html>'''
    (out / "report.html").write_text(page, encoding="utf-8")
    return {"report": str((out / "report.html").resolve()), "boundary_cases": len(cases), "sensitivity": rows}
