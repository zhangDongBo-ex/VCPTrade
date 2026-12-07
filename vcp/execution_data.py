"""Restricted, explicitly modelled 2023–2025 mature main-board cash-only adapter."""
import hashlib
import json
import math
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from .baostock_source import digest, atomic_json, source_code
from .data import validate_date, write_csv
from .research import EXECUTION_FIELDS, read_bundle, prepare_backtest, number

ASSUMPTIONS = [
    "仅支持2023–2025年已上市至少250交易日、非ST且无停牌的主板样本，不能推广到特殊交易日",
    "涨跌停为供应商前收盘参考价乘以±10%并四舍五入到分的规则推导值，不是交易所逐日报价",
    "可交易标记仅表示模型资格；假设常规交易日开盘可成交，未验证盘口排队",
    "仅支持现金分红，按税前金额的20%预留税额；不等同于真实按持股期限补税",
    "除息日确认应收分红，派息日在模型开盘前可用；若派息日非交易日，下一交易日可用",
    "指定股票样本，不代表历史全市场股票池；零交易结果不能证明策略有效",
]
SOURCES = [
    "https://investor.szse.cn/knowledge/stock/deal/t20180801_553961.html",
    "https://www.sse.com.cn/lawandrules/sselawsrules2025/repeal/rules/c/c_20250612_10824490.shtml",
    "https://www.chinatax.gov.cn/n810341/n810755/c1797427/content.html",
    "https://pypi.org/project/baostock/",
]


def price_limits(reference):
    reference = Decimal(str(reference))
    if not reference.is_finite() or reference <= 0:
        raise ValueError("无效的前收盘参考价")
    up = (reference * Decimal('1.10')).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    down = (reference * Decimal('.90')).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    return float(up), float(down)


