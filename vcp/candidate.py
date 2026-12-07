"""Frozen, opt-in signal experiment. Never changes the default strategy."""
import hashlib
import html
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from . import __version__
from .baostock_source import digest
from .data import validate_date, write_csv
from .diagnostics import LABELS
from .morphology import completed_declines, confirmed_pivots
from .research import read_bundle
from .strategy import Config, generate_signals, setup_metrics


MODEL = {
    "name": "confirmed_declines_v1", "lookback": 35, "pivot_flank": 2, "declines": 3,
    "first_depth_max": .30, "last_depth_min": .008, "last_depth_max": .08,
    "comparison": "Replace only the three fixed-window price-width tests with the last three confirmed close drawdowns.",
    "unchanged": "Eligibility, 35-day active window, last5/first20 dry volume, 35-day high resistance, last5 low stop, breakout volume 1.5, pullbacks and anchor lifecycle.",
    "timing": "Shape input ends before signal day. Both right-hand confirmation sessions must have ended. No cherry-picking earlier drawdowns.",
}
REASON = "候选C1：35日内最后3次已确认收盘回撤收缩；缩量后放量突破35日阻力"
EXTRA_LABELS = {"three_declines": "至少3次已确认收盘回撤", "first_depth": "首轮回撤不超过30%",
                "second_depth": "第二轮回撤收缩", "third_depth": "第三轮回撤收缩且在0.8%至8%内"}


def candidate_shape(history, cfg):
    metrics = setup_metrics(history)
    if metrics is None:
        return None, {"setup_history": False}
    declines = completed_declines(confirmed_pivots(history[-35:], flank=2))[-3:]
    depths = [d["depth"] for d in declines]
    enough = len(depths) == 3
    metrics = {**metrics, "declines": declines}
    checks = {"window_active": metrics["window_active"], "three_declines": enough,
              "first_depth": enough and 0 < depths[0] <= .30,
              "second_depth": enough and depths[1] <= depths[0] * cfg.contraction_ratio,
              "third_depth": enough and .008 <= depths[2] <= min(.08, depths[1] * cfg.contraction_ratio),
              "volume_dry": metrics["volume_5"] <= metrics["volume_20"] * cfg.dry_volume_ratio}
    return metrics, checks


def source_hashes():
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(Path(__file__).parent.glob("*.py"))}


def lock_candidate(sample_path, validation_end, out):
    validate_date(validation_end)
    if validation_end < "2026-01-01":
        raise ValueError("本实验验证区间从2026-01-01开始")
    sample = json.loads(Path(sample_path).read_text(encoding="utf-8-sig"))
    if sample.get("schema") != 1 or sample.get("start") != "2023-01-01" or sample.get("end") != "2025-12-31":
        raise ValueError("本实验沿用2023—2025年固定样本")
    cfg = Config()
    payload = {"schema": 1, "engine_version": __version__, "model": MODEL, "config": asdict(cfg),
               "source_sha256": source_hashes(), "sample": sample, "sample_sha256": digest(sample),
               "development": {"start": "2023-01-01", "end": "2025-12-31"},
               "validation": {"start": "2026-01-01", "end": validation_end, "history_start": "2025-01-01"},
               "limitations": ["2026是本项目尚未查看的时间段，但股票名单是在2026年选定，仍有选样/幸存者偏差；不是前瞻实盘或无偏样本外检验。",
                               "仅比较信号数量和筛选过程，不计算收益，不按结果改阈值；新规则仍需独立验证。",
                               "原35日限制、收盘拐点、严格极值及2日确认延迟均为研究假设。"],
               "policy": "锁文件使用独占创建；任何代码/规则改变均拒绝复用该锁。信号生成先用预热历史，再只统计指定评估区间。"}
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8") as stream:
        json.dump({"sha256": digest(payload), "payload": payload}, stream, ensure_ascii=False, indent=2, allow_nan=False)
    return {"lock": str(out.resolve()), "sha256": digest(payload), "validation": payload["validation"]}


