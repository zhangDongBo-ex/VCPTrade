"""Post-validation volume diagnostics outside the frozen vcp source tree."""
import argparse
import hashlib
import html
import json
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean

from vcp.baostock_source import digest
from vcp.candidate import REASON, candidate_shape, read_lock, validate_period
from vcp.data import write_csv
from vcp.morphology import confirmed_pivots, swing_chart
from vcp.research import read_bundle
from vcp.strategy import Config, generate_signals


OMITTED = {"volume_dry", "breakout_price", "breakout_extension", "breakout_volume"}
PLAN = {
    "name": "c1_post_validation_volume_audit_v1",
    "scope": "已查看C1验证结果后的解释性分析；不修改冻结代码，不生成新策略，不计算收益。",
    "population": "全部通过资格及C1价格收缩条件的股票日，包括通过和未通过缩量的记录。",
    "fixed_ratio": "此前35日中末5日均量/首20日均量；分别计算原始股数和volume/adj_factor。",
    "wave_ratio": "末次已确认回撤均量/首次已确认回撤均量；高点日至低点日均含端点，使用日均值而非总量。",
    "events": "同股票、相同3组高低点日期合并；它们是形态标识，不承诺统计独立性。",
    "counterfactual": "只检查其他全部突破条件是否同时满足；不推导回踩、不模拟成交或收益。",
}


def event_key(symbol, declines):
    return symbol + "|" + "|".join(f'{d["high_date"]}>{d["low_date"]}' for d in declines)


def volume_metrics(history, trace, cfg):
    window = history[-35:]
    if len(window) != 35 or window[-1].date >= trace["date"]:
        raise ValueError("量能窗口须包含35日且严格结束于观察日前")
    declines = trace["metrics"]["declines"]
    if len(declines) != 3 or any(d["confirmed_on"] >= trace["date"] for d in declines):
        raise ValueError("量能诊断仅接受观察日前已确认的3次回撤")
    raw = lambda bars: mean(b.volume for b in bars)
    comparable = lambda bars: mean(b.volume / b.adj_factor for b in bars)
    first, last = window[:20], window[-5:]
    waves = []
    for d in declines:
        bars = [b for b in window if d["high_date"] <= b.date <= d["low_date"]]
        if not bars or bars[0].date != d["high_date"] or bars[-1].date != d["low_date"]:
            raise ValueError("回撤区间端点不在量能窗口内")
        waves.append({**d, "sessions": len(bars), "mean_raw_volume": raw(bars), "mean_comparable_volume": comparable(bars)})
    denominators = (raw(first), comparable(first), waves[0]["mean_raw_volume"], waves[0]["mean_comparable_volume"])
    if min(denominators) <= 0:
        raise ValueError("量能比较的分母必须大于零")
    fixed_raw, fixed = raw(last) / denominators[0], comparable(last) / denominators[1]
    wave_raw, wave = waves[-1]["mean_raw_volume"] / denominators[2], waves[-1]["mean_comparable_volume"] / denominators[3]
    other = all(v for k, v in trace["checks"].items() if k != "volume_dry")
    wave_pass = waves[-1]["mean_comparable_volume"] <= cfg.dry_volume_ratio * denominators[3]
    row = {"date": trace["date"], "symbol": trace["symbol"], "event_key": event_key(trace["symbol"], declines),
           "fixed_window_start": window[0].date, "first20_end": first[-1].date,
           "last5_start": last[0].date, "history_end": window[-1].date,
           "fixed_raw_ratio": fixed_raw, "fixed_comparable_ratio": fixed,
           "wave_raw_ratio": wave_raw, "wave_comparable_ratio": wave,
           "fixed_first20_mean": comparable(first), "fixed_last5_mean": comparable(last),
           "factor_relative_span": max(b.adj_factor for b in window) / min(b.adj_factor for b in window) - 1,
           "dry_threshold": cfg.dry_volume_ratio,
           "fixed_dry_pass": trace["checks"]["volume_dry"], "raw_fixed_dry_pass": raw(last) <= cfg.dry_volume_ratio * denominators[0],
           "wave_dry_pass": wave_pass,
           "price_breakout": trace["checks"]["breakout_price"], "breakout_volume_pass": trace["checks"]["breakout_volume"],
           "breakout_volume_ratio": trace["breakout_volume_ratio"],
           "other_breakout_checks_pass": other,
           "wave_shadow_breakout": other and wave_pass,
           "frozen_breakout": trace["breakout"],
           "last5_overlap_last_wave_sessions": sum(declines[-1]["high_date"] <= b.date <= declines[-1]["low_date"] for b in last)}
    return row, waves