def build_execution(bundle, actions, out, supplements=None):
    data, dates, series, _ = read_bundle(bundle)
    envelope = json.loads(Path(actions).read_text(encoding="utf-8"))
    source = envelope["payload"]
    if envelope.get("sha256") != digest(source) or source.get("bundle_sha256") != digest(data):
        raise ValueError("权益数据校验失败或与行情包不匹配")
    if set(source["stocks"]) != set(series):
        raise ValueError("权益数据证券清单不完整")
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    audit = {"status": "blocked", "model": "mature_mainboard_cash_only_v1",
             "bundle_sha256": digest(data), "actions_sha256": digest(source),
             "assumptions": ASSUMPTIONS, "sources": SOURCES, "issues": [], "cash_events": 0}
    # A failed rebuild must not let an earlier dataset look newly approved.
    atomic_json(out / "provenance.json", audit)
    extra_records, reference_adjustments = {}, {}
    if supplements:
        supplement_data = json.loads(Path(supplements).read_text(encoding="utf-8"))
        if supplement_data.get("schema") != 1:
            raise ValueError("补充事件格式版本不兼容")
        audit["supplements_sha256"] = digest(supplement_data)
        audit["supplement_sources"] = []
        for item in supplement_data["records"]:
            symbol = item["symbol"]
            if symbol not in series:
                continue
            row = item["record"]
            validate_date(row["dividOperateDate"])
            if not dates[0] <= row["dividOperateDate"] <= dates[-1]:
                continue
            if not item["source_url"].startswith("https://") or not item["source_title"]:
                raise ValueError("补充事件必须带来源网址和公告标题")
            extra_records.setdefault(symbol, []).append(row)
            audit["supplement_sources"].append({"symbol": symbol, "date": row["dividOperateDate"],
                                               "url": item["source_url"], "title": item["source_title"]})
        for item in supplement_data.get("reference_cash_adjustments", []):
            symbol, d = item["symbol"], item["ex_date"]
            validate_date(d)
            validate_date(item["announcement_date"])
            if symbol not in series or not dates[0] <= d <= dates[-1]:
                continue
            if (symbol, d) in reference_adjustments or item["announcement_date"] >= d:
                raise ValueError("参考价扣减补充重复或公告日期无效")
            if not item["source_url"].startswith("https://") or not item["source_title"]:
                raise ValueError("参考价扣减补充必须带来源")
            reference_adjustments[(symbol, d)] = number(item["reference_cash"], True)
            audit["supplement_sources"].append({"symbol": symbol, "date": d,
                                               "url": item["source_url"], "title": item["source_title"]})
    rows, event_rows = [], []
    if dates[0] < "2023-01-01" or dates[-1] > "2025-12-31":
        audit["issues"].append("自动规则仅核对了2023–2025样本范围")
    for symbol, bars in series.items():
        try:
            code = source_code(symbol)
            raw = {r["date"]: r for r in data["stocks"][symbol]["raw"]}
            factors = {}
            for r in source["stocks"][symbol]["factors"]:
                d = r["dividOperateDate"]
                validate_date(d)
                if r["code"] != code or d in factors:
                    raise ValueError("复权事件代码不符或日期重复")
                factors[d] = number(r["backAdjustFactor"], True)
            actions_by_date = {}
            for r in source["stocks"][symbol]["dividends"] + extra_records.get(symbol, []):
                d = r["dividOperateDate"]
                validate_date(d)
                if not dates[0] <= d <= dates[-1]:
                    continue
                if d not in raw or r["code"] != code or d in actions_by_date:
                    raise ValueError(f"{d}: 分红事件日期重复/不在日历中/代码不符")
                if number(r["dividStocksPs"] or "0") != 0 or number(r["dividReserveToStockPs"] or "0") != 0:
                    raise ValueError(f"{d}: 含送转股，当前模型不支持")
                gross = number(r["dividCashPsBeforeTax"], True)
                for key in ("dividRegistDate", "dividPayDate", "dividPlanDate"):
                    validate_date(r[key])
                idx = dates.index(d)
                if idx == 0 or r["dividRegistDate"] != dates[idx - 1]:
                    raise ValueError(f"{d}: 登记日不是样本内前一交易日，不能直接确认持仓权益")
                if r["dividPayDate"] < d or r["dividPlanDate"] > r["dividRegistDate"]:
                    raise ValueError(f"{d}: 派息/实施公告日期异常")
                actions_by_date[d] = (gross, r["dividPayDate"])
                event_rows.append({"symbol": symbol, "ex_date": d, "record_date": r["dividRegistDate"],
                                   "pay_date": r["dividPayDate"], "gross_per_share": gross,
                                   "reference_cash_adjustment": reference_adjustments.get((symbol, d), gross),
                                   "model_tax_reserve": gross * .2, "model_net_per_share": gross * .8})
            if any(s == symbol and d not in actions_by_date for s, d in reference_adjustments):
                raise ValueError("参考价扣减补充没有对应分红事件")
            ordered = sorted(factors.items())
            factor, cursor, baseline, previous_factor = 1.0, 0, None, None
            for i, b in enumerate(bars):
                if b.is_st or b.suspended or b.listed_days < 250 or b.volume <= 0:
                    raise ValueError(f"{b.date}: ST/停牌/上市时长/零成交不满足常规主板模型")
                while cursor < len(ordered) and ordered[cursor][0] <= b.date:
                    factor = ordered[cursor][1]
                    cursor += 1
                if baseline is None:
                    baseline = factor
                normalized = factor / baseline
                if not math.isclose(normalized, b.adj_factor / bars[0].adj_factor, rel_tol=.001):
                    raise ValueError(f"{b.date}: 官方因子序列与后复权行情不匹配")
                gross, pay = actions_by_date.get(b.date, (0, ""))
                reference = number(raw[b.date]["preclose"], True)
                if i:
                    changed = not math.isclose(factor, previous_factor, rel_tol=1e-8)
                    if changed != bool(gross):
                        raise ValueError(f"{b.date}: 因子事件与现金分红不一一对应，可能缺失配股/送转/分红")
                    reference_cash = reference_adjustments.get((symbol, b.date), gross)
                    if abs(bars[i - 1].close - reference_cash - reference) > .011:
                        raise ValueError(f"{b.date}: 前收盘参考价不能由已知现金分红解释")
                up, down = price_limits(reference)
                if b.high > up + .001 or b.low < down - .001:
                    raise ValueError(f"{b.date}: OHLC超出推导涨跌停，可能是特殊规则日")
                rows.append({"date": b.date, "symbol": symbol, "adj_factor": normalized,
                             "limit_up": up, "limit_down": down, "share_multiplier": 1,
                             "cash_dividend": gross * .8, "dividend_pay_date": pay,
                             "can_buy": 1, "can_sell": 1})
                previous_factor = factor
        except (ValueError, TypeError, KeyError) as exc:
            audit["issues"].append(f"{symbol}: {exc}")
    audit["cash_events"] = len(event_rows)
    write_csv(out / "corporate_actions_audit.csv", event_rows,
              ["symbol", "ex_date", "record_date", "pay_date", "gross_per_share", "reference_cash_adjustment", "model_tax_reserve", "model_net_per_share"])
    if audit["issues"]:
        atomic_json(out / "provenance.json", audit)
        raise ValueError("自动转换已停止: " + "; ".join(audit["issues"]))
    execution = out / "execution_model.csv"
    write_csv(execution, rows, ["date", "symbol"] + EXECUTION_FIELDS + ["dividend_pay_date"])
    try:
        prepare_backtest(bundle, execution, out)
    except Exception:
        atomic_json(out / "provenance.json", audit)
        raise
    audit.update(status="research_model_ready", rows=len(rows),
                 bars_sha256=hashlib.sha256((out / "bars.csv").read_bytes()).hexdigest(),
                 benchmark_sha256=hashlib.sha256((out / "benchmark.csv").read_bytes()).hexdigest())
    atomic_json(out / "provenance.json", audit)
    return audit
