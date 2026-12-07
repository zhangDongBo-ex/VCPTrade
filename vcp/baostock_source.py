"""Optional BaoStock downloader. Isolated worker bounds SDK network hangs."""
import hashlib
import json
import os
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from .data import validate_date

SCHEMA = 1
RAW_FIELDS = "date,code,open,high,low,close,preclose,volume,amount,tradestatus,isST"
ADJUSTED_FIELDS = "date,code,open,high,low,close"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".{os.getpid()}.tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temp.replace(path)


def source_code(symbol):
    parts = symbol.upper().split(".")
    prefixes = {"SH": ("600", "601", "603", "605"), "SZ": ("000", "001", "002", "003")}
    if len(parts) != 2 or len(parts[0]) != 6 or not parts[0].isdigit() or not parts[0].startswith(prefixes.get(parts[1], ("!",))):
        raise ValueError(f"仅接受沪深主板代码: {symbol}")
    return f"{parts[1].lower()}.{parts[0]}"


def collect(result):
    if result is None or result.error_code != "0":
        raise ValueError(f"BaoStock 查询失败: {getattr(result, 'error_code', '?')} {getattr(result, 'error_msg', '')}")
    columns, rows = list(result.fields), []
    if not columns or len(columns) != len(set(columns)):
        raise ValueError("BaoStock 响应列无效")
    while result.next():
        if result.error_code != "0":
            raise ValueError(f"BaoStock 分页失败: {result.error_msg}")
        values = result.get_row_data()
        if len(values) != len(columns):
            raise ValueError("BaoStock 响应行列数不一致")
        rows.append(dict(zip(columns, values)))
    if result.error_code != "0":
        raise ValueError(f"BaoStock 查询未完整返回: {result.error_msg}")
    return rows


class CachedClient:
    def __init__(self, cache, refresh=False, sdk=None):
        self.cache, self.refresh, self.sdk = Path(cache), refresh, sdk
        self.logged_in = False

    def query(self, method, allow_empty=False, **kwargs):
        request = {"schema": SCHEMA, "provider": "baostock-0.9.4", "method": method, "args": kwargs}
        path = self.cache / (digest(request) + ".json")
        if path.exists() and not self.refresh:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if cached.get("request") != request or cached.get("sha256") != digest(cached.get("rows")):
                raise ValueError(f"缓存校验失败，请使用 --refresh: {path}")
            if not cached["rows"] and not allow_empty:
                raise ValueError("缓存为空，不满足当前查询要求")
            return cached["rows"]
        if not self.logged_in:
            if self.sdk is None:
                local = Path(__file__).resolve().parents[1] / ".deps"
                if local.exists():
                    sys.path.insert(0, str(local))
                try:
                    import baostock
                except ImportError as exc:
                    raise ValueError("缺少数据依赖；用同一个 Python 执行 -m pip install -r requirements-data.txt") from exc
                self.sdk = baostock
            socket.setdefaulttimeout(15)
            login = self.sdk.login()
            if login.error_code != "0":
                raise ValueError(f"BaoStock 登录失败: {login.error_msg}")
            self.logged_in = True
        rows = collect(getattr(self.sdk, method)(**kwargs))
        if not rows and not allow_empty:
            raise ValueError(f"BaoStock 返回空数据，不缓存: {method} {kwargs}")
        atomic_json(path, {"request": request, "fetched_at": datetime.now(timezone.utc).isoformat(),
                           "sha256": digest(rows), "rows": rows})
        return rows

    def close(self):
        if self.logged_in:
            self.sdk.logout()


def download(symbols, start, end, out, refresh=False, sample=None):
    symbols = [symbol.upper() for symbol in symbols]
    validate_date(start)
    validate_date(end)
    if start > end or start < "2008-09-19":
        raise ValueError("日期范围不合法；起点不能早于 2008-09-19")
    if not symbols or len(symbols) != len(set(symbols)) or len(symbols) > 50:
        raise ValueError("提供 1 至 50 个不重复的主板代码；这是指定样本，不是全市场股票池")
    for symbol in symbols:
        source_code(symbol)
    request = {"symbols": symbols, "start": start, "end": end, "out": str(Path(out).resolve()), "refresh": refresh}
    if sample:
        request["sample"] = sample
    path = Path(out) / "request.json"
    atomic_json(path, request)
    try:
        subprocess.run([sys.executable, "-X", "utf8", "-m", "vcp.baostock_source", str(path.resolve())],
                       cwd=Path(__file__).resolve().parents[1], check=True, timeout=180)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("下载超过 180 秒已停止；成功的查询已缓存，重跑可继续") from exc
    except subprocess.CalledProcessError as exc:
        raise ValueError("数据下载未完成；见上方原因。成功查询已缓存，不生成新数据包") from exc