def summarize_events(rows):
    groups = defaultdict(list)
    for r in rows:
        groups[r["event_key"]].append(r)
    return [{"event_key": key, "symbol": group[0]["symbol"], "first_observed": min(r["date"] for r in group),
             "last_observed": max(r["date"] for r in group), "observed_stock_days": len(group),
             "fixed_ratio_min": min(r["fixed_comparable_ratio"] for r in group),
             "fixed_ratio_max": max(r["fixed_comparable_ratio"] for r in group),
             "wave_ratio": group[0]["wave_comparable_ratio"],
             "fixed_pass_days": sum(r["fixed_dry_pass"] for r in group),
             "wave_pass_days": sum(r["wave_dry_pass"] for r in group),
             "without_dry_breakout_days": sum(r["other_breakout_checks_pass"] for r in group)}
            for key, group in sorted(groups.items())]


def inspect_phase(data, dates, series, benchmark, lock, phase):
    start, end, evaluation = validate_period(data, dates, series, lock, phase)
    cfg = Config(**lock["config"])
    traces = []
    signals = generate_signals(series, benchmark, cfg, trace=traces.append,
                               shape_evaluator=candidate_shape, breakout_reason=REASON)
    positions = {s: {b.date: i for i, b in enumerate(bars)} for s, bars in series.items()}
    rows, waves, snapshots = [], [], {}
    for trace in traces:
        if not start <= trace["date"] <= end or not all(v for k, v in trace["checks"].items() if k not in OMITTED):
            continue
        history = series[trace["symbol"]][:positions[trace["symbol"]][trace["date"]]]
        row, wave_rows = volume_metrics(history, trace, cfg)
        rows.append(row)
        waves.extend({"date": row["date"], "symbol": row["symbol"], "wave": i + 1, **w} for i, w in enumerate(wave_rows))
        snapshots.setdefault(row["event_key"], (history, trace))
    groups = summarize_events(rows)
    counter = Counter(s.strategy for s in signals if start <= s.date <= end)
    if sum(r["frozen_breakout"] for r in rows) != counter["breakout"]:
        raise AssertionError("诊断记录与冻结突破信号不一致")
    counts = {"price_shape_stock_days": len(rows), "distinct_pivot_groups": len(groups),
              "fixed_dry_days": sum(r["fixed_dry_pass"] for r in rows),
              "wave_dry_days": sum(r["wave_dry_pass"] for r in rows),
              "raw_vs_comparable_fixed_pass_disagreements": sum(r["fixed_dry_pass"] != r["raw_fixed_dry_pass"] for r in rows),
              "without_dry_breakout_days": sum(r["other_breakout_checks_pass"] for r in rows),
              "wave_shadow_breakout_days": sum(r["wave_shadow_breakout"] for r in rows),
              "frozen_breakout_signals": counter["breakout"], "frozen_pullback_signals": counter["pullback"],
              "max_abs_raw_comparable_ratio_difference": max((abs(r["fixed_raw_ratio"] - r["fixed_comparable_ratio"]) for r in rows), default=0)}
    return {"phase": phase, "evaluation_start": evaluation[0], "evaluation_end": evaluation[-1],
            "bundle_sha256": digest(data), "counts": counts, "events": groups}, rows, waves, snapshots


