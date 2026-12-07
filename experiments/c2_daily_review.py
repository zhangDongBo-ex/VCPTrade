"""Date-explicit, signal-only C2 observation report; leaves frozen experiments intact."""
import argparse
import hashlib
import html
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from experiments.c2_volume_basis import build_volume_basis, load_actions
from vcp.baostock_source import atomic_json, digest
from vcp.candidate import EXTRA_LABELS, candidate_shape, read_lock
from vcp.data import validate_date, write_csv
from vcp.diagnostics import LABELS
from vcp.morphology import confirmed_pivots, swing_chart
from vcp.research import read_bundle
from vcp.strategy import Config, generate_signals


LABELS = {**LABELS, **EXTRA_LABELS}
STATES = {
    "breakout": "当日突破信号", "pullback": "当日回踩信号",
    "setup": "形态通过，未触发信号", "shape_failed": "资格通过，形态未通过",
    "ineligible": "资格未通过",
}


def truncate_series(series, benchmark, as_of):
    validate_date(as_of)
    if as_of not in benchmark:
        raise ValueError("观察日不在输入交易日历中；不自动使用更早日期")
    result = {}
    for symbol, bars in series.items():
        prefix = [b for b in bars if b.date <= as_of]
        if not prefix or prefix[-1].date != as_of or len(prefix) < 221:
            raise ValueError(f"{symbol}: 观察日缺少行情或不足220日预热加当日")
        result[symbol] = prefix
    if not result:
        raise ValueError("股票名单为空")
    return result, {d: value for d, value in benchmark.items() if d <= as_of}


def snapshot(series, benchmark, cfg, as_of, names=None):
    series, benchmark = truncate_series(series, benchmark, as_of)
    latest = {}
    def collect(trace):
        if trace["date"] == as_of:
            latest[trace["symbol"]] = trace
    signals = generate_signals(series, benchmark, cfg, trace=collect, shape_evaluator=candidate_shape,
                               breakout_reason="候选C2：确认回撤；量能仅按送转股数调整")
    signals = [asdict(s) for s in signals if s.date == as_of]
    rows, details = [], []
    for symbol, bars in sorted(series.items()):
        t = latest[symbol]
        checks, metrics = t["checks"], t["metrics"]
        shape = all(value for key, value in checks.items() if not key.startswith("breakout_"))
        state = ("breakout" if t["breakout"] else "pullback" if t["pullback"] else "setup" if shape
                 else "shape_failed" if t["qualified"] else "ineligible")
        failed = [k for k, v in checks.items() if not v]
        ratio = metrics["volume_5"] / metrics["volume_20"] if metrics["volume_20"] else None
        row = {"date": as_of, "symbol": symbol, "name": (names or {}).get(symbol, symbol), "state": state, "status": STATES[state],
               "qualified": t["qualified"], "setup_pass": shape,
               "breakout": t["breakout"], "pullback": t["pullback"],
               "close_raw": bars[-1].close, "dry_ratio": ratio,
               "breakout_volume_ratio": t["breakout_volume_ratio"],
               "relative_return_60": t["relative_return_60"],
               "breakout_failed_conditions": " | ".join(LABELS.get(k, k) for k in failed),
               "pullback_candidate": t["pullback_candidate"],
               "pullback_failed_conditions": " | ".join(LABELS.get(k, k) for k, v in t["pullback_checks"].items() if not v),
               "shape_start": bars[-36].date, "shape_end": bars[-2].date}
        rows.append(row)
        details.append({"row": row, "trace": t})
    if {(s["symbol"], s["strategy"]) for s in signals} != {
            (r["symbol"], strategy) for r in rows for strategy in ("breakout", "pullback") if r[strategy]}:
        raise AssertionError("观察状态与信号不一致")
    remaining, stages = list(latest.values()), []
    for key in next(iter(latest.values()))["checks"]:
        passed = [t for t in remaining if t["checks"][key]]
        stages.append({"stage": key, "label": LABELS.get(key, key), "entered": len(remaining),
                       "passed": len(passed), "first_rejected": len(remaining) - len(passed),
                       "independent_failed": sum(not t["checks"][key] for t in latest.values())})
        remaining = passed
    return rows, details, signals, stages


