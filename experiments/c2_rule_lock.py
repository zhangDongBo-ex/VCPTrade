"""Independent C2 rule lock; does not retroactively label explored data unseen."""
import argparse
import hashlib
import html
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from vcp.baostock_source import atomic_json, digest
from vcp.candidate import read_lock
from vcp.data import validate_date
from vcp.research import read_bundle


SHANGHAI = timezone(timedelta(hours=8))
MODEL = {"name": "C2_share_basis_volume_v1", "price_shape": "C1此前35日最后3次已确认收盘回撤",
         "volume": "原始成交股数除以累计送转股数乘数；现金分红不改变股数乘数",
         "timing": "形态排除观察日；逐日推进突破和回踩状态；不使用未来确认拐点",
         "scope": "固定20只便利样本的信号观察，不模拟成交或计算收益"}
LOCKED_SOURCES = ("c2_volume_basis.py", "c2_daily_review.py")
PERIOD_LABELS = {"historical_replay": "历史复核（不计为冻结后观察）",
                 "post_lock_observation": "冻结后日期观察（未验证收益）"}


def source_hashes():
    return {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() for name in LOCKED_SOURCES}


def binding(c1_lock, supplements, evidence):
    c1, c1_hash = read_lock(c1_lock)
    sup = json.loads(Path(supplements).read_text(encoding="utf-8"))
    ev = json.loads(Path(evidence).read_text(encoding="utf-8"))
    if sup.get("schema") != 1 or ev.get("schema") != 1:
        raise ValueError("权益补充资料格式版本无效")
    return {"c1_lock_sha256": c1_hash, "config": c1["config"], "symbols": c1["sample"]["symbols"],
            "source_sha256": source_hashes(), "supplements_sha256": digest(sup), "evidence_sha256": digest(ev)}


def freeze_c2(c1_lock, supplements, evidence, seen_bundles, out, name):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
        raise ValueError("实验名称仅接受1至64位字母、数字、点、下划线和短横线")
    current = binding(c1_lock, supplements, evidence)
    seen = []
    for file in seen_bundles:
        data, dates, series, _ = read_bundle(file)
        if set(series) != set(current["symbols"]):
            raise ValueError("已查看行情包股票名单与固定样本不同")
        seen.append({"bundle_sha256": digest(data), "first_date": dates[0], "last_date": dates[-1],
                     "symbols": len(series), "sessions": len(dates)})
    if not seen:
        raise ValueError("必须记录已查看的行情包，不能将已探索数据当作未见数据")
    now = datetime.now(SHANGHAI)
    seen_end = max(row["last_date"] for row in seen)
    if seen_end > now.date().isoformat():
        raise ValueError("已查看行情包包含未来日期")
    first_eligible = (now.date() + timedelta(days=1)).isoformat()
    payload = {"schema": 1, "experiment_name": name, "created_at": now.isoformat(timespec="seconds"),
               "model": MODEL, **current, "seen_datasets": seen, "seen_through": seen_end,
               "post_lock_dates_from": first_eligible,
               "policy": "冻结当天及更早日期只算历史复核；之后的输入交易日可标记为冻结后日期观察，不保证未见、无偏或盈利。",
               "limitations": ["本地代码与内容摘要用于发现意外漂移，不是第三方时间戳或防篡改认证。",
                               "20只便利样本有选样和幸存者偏差；供应商可能修订历史行情。",
                               "修改已锁定代码、参数、样本或补充资料须另建实验版本，不能覆盖原锁。"]}
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8") as stream:
        json.dump({"sha256": digest(payload), "payload": payload}, stream, ensure_ascii=False, indent=2, allow_nan=False)
    return {"lock": str(out.resolve()), "sha256": digest(payload), "experiment_name": name,
            "seen_through": seen_end, "post_lock_dates_from": first_eligible}


def read_c2_lock(path, c1_lock, supplements, evidence):
    envelope = json.loads(Path(path).read_text(encoding="utf-8"))
    payload = envelope["payload"]
    if envelope.get("sha256") != digest(payload) or payload.get("schema") != 1 or payload.get("model") != MODEL:
        raise ValueError("C2规则锁摘要、版本或模型不匹配")
    for key, value in binding(c1_lock, supplements, evidence).items():
        if payload.get(key) != value:
            raise ValueError(f"C2规则锁与当前{key}不一致；请保留原锁并另建实验版本")
    created = datetime.fromisoformat(payload["created_at"])
    if created.tzinfo is None:
        raise ValueError("C2冻结时间缺少时区")
    created_day = created.astimezone(SHANGHAI).date()
    for day in (payload["seen_through"], payload["post_lock_dates_from"]):
        validate_date(day)
    seen = payload["seen_datasets"]
    if not seen or max(r["last_date"] for r in seen) != payload["seen_through"]:
        raise ValueError("C2已查看数据范围不一致")
    if (payload["seen_through"] > created_day.isoformat()
            or payload["post_lock_dates_from"] != (created_day + timedelta(days=1)).isoformat()):
        raise ValueError("C2冻结后日期边界无效，不能把冻结当日或已查看日期算入")
    return payload, envelope["sha256"]


