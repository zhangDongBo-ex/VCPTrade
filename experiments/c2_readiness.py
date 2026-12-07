"""Fresh, bounded benchmark-date preflight; never certifies the full stock universe."""
import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from vcp.baostock_source import CachedClient, atomic_json, digest
from vcp.data import validate_date
from vcp.research import number


class DataNotReady(ValueError):
    """Expected provider lag, distinct from malformed data or a network failure."""


def evaluate_readiness(start, end, calendar, benchmark):
    validate_date(start)
    validate_date(end)
    days = [(date.fromisoformat(start) + timedelta(days=i)).isoformat()
            for i in range((date.fromisoformat(end) - date.fromisoformat(start)).days + 1)]
    indexed = {}
    for row in calendar:
        d = row["calendar_date"]
        if d in indexed or d not in days or row["is_trading_day"] not in {"0", "1"}:
            raise ValueError("预检交易日历重复、越界或状态无效")
        indexed[d] = row["is_trading_day"]
    if not days or set(indexed) != set(days):
        raise ValueError("预检交易日历未完整覆盖查询区间")
    result = {"requested_end": end, "window_start": start,
              "scope": "仅检查近期基准日线日期；不证明个股、权益或全历史完整，也不保证日线不会后续修订"}
    if indexed[end] != "1":
        return {**result, "status": "non_trading_day", "benchmark_last": None, "missing_dates": []}
    actual = set()
    for row in benchmark:
        d = row["date"]
        if row["code"] != "sh.000300" or d in actual or d not in indexed or indexed[d] != "1":
            raise ValueError("预检基准代码、日期或重复记录无效")
        number(row["close"], True)
        actual.add(d)
    expected = {d for d, trading in indexed.items() if trading == "1"}
    missing = sorted(expected - actual)
    return {**result, "status": "waiting_data" if missing else "ready",
            "benchmark_last": max(actual, default=None), "missing_dates": missing}


def worker(request):
    out = Path(request["out"])
    client = CachedClient(out / "cache", refresh=True)
    try:
        calendar = client.query("query_trade_dates", start_date=request["start"], end_date=request["end"])
        # Validate the calendar even on a closed day; skip the unnecessary benchmark request then.
        preliminary = evaluate_readiness(request["start"], request["end"], calendar, [])
        benchmark = []
        if preliminary["status"] != "non_trading_day":
            benchmark = client.query("query_history_k_data_plus", allow_empty=True, code="sh.000300",
                                     fields="date,code,close", start_date=request["start"], end_date=request["end"],
                                     frequency="d", adjustflag="3")
        result = evaluate_readiness(request["start"], request["end"], calendar, benchmark)
        payload = {"schema": 1, "request": request, "provider": "baostock", "result": result,
                   "checked_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")}
        atomic_json(out / "result.json", {"sha256": digest(payload), "payload": payload})
    finally:
        client.close()


def check_readiness(end, out):
    validate_date(end)
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    request = {"schema": 1, "request_id": uuid4().hex, "end": end,
               "start": (date.fromisoformat(end) - timedelta(days=10)).isoformat(), "out": str(out)}
    request_path = out / "request.json"
    atomic_json(request_path, request)
    log = out / "worker.log"
    try:
        with log.open("w", encoding="utf-8") as stream:
            subprocess.run([sys.executable, "-X", "utf8", "-m", "experiments.c2_readiness", str(request_path)],
                           cwd=Path(__file__).resolve().parents[1], stdout=stream, stderr=subprocess.STDOUT,
                           check=True, timeout=45)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("数据就绪预检超过45秒，已停止；不是确认数据未到，请查看readiness/worker.log") from exc
    except subprocess.CalledProcessError as exc:
        tail = log.read_text(encoding="utf-8", errors="replace")[-1600:]
        raise ValueError(f"数据就绪预检查询失败，未进入整批下载：{tail}") from exc
    envelope = json.loads((out / "result.json").read_text(encoding="utf-8"))
    payload = envelope["payload"]
    if (envelope.get("sha256") != digest(payload) or payload.get("schema") != 1
            or payload.get("request") != request or payload["result"]["requested_end"] != end
            or payload["result"]["status"] not in {"ready", "waiting_data", "non_trading_day"}):
        raise ValueError("预检结果摘要、请求或状态不匹配，拒绝使用旧结果")
    return payload["result"]


if __name__ == "__main__":
    worker(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")))
