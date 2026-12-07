import html
import json
from dataclasses import asdict
from pathlib import Path
from .data import write_csv


def save_report(directory, results, signals, cfg, metadata):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    signal_rows = [asdict(s) for s in signals]
    write_csv(directory / "signals.csv", signal_rows, ["date", "symbol", "strategy", "reference", "stop", "score", "reason"])
    write_csv(directory / "latest_candidates.csv", [s for s in signal_rows if s["date"] == metadata["end"]],
              ["date", "symbol", "strategy", "reference", "stop", "score", "reason"])
    payload = {"metadata": metadata, "config": asdict(cfg), "results": {s: r["summary"] for s, r in results.items()}}
    (directory / "summary.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    sections = []
    for strategy, result in results.items():
        for name, columns in {
            "equity": ["date", "cash", "market_value", "receivables", "equity", "positions"],
            "trades": ["symbol", "strategy", "entry_date", "exit_date", "entry_price", "exit_price", "exit_shares", "pnl", "entry_fees", "exit_fees", "entry_slippage", "exit_slippage", "r_multiple", "reason"],
            "events": ["date", "symbol", "event"],
        }.items():
            write_csv(directory / f"{strategy}_{name}.csv", result[name], columns)
        (directory / f"{strategy}_positions.json").write_text(json.dumps(result["positions"], ensure_ascii=False, indent=2), encoding="utf-8")
        (directory / f"{strategy}_receivables.json").write_text(json.dumps(result.get("receivables", []), ensure_ascii=False, indent=2), encoding="utf-8")
        s = result["summary"]
        values = [p["equity"] for p in result["equity"]]
        lo, hi = min(values), max(values)
        points = " ".join(f"{40 + i * 720 / max(1, len(values)-1):.1f},{180 - (v-lo)*140/max(1,hi-lo):.1f}" for i, v in enumerate(values))
        wins = "—" if s["win_rate"] is None else f'{s["win_rate"]:.1%}'
        no_trades = '<p class="notice">本样本未发生交易，不能评估策略盈利能力。</p>' if not s["closed_trades"] and not s["open_positions"] else ''
        sections.append(f'''<section><h2>{"VCP 突破" if strategy == "breakout" else "突破后缩量回踩"}</h2>
        {no_trades}
        <div class="metrics"><p>区间收益<strong>{s["total_return"]:.2%}</strong></p><p>最大回撤<strong>{s["max_drawdown"]:.2%}</strong></p><p>平仓笔数<strong>{s["closed_trades"]}</strong></p><p>胜率<strong>{wins}</strong></p></div>
        <svg viewBox="0 0 800 220" role="img" aria-label="账户权益曲线，纵轴为人民币，横轴为样本交易日"><text x="40" y="22">权益范围 ¥{lo:,.0f}–¥{hi:,.0f}</text><polyline fill="none" stroke="#176b65" stroke-width="3" points="{points}"/><text x="40" y="210">{metadata["start"]}</text><text x="650" y="210">{metadata["end"]}</text></svg>
        <p>信号 {s["signal_count"]} 个 · 期末未平仓 {s["open_positions"]} 笔 · 已实现盈亏 ¥{s["realized_pnl"]:,.2f}</p>
        <p>{html.escape(s["note"])}</p><p>成交价格记录开盘价或止损触发价；滑点单列为现金成本，已计入盈亏，不使用当日后续高低价修正开盘成交。</p><a href="{strategy}_trades.csv">交易记录</a> · <a href="{strategy}_events.csv">成交与拒单日志</a> · <a href="{strategy}_equity.csv">每日权益</a></section>''')
    label = "合成数据 · 仅验证程序，不代表真实收益" if metadata["data_kind"] == "synthetic" else "导入历史数据 · 尚未独立核验数据完整性及样本外表现"
    assumptions = metadata.get("execution_provenance", {}).get("assumptions", [])
    model_notice = '<p class="notice">执行模型：' + html.escape('；'.join(assumptions)) + '</p>' if assumptions else ''
    document = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>A 股 VCP 研究报告</title>
    <style>body{{font:16px/1.7 system-ui,sans-serif;background:#f3f5f3;color:#233430;max-width:960px;margin:auto;padding:32px}}h1{{font-size:32px}}section{{background:white;border-radius:14px;padding:24px;margin:22px 0}}.notice{{background:#fff0cc;padding:18px;border-radius:10px}}.metrics{{display:flex;gap:32px;flex-wrap:wrap}}strong{{display:block;font-size:25px}}svg{{width:100%;max-height:270px}}svg text{{font:13px system-ui;fill:#50645d}}a{{color:#176b65}}</style>
    <h1>A 股 VCP 研究原型</h1><p class="notice">{label}</p>{model_notice}<p>两个策略使用各自独立的初始资金，结果不可相加。全部参数是研究假设，不是 J Law 原版。</p>
    {''.join(sections)}<section><h2>复现与限制</h2><p>20/10/5 日窗口是形态代理，尚未实现真实波段识别。日线撮合不能重建盘口排队；涨跌停附近采用保守拒单。现金分红按提供的派息日到账，未覆盖退市清算、复杂送转及真实差别化补税。</p>
    <p>历史回测必须使用当时股票池、状态与完整交易日，不能只导入今天仍上市的股票。当前导入器会拒绝中途消失的股票，无法自动证明股票池完整。</p>
    <a href="summary.json">参数、数据摘要与统计</a> · <a href="signals.csv">全部信号</a> · <a href="latest_candidates.csv">最后交易日候选</a></section></html>'''
    (directory / "report.html").write_text(document, encoding="utf-8")