def observation_period(payload, day):
    validate_date(day)
    kind = "post_lock_observation" if day >= payload["post_lock_dates_from"] else "historical_replay"
    return {"kind": kind, "label": PERIOD_LABELS[kind]}


def verify_report(lock, c1_lock, supplements, evidence, out):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.html").write_text('<meta charset="utf-8"><h1>C2规则锁尚未校验通过</h1>', encoding="utf-8")
    audit = {"status": "blocked", "issues": []}
    atomic_json(out / "verification.json", audit)
    try:
        payload, sha = read_c2_lock(lock, c1_lock, supplements, evidence)
        checked = datetime.now(SHANGHAI).isoformat(timespec="seconds")
        atomic_json(out / "lock.json", {"sha256": sha, "payload": payload})
        rows = ''.join(f'<tr><td>{html.escape(name)}</td><td class="hash">{value}</td></tr>' for name, value in payload["source_sha256"].items())
        seen = ''.join(f'<tr><td>{r["first_date"]}—{r["last_date"]}</td><td>{r["symbols"]}</td><td>{r["sessions"]}</td></tr>' for r in payload["seen_datasets"])
        page = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>C2规则冻结记录</title>
<style>body{{font:17px/1.8 system-ui,"Microsoft YaHei",sans-serif;max-width:1050px;margin:auto;padding:28px;background:#f4f7f6;color:#243d38}}section{{background:white;padding:24px;border-radius:12px;margin:22px 0}}.notice{{background:#fff0cc;padding:18px}}td,th{{text-align:left;padding:10px;border-bottom:1px solid #ddd}}table{{width:100%;border-collapse:collapse}}.hash{{font:13px/1.6 monospace;overflow-wrap:anywhere}}a{{color:#176b65}}</style>
<h1>C2 规则已冻结</h1><p><b>{html.escape(payload["experiment_name"])}</b> · 冻结于 {payload["created_at"]}<br>本页生成时校验通过：{checked}</p>
<p class="notice">这是研究版本记录，不是策略有效性证明。锁定后仍不计算收益、不模拟委托。本地摘要不能替代第三方时间戳或防篡改认证。</p>
<section><h2>日期边界</h2><p>已查看行情截至 <b>{payload["seen_through"]}</b>。冻结当天及更早日期均按历史复核处理。从 <b>{payload["post_lock_dates_from"]}</b> 起，实际存在于输入日历的交易日期才可标记为“冻结后日期观察”；这不是对该日期为交易日的预先判断，也不保证数据未见或研究无偏。</p><table><tr><th>已查看日期范围</th><th>股票数</th><th>交易日数</th></tr>{seen}</table></section>
<section><h2>绑定的规则和资料</h2><p>C1冻结规则、完整参数及20只股票名单；C2价格与股数量能口径；当前权益补充记录及公告证据。修改任何绑定内容都会拒绝复用本锁，需使用新的实验名称和锁文件。</p><table><tr><th>冻结文件</th><th>SHA-256</th></tr>{rows}</table><p>完整C1源码由原C1锁核对。更新调度、预检和变化报告脚本另按每次运行记录，不纳入本锁的代码清单。</p></section>
<section><h2>复核记录</h2><p><a href="lock.json">完整规则锁副本</a> · <a href="verification.json">本次校验记录</a></p><p class="hash">C2锁摘要：{sha}</p></section></html>'''
        (out / "report.html").write_text(page, encoding="utf-8")
        audit.update(status="verified", checked_at=checked, c2_lock_sha256=sha, experiment_name=payload["experiment_name"],
                     seen_through=payload["seen_through"], post_lock_dates_from=payload["post_lock_dates_from"])
        atomic_json(out / "verification.json", audit)
        return {**audit, "report": str((out / "report.html").resolve())}
    except Exception as exc:
        audit["issues"].append(str(exc))
        atomic_json(out / "verification.json", audit)
        raise


def main():
    parser = argparse.ArgumentParser(description="独立创建或校验C2研究规则锁")
    parser.add_argument("action", choices=["freeze", "verify"])
    parser.add_argument("--lock", default="reference_data/candidate_c2_lock.json")
    parser.add_argument("--name", default="C2-20261207-v1")
    parser.add_argument("--c1-lock", default="reference_data/candidate_c1_lock.json")
    parser.add_argument("--supplements", default="reference_data/c2_action_supplements.json")
    parser.add_argument("--evidence", default="reference_data/c2_volume_evidence.json")
    parser.add_argument("--seen-bundles", nargs="+", default=["data/fixed-sample/bundle.json", "data/candidate-c1-validation/bundle.json"])
    parser.add_argument("--out", default="output/c2-rule-lock")
    args = parser.parse_args()
    if args.action == "freeze":
        result = freeze_c2(args.c1_lock, args.supplements, args.evidence, args.seen_bundles, args.lock, args.name)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(verify_report(args.lock, args.c1_lock, args.supplements, args.evidence, args.out), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