def volume_chart(history, row, waves):
    bars = history[-35:]
    base = row["fixed_first20_mean"]
    values = [b.volume / b.adj_factor / base for b in bars]
    ceiling = max(max(values), 1) * 1.15
    x = lambda i: 65 + 970 * i / 34
    y = lambda value: 220 - value / ceiling * 150
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1100 305" role="img" aria-label="回撤区间与固定缩量窗口">',
             '<rect width="1100" height="305" fill="white"/><g font-family="system-ui,Microsoft YaHei,sans-serif" font-size="12" fill="#243d38">',
             '<text x="65" y="22" font-size="16">成交量与两种分段口径</text><text x="65" y="44">每柱=volume/adj_factor，再除以固定首20日均量；只显示观察日前数据。</text>']
    for index, wave in enumerate(waves):
        a = next(i for i, b in enumerate(bars) if b.date == wave["high_date"])
        b = next(i for i, b in enumerate(bars) if b.date == wave["low_date"])
        xx, width = x(a) - 10, x(b) - x(a) + 20
        color = ("#dfebf6", "#ddf1e6", "#fff0cb")[index]
        parts.append(f'<rect x="{xx:.2f}" y="62" width="{width:.2f}" height="158" fill="{color}"/><text x="{xx:.2f}" y="59">回撤{index + 1}</text>')
    for i, (bar, value) in enumerate(zip(bars, values)):
        parts.append(f'<rect x="{x(i) - 6:.2f}" y="{y(value):.2f}" width="12" height="{220 - y(value):.2f}" fill="#398575"><title>{bar.date}：{value:.6f}</title></rect>')
    for level in (0.7, 1):
        parts.append(f'<path d="M65,{y(level):.2f}H1035" stroke="#805099" stroke-dasharray="4 4"/><text x="15" y="{y(level) + 4:.2f}">{level:g}</text>')
    for a, b, color, label in ((0, 19, "#2674a3", "固定首20日：均量分母"), (30, 34, "#bb6541", "固定末5日")):
        parts.append(f'<path d="M{x(a):.2f},238H{x(b):.2f}" stroke="{color}" stroke-width="4"/><text x="{(x(a) + x(b)) / 2:.2f}" y="257" text-anchor="middle" fill="{color}">{label}</text>')
    for i in (0, 19, 30, 34):
        parts.append(f'<text x="{x(i):.2f}" y="282" text-anchor="middle">{bars[i].date}</text>')
    parts.append('<text x="65" y="302">阴影为实际高点至低点（含端点）；0.7线用于观察尺度，缩量条件比较的是均值，非每根量柱。</text></g></svg>')
    return ''.join(parts)


