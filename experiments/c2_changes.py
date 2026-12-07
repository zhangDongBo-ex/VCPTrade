"""Compare two observation dates recomputed from one C2 input snapshot."""
import argparse
import hashlib
import html
import json
from pathlib import Path
from types import SimpleNamespace

from experiments.c2_daily_review import LABELS, STATES, run_review
from vcp.baostock_source import atomic_json
from vcp.data import validate_date, write_csv
from vcp.research import read_bundle


SIGNALS = {"breakout": "突破", "pullback": "回踩"}
OCCURRENCE = {"only_after": "仅后日出现", "only_before": "仅前日出现", "both": "两日均出现"}


def indexed_snapshot(snapshot):
    day = snapshot["as_of"]
    validate_date(day)
    indexed = {}
    for item in snapshot["stocks"]:
        row, trace = item["row"], item["trace"]
        symbol = row["symbol"]
        if symbol in indexed or trace["symbol"] != symbol or row["date"] != day or trace["date"] != day:
            raise ValueError("观察快照存在重复股票、代码或日期不一致")
        if row["state"] not in STATES or any(type(v) is not bool for v in trace["checks"].values()):
            raise ValueError("观察快照状态或条件类型无效")
        if any(row[k] != trace[k] or type(row[k]) is not bool for k in SIGNALS):
            raise ValueError("观察快照信号标记不一致")
        indexed[symbol] = item
    events = set()
    for signal in snapshot["signals"]:
        key = signal["symbol"], signal["strategy"]
        if signal["date"] != day or key in events or key[0] not in indexed or key[1] not in SIGNALS:
            raise ValueError("信号日期、股票、策略或重复记录无效")
        events.add(key)
    expected = {(s, k) for s, item in indexed.items() for k in SIGNALS if item["row"][k]}
    if events != expected or not indexed:
        raise ValueError("快照股票/信号清单不完整或不一致")
    return indexed, events


def diff_snapshots(before, after):
    if before["as_of"] >= after["as_of"]:
        raise ValueError("对比要求前日早于后日，不比较同日重跑")
    old, old_events = indexed_snapshot(before)
    new, new_events = indexed_snapshot(after)
    if set(old) != set(new):
        raise ValueError("前后股票名单不同，不能通过删股产生对比")
    rows, conditions, signals = [], [], []
    for symbol in sorted(old):
        a, b = old[symbol], new[symbol]
        at, bt = a["trace"], b["trace"]
        if set(at["checks"]) != set(bt["checks"]):
            raise ValueError("前后突破条件集合不同")
        improved, worsened = [], []
        for key, previous in at["checks"].items():
            current = bt["checks"][key]
            if previous != current:
                label = LABELS.get(key, key)
                (improved if current else worsened).append(label)
                conditions.append({"symbol": symbol, "name": b["row"]["name"], "path": "breakout",
                                   "condition": key, "label": label, "before": previous, "after": current})
        was_pb, is_pb = at["pullback_candidate"], bt["pullback_candidate"]
        pb_changed = 0
        if was_pb and is_pb:
            if set(at["pullback_checks"]) != set(bt["pullback_checks"]):
                raise ValueError("两日可评估回踩条件集合不同")
            for key, previous in at["pullback_checks"].items():
                current = bt["pullback_checks"][key]
                if previous != current:
                    conditions.append({"symbol": symbol, "name": b["row"]["name"], "path": "pullback",
                                       "condition": key, "label": LABELS.get(key, key), "before": previous, "after": current})
                    pb_changed += 1
            pb_context = f"两日均可评估，{pb_changed}项回踩条件改变"
        else:
            pb_context = ("后日进入可评估回踩状态" if is_pb else "后日不再处于可评估回踩状态" if was_pb
                          else "两日均不在可评估回踩状态")
        ar, br = a["row"], b["row"]
        state_changed = ar["state"] != br["state"]
        rows.append({"symbol": symbol, "name": br["name"], "before_date": before["as_of"], "after_date": after["as_of"],
                     "before_status": STATES[ar["state"]], "after_status": STATES[br["state"]], "state_changed": state_changed,
                     "before_signal": "、".join(SIGNALS[k] for k in SIGNALS if ar[k]) or "无",
                     "after_signal": "、".join(SIGNALS[k] for k in SIGNALS if br[k]) or "无",
                     "newly_passed": " | ".join(improved), "newly_failed": " | ".join(worsened),
                     "before_dry_ratio": ar["dry_ratio"], "after_dry_ratio": br["dry_ratio"],
                     "before_volume_ratio": ar["breakout_volume_ratio"], "after_volume_ratio": br["breakout_volume_ratio"],
                     "pullback_context": pb_context,
                     "changed": bool(state_changed or improved or worsened or was_pb != is_pb or pb_changed
                                     or any(ar[k] != br[k] for k in SIGNALS))})
    for symbol, strategy in sorted(old_events | new_events):
        a, b = (symbol, strategy) in old_events, (symbol, strategy) in new_events
        signals.append({"symbol": symbol, "name": new[symbol]["row"]["name"], "strategy": strategy,
                        "before": a, "after": b, "occurrence": "both" if a and b else "only_after" if b else "only_before"})
    for item in conditions + signals:
        item.update(before_date=before["as_of"], after_date=after["as_of"])
    counts = {"symbols": len(rows), "state_changed": sum(r["state_changed"] for r in rows),
              "condition_or_state_changed": sum(r["changed"] for r in rows),
              "breakout_condition_flips": sum(r["path"] == "breakout" for r in conditions),
              "pullback_condition_flips": sum(r["path"] == "pullback" for r in conditions),
              "signals_only_after": len(new_events - old_events), "signals_only_before": len(old_events - new_events),
              "signals_both_days": len(old_events & new_events)}
    return rows, conditions, signals, counts


