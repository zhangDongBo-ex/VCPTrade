"""C2: separate price adjustment from share-unit volume normalization, outside frozen C1."""
import argparse
import bisect
import hashlib
import html
import json
import math
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from vcp.baostock_source import atomic_json, digest, source_code
from vcp.candidate import REASON, candidate_shape, read_lock, validate_period
from vcp.data import validate_date, write_csv
from vcp.research import number, read_bundle
from vcp.strategy import Config, generate_signals


@dataclass(frozen=True)
class VolumeBasisBar:
    """Signal-only adapter: prices delegate unchanged; compatibility divisor is share factor."""
    source: object
    share_factor: float

    def __getattr__(self, name):
        return getattr(self.source, name)

    @property
    def adj_factor(self):
        return self.share_factor

    def adjusted(self, field="close"):
        return self.source.adjusted(field)


def load_actions(path, data):
    envelope = json.loads(Path(path).read_text(encoding="utf-8"))
    payload = envelope["payload"]
    if envelope.get("sha256") != digest(payload) or payload.get("schema") != 1 or payload.get("bundle_sha256") != digest(data):
        raise ValueError("权益包校验失败或不属于该行情快照")
    if set(payload["stocks"]) != set(data["symbols"]):
        raise ValueError("权益包股票名单不完整")
    return payload


def merge_identical_events(records):
    merged = {}
    for original in records:
        r = dict(original)
        d = r["dividOperateDate"]
        if d not in merged:
            r["merged_source_rows"] = 1
            merged[d] = r
            continue
        previous = merged[d]
        for key in ("code", "dividRegistDate", "dividPayDate", "dividStockMarketDate"):
            if r.get(key, "") != previous.get(key, ""):
                raise ValueError(f"{d}: 重复权益记录关键日期或代码冲突")
        for key in ("dividCashPsBeforeTax", "dividStocksPs", "dividReserveToStockPs"):
            if number(r.get(key) or "0") != number(previous.get(key) or "0"):
                raise ValueError(f"{d}: 重复权益记录经济字段冲突")
        if r.get("dividPlanDate") and previous.get("dividPlanDate") and r["dividPlanDate"] != previous["dividPlanDate"]:
            raise ValueError(f"{d}: 重复权益实施公告日期冲突")
        if not previous.get("dividPlanDate"):
            previous["dividPlanDate"] = r.get("dividPlanDate", "")
        previous["merged_source_rows"] += 1
    return list(merged.values())


