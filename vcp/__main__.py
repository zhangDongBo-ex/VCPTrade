import argparse
import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from . import __version__
from .data import load_bars, load_benchmark
from .demo import create_demo
from .engine import backtest
from .report import save_report
from .strategy import Config, generate_signals


def main():
    parser = argparse.ArgumentParser(description="A 股 VCP CSV 研究原型（不连接券商）")
    sub = parser.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo", help="生成合成行情并运行两种策略")
    demo.add_argument("--out", default="output/demo")
    run = sub.add_parser("backtest", help="验证 CSV 并运行回测")
    run.add_argument("--bars", required=True)
    run.add_argument("--benchmark", required=True)
    run.add_argument("--data-kind", required=True, choices=["synthetic", "historical"])
    run.add_argument("--out", default="output/backtest")
    run.add_argument("--config", help="覆盖默认参数的 JSON 对象")
    sub.add_parser("config", help="打印完整默认参数")
    fetch = sub.add_parser("fetch", help="下载指定主板股票的真实行情；不是全市场股票池")
    fetch.add_argument("--symbols", nargs="+", required=True)
    fetch.add_argument("--start", required=True)
    fetch.add_argument("--end", required=True)
    fetch.add_argument("--out", default="data/baostock")
    fetch.add_argument("--refresh", action="store_true")
    fixed = sub.add_parser("fetch-sample", help="按事先保存的固定名单下载")
    fixed.add_argument("--sample", required=True)
    fixed.add_argument("--out", default="data/fixed-sample")
    fixed.add_argument("--refresh", action="store_true")
    diagnose = sub.add_parser("diagnose", help="不改变参数，统计筛选条件淘汰过程")
    diagnose.add_argument("--bundle", required=True)
    diagnose.add_argument("--out", default="output/diagnostics")
    diagnose.add_argument("--config")
    diagnose.add_argument("--baseline-bundle", help="相同日期和基准的子集样本，用于比较扩样结果")
    review = sub.add_parser("review-cases", help="绘制边界案例并探索单一放量阈值的信号敏感性")
    review.add_argument("--bundle", required=True)
    review.add_argument("--plan", required=True)
    review.add_argument("--out", default="output/case-review")
    review.add_argument("--config")
    morphology = sub.add_parser("audit-shape", help="对照固定窗口、等长窗口和已确认收盘回撤")
    morphology.add_argument("--bundle", required=True)
    morphology.add_argument("--plan", required=True)
    morphology.add_argument("--out", default="output/shape-audit")
    morphology.add_argument("--config")
    freeze = sub.add_parser("lock-candidate", help="独占创建候选C1规则锁，禁止覆盖已有实验")
    freeze.add_argument("--sample", required=True)
    freeze.add_argument("--validation-end", required=True)
    freeze.add_argument("--out", required=True)
    compare = sub.add_parser("compare-candidate", help="按冻结规则对照原信号与候选C1")
    compare.add_argument("--bundle", required=True)
    compare.add_argument("--lock", required=True)
    compare.add_argument("--phase", choices=["development", "validation"], required=True)
    compare.add_argument("--out", required=True)
    scan = sub.add_parser("scan", help="离线筛选真实行情，不计算收益")
    scan.add_argument("--bundle", required=True)
    scan.add_argument("--out", default="output/real-screening")
    scan.add_argument("--config")
    prepare = sub.add_parser("prepare-backtest", help="合并经核实的执行补充字段，生成严格回测 CSV")
    prepare.add_argument("--bundle", required=True)
    prepare.add_argument("--execution", required=True)
    prepare.add_argument("--out", default="data/prepared")
    actions = sub.add_parser("fetch-actions", help="下载与行情包对应的分红和复权事件")
    actions.add_argument("--bundle", required=True)
    actions.add_argument("--out", default="data/actions")
    actions.add_argument("--refresh", action="store_true")
    enrich = sub.add_parser("build-execution", help="构建受限主板研究模型的执行数据和审计记录")
    enrich.add_argument("--bundle", required=True)
    enrich.add_argument("--actions", required=True)
    enrich.add_argument("--out", default="data/prepared-model")
    enrich.add_argument("--supplements", help="带公告来源的缺失权益事件补充JSON")
    args = parser.parse_args()
    if args.command == "lock-candidate":
        from .candidate import lock_candidate
        print(json.dumps(lock_candidate(args.sample, args.validation_end, args.out), ensure_ascii=False, indent=2))
        return
    if args.command == "compare-candidate":
        from .candidate import compare_bundle
        print(json.dumps(compare_bundle(args.bundle, args.lock, args.phase, args.out), ensure_ascii=False, indent=2))
        return
    if args.command == "fetch-sample":
        from .baostock_source import download
        sample = json.loads(Path(args.sample).read_text(encoding="utf-8-sig"))
        if sample.get("schema") != 1:
            raise ValueError("样本名单版本无效")
        download(sample["symbols"], sample["start"], sample["end"], args.out, args.refresh, sample)
        return
    if args.command == "fetch-actions":
        from .baostock_source import download_actions
        download_actions(args.bundle, args.out, args.refresh)
        return
    if args.command == "build-execution":
        from .execution_data import build_execution
        print(json.dumps(build_execution(args.bundle, args.actions, args.out, args.supplements), ensure_ascii=False, indent=2))
        return
    if args.command == "fetch":
        from .baostock_source import download
        download(args.symbols, args.start, args.end, args.out, args.refresh)
        return
    if args.command == "prepare-backtest":
        from .research import prepare_backtest
        print(json.dumps(prepare_backtest(args.bundle, args.execution, args.out), ensure_ascii=False))
        return
    if args.command == "config":
        print(json.dumps(asdict(Config()), ensure_ascii=False, indent=2))
        return
    cfg = Config()
    if args.command == "demo":
        create_demo(Path(args.out) / "input")
        args.bars = str(Path(args.out) / "input/bars.csv")
        args.benchmark = str(Path(args.out) / "input/benchmark.csv")
        args.data_kind = "synthetic"
    elif getattr(args, "config", None):
        cfg = Config(**json.loads(Path(args.config).read_text(encoding="utf-8-sig")))
    cfg.validate()
    if args.command == "audit-shape":
        from .morphology import audit_bundle
        print(json.dumps(audit_bundle(args.bundle, args.out, cfg, args.plan), ensure_ascii=False, indent=2))
        return
    if args.command == "review-cases":
        from .case_review import review_bundle
        print(json.dumps(review_bundle(args.bundle, args.out, cfg, args.plan), ensure_ascii=False, indent=2))
        return
    if args.command == "diagnose":
        from .diagnostics import diagnose_bundle
        print(json.dumps(diagnose_bundle(args.bundle, args.out, cfg, args.baseline_bundle), ensure_ascii=False, indent=2))
        return
    if args.command == "scan":
        from .research import scan_bundle
        summary = scan_bundle(args.bundle, args.out, cfg)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        print(f'Report: {Path(args.out).resolve() / "report.html"}')
        return
    provenance_path = Path(args.bars).parent / "provenance.json"
    provenance = None
    if provenance_path.exists():
        provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
        if provenance.get("status") == "blocked":
            raise ValueError("此目录的执行数据构建未通过审计，不能使用残留 CSV 回测")
        for key, file in (("bars_sha256", args.bars), ("benchmark_sha256", args.benchmark)):
            if key in provenance and provenance[key] != hashlib.sha256(Path(file).read_bytes()).hexdigest():
                raise ValueError("执行审计与输入 CSV 摘要不一致，需重新构建")
    dates, series = load_bars(args.bars)
    benchmark = load_benchmark(args.benchmark, dates)
    if len(dates) < 221:
        raise ValueError("至少需要 221 个交易日；前 220 日用于指标预热")
    signals = generate_signals(series, benchmark, cfg)
    results = {s: backtest(dates, series, signals, cfg, s) for s in ("breakout", "pullback")}
    metadata = {"engine_version": __version__, "slippage_model": "separate_cash_cost",
                "data_kind": args.data_kind, "start": dates[0], "end": dates[-1],
                "sessions": len(dates), "symbols": len(series), "warmup_sessions": 220,
                "bars_sha256": hashlib.sha256(Path(args.bars).read_bytes()).hexdigest(),
                "benchmark_sha256": hashlib.sha256(Path(args.benchmark).read_bytes()).hexdigest()}
    if provenance:
        metadata["execution_provenance"] = provenance
    save_report(args.out, results, signals, cfg, metadata)
    for s, result in results.items():
        r = result["summary"]
        print(f'{s}: signals={r["signal_count"]}, closed={r["closed_trades"]}, return={r["total_return"]:.2%}')
    print(f'Data: {args.data_kind}; report: {Path(args.out).resolve() / "report.html"}')


if __name__ == "__main__":
    try:
        main()
    except (ValueError, TypeError, KeyError, OSError) as exc:
        raise SystemExit(f"输入或配置错误: {exc}") from exc
