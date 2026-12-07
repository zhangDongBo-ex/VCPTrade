"""Explicit-date C2 refresh, isolated snapshots and a last-successful report index."""
import argparse
import hashlib
import html
import json
import os
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from experiments.c2_daily_review import run_review
from experiments.c2_changes import build_update_comparison
from experiments.c2_readiness import DataNotReady, check_readiness
from experiments.c2_rule_lock import observation_period, read_c2_lock
from vcp.baostock_source import atomic_json, digest, download, download_actions
from vcp.candidate import read_lock
from vcp.data import validate_date
from vcp.research import read_bundle


SHANGHAI = timezone(timedelta(hours=8))
STAGE_NAMES = {"starting": "准备输入", "readiness": "检查基准日线是否就绪", "prices": "下载行情", "validate_prices": "核对行情覆盖",
               "actions": "下载权益", "review": "核对权益并生成报告", "changes": "比较前一交易日变化", "complete": "完成"}


def stamp():
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


def render_index(state):
    attempt, success = state["latest_attempt"], state.get("last_success")
    esc = html.escape
    status = {"running": "正在更新", "waiting_data": "等待供应商数据，本次未生成新报告", "failed": "本次更新未完成", "complete": "本次更新完成"}[attempt["status"]]
    issues = ''.join(f'<li>{esc(issue)}</li>' for issue in attempt.get("issues", []))
    coverage_link = f'<p><a href="{esc(attempt["coverage"], quote=True)}">逐股行情覆盖缺口</a></p>' if attempt.get("coverage") else ""
    readiness_link = f'<p><a href="{esc(attempt["readiness"], quote=True)}">基准日期预检记录</a></p>' if attempt.get("readiness") else ""
    experiment = ""
    if attempt.get("c2_experiment_name"):
        experiment = f'<p>研究版本：<b>{esc(attempt["c2_experiment_name"])}</b> · {esc(attempt["observation_period"]["label"])} · <a href="runs/{esc(attempt["run_id"])}/references/c2_lock.json">规则锁</a></p>'
    last = '<p>尚无成功报告。</p>'
    if success:
        mode = "联网下载" if success["mode"] == "online" else "本地快照复现"
        counts = success["counts"]
        last = f'''<p><b>行情截至 {esc(success["end"])}</b> · {mode} · 成功记录 {esc(success["finished_at"])}</p>
<p>突破 {counts.get("breakout", 0)} · 回踩 {counts.get("pullback", 0)} · 形态通过未触发 {counts.get("setup", 0)} · 资格通过但形态未通过 {counts.get("shape_failed", 0)} · 资格未通过 {counts.get("ineligible", 0)}</p>
<p><a href="{esc(success["report"], quote=True)}">打开该日期的观察报告</a></p>'''
        if success.get("changes"):
            last += f'<p><a href="{esc(success["changes"], quote=True)}">查看与前一交易日的变化</a>（使用同一快照重算）</p>'
        elif success.get("changes_status") == "insufficient_previous_history":
            last += '<p>前一交易日的预热历史不足，未生成两日对比。</p>'
        if success.get("c2_experiment_name"):
            last += f'<p>研究版本：{esc(success["c2_experiment_name"])} · {esc(success["observation_period"]["label"])}</p>'
        else:
            last += '<p>该旧报告生成时尚未绑定独立C2规则锁。</p>'
    return f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>C2 更新状态</title>