def render_report(rows, details, signals, stages, series, as_of, bundle_end):
    esc = html.escape
    fmt = lambda x: "不可计算" if x is None else f"{x:.3f}"
    counts = Counter(r["state"] for r in rows)
    cards = ''.join(f'<div><strong>{counts[k]}</strong><span>{v}</span></div>' for k, v in STATES.items())
    table, panels = [], []
    for item in details:
        r, trace = item["row"], item["trace"]
        symbol, state = r["symbol"], r["state"]
        table.append(f'<tr data-state="{state}" data-search="{esc(symbol + " " + r["name"], quote=True)}"><td><a href="#{esc(symbol)}">{esc(r["name"])}</a><br>{esc(symbol)}</td><td>{esc(r["status"])}</td><td>{r["close_raw"]:.2f}</td><td>{fmt(r["dry_ratio"])}</td><td>{fmt(r["breakout_volume_ratio"])}</td><td>{esc(r["breakout_failed_conditions"]) or "无"}</td></tr>')
        checks = ''.join(f'<li class="{"pass" if v else "fail"}">{"通过" if v else "未通过"} · {esc(LABELS.get(k, k))}</li>' for k, v in trace["checks"].items())
        pb = ('；'.join(f'{LABELS.get(k, k)}：{"通过" if v else "未通过"}' for k, v in trace["pullback_checks"].items())
              if trace["pullback_candidate"] else '当日不在可评估回踩状态（可能因资格、锚点、时窗或突破优先条件）。')
        history = [b for b in series[symbol] if b.date < as_of][-35:]
        chart = swing_chart(history, {"pivots": confirmed_pivots(history), "declines": trace["metrics"]["declines"]})
        panels.append(f'<details id="{esc(symbol)}"><summary>{esc(r["name"])} · {esc(symbol)} · {esc(r["status"])}</summary><p>形态窗口：{r["shape_start"]}—{r["shape_end"]}，不含观察日。红线仅显示模型使用的最后至多3次已确认回撤。</p>{chart}<h3>突破路径的逐项条件</h3><ul class="checks">{checks}</ul><h3>回踩路径</h3><p>{esc(pb)}</p><p><a href="#stocks">返回样本表</a></p></details>')
    funnel = ''.join(f'<tr><td>{esc(r["label"])}</td><td>{r["entered"]}</td><td>{r["passed"]}</td><td>{r["first_rejected"]}</td><td>{r["independent_failed"]}</td></tr>' for r in stages)
    options = ''.join(f'<option value="{k}">{v}</option>' for k, v in STATES.items())
    return f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>C2 日终观察 · {as_of}</title><style>