def render_changes(before, after, interval, rows, conditions, signals, counts):
    esc = html.escape
    fmt = lambda v: "不可计算" if v is None else f"{v:.3f}"
    body = ''.join(f'<tr><td>{esc(r["name"])}<br>{esc(r["symbol"])}</td><td>{esc(r["before_status"])}<br>→ {esc(r["after_status"])}</td><td>{esc(r["newly_passed"]) or "无"}</td><td>{esc(r["newly_failed"]) or "无"}</td><td>{fmt(r["before_dry_ratio"])} → {fmt(r["after_dry_ratio"])}</td></tr>' for r in rows if r["changed"])
    if not body:
        body = '<tr><td colspan="5">两个日期的状态和条件判定均无变化。数值仍可能改变，详见全部股票CSV。</td></tr>'
    signal_body = ''.join(f'<tr><td>{esc(r["name"])} · {esc(r["symbol"])}</td><td>{SIGNALS[r["strategy"]]}</td><td>{OCCURRENCE[r["occurrence"]]}</td></tr>' for r in signals)
    if not signals:
        signal_body = '<tr><td colspan="3">两个观察日均无突破或回踩信号。</td></tr>'
    pb = ''.join(f'<tr><td>{esc(r["name"])} · {esc(r["symbol"])}</td><td>{esc(r["pullback_context"])}</td></tr>' for r in rows if r["pullback_context"] != "两日均不在可评估回踩状态")
    return f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>C2 两日变化 · {after}</title>