def build_volume_basis(data, series, source, supplements, evidence):
    adjusted, event_audit, daily, issues = {}, [], [], []
    if supplements.get("schema") != 1 or evidence.get("schema") != 1:
        raise ValueError("补充/公告证据格式版本无效")
    official = {(r["symbol"], r["ex_date"]): r for r in evidence["records"]}
    for symbol, bars in series.items():
        try:
            code = source_code(symbol)
            raw = {r["date"]: r for r in data["stocks"][symbol]["raw"]}
            events, overrides, source_links = {}, {}, {}
            extra = [r for r in supplements.get("records", []) if r["symbol"] == symbol]
            records = list(source["stocks"][symbol]["dividends"])
            for item in extra:
                record = item["record"]
                if bars[0].date <= record["dividOperateDate"] <= bars[-1].date:
                    if not item["source_url"].startswith("https://"):
                        raise ValueError("补充事件缺少公告来源")
                    records.append(record)
                    source_links[record["dividOperateDate"]] = item["source_url"]
            for item in supplements.get("reference_cash_adjustments", []):
                if item["symbol"] != symbol or not bars[0].date <= item["ex_date"] <= bars[-1].date:
                    continue
                if item["announcement_date"] >= item["ex_date"] or not item["source_url"].startswith("https://"):
                    raise ValueError("参考价补充未在事件前公布或没有来源")
                if item["ex_date"] in overrides:
                    raise ValueError("参考价补充重复")
                overrides[item["ex_date"]] = number(item["reference_cash"])
                source_links[item["ex_date"]] = item["source_url"]
            for r in merge_identical_events(records):
                d = r["dividOperateDate"]
                validate_date(d)
                if not bars[0].date <= d <= bars[-1].date:
                    continue
                if r["code"] != code or d in events or d not in raw:
                    raise ValueError(f"{d}: 权益代码、日期或重复记录无效")
                validate_date(r["dividPlanDate"])
                if r["dividPlanDate"] >= d:
                    raise ValueError(f"{d}: 权益实施公告必须早于生效日")
                cash = number(r["dividCashPsBeforeTax"] or "0")
                multiplier = 1 + number(r["dividStocksPs"] or "0") + number(r["dividReserveToStockPs"] or "0")
                if not cash and multiplier == 1:
                    raise ValueError(f"{d}: 无有效现金或送转信息")
                if multiplier != 1 and r.get("dividStockMarketDate") != d:
                    raise ValueError(f"{d}: 新增股份上市日与除权日不同或缺失，当前信号适配器不支持")
                verified = official.get((symbol, d))
                if verified:
                    if not math.isclose(cash, verified["cash_per_share"], abs_tol=1e-9) or not math.isclose(multiplier, verified["share_multiplier"], abs_tol=1e-9):
                        raise ValueError(f"{d}: 供应商记录与已核实公告冲突")
                    if verified["published_on"] >= d or r["dividRegistDate"] != verified["record_date"]:
                        raise ValueError(f"{d}: 公告/登记日期冲突")
                    source_links[d] = verified["source_url"]
                events[d] = {"cash": cash, "reference_cash": overrides.get(d, cash), "multiplier": multiplier,
                             "announced_on": r["dividPlanDate"], "official_verified": bool(verified),
                             "listing_date": r.get("dividStockMarketDate", ""), "merged_source_rows": r["merged_source_rows"]}
            if set(overrides) - set(events):
                raise ValueError("参考价补充缺少对应权益事件")
            factors = {}
            for r in source["stocks"][symbol]["factors"]:
                d = r["dividOperateDate"]
                validate_date(d)
                if r["code"] != code or d in factors:
                    raise ValueError("价格因子代码错误或日期重复")
                factors[d] = number(r["backAdjustFactor"], True)
            factor_dates = sorted(factors)
            def factor_at(d):
                i = bisect.bisect_right(factor_dates, d) - 1
                return factors[factor_dates[i]] if i >= 0 else 1.0
            baseline = factor_at(bars[0].date)
            share_factor, previous, adapted = 1.0, None, []
            for i, bar in enumerate(bars):
                factor = factor_at(bar.date)
                if not math.isclose(factor / baseline, bar.adj_factor / bars[0].adj_factor, rel_tol=.001):
                    raise ValueError(f"{bar.date}: 价格因子与复权行情不一致")
                event = events.get(bar.date)
                if i:
                    changed = not math.isclose(factor, previous, rel_tol=1e-8)
                    if changed != bool(event):
                        raise ValueError(f"{bar.date}: 因子变化缺失权益解释或事件未对应因子")
                    reference = number(raw[bar.date]["preclose"], True)
                    expected = (bars[i - 1].close - (event["reference_cash"] if event else 0)) / (event["multiplier"] if event else 1)
                    if abs(reference - expected) > .011:
                        raise ValueError(f"{bar.date}: 前收盘参考价无法由现金/送转解释")
                    if changed and not math.isclose(factor / previous, bars[i - 1].close / reference, rel_tol=.001):
                        raise ValueError(f"{bar.date}: 价格因子倍数无法由参考价解释")
                if event:
                    share_factor *= event["multiplier"]
                    event_audit.append({"symbol": symbol, "ex_date": bar.date, **event,
                                        "price_factor_multiplier": factor / previous if i else None,
                                        "cumulative_share_factor": share_factor, "source_url": source_links.get(bar.date, ""),
                                        "prior_close": bars[i - 1].close if i else None,
                                        "preclose": raw[bar.date]["preclose"]})
                adapted.append(VolumeBasisBar(bar, share_factor))
                daily.append({"date": bar.date, "symbol": symbol, "price_factor": bar.adj_factor,
                              "share_factor": share_factor, "raw_volume": bar.volume,
                              "c1_volume": bar.volume / bar.adj_factor, "c2_volume": bar.volume / share_factor})
                previous = factor
            adjusted[symbol] = adapted
        except (ValueError, KeyError, TypeError) as exc:
            issues.append(f"{symbol}: {exc}")
    if issues:
        raise ValueError("权益核对未通过，未删除任何股票：" + "; ".join(issues))
    return adjusted, event_audit, daily