body{{font:16px/1.65 system-ui,"Microsoft YaHei",sans-serif;max-width:1200px;margin:auto;padding:24px;background:#f4f7f6;color:#243d38}}h1{{margin-bottom:8px}}section,details{{background:white;padding:24px;border-radius:12px;margin:22px 0}}.notice{{padding:18px;background:#fff0cc}}.cards{{display:grid;grid-template-columns:repeat(5,1fr);gap:12px}}.cards div{{background:white;padding:16px;border-radius:10px}}strong,span{{display:block}}strong{{font-size:30px}}table{{width:100%;border-collapse:collapse}}th,td{{text-align:left;padding:10px;border-bottom:1px solid #dde5e1;vertical-align:top}}th{{white-space:nowrap}}td:last-child{{min-width:260px}}.scroll{{overflow:auto}}a{{color:#176b65}}input,select{{font:inherit;padding:8px;margin:8px 12px 8px 0;max-width:100%}}summary{{cursor:pointer;font-weight:600}}svg{{width:100%;height:auto}}.checks{{columns:2;padding-left:22px}}.checks li{{break-inside:avoid}}.pass{{color:#286552}}.fail{{color:#9c443b}}[hidden]{{display:none!important}}@media(max-width:650px){{body{{padding:12px}}.cards{{grid-template-columns:repeat(2,1fr)}}section,details{{padding:16px}}.checks{{columns:1}}}}
#stock-table td:first-child{{min-width:105px}}#stock-table td:nth-child(2){{min-width:145px}}
</style><h1>C2 日终观察</h1><p>观察日 <b>{as_of}</b> · 输入快照截至 {bundle_end} · {len(rows)}只固定样本 · 收盘后判定</p>
<p class="notice">这是指定历史日期的研究快照，不是实时行情。C2尚未验证收益；固定20只便利样本不代表全市场。形态通过不等于交易信号；页面不提供委托价格，不模拟成交。</p>
<div class="cards">{cards}</div><section id="stocks"><h2>全部样本及未通过条件</h2><p>按代码排序。缩量比为此前35日末5日/首20日均量，门槛≤0.7；当日放量比为当日量/此前20日均量，门槛≥1.5。两项均使用C2股数单位。未通过条件针对突破路径，回踩路径单独查看。</p>
<label>股票 <input id="query" type="search" placeholder="输入代码或名称"></label><label>状态 <select id="state"><option value="">全部状态</option>{options}</select></label><p id="visible" aria-live="polite">显示 {len(rows)} / {len(rows)} 只</p>
<div class="scroll"><table id="stock-table"><thead><tr><th>股票</th><th>状态</th><th>原始收盘</th><th>缩量比</th><th>当日放量比</th><th>突破路径未通过条件</th></tr></thead><tbody>{''.join(table)}</tbody></table></div></section>
<section><h2>观察日突破筛选过程</h2><p>顺序淘汰数取决于检查顺序；独立失败数在全部样本中统计，各项可能重叠。回踩不要求再次满足整个突破漏斗。</p><div class="scroll"><table><tr><th>条件</th><th>进入</th><th>通过</th><th>本关淘汰</th><th>独立失败</th></tr>{funnel}</table></div></section>
<h2>逐股复核</h2><p>点击股票展开价格形态与完整条件。走势图基于后复权收盘价，首日归一为100。</p>{''.join(panels)}
<section><h2>复现与数据</h2><p><a href="watchlist.csv">全部样本CSV</a> · <a href="signals.csv">当日信号</a> · <a href="funnel.csv">当日筛选过程</a> · <a href="snapshot.json">完整判定快照</a> · <a href="provenance.json">输入与代码摘要</a></p><p>历史日期模式先截断输入，再推进突破与回踩状态；禁止用未来日期补全拐点。原始行情仍来自当前下载快照，不能证明历史当时供应商提供了相同数据。页面不改变C1、C2规则或阈值。</p></section>
<script>
const query=document.querySelector('#query'),state=document.querySelector('#state');
function filter(){{let count=0;const rows=document.querySelectorAll('#stock-table tbody tr');for(const r of rows){{r.hidden=!(r.dataset.search.toLowerCase().includes(query.value.trim().toLowerCase())&&(!state.value||r.dataset.state===state.value));if(!r.hidden)count++;}}document.querySelector('#visible').textContent=`显示 ${{count}} / ${{rows.length}} 只`;}}
query.addEventListener('input',filter);state.addEventListener('change',filter);
function openTarget(){{const target=document.getElementById(decodeURIComponent(location.hash.slice(1)));if(target&&target.tagName==='DETAILS'){{target.open=true;requestAnimationFrame(()=>target.scrollIntoView({{block:'start'}}));}}}}
window.addEventListener('hashchange',openTarget);openTarget();
</script></html>'''


def run_review(args):
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    audit = {"status": "blocked", "issues": []}
    atomic_json(out / "provenance.json", audit)
    (out / "report.html").write_text('<meta charset="utf-8"><h1>观察报告尚未生成</h1><p>请查看provenance.json。</p>', encoding="utf-8")
    try:
        lock, lock_hash = read_lock(args.lock)
        data, dates, series, benchmark = read_bundle(args.bundle)
        if set(series) != set(lock["sample"]["symbols"]):
            raise ValueError("样本名单与C1固定名单不一致，不得删股")
        source = load_actions(args.actions, data)
        as_of = args.as_of or dates[-1]
        series, benchmark = truncate_series(series, benchmark, as_of)
        supplements = json.loads(Path(args.supplements).read_text(encoding="utf-8"))
        evidence = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
        adapted, events, _ = build_volume_basis(data, series, source, supplements, evidence)
        names = {s: data["stocks"][s]["basic"][0].get("code_name", s) for s in series}
        rows, details, signals, stages = snapshot(adapted, benchmark, Config(**lock["config"]), as_of, names)
        for name, values, fields in (("watchlist", rows, list(rows[0])), ("funnel", stages, list(stages[0])),
                                     ("signals", signals, ["date", "symbol", "strategy", "reference", "stop", "score", "reason"])):
            write_csv(out / f"{name}.csv", values, fields)
        atomic_json(out / "snapshot.json", {"as_of": as_of, "stocks": details, "signals": signals,
                                             "signal_price_scale": "后复权分析价，不能直接用作委托价"})
        audit.update(status="historical_observation_complete", as_of=as_of, input_end=dates[-1],
                     symbols=len(rows), counts=dict(Counter(r["state"] for r in rows)),
                     bundle_sha256=digest(data), actions_sha256=digest(source), c1_lock_sha256=lock_hash,
                     supplements_sha256=digest(supplements), evidence_sha256=digest(evidence),
                     source_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in
                                    (Path(__file__), Path(__file__).with_name("c2_volume_basis.py"))},
                     config=lock["config"], checked_events=len(events))
        page = render_report(rows, details, signals, stages, adapted, as_of, dates[-1])
        read_lock(args.lock)
        (out / "report.html").write_text(page, encoding="utf-8")
        atomic_json(out / "provenance.json", audit)
        return {"report": str((out / "report.html").resolve()), "as_of": as_of, "counts": audit["counts"]}
    except Exception as exc:
        audit.update(status="blocked", issues=[str(exc)])
        atomic_json(out / "provenance.json", audit)
        raise


def main():
    parser = argparse.ArgumentParser(description="C2指定历史日期的日终观察报告")
    parser.add_argument("--bundle", default="data/candidate-c1-validation/bundle.json")
    parser.add_argument("--actions", default="data/c2-validation-actions/actions.json")
    parser.add_argument("--lock", default="reference_data/candidate_c1_lock.json")
    parser.add_argument("--supplements", default="reference_data/c2_action_supplements.json")
    parser.add_argument("--evidence", default="reference_data/c2_volume_evidence.json")
    parser.add_argument("--as-of", help="精确交易日期YYYY-MM-DD，默认输入最后一日")
    parser.add_argument("--out", default="output/c2-daily-review")
    print(json.dumps(run_review(parser.parse_args()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
