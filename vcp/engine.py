"""Daily event order: opening exits, opening entries, intraday stops, close signals."""
from dataclasses import asdict, dataclass
from math import floor
from .strategy import ma


@dataclass
class Position:
    symbol: str
    entry_date: str
    entry_price: float
    shares: float
    invested: float  # includes entry fees
    stop: float  # adjusted price
    initial_risk: float
    strategy: str
    entry_fees: float = 0
    entry_slippage: float = 0
    dividends: float = 0
    age: int = 0
    pending_exit: str = ""


def fees(value, date, cfg, selling=False):
    # Prototype schedule, supported period starts after the 2008 unilateral-tax reform.
    if date < "2008-09-19":
        raise ValueError("原型成本表仅支持 2008-09-19 之后的数据")
    tax = (.0005 if date >= "2023-08-28" else .001) if selling else 0
    return max(cfg.min_commission, value * cfg.commission) + value * (cfg.transfer_fee + tax)


def fill_price(bar, price, buying, cfg):
    # Only the known quote and opening eligibility may affect an opening fill.
    # Slippage is a separate cash cost, never clamped using future daily extrema.
    if bar.suspended or not (bar.can_buy if buying else bar.can_sell):
        return None
    if buying and price >= bar.limit_up - .005:
        return None
    if not buying and price <= bar.limit_down + .005:
        return None
    value = round(price, 2)
    at_limit = value >= bar.limit_up - .005 if buying else value <= bar.limit_down + .005
    if at_limit:
        return None
    return value


def slippage_cost(value, cfg):
    """Adverse execution-cost allowance, distinct from the observed quote."""
    return value * cfg.slippage_bps / 10000