def read_lock(path):
    envelope = json.loads(Path(path).read_text(encoding="utf-8"))
    payload = envelope["payload"]
    if envelope.get("sha256") != digest(payload) or payload.get("schema") != 1:
        raise ValueError("候选规则锁校验失败")
    if payload["source_sha256"] != source_hashes() or payload["model"] != MODEL:
        raise ValueError("候选规则锁与当前代码不一致，必须建立新的实验版本")
    if payload["config"] != asdict(Config()):
        raise ValueError("候选规则锁与默认配置不一致")
    return payload, envelope["sha256"]


def validate_period(data, dates, series, lock, phase):
    if phase not in {"development", "validation"}:
        raise ValueError("实验阶段无效")
    period = lock[phase]
    start, end = period["start"], period["end"]
    if set(series) != set(lock["sample"]["symbols"]):
        raise ValueError("实验股票名单与锁文件不一致，不得删股")
    if data["start"] > start or data["end"] < end or dates[-1] < end:
        raise ValueError("数据未覆盖锁定的完整评估区间；不自动截短验证期")
    evaluation = [d for d in dates if start <= d <= end]
    if not evaluation:
        raise ValueError("评估区间没有行情")
    if phase == "validation":
        if data["start"] > period["history_start"]:
            raise ValueError("验证数据未包含锁定的预热起点")
        if any(sum(b.date < start for b in bars) < 220 for bars in series.values()):
            raise ValueError("验证期前必须为每只股票保留至少220日预热")
    return start, end, evaluation


