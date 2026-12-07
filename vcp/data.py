"""Strict, point-in-time CSV contract; prices are unadjusted execution prices."""
import csv
import math
from dataclasses import dataclass, fields
from datetime import date
from pathlib import Path


@dataclass(frozen=True)
class Bar:
    date: str
    symbol: str
    open: float
    high: float
    low: float
    close: float
    volume: float  # shares, not lots
    amount: float  # CNY
    adj_factor: float
    listed_days: int  # elapsed exchange sessions since listing
    is_st: bool
    suspended: bool
    can_buy: bool  # conservative daily liquidity eligibility supplied by source
    can_sell: bool
    limit_up: float
    limit_down: float
    share_multiplier: float  # effective share entitlement per prior share
    cash_dividend: float  # net entitlement per prior share, recognized on this ex-date
    dividend_pay_date: str = ""  # blank preserves legacy same-ex-date settlement

    def adjusted(self, field="close"):
        return getattr(self, field) * self.adj_factor


BOOLS = {"is_st", "suspended", "can_buy", "can_sell"}


def validate_header(reader, required):
    names = reader.fieldnames or []
    if len(names) != len(set(names)):
        raise ValueError("CSV 包含重复列")
    if not required.issubset(names):
        raise ValueError(f"缺少列: {sorted(required - set(names))}")


def validate_date(value):
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("日期必须为 YYYY-MM-DD")


def load_bars(path):
    series = {}
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {f.name for f in fields(Bar)} - {"dividend_pay_date"}
        validate_header(reader, required)
        for line, row in enumerate(reader, 2):
            try:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("CSV 行列数与表头不一致")
                values = {}
                for name in required:
                    value = row[name]
                    if name in BOOLS:
                        if value not in {"0", "1"}:
                            raise ValueError(f"{name} 必须为 0 或 1")
                        values[name] = value == "1"
                    elif name in {"date", "symbol"}:
                        values[name] = value
                    elif name == "listed_days":
                        values[name] = int(value)
                    else:
                        values[name] = float(value)
                        if not math.isfinite(values[name]):
                            raise ValueError(f"{name} 不是有限数")
                values["dividend_pay_date"] = row.get("dividend_pay_date", "")
                b = Bar(**values)
                validate_date(b.date)
                if b.dividend_pay_date:
                    validate_date(b.dividend_pay_date)
                    if b.dividend_pay_date < b.date or b.cash_dividend <= 0:
                        raise ValueError("派息日必须不早于除息日，且仅能用于正现金分红")
                if b.date < "2008-09-19":
                    raise ValueError("原型成本表仅支持 2008-09-19 之后的数据")
                code, suffix = b.symbol.split(".")
                prefixes = {"SH": ("600", "601", "603", "605"), "SZ": ("000", "001", "002", "003")}
                if len(code) != 6 or not code.isdigit() or not code.startswith(prefixes.get(suffix, ("!",))):
                    raise ValueError("第一版仅支持沪深主板代码，例如 600000.SH")
                if not (0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high):
                    raise ValueError("OHLC 不合法")
                if min(b.volume, b.amount, b.cash_dividend, b.listed_days) < 0:
                    raise ValueError("数量/金额/上市天数不能为负")
                if min(b.adj_factor, b.share_multiplier, b.limit_down) <= 0 or b.limit_up < b.limit_down:
                    raise ValueError("复权因子/权益倍数/涨跌停价格不合法")
                if b.low < b.limit_down - .011 or b.high > b.limit_up + .011:
                    raise ValueError("OHLC 超出所提供的涨跌停范围")
                if b.suspended and (b.can_buy or b.can_sell or b.volume != 0):
                    raise ValueError("停牌行必须禁止成交且成交量为 0")
                if (b.volume == 0) != (b.amount == 0):
                    raise ValueError("成交量和成交额的零值状态不一致")
                if b.volume == 0 and (b.can_buy or b.can_sell):
                    raise ValueError("零成交记录不能标记为可成交")
                if b.date in series.setdefault(b.symbol, {}):
                    raise ValueError("股票日期重复")
                series[b.symbol][b.date] = b
            except (ValueError, TypeError, KeyError) as exc:
                raise ValueError(f"{path}:{line}: {exc}") from exc
    if not series:
        raise ValueError("行情为空")
    dates = sorted({d for rows in series.values() for d in rows})
    # Missing active sessions must not silently turn into tradable next-day orders.
    # Symbols may start later (IPO) but may not disappear before the end of the file.
    for symbol, rows in series.items():
        expected = [d for d in dates if d >= min(rows)]
        if sorted(rows) != expected:
            raise ValueError(f"{symbol}: 存在缺失交易日或提前结束；停牌也必须提供记录。退市需先处理，不得静默删除")
        ordered = [rows[d] for d in expected]
        for prev, current in zip(ordered, ordered[1:]):
            changed = not math.isclose(prev.adj_factor, current.adj_factor, rel_tol=1e-8)
            action = current.share_multiplier != 1 or current.cash_dividend != 0
            if changed != action:
                raise ValueError(f"{symbol} {current.date}: 复权因子变动与权益事件不匹配，不能直接用复权价撮合")
    return dates, {s: [rows[d] for d in sorted(rows)] for s, rows in series.items()}


def load_benchmark(path, dates):
    result = {}
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        validate_header(reader, {"date", "close"})
        for line, row in enumerate(reader, 2):
            try:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("CSV 行列数与表头不一致")
                validate_date(row["date"])
                value = float(row["close"])
                if not math.isfinite(value) or value <= 0 or row["date"] in result:
                    raise ValueError("基准收盘价无效或日期重复")
                result[row["date"]] = value
            except (ValueError, TypeError, KeyError) as exc:
                raise ValueError(f"{path}:{line}: {exc}") from exc
    if not dates:
        raise ValueError("行情交易日不能为空")
    if set(dates) - result.keys():
        raise ValueError("基准缺失行情日期")
    first_date, last_date = min(dates), max(dates)
    missing = {d for d in result if first_date <= d <= last_date} - set(dates)
    if missing:
        raise ValueError(f"行情缺失基准交易日: {sorted(missing)[:5]}")
    return result


def write_csv(path, rows, columns):
    with Path(path).open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