def worker(request):
    out = Path(request["out"])
    client = CachedClient(out / "cache", request["refresh"])
    try:
        # Bound response size; decades of calendar data can time out in one SDK call.
        calendar = []
        first_year, last_year = 1990, int(request["end"][:4])
        for year in range(first_year, last_year + 1, 3):
            lower = "1990-12-19" if year == 1990 else f"{year}-01-01"
            upper = min(f"{year + 2}-12-31", request["end"])
            print(f"Calendar {lower}..{upper}", flush=True)
            calendar.extend(client.query("query_trade_dates", start_date=lower, end_date=upper))
        benchmark = client.query("query_history_k_data_plus", code="sh.000300", fields="date,code,close",
                                 start_date=request["start"], end_date=request["end"], frequency="d", adjustflag="3")
        stocks = {}
        for symbol in request["symbols"]:
            print(f"Loading {symbol} (cache unless refreshed)", flush=True)
            code = source_code(symbol)
            basic = client.query("query_stock_basic", code=code)
            kwargs = dict(code=code, start_date=request["start"], end_date=request["end"], frequency="d")
            raw = client.query("query_history_k_data_plus", fields=RAW_FIELDS, adjustflag="3", **kwargs)
            adjusted = client.query("query_history_k_data_plus", fields=ADJUSTED_FIELDS, adjustflag="1", **kwargs)
            stocks[symbol] = {"basic": basic, "raw": raw, "adjusted": adjusted}
        payload = {"schema": SCHEMA, "provider": "baostock", "symbols": request["symbols"],
                   "start": request["start"], "end": request["end"], "benchmark_code": "sh.000300",
                   "calendar": calendar, "benchmark": benchmark, "stocks": stocks,
                   "universe": "user_selected_sample_not_point_in_time_universe"}
        if request.get("sample"):
            payload["sample"] = request["sample"]
            payload["sample_sha256"] = digest(request["sample"])
        atomic_json(out / "bundle.json", {"sha256": digest(payload), "payload": payload})
        print(f"Saved {out / 'bundle.json'}", flush=True)
    finally:
        client.close()


def download_actions(bundle, out, refresh=False):
    from .research import read_bundle
    read_bundle(bundle)
    request = {"kind": "actions", "bundle": str(Path(bundle).resolve()),
               "out": str(Path(out).resolve()), "refresh": refresh}
    path = Path(out) / "actions_request.json"
    atomic_json(path, request)
    try:
        subprocess.run([sys.executable, "-X", "utf8", "-m", "vcp.baostock_source", str(path.resolve())],
                       cwd=Path(__file__).resolve().parents[1], check=True, timeout=180)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        raise ValueError("权益数据下载未完成，成功查询已缓存，可重试") from exc


def actions_worker(request):
    from .research import read_bundle
    data, _, _, _ = read_bundle(request["bundle"])
    out = Path(request["out"])
    client = CachedClient(out / "cache", request["refresh"])
    stocks = {}
    try:
        for symbol in data["symbols"]:
            code = source_code(symbol)
            print(f"Actions {symbol}", flush=True)
            dividends = []
            for year in range(int(data["start"][:4]), int(data["end"][:4]) + 1):
                dividends.extend(client.query("query_dividend_data", allow_empty=True,
                                               code=code, year=str(year), yearType="operate"))
            ipo = data["stocks"][symbol]["basic"][0]["ipoDate"]
            factors = client.query("query_adjust_factor", allow_empty=True, code=code,
                                   start_date=ipo, end_date=data["end"])
            stocks[symbol] = {"dividends": dividends, "factors": factors}
        payload = {"schema": 1, "bundle_sha256": digest(data), "stocks": stocks,
                   "provider": "baostock", "queried_years": [data["start"][:4], data["end"][:4]]}
        atomic_json(out / "actions.json", {"sha256": digest(payload), "payload": payload})
        print(f"Saved {out / 'actions.json'}", flush=True)
    finally:
        client.close()


if __name__ == "__main__":
    try:
        request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        (actions_worker if request.get("kind") == "actions" else worker)(request)
    except (ValueError, OSError) as exc:
        raise SystemExit(f"下载失败: {exc}")