def compare_phase(data, dates, series, benchmark, adapted, lock, phase):
    start, end, evaluation = validate_period(data, dates, series, lock, phase)
    cfg = Config(**lock["config"])
    results, trace_maps, signal_rows = [], {}, []
    for variant, inputs in (("C1", series), ("C2", adapted)):
        traces = []
        signals = generate_signals(inputs, benchmark, cfg, trace=traces.append, shape_evaluator=candidate_shape,
                                   breakout_reason=REASON if variant == "C1" else "候选C2：C1价格形态；量能仅按送转股数因子调整")
        traces = [r for r in traces if start <= r["date"] <= end]
        signals = [s for s in signals if start <= s.date <= end]
        trace_maps[variant] = {(r["symbol"], r["date"]): r for r in traces}
        counts = Counter(s.strategy for s in signals)
        results.append({"phase": phase, "variant": variant, "shape_stock_days": sum(all(v for k, v in r["checks"].items() if not k.startswith("breakout_")) for r in traces),
                        "breakout_signals": counts["breakout"], "pullback_signals": counts["pullback"]})
        signal_rows.extend({"phase": phase, "variant": variant, **asdict(s)} for s in signals)
    differences, target = [], []
    for key, old in trace_maps["C1"].items():
        new = trace_maps["C2"][key]
        immutable = [k for k in old["checks"] if k not in {"volume_dry", "breakout_volume"}]
        if any(old["checks"][k] != new["checks"][k] for k in immutable):
            raise AssertionError("量能适配器改变了价格/资格条件")
        def row():
            return {"phase": phase, "symbol": key[0], "date": key[1],
                    "c1_dry_ratio": old["metrics"]["volume_5"] / old["metrics"]["volume_20"],
                    "c2_dry_ratio": new["metrics"]["volume_5"] / new["metrics"]["volume_20"],
                    "c1_dry_pass": old["checks"]["volume_dry"], "c2_dry_pass": new["checks"]["volume_dry"],
                    "c1_breakout_volume_ratio": old["breakout_volume_ratio"], "c2_breakout_volume_ratio": new["breakout_volume_ratio"],
                    "c1_breakout_volume_pass": old["checks"]["breakout_volume"], "c2_breakout_volume_pass": new["checks"]["breakout_volume"],
                    "price_and_eligibility_pass": all(old["checks"][k] for k in immutable),
                    "c1_breakout": old["breakout"], "c2_breakout": new["breakout"],
                    "c1_pullback": old["pullback"], "c2_pullback": new["pullback"]}
        if (any(old["checks"][k] != new["checks"][k] for k in ("volume_dry", "breakout_volume"))
                or old["breakout"] != new["breakout"] or old["pullback"] != new["pullback"]):
            differences.append(row())
        if key == ("600036.SH", "2024-08-21"):
            target.append(row())
    return results, signal_rows, differences, target