<style>body{{font:16px/1.8 system-ui,"Microsoft YaHei",sans-serif;max-width:1200px;margin:auto;padding:24px;background:#f4f7f6;color:#243d38}}section{{background:white;padding:24px;margin:24px 0;border-radius:12px}}.notice{{background:#fff0cc;padding:18px}}.scroll{{overflow:auto}}table{{width:100%;border-collapse:collapse}}td,th{{padding:12px;border-bottom:1px solid #dde5e1;text-align:left;vertical-align:top}}td:first-child{{min-width:100px}}td:nth-child(2){{min-width:160px}}a{{color:#176b65}}.cards{{display:flex;flex-wrap:wrap;gap:16px}}.cards div{{background:white;padding:16px 24px;border-radius:10px}}strong{{font-size:30px;display:block}}</style>
<h1>C2 两个观察日的变化</h1><p><b>{before} → {after}</b> · 相隔 {interval} 个输入交易日 · {len(rows)}只固定样本</p>
<p class="notice">基于同一行情与权益快照重算两个日期，只比较端点，不统计中间日期的信号。前日出现而后日未出现，不代表卖出或撤销此前信号；两日均出现也只是两个观察日各自有信号。比较不计算收益。</p>
<div class="cards"><div><strong>{counts["state_changed"]}</strong>股票状态改变</div><div><strong>{counts["condition_or_state_changed"]}</strong>状态或条件改变</div><div><strong>{counts["signals_only_after"]}</strong>仅后日出现的信号</div><div><strong>{counts["signals_only_before"]}</strong>仅前日出现的信号</div></div>
<section><h2>信号事件对照</h2><div class="scroll"><table><tr><th>股票</th><th>类型</th><th>出现情况</th></tr>{signal_body}</table></div></section>
<section><h2>发生变化的股票</h2><p>转为通过/未通过均指突破路径条件。部分条件共享前置要求：不足3次确认回撤时，后续回撤检查也会未通过，不代表实测回撤突然变大。变化项数不能视作独立事件，条件通过更多不代表获利概率更高。缩量比为C2股数单位下的末5日/首20日均量。</p><div class="scroll"><table><tr><th>股票</th><th>前日 → 后日状态</th><th>转为通过</th><th>转为未通过</th><th>缩量比</th></tr>{body}</table></div></section>
<section><h2>回踩路径</h2><p>只有两日均在可评估回踩状态时，才逐项比较回踩条件；其他情况只说明评估范围变化。{counts["pullback_condition_flips"]}项回踩条件改变。</p>{'<table>' + pb + '</table>' if pb else '<p>全部样本两日均不在可评估回踩状态。</p>'}</section>
<section><h2>逐日复核与导出</h2><p><a href="before/report.html">前日完整观察报告</a> · <a href="after/report.html">后日完整观察报告</a> · <a href="changes.csv">全部股票对照</a> · <a href="condition_changes.csv">逐项条件变化</a> · <a href="signal_changes.csv">信号对照</a> · <a href="provenance.json">输入与代码摘要</a></p><p>历史行情来自当前下载快照，后续修订可能改变重算结果。两日分别截断行情并推进突破/回踩状态，形态均排除各自观察日。样本和参数保持一致；来源不一致时停止生成对比。</p></section></html>'''


def compare_days(args):
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    audit = {"status": "blocked", "issues": []}
    atomic_json(out / "provenance.json", audit)
    (out / "report.html").write_text('<meta charset="utf-8"><h1>两日对比尚未完成</h1>', encoding="utf-8")
    try:
        script_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        _, dates, _, _ = read_bundle(args.bundle)
        after = args.after or dates[-1]
        validate_date(after)
        if after not in dates or dates.index(after) == 0:
            raise ValueError("后日不在输入交易日历中或没有前一交易日")
        before = args.before or dates[dates.index(after) - 1]
        validate_date(before)
        if before not in dates or before >= after:
            raise ValueError("前日必须是早于后日的输入交易日")
        snapshots, provenances = [], []
        for label, day in (("before", before), ("after", after)):
            run_review(SimpleNamespace(bundle=args.bundle, actions=args.actions, lock=args.lock,
                                       supplements=args.supplements, evidence=args.evidence, as_of=day, out=str(out / label)))
            snapshots.append(json.loads((out / label / "snapshot.json").read_text(encoding="utf-8")))
            provenances.append(json.loads((out / label / "provenance.json").read_text(encoding="utf-8")))
            if (snapshots[-1]["as_of"] != day or provenances[-1]["as_of"] != day
                    or provenances[-1]["status"] != "historical_observation_complete"):
                raise ValueError("逐日报告未完成或观察日与请求不一致")
        common = ("bundle_sha256", "actions_sha256", "c1_lock_sha256", "supplements_sha256", "evidence_sha256", "source_sha256", "config", "symbols")
        if any(provenances[0][k] != provenances[1][k] for k in common):
            raise ValueError("两日的输入、规则、代码或样本不同，不能视为日期变化")
        rows, conditions, signals, counts = diff_snapshots(*snapshots)
        interval = dates.index(after) - dates.index(before)
        for name, data, fields in (("changes", rows, list(rows[0])),
                                   ("condition_changes", conditions, ["symbol", "name", "path", "condition", "label", "before", "after", "before_date", "after_date"]),
                                   ("signal_changes", signals, ["symbol", "name", "strategy", "before", "after", "occurrence", "before_date", "after_date"])):
            write_csv(out / f"{name}.csv", data, fields)
        snapshot_hashes = {label: hashlib.sha256((out / label / "snapshot.json").read_bytes()).hexdigest() for label in ("before", "after")}
        if script_hash != hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
            raise ValueError("对比期间脚本发生变化，结果未发布")
        audit.update(status="two_date_comparison_complete", before=before, after=after, trading_day_interval=interval,
                     counts=counts, shared_inputs={k: provenances[0][k] for k in common}, snapshot_sha256=snapshot_hashes,
                     script_sha256=script_hash)
        (out / "report.html").write_text(render_changes(before, after, interval, rows, conditions, signals, counts), encoding="utf-8")
        atomic_json(out / "provenance.json", audit)
        return {"status": audit["status"], "report": str((out / "report.html").resolve()), "before": before,
                "after": after, "counts": counts, "after_snapshot_sha256": snapshot_hashes["after"]}
    except Exception as exc:
        audit.update(status="blocked", issues=[str(exc)])
        atomic_json(out / "provenance.json", audit)
        raise


def build_update_comparison(args):
    _, dates, series, _ = read_bundle(args.bundle)
    if args.after not in dates:
        raise ValueError("更新对比日期不在输入交易日历中")
    if dates.index(args.after) < 1 or any(sum(b.date < args.after for b in bars) < 221 for bars in series.values()):
        return {"status": "insufficient_previous_history"}
    return compare_days(args)


def main():
    parser = argparse.ArgumentParser(description="使用同一快照重算两个观察日并比较状态、条件和信号")
    parser.add_argument("--bundle", default="data/candidate-c1-validation/bundle.json")
    parser.add_argument("--actions", default="data/c2-validation-actions/actions.json")
    parser.add_argument("--lock", default="reference_data/candidate_c1_lock.json")
    parser.add_argument("--supplements", default="reference_data/c2_action_supplements.json")
    parser.add_argument("--evidence", default="reference_data/c2_volume_evidence.json")
    parser.add_argument("--before")
    parser.add_argument("--after")
    parser.add_argument("--out", default="output/c2-day-changes")
    print(json.dumps(compare_days(parser.parse_args()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