def backtest(dates, series, signals, cfg, strategy):
    cfg.validate()
    if not dates or dates != sorted(set(dates)):
        raise ValueError("交易日不能为空，且必须唯一、升序排列")
    if dates[0] < "2008-09-19":
        raise ValueError("原型成本表仅支持 2008-09-19 之后的数据")
    rows = {s: {b.date: b for b in bars} for s, bars in series.items()}
    by_date = {}
    for signal in signals:
        if signal.strategy == strategy:
            by_date.setdefault(signal.date, []).append(signal)
    cash = cfg.initial_cash
    positions, history = {}, {s: [] for s in series}
    equity, trades, events = [], [], []
    receivables = []  # cash entitlements survive a position being sold before payment

    def event(d, s, reason):
        events.append({"date": d, "symbol": s, "event": reason})

    def sell(d, symbol, price, reason):
        nonlocal cash
        p, b = positions[symbol], rows[symbol][d]
        if p.entry_date == d:
            p.pending_exit = reason
            event(d, symbol, "T+1：止损触发，最早下一交易日退出")
            return
        fill = fill_price(b, price, False, cfg)
        if fill is None:
            p.pending_exit = reason
            event(d, symbol, "退出未成交：停牌/跌停/流动性约束")
            return
        revenue = fill * p.shares
        cost = fees(revenue, d, cfg, True)
        slip = slippage_cost(revenue, cfg)
        cash += revenue - cost - slip
        pnl = revenue - cost - slip + p.dividends - p.invested
        trades.append({"symbol": symbol, "strategy": p.strategy, "entry_date": p.entry_date,
                       "exit_date": d, "entry_price": p.entry_price, "exit_price": fill,
                       "exit_shares": p.shares, "pnl": round(pnl, 2),
                       "entry_fees": round(p.entry_fees, 4), "exit_fees": round(cost, 4),
                       "entry_slippage": round(p.entry_slippage, 4), "exit_slippage": round(slip, 4),
                       "r_multiple": round(pnl / p.initial_risk, 4), "reason": reason})
        del positions[symbol]

    for i, d in enumerate(dates):
        # Recognize entitlements before the ex-date open, but do not spend unpaid cash.
        for symbol, p in list(positions.items()):
            b = rows[symbol][d]
            dividend = p.shares * b.cash_dividend
            if dividend:
                receivables.append({"symbol": symbol, "pay_date": b.dividend_pay_date or d, "amount": dividend})
            p.dividends += dividend
            p.shares *= b.share_multiplier
            p.age += 1
        cash += sum(r["amount"] for r in receivables if r["pay_date"] <= d)
        receivables = [r for r in receivables if r["pay_date"] > d]
        for symbol, p in list(positions.items()):
            b = rows[symbol][d]
            stop = p.stop / b.adj_factor
            if p.pending_exit or (not b.suspended and b.open <= stop):
                sell(d, symbol, b.open, p.pending_exit or "gap_stop")

        # Only prior close signals are available at today's open. Intraday exit cash
        # cannot finance these entries. Each order expires after this opening attempt.
        if i:
            candidates = sorted(by_date.get(dates[i - 1], []), key=lambda s: (-s.score, s.symbol))
            for signal in candidates:
                symbol = signal.symbol
                if symbol in positions:
                    continue
                b = rows[symbol][d]
                price = fill_price(b, b.open, True, cfg)
                if b.is_st or price is None or price * (1 + cfg.slippage_bps / 10000) * b.adj_factor > signal.reference * (1 + cfg.max_chase):
                    event(d, symbol, "取消入场：ST/无法成交/追价上限")
                    continue
                stop = signal.stop / b.adj_factor
                distance = (price - stop) / price
                if not cfg.min_stop_distance <= distance <= cfg.max_stop_distance:
                    event(d, symbol, "取消入场：开盘后的止损距离不合格")
                    continue
                exposure = sum(p.shares * rows[s][d].open for s, p in positions.items())
                nav = cash + exposure + sum(r["amount"] for r in receivables)
                budget = min(nav * cfg.max_position, nav * cfg.max_exposure - exposure, cash)
                previous = history[symbol][-1]
                liquidity_shares = previous.volume * b.share_multiplier * .01
                count = min(nav * cfg.risk_fraction / (price - stop), budget / price, liquidity_shares)
                shares = floor(count / 100) * 100
                while shares > 0 and shares * price + fees(shares * price, d, cfg) + slippage_cost(shares * price, cfg) > budget:
                    shares -= 100
                if shares <= 0 or len(positions) >= cfg.max_positions:
                    event(d, symbol, "取消入场：资金/仓位/整手/流动性限制")
                    continue
                entry_fees = fees(shares * price, d, cfg)
                entry_slippage = slippage_cost(shares * price, cfg)
                invested = shares * price + entry_fees + entry_slippage
                cash -= invested
                positions[symbol] = Position(symbol, d, price, shares, invested, signal.stop,
                                             shares * (price - stop), strategy, entry_fees, entry_slippage)
                event(d, symbol, "买入成交")

        # Stops on opening entries cannot be executed on the entry session (T+1).
        for symbol, p in list(positions.items()):
            b = rows[symbol][d]
            stop = p.stop / b.adj_factor
            if not b.suspended and b.volume > 0 and b.low <= stop and not p.pending_exit:
                sell(d, symbol, min(b.open, stop), "structural_stop")

        for symbol in series:
            if d in rows[symbol]:
                history[symbol].append(rows[symbol][d])
        for symbol, p in positions.items():
            bars = history[symbol]
            if p.pending_exit:
                continue
            if bars[-1].is_st:
                p.pending_exit = "st_exit"
            elif not bars[-1].suspended and len(bars) >= 20 and bars[-1].adjusted() < ma(bars, 20):
                p.pending_exit = "close_below_ma20"
            elif p.age >= cfg.max_holding_days:
                p.pending_exit = "max_holding_days"
        value = sum(p.shares * rows[s][d].close for s, p in positions.items())
        pending_cash = sum(r["amount"] for r in receivables)
        equity.append({"date": d, "cash": round(cash, 4), "market_value": round(value, 4),
                       "receivables": round(pending_cash, 4),
                       "equity": round(cash + value + pending_cash, 4), "positions": len(positions)})

    peak, drawdown = cfg.initial_cash, 0
    for point in equity:
        peak = max(peak, point["equity"])
        drawdown = min(drawdown, point["equity"] / peak - 1)
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] < 0]
    pnl = sum(t["pnl"] for t in trades)
    unrealized = sum(p.shares * rows[s][dates[-1]].close + p.dividends - p.invested for s, p in positions.items())
    final = equity[-1]["equity"]
    if abs(final - cfg.initial_cash - pnl - unrealized) > .02 * (len(trades) + 1):
        raise AssertionError("现金/持仓/已实现盈亏核对失败")
    summary = {"strategy": strategy, "total_return": final / cfg.initial_cash - 1,
               "max_drawdown": drawdown, "closed_trades": len(trades),
               "win_rate": len(wins) / len(trades) if trades else None,
               "profit_factor": sum(wins) / abs(sum(losses)) if losses else None,
               "average_win_loss_ratio": (sum(wins) / len(wins)) / abs(sum(losses) / len(losses)) if wins and losses else None,
               "realized_pnl": pnl, "unrealized_pnl": round(unrealized, 2), "final_equity": final,
               "open_positions": len(positions), "signal_count": sum(map(len, by_date.values())),
               "dividend_receivables": round(sum(r["amount"] for r in receivables), 4),
               "note": "期末持仓按收盘价估值，未强制卖出；权益及盈亏包含已确认但未到账的分红，未扣未来卖出成本；这不是样本外验证。"}
    return {"summary": summary, "equity": equity, "trades": trades, "events": events,
            "positions": [asdict(p) for p in positions.values()], "receivables": receivables}