def run_comparison(args):
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    audit = {"status": "blocked", "model": "C2_share_basis_volume_v1", "issues": [], "phases": []}
    atomic_json(out / "provenance.json", audit)
    (out / "report.html").write_text('<meta charset="utf-8"><h1>C2尚未通过权益检查</h1><p>结果未生成，请查看provenance.json。</p>', encoding="utf-8")
    try:
        lock, lock_hash = read_lock(args.lock)
        supplements = json.loads(Path(args.supplements).read_text(encoding="utf-8"))
        evidence = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
        audit.update(c1_lock_sha256=lock_hash, script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                     supplements_sha256=digest(supplements), evidence_sha256=digest(evidence), config=lock["config"])
        comparison, events, daily, signals, differences, targets = [], [], [], [], [], []
        for phase, bundle, actions_path in (("development", args.development_bundle, args.development_actions),
                                             ("validation", args.validation_bundle, args.validation_actions)):
            data, dates, series, benchmark = read_bundle(bundle)
            source = load_actions(actions_path, data)
            adapted, event_rows, daily_rows = build_volume_basis(data, series, source, supplements, evidence)
            rows, signal_rows, changed, target = compare_phase(data, dates, series, benchmark, adapted, lock, phase)
            comparison.extend(rows)
            signals.extend(signal_rows)
            differences.extend(changed)
            targets.extend(target)
            events.extend({"phase": phase, **r} for r in event_rows)
            daily.extend({"phase": phase, **r} for r in daily_rows)
            audit["phases"].append({"phase": phase, "bundle_sha256": digest(data), "actions_sha256": digest(source),
                                    "rows": len(daily_rows), "events": len(event_rows)})
        for name, rows, empty in (("comparison", comparison, ["phase", "variant"]), ("events", events, ["phase", "symbol", "ex_date"]),
                                  ("volume_factors", daily, ["phase", "date", "symbol"]), ("signals", signals, ["phase", "variant", "date", "symbol", "strategy"]),
                                  ("condition_changes", differences, ["phase", "date", "symbol"]), ("target_case", targets, ["phase", "date", "symbol"])):
            write_csv(out / f"{name}.csv", rows, list(rows[0]) if rows else empty)
        audit.update(status="research_signal_comparison_complete", comparison=comparison, target=targets,
                     condition_change_stock_days=len(differences), official_evidence=evidence)
        read_lock(args.lock)
        atomic_json(out / "provenance.json", audit)
        table = ''.join(f'<tr><td>{"2023—2025" if r["phase"] == "development" else "2026已查看时段"}</td><td>{r["variant"]}</td><td>{r["shape_stock_days"]}</td><td>{r["breakout_signals"]}</td><td>{r["pullback_signals"]}</td></tr>' for r in comparison)
        target_table = ''.join(f'<tr><td>{r["symbol"]} · {r["date"]}</td><td>{r["c1_dry_ratio"]:.6f}</td><td>{r["c2_dry_ratio"]:.6f}</td><td>{"通过" if r["c1_dry_pass"] else "未通过"} → {"通过" if r["c2_dry_pass"] else "未通过"}</td></tr>' for r in targets)
        links = ''.join(f'<li><a href="{html.escape(r["source_url"], quote=True)}">{html.escape(r["source_title"])}</a></li>' for r in evidence["records"])
        page = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>C2 量能口径修正</title><style>body{{font:16px/1.7 system-ui;max-width:1100px;margin:auto;padding:24px;background:#f5f7f6;color:#243d38}}section{{background:white;padding:24px;margin:24px 0;border-radius:12px}}.notice{{padding:18px;background:#fff0cc}}table{{width:100%;border-collapse:collapse}}td,th{{padding:10px;text-align:left;border-bottom:1px solid #ddd}}a{{color:#176b65}}</style>
        <h1>C2：价格复权与成交量股数单位分开</h1><p class="notice">C1冻结代码与参数保留。C2是看过2026结果后的口径修正实验，不能重新声称2026是未见验证集；只比较信号，不计算收益。</p>
        <section><h2>已核实的问题</h2><p>招商银行2024-07-11每股现金分红1.972元，没有送转股。样本前收盘34.68元、除息参考价32.71元，价格因子约增加6.023%；现金分红不改变本次成交股数单位。C1把价格因子用于量能分母，导致2024-08-21的缩量判断改变。</p><table><tr><th>案例</th><th>C1量比</th><th>C2量比</th><th>0.7门槛判定</th></tr>{target_table}</table><ul>{links}</ul></section>
        <section><h2>修正方法</h2><p>价格指标继续使用原后复权OHLC；C2量能使用原始成交股数÷累计送转乘数。现金分红的股数乘数为1；送股/转增乘数=1+每股送股数+每股转增数。比亚迪2025-07-29每10股送8转12，乘数为3，新增股上市日与除权日相同，已核对公告。</p>
        <p>该因子统一历史成交股数的计量单位，不是流通股本或换手率模型。仅支持已解释的现金分红、普通送转且新增股上市日与除权日一致的情形；配股、合并、上市等待期等无法解释的记录会停止整个构建，不删股。价格因子、除权参考价与权益事件逐日核对，允许价格最小单位及来源舍入差异。</p></section>
        <section><h2>完整重跑对照</h2><table><tr><th>区间</th><th>模型</th><th>形态通过股票日</th><th>突破信号</th><th>回踩信号</th></tr>{table}</table><p>同一量能口径同时用于缩量、突破放量及回踩与突破日量的比较。价格与资格条件逐日核对完全一致。全部股票日中有 {len(differences)} 个量能条件或信号判定存在差异，详见CSV；这不等于新增交易数。</p></section>
        <section><h2>来源与限制</h2><p>两阶段共核对 {len(events)} 条区间事件（重叠年份会重复），未将供应商核对称为全量交易所认证。招行现金分红、比亚迪送转用公告独立核实；沿用茅台补充记录，并按公告增加9笔除息参考价现金扣减额解释，实际派息额不变。事件CSV保留来源链接。供应商重复记录仅在经济字段和关键日期一致时合并，并保留原记录条数；原始缓存不变。其他事件依赖供应商记录与价格勾稽。</p>
        <p><a href="comparison.csv">对照汇总</a> · <a href="target_case.csv">问题案例</a> · <a href="condition_changes.csv">所有判定变化</a> · <a href="volume_factors.csv">逐日双因子</a> · <a href="events.csv">权益核对</a> · <a href="signals.csv">信号</a> · <a href="provenance.json">代码与来源摘要</a></p></section></html>'''
        (out / "report.html").write_text(page, encoding="utf-8")
        return {"report": str((out / "report.html").resolve()), "comparison": comparison, "condition_change_stock_days": len(differences)}
    except Exception as exc:
        audit["status"] = "blocked"
        audit["issues"].append(str(exc))
        atomic_json(out / "provenance.json", audit)
        raise


def main():
    p = argparse.ArgumentParser(description="C2：独立股数因子量能口径研究")
    for arg in ("development-bundle", "development-actions", "validation-bundle", "validation-actions", "lock", "supplements", "evidence"):
        p.add_argument("--" + arg, required=True)
    p.add_argument("--out", default="output/c2-volume-basis")
    args = p.parse_args()
    print(json.dumps(run_comparison(args), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