<style>body{{font:17px/1.8 system-ui,"Microsoft YaHei",sans-serif;max-width:1000px;margin:auto;padding:28px;background:#f4f7f6;color:#243d38}}section{{background:white;border-radius:12px;padding:24px;margin:22px 0}}.notice{{background:#fff0cc;padding:16px}}a{{color:#176b65}}li{{overflow-wrap:anywhere}}</style>
<h1>C2 数据更新与观察报告</h1><p class="notice">{status}。请求截止日 {esc(attempt["end"])}，阶段：{STAGE_NAMES[attempt["stage"]]}。这是供应商日线快照，后续仍可能修订；不是实时行情或收益验证。</p>
<section><h2>本次运行</h2><p>开始于 {esc(attempt["started_at"])} · {"联网下载" if attempt["mode"] == "online" else "本地快照复现"}</p>{experiment}<ul>{issues}</ul>{coverage_link}{readiness_link}<p><a href="runs/{esc(attempt["run_id"])}/run.json">运行记录</a> · <a href="state.json">完整更新状态</a></p></section>
<section><h2>最近成功日期的报告</h2>{last}<p>失败运行不会替换成功报告；重跑更早日期不会让最近成功日期倒退。每次输入和结果均单独保存。当前页面不会自动刷新，可重新打开查看运行状态。</p></section></html>'''


def publish(root, state):
    atomic_json(root / "state.json", state)
    target = root / "report.html"
    temp = target.with_name(f"report.{os.getpid()}.tmp")
    temp.write_text(render_index(state), encoding="utf-8")
    temp.replace(target)


def validate_coverage(bundle, lock, start, end):
    data, dates, series, _ = read_bundle(bundle)
    if data["start"] != start or data["end"] != end or dates[-1] != end:
        raise ValueError("行情未精确覆盖请求截止交易日，不自动退回更早日期")
    if set(data["symbols"]) != set(lock["sample"]["symbols"]) or set(series) != set(lock["sample"]["symbols"]):
        raise ValueError("固定股票名单不完整，不得删股")
    if any(len(bars) < 221 or bars[-1].date != end for bars in series.values()):
        raise ValueError("逐股截止日期不一致或不足220日预热加当日")
    return digest(data)


def coverage_diagnostic(bundle):
    """Describe missing dates in a checksummed failed snapshot; never mark it valid."""
    envelope = json.loads(Path(bundle).read_text(encoding="utf-8"))
    data = envelope["payload"]
    if envelope.get("sha256") != digest(data) or data.get("schema") != 1:
        raise ValueError("缺口诊断拒绝摘要或版本不符的行情包")
    dates = {r["calendar_date"] for r in data["calendar"] if r["is_trading_day"] == "1" and data["start"] <= r["calendar_date"] <= data["end"]}
    benchmark = {r["date"] for r in data["benchmark"]}
    stocks = []
    for symbol, stock in sorted(data["stocks"].items()):
        row = {"symbol": symbol}
        for kind in ("raw", "adjusted"):
            actual = {r["date"] for r in stock[kind]}
            row[kind + "_last"] = max(actual, default=None)
            row[kind + "_missing_dates"] = sorted(dates - actual)
        stocks.append(row)
    return {"status": "coverage_diagnostic_only_not_validation", "bundle_sha256": digest(data),
            "requested_end": data["end"], "calendar_last": max(dates, default=None),
            "benchmark_last": max(benchmark, default=None), "benchmark_missing_dates": sorted(dates - benchmark),
            "stocks": stocks}


def attach_coverage(root, run_dir, attempt):
    diagnostic = coverage_diagnostic(run_dir / "prices" / "bundle.json")
    diagnostic.update(diagnosed_at=stamp(), inspector_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    atomic_json(run_dir / "prices" / "coverage.json", diagnostic)
    attempt["coverage"] = f'runs/{attempt["run_id"]}/prices/coverage.json'
    count = sum(bool(r["raw_missing_dates"] or r["adjusted_missing_dates"]) for r in diagnostic["stocks"])
    explanation = (f'覆盖缺口：交易日历截至{diagnostic["calendar_last"]}，基准截至{diagnostic["benchmark_last"]}；'
                   f'{count}/{len(diagnostic["stocks"])}只股票缺少区间内原始或复权日线。数据未到齐时，请稍后全新运行，不复用该批不完整缓存。')
    if explanation not in attempt["issues"]:
        attempt["issues"].append(explanation)


def run_update(args):
    validate_date(args.end)
    if args.end > datetime.now(SHANGHAI).date().isoformat():
        raise ValueError("请求截止日不能晚于上海当前日期")
    if bool(args.offline_bundle) != bool(args.offline_actions):
        raise ValueError("本地复现必须同时指定行情包和权益包")
    root = Path(args.out).resolve()
    root.mkdir(parents=True, exist_ok=True)
    guard = root / "update.lock"
    try:
        handle = guard.open("x", encoding="utf-8")
    except FileExistsError as exc:
        raise ValueError(f"此输出目录已有更新锁：{guard}；请等待正在运行的任务，异常退出时先核实进程再清理锁") from exc
    with handle:
        handle.write(json.dumps({"pid": os.getpid(), "started_at": stamp()}))
    run_dir, state, attempt, previous_success = None, None, None, None
    try:
        state = json.loads((root / "state.json").read_text(encoding="utf-8")) if (root / "state.json").exists() else {"schema": 1, "last_success": None}
        if state.get("schema") != 1:
            raise ValueError("更新状态格式版本无效")
        previous_success = state.get("last_success")
        run_id = datetime.now(SHANGHAI).strftime("%Y%m%dT%H%M%S") + "-" + uuid4().hex[:8]
        run_dir = root / "runs" / run_id
        run_dir.mkdir(parents=True)
        attempt = {"run_id": run_id, "end": args.end, "status": "running", "stage": "starting",
                   "started_at": stamp(), "mode": "offline" if args.offline_bundle else "online", "issues": []}
        def checkpoint(stage):
            attempt["stage"] = stage
            atomic_json(run_dir / "run.json", attempt)
            state["latest_attempt"] = dict(attempt)
            publish(root, state)
            print(f'C2 {args.end}: {STAGE_NAMES[stage]}', flush=True)
        checkpoint("starting")
        refs = run_dir / "references"
        refs.mkdir()
        for name, source in (("c1_lock.json", args.lock), ("c2_lock.json", getattr(args, "c2_lock", "reference_data/candidate_c2_lock.json")),
                             ("supplements.json", args.supplements), ("evidence.json", args.evidence)):
            shutil.copy2(source, refs / name)
        lock, lock_hash = read_lock(refs / "c1_lock.json")
        c2, c2_hash = read_c2_lock(refs / "c2_lock.json", refs / "c1_lock.json", refs / "supplements.json", refs / "evidence.json")
        attempt.update(c2_lock_sha256=c2_hash, c2_experiment_name=c2["experiment_name"],
                       observation_period=observation_period(c2, args.end))
        start = lock["validation"]["history_start"]
        if args.end < start:
            raise ValueError("请求日期早于固定预热起点")
        sources = run_dir / "sources"
        sources.mkdir()
        attempt.update(history_start=start, c1_lock_sha256=lock_hash, source_sha256={})
        for name in ("c2_update.py", "c2_daily_review.py", "c2_volume_basis.py", "c2_readiness.py", "c2_changes.py", "c2_rule_lock.py"):
            p = Path(__file__).with_name(name)
            shutil.copy2(p, sources / name)
            attempt["source_sha256"][name] = hashlib.sha256(p.read_bytes()).hexdigest()
        prices, actions = run_dir / "prices", run_dir / "actions"
        prices.mkdir()
        actions.mkdir()
        bundle_path, actions_path = prices / "bundle.json", actions / "actions.json"
        cache_parent = getattr(args, "cache_from_run", None)
        if cache_parent:
            if args.offline_bundle or not re.fullmatch(r"\d{8}T\d{6}-[0-9a-f]{8}", cache_parent):
                raise ValueError("缓存续跑仅接受本目录内的联网失败运行标识")
            parent = (root / "runs" / cache_parent).resolve()
            if not parent.is_relative_to((root / "runs").resolve()):
                raise ValueError("缓存来源越出运行目录")
            record = json.loads((parent / "run.json").read_text(encoding="utf-8"))
            if (record["status"] != "failed" or record["mode"] != "online" or record.get("stage") not in {"prices", "actions"} or record["end"] != args.end
                    or record.get("c1_lock_sha256") != lock_hash or record.get("history_start") != start
                    or record.get("c2_lock_sha256") != c2_hash
                    or record["started_at"][:10] != datetime.now(SHANGHAI).date().isoformat()):
                raise ValueError("续跑缓存必须来自同日、同截止日、同预热起点及规则锁的下载阶段失败；覆盖或权益校验失败不能复用")
            for name, destination in (("prices", prices), ("actions", actions)):
                cached = parent / name / "cache"
                if cached.exists():
                    shutil.copytree(cached, destination / "cache")
            attempt["cache_parent_run"] = cache_parent
        if not args.offline_bundle:
            checkpoint("readiness")
            result = check_readiness(args.end, run_dir / "readiness")
            attempt["readiness"] = f"runs/{run_id}/readiness/result.json"
            attempt["readiness_result"] = result
            if result["status"] == "non_trading_day":
                raise ValueError("请求截止日不是交易日，请明确指定交易日；不自动回退日期")
            if result["status"] == "waiting_data":
                last = result["benchmark_last"] or "近期没有返回记录"
                raise DataNotReady(f'请求{args.end}，近期基准日线截至{last}，缺少日期：{", ".join(result["missing_dates"])}。已停止整批下载；本次未查询个股更新情况，也未生成新信号。')
        def bounded_fetch(kind, operation):
            for number in (1, 2):
                attempt[f"{kind}_attempts"] = number
                checkpoint(kind)
                try:
                    operation()
                    return
                except ValueError as exc:
                    attempt.setdefault("download_failures", []).append({"stage": kind, "attempt": number, "reason": str(exc)})
                    if number == 2:
                        raise
                    print(f'{kind}: 首次下载未完成，复用本次已校验缓存重试一次。', flush=True)
        checkpoint("prices")
        if args.offline_bundle:
            shutil.copy2(args.offline_bundle, bundle_path)
        else:
            # New cache unless an explicitly checked same-day failed run was supplied.
            bounded_fetch("prices", lambda: download(lock["sample"]["symbols"], start, args.end, prices))
        checkpoint("validate_prices")
        attempt["bundle_sha256"] = validate_coverage(bundle_path, lock, start, args.end)
        checkpoint("actions")
        if args.offline_actions:
            shutil.copy2(args.offline_actions, actions_path)
        else:
            # Sequential SDK sessions: no overlapping anonymous login/logout operations.
            bounded_fetch("actions", lambda: download_actions(bundle_path, actions))
        checkpoint("review")
        result = run_review(SimpleNamespace(bundle=str(bundle_path), actions=str(actions_path),
                                             lock=str(refs / "c1_lock.json"), supplements=str(refs / "supplements.json"),
                                             evidence=str(refs / "evidence.json"), as_of=args.end, out=str(run_dir / "review")))
        provenance_path = run_dir / "review" / "provenance.json"
        provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
        if provenance["status"] != "historical_observation_complete" or result["as_of"] != args.end:
            raise ValueError("观察报告未完成或日期不匹配")
        checkpoint("changes")
        comparison = build_update_comparison(SimpleNamespace(bundle=str(bundle_path), actions=str(actions_path),
                                                             lock=str(refs / "c1_lock.json"), supplements=str(refs / "supplements.json"),
                                                             evidence=str(refs / "evidence.json"), before=None, after=args.end,
                                                             out=str(run_dir / "changes")))
        attempt["changes_status"] = comparison["status"]
        if comparison["status"] == "two_date_comparison_complete":
            actual = hashlib.sha256((run_dir / "review" / "snapshot.json").read_bytes()).hexdigest()
            if actual != comparison["after_snapshot_sha256"]:
                raise ValueError("两日对比的后日快照与本次主报告不一致")
            attempt.update(changes=f"runs/{run_id}/changes/report.html", changes_counts=comparison["counts"],
                           changes_report_sha256=hashlib.sha256((run_dir / "changes" / "report.html").read_bytes()).hexdigest())
        elif comparison["status"] != "insufficient_previous_history":
            raise ValueError("两日对比未完成")
        _, verified_c2_hash = read_c2_lock(refs / "c2_lock.json", refs / "c1_lock.json", refs / "supplements.json", refs / "evidence.json")
        if verified_c2_hash != c2_hash:
            raise ValueError("运行期间C2规则锁发生变化，结果未发布")
        if any(hashlib.sha256(Path(__file__).with_name(n).read_bytes()).hexdigest() != h for n, h in attempt["source_sha256"].items()):
            raise ValueError("运行期间实验代码发生变化，结果未发布")
        attempt.update(status="complete", finished_at=stamp(), counts=result["counts"],
                       report=f"runs/{run_id}/review/report.html", actions_sha256=provenance["actions_sha256"],
                       report_sha256=hashlib.sha256((run_dir / "review" / "report.html").read_bytes()).hexdigest(),
                       provenance_sha256=hashlib.sha256(provenance_path.read_bytes()).hexdigest())
        if not state.get("last_success") or args.end >= state["last_success"]["end"]:
            state["last_success"] = {**attempt, "stage": "complete"}
        checkpoint("complete")
        return {"index": str(root / "report.html"), "report": str(run_dir / "review" / "report.html"),
                "as_of": args.end, "mode": attempt["mode"], "counts": result["counts"]}
    except Exception as exc:
        if attempt is not None:
            attempt.update(status="waiting_data" if isinstance(exc, DataNotReady) else "failed", finished_at=stamp(), issues=[str(exc)])
            if attempt["stage"] == "validate_prices":
                try:
                    attach_coverage(root, run_dir, attempt)
                except (ValueError, KeyError, OSError, TypeError):
                    pass  # Keep the original failure; malformed input cannot support a diagnostic.
            atomic_json(run_dir / "run.json", attempt)
            state["last_success"] = previous_success
            state["latest_attempt"] = dict(attempt)
            publish(root, state)
        raise
    finally:
        guard.unlink()


def main():
    parser = argparse.ArgumentParser(description="按明确截止日期更新完整C2样本，成功后发布观察报告")
    parser.add_argument("--end", required=True, help="必须是已提供完整日线的交易日，不自动回退")
    parser.add_argument("--out", default="output/c2-updates")
    parser.add_argument("--lock", default="reference_data/candidate_c1_lock.json")
    parser.add_argument("--c2-lock", default="reference_data/candidate_c2_lock.json")
    parser.add_argument("--supplements", default="reference_data/c2_action_supplements.json")
    parser.add_argument("--evidence", default="reference_data/c2_volume_evidence.json")
    parser.add_argument("--offline-bundle", help="显式本地复现，不联网")
    parser.add_argument("--offline-actions", help="与本地行情快照绑定的权益包")
    parser.add_argument("--cache-from-run", help="显式复用同日同请求的联网失败运行缓存；仍重新校验")
    args = parser.parse_args()
    try:
        print(json.dumps(run_update(args), ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise SystemExit(f"C2更新未完成：{exc}") from exc


if __name__ == "__main__":
    main()