def compare_bundle(bundle, lock_path, phase, out):
    lock, lock_hash = read_lock(lock_path)
    data, dates, series, benchmark = read_bundle(bundle)
    start, end, evaluation = validate_period(data, dates, series, lock, phase)
    cfg = Config(**lock["config"])
    counts, all_signals, stages, all_traces = [], [], [], []
    for variant in ("baseline", "candidate_c1"):
        traces = []
        kwargs = {} if variant == "baseline" else {"shape_evaluator": candidate_shape, "breakout_reason": REASON}
        signals = generate_signals(series, benchmark, cfg, trace=traces.append, **kwargs)
        signals = [s for s in signals if start <= s.date <= end]
        traces = [r for r in traces if start <= r["date"] <= end]
        counter = Counter(s.strategy for s in signals)
        counts.append({"variant": variant, "evaluated_stock_days": len(traces), "qualified_stock_days": sum(r["qualified"] for r in traces),
                       "shape_stock_days": sum(all(v for k, v in r["checks"].items() if not k.startswith("breakout_")) for r in traces),
                       "breakout_signals": counter["breakout"], "pullback_signals": counter["pullback"],
                       "unique_symbols": len({s.symbol for s in signals})})
        all_signals.extend({"variant": variant, **asdict(s)} for s in signals)
        remaining = traces
        for key in traces[0]["checks"] if traces else []:
            passed = [r for r in remaining if r["checks"][key]]
            stages.append({"variant": variant, "stage": key, "label": EXTRA_LABELS.get(key, LABELS.get(key, key)),
                           "entered": len(remaining), "passed": len(passed), "first_rejected": len(remaining) - len(passed)})
            remaining = passed
        for trace in traces:
            declines = trace["metrics"].get("declines", [])
            all_traces.append({"variant": variant, "date": trace["date"], "symbol": trace["symbol"],
                               "first_failed": next((k for k, v in trace["checks"].items() if not v), ""),
                               "breakout": trace["breakout"], "pullback": trace["pullback"],
                               "last_depths": json.dumps([d["depth"] for d in declines]),
                               "last_confirmation": declines[-1]["confirmed_on"] if declines else ""})
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    write_csv(out / "comparison.csv", counts, list(counts[0]))
    write_csv(out / "signals.csv", all_signals, ["variant", "date", "symbol", "strategy", "reference", "stop", "score", "reason"])
    write_csv(out / "funnel.csv", stages, ["variant", "stage", "label", "entered", "passed", "first_rejected"])
    write_csv(out / "daily_audit.csv", all_traces, ["variant", "date", "symbol", "first_failed", "breakout", "pullback", "last_depths", "last_confirmation"])
    summary = {"engine_version": __version__, "status": "signal_comparison_complete_no_return_claim", "phase": phase,
               "evaluation_start": evaluation[0], "evaluation_end": evaluation[-1], "evaluation_sessions": len(evaluation),
               "requested_period": lock[phase], "data_start": dates[0], "data_end": dates[-1],
               "lock_sha256": lock_hash, "lock": lock, "bundle_sha256": digest(data), "comparison": counts}
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    names = {"baseline": "原固定窗口", "candidate_c1": "候选C1：确认回撤"}
    body = ''.join(f'<tr><td>{names[r["variant"]]}</td><td>{r["qualified_stock_days"]}</td><td>{r["shape_stock_days"]}</td><td>{r["breakout_signals"]}</td><td>{r["pullback_signals"]}</td></tr>' for r in counts)
    funnel_body = ''.join(f'<tr><td>{names[r["variant"]]}</td><td>{html.escape(r["label"])}</td><td>{r["entered"]}</td><td>{r["passed"]}</td><td>{r["first_rejected"]}</td></tr>' for r in stages)
    phase_name = "已用于探索的开发期" if phase == "development" else "锁定规则后的新时间段检查"
    document = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VCP 候选C1对照</title>
    <style>body{{font:16px/1.7 system-ui;max-width:1100px;margin:auto;padding:24px;background:#f5f7f6;color:#243d38}}section{{background:white;padding:24px;border-radius:12px;margin:24px 0}}.notice{{background:#fff0cc;padding:18px}}table{{width:100%;border-collapse:collapse}}td,th{{padding:10px;border-bottom:1px solid #ddd;text-align:left}}a{{color:#176b65}}</style>
    <h1>原模型与候选C1对照</h1><p>{phase_name} · {evaluation[0]}—{evaluation[-1]} · {len(series)}只股票</p>
    <p class="notice">只比较信号，不计算收益，不选择最优参数。股票名单事后选定，存在选样和幸存者偏差；新时间段也不能视为无偏样本外检验或前瞻实盘。</p>
    <section><h2>只替换价格形态定义</h2><p>C1要求此前35日最后3次已确认收盘回撤逐次收缩：首轮≤30%，后轮≤前轮80%，末轮为0.8%–8%。拐点严格比较左右各2日，全部确认必须发生在信号日前。</p>
    <p>其他规则保持原样：趋势与流动性、末5日/首20日缩量、35日最高阻力、末5日低点止损、1.5倍突破放量、突破后的回踩及锚点失效。仅新增独立实验命令，默认回测继续使用原模型。</p></section>
    <section><h2>信号比较</h2><table><tr><th>模型</th><th>资格通过股票日</th><th>形态通过股票日</th><th>突破</th><th>回踩</th></tr>{body}</table><p>形态和资格以股票日计数；同一股票可重复出现。先用数据包历史预热并生成信号，再仅统计锁定评估期；不会把2025年预热信号计入2026年。</p></section>
    <section><h2>逐项筛选</h2><table><tr><th>模型</th><th>条件</th><th>进入</th><th>通过</th><th>本关淘汰</th></tr>{funnel_body}</table></section>
    <section><h2>可复核记录</h2><p><a href="comparison.csv">比较汇总</a> · <a href="signals.csv">全部信号</a> · <a href="funnel.csv">筛选过程</a> · <a href="daily_audit.csv">逐日判定与确认日</a> · <a href="summary.json">冻结规则与来源摘要</a></p><p>规则锁摘要：{lock_hash}。代码和参数均与冻结锁核对；更改后不能复用同一实验锁。</p></section></html>'''
    (out / "report.html").write_text(document, encoding="utf-8")
    return {"report": str((out / "report.html").resolve()), "phase": phase, "comparison": counts}