def run_audit(development_bundle, validation_bundle, lock_path, out):
    lock, lock_hash = read_lock(lock_path)
    summaries, all_rows, all_waves, validation_snapshots = [], [], [], {}
    for phase, bundle in (("development", development_bundle), ("validation", validation_bundle)):
        summary, rows, waves, snapshots = inspect_phase(*read_bundle(bundle), lock, phase)
        summaries.append(summary)
        all_rows.extend({"phase": phase, **r} for r in rows)
        all_waves.extend({"phase": phase, **r} for r in waves)
        if phase == "validation":
            validation_snapshots = snapshots
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "charts").mkdir(exist_ok=True)
    write_csv(out / "daily_volume_checks.csv", all_rows, list(all_rows[0]) if all_rows else ["phase", "date", "symbol"])
    write_csv(out / "wave_volume_checks.csv", all_waves, list(all_waves[0]) if all_waves else ["phase", "date", "symbol"])
    events = [{"phase": s["phase"], **e} for s in summaries for e in s["events"]]
    write_csv(out / "event_groups.csv", events, list(events[0]) if events else ["phase", "event_key"])
    disagreements = [r for r in all_rows if r["fixed_dry_pass"] != r["raw_fixed_dry_pass"]]
    write_csv(out / "volume_basis_disagreements.csv", disagreements, list(all_rows[0]) if all_rows else ["phase", "date", "symbol"])
    summary = {"audit_version": "1.0", "audit_script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
               "plan": PLAN, "lock_sha256": lock_hash, "frozen_config": lock["config"], "phases": summaries}
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    comparisons = ''.join(f'<tr><td>{"2023—2025开发期" if s["phase"] == "development" else "2026已查看时段"}</td><td>{s["counts"]["price_shape_stock_days"]}</td><td>{s["counts"]["distinct_pivot_groups"]}</td><td>{s["counts"]["fixed_dry_days"]}</td><td>{s["counts"]["wave_dry_days"]}</td><td>{s["counts"]["without_dry_breakout_days"]}</td></tr>' for s in summaries)
    cards = []
    for event in summaries[1]["events"]:
        key = event["event_key"]
        history, trace = validation_snapshots[key]
        rows = [r for r in all_rows if r["phase"] == "validation" and r["event_key"] == key]
        first = rows[0]
        waves = [r for r in all_waves if r["phase"] == "validation" and r["symbol"] == first["symbol"] and r["date"] == first["date"]]
        details = {"pivots": confirmed_pivots(history[-35:]), "declines": trace["metrics"]["declines"]}
        price_svg, volume_svg = swing_chart(history, details), volume_chart(history, first, waves)
        name = f'{event["symbol"]}_{event["first_observed"]}'
        (out / "charts" / f'{name}_price.svg').write_text(price_svg, encoding="utf-8")
        (out / "charts" / f'{name}_volume.svg').write_text(volume_svg, encoding="utf-8")
        table = ''.join(f'<tr><td>{r["date"]}</td><td>{r["fixed_comparable_ratio"]:.6f}</td><td>{r["fixed_raw_ratio"]:.6f}</td><td>{r["wave_comparable_ratio"]:.6f}</td><td>{"是" if r["price_breakout"] else "否"}</td><td>{r["breakout_volume_ratio"]:.3f}</td></tr>' for r in rows)
        cards.append(f'''<section><h2>{event['symbol']}：{event['first_observed']}—{event['last_observed']}</h2><p>同一组3次回撤被观察 {event['observed_stock_days']} 个股票日，不是 {event['observed_stock_days']} 个独立机会。图表取首次观察日前的快照。</p>
        <div class="scroll"><table><tr><th>观察日</th><th>固定缩量比</th><th>原始股数缩量比</th><th>回撤均量比</th><th>收盘已突破</th><th>当日突破量比</th></tr>{table}</table></div>
        <p>固定缩量比=末5日/首20日均量；回撤均量比=末轮/首轮回撤均量；两者均与0.7对照。当日突破量比=当日/此前20日均量，与1.5对照，不要混用这两个条件。</p>
        <p>35日内复权因子最大相对变化 {max(r['factor_relative_span'] for r in rows):.8%}；首次观察的末5日与末轮回撤重叠 {first['last5_overlap_last_wave_sessions']} 日。</p>
        <div class="chart">{price_svg}</div><div class="chart">{volume_svg}</div><p><a href="charts/{name}_price.svg">独立价格图</a> · <a href="charts/{name}_volume.svg">独立量能图</a></p></section>''')
    validation = summaries[1]["counts"]
    basis_rows = ''.join(f'<tr><td>{r["date"]}</td><td>{r["symbol"]}</td><td>{r["fixed_raw_ratio"]:.6f}</td><td>{r["fixed_comparable_ratio"]:.6f}</td><td>{r["factor_relative_span"]:.3%}</td><td>{"是" if r["price_breakout"] else "否"}</td></tr>' for r in disagreements)
    page = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>C1 缩量条件诊断</title>
    <style>body{{font:16px/1.7 system-ui;max-width:1120px;margin:auto;padding:24px;background:#f5f7f6;color:#243d38}}section{{background:white;padding:24px;border-radius:12px;margin:24px 0}}.notice{{padding:18px;background:#fff0cc}}table{{border-collapse:collapse;width:100%}}td,th{{text-align:left;padding:10px;border-bottom:1px solid #ddd}}.scroll,.chart{{overflow-x:auto}}svg{{width:100%;min-width:760px;height:auto}}a{{color:#176b65}}</style>
    <h1>C1 缩量条件诊断</h1><p class="notice">本次是看过2026结果后的解释性分析。冻结C1代码、参数与原信号均未改变；波段量比只是对照，不是已验证的新规则。</p>
    <section><h2>价格形态通过后，缩量在哪一步失败？</h2><div class="scroll"><table><tr><th>区间</th><th>价格形态股票日</th><th>不同回撤组合</th><th>固定缩量通过日</th><th>波段缩量通过日</th><th>去掉缩量后满足其余突破条件日</th></tr>{comparisons}</table></div>
    <p>各行都包含所有价格形态通过日，没有只挑缩量失败的样本。回撤组合按股票和3组高低点日期合并，仍可能彼此重叠，不能当作统计独立样本。波段对照比较日均量，避免不同波段时长造成总量差异。</p>
    <p>2026共有 {validation['price_shape_stock_days']} 个观察日、{validation['distinct_pivot_groups']} 组回撤；原始股数与模型可比量对固定缩量是否通过的分歧为 {validation['raw_vs_comparable_fixed_pass_disagreements']} 天。完全去掉缩量后，满足其余全部突破条件的仍为 {validation['without_dry_breakout_days']} 天。</p></section>
    {''.join(cards) if cards else '<section>2026没有价格形态通过日。</section>'}
    <section><h2>原始股数与模型变换是否改变判定？</h2><p>全部价格形态通过日中，有 {len(disagreements)} 个股票日的固定缩量判定不同。下表保留所有分歧；具体因子变化的权益来源尚未在此诊断中核实。</p><div class="scroll"><table><tr><th>观察日</th><th>股票</th><th>原始股数量比</th><th>模型可比量比</th><th>因子相对变化</th><th>已突破阻力</th></tr>{basis_rows}</table></div><a href="volume_basis_disagreements.csv">下载全部口径分歧</a></section>
    <section><h2>解释边界</h2><p>volume/价格复权因子是现有模型的可比量近似，不等于已核实的股数调整因子。原始股数对照只检验这些窗口的判定是否受该变换影响，不能据此证明所有权益事件附近的量能处理正确。</p>
    <p>去掉缩量的数字仅表示其他静态突破条件是否同时满足；不生成新的回踩信号，不模拟成交或收益。不能根据这一个形态组合挑选新阈值，也不能将已查看的2026时段再次称为未见数据。</p>
    <p><a href="daily_volume_checks.csv">逐日完整量比与条件</a> · <a href="wave_volume_checks.csv">每轮回撤量能</a> · <a href="event_groups.csv">合并后的回撤组合</a> · <a href="summary.json">冻结锁与诊断来源</a></p></section></html>'''
    (out / "report.html").write_text(page, encoding="utf-8")
    read_lock(lock_path)
    return {"report": str((out / "report.html").resolve()), "phases": [{"phase": s["phase"], **s["counts"]} for s in summaries]}


def main():
    parser = argparse.ArgumentParser(description="冻结C1之外的量能诊断")
    parser.add_argument("--development-bundle", required=True)
    parser.add_argument("--validation-bundle", required=True)
    parser.add_argument("--lock", required=True)
    parser.add_argument("--out", default="output/c1-volume-audit")
    args = parser.parse_args()
    print(json.dumps(run_audit(args.development_bundle, args.validation_bundle, args.lock, args.out), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
