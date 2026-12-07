"""All thresholds below are explicit research assumptions, not J Law parameters."""
from dataclasses import dataclass, asdict
from statistics import mean


@dataclass(frozen=True)
class Config:
    initial_cash: float = 100000
    risk_fraction: float = .003
    max_position: float = .15
    max_exposure: float = .60
    max_positions: int = 5
    min_amount: float = 100000000
    min_listed_days: int = 250
    contraction_ratio: float = .80
    dry_volume_ratio: float = .70
    breakout_volume_ratio: float = 1.50
    max_chase: float = .03
    min_stop_distance: float = .01
    max_stop_distance: float = .10
    commission: float = .0003
    min_commission: float = 5
    transfer_fee: float = .00001  # fixed prototype assumption, both sides
    slippage_bps: float = 10
    max_holding_days: int = 60

    def validate(self):
        import math
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in asdict(self).values()):
            raise ValueError("配置必须为有限数值")
        if self.initial_cash <= 0 or not 0 < self.risk_fraction <= self.max_position <= self.max_exposure <= 1:
            raise ValueError("资金或仓位配置不合法")
        if not 0 < self.min_stop_distance < self.max_stop_distance < 1:
            raise ValueError("止损距离配置不合法")
        if not 0 < self.contraction_ratio < 1 or not 0 < self.dry_volume_ratio <= 1:
            raise ValueError("收缩配置不合法")
        if min(self.commission, self.min_commission, self.transfer_fee, self.slippage_bps, self.min_amount) < 0:
            raise ValueError("成本和成交额不能为负")
        if not 0 <= self.max_chase < 1 or not 0 <= self.slippage_bps < 1000 or self.breakout_volume_ratio <= 0:
            raise ValueError("突破/追价/滑点参数不合法")
        for name in ("max_positions", "min_listed_days", "max_holding_days"):
            if not isinstance(getattr(self, name), int) or getattr(self, name) <= 0:
                raise ValueError(f"{name} 必须为正整数")


@dataclass(frozen=True)
class Signal:
    date: str
    symbol: str
    strategy: str
    reference: float  # adjusted close; signal known only after close
    stop: float  # adjusted structural invalidation level
    score: float  # 60-session relative return
    reason: str


def ma(bars, n):
    return mean(b.adjusted() for b in bars[-n:])


def relative_strength(bars, benchmark):
    return bars[-1].adjusted() / bars[-61].adjusted() - benchmark[bars[-1].date] / benchmark[bars[-61].date]


def eligibility_checks(bars, benchmark, cfg):
    if len(bars) < 220:
        return {"history": False}
    b = bars[-1]
    m50, m120, m200 = ma(bars, 50), ma(bars, 120), ma(bars, 200)
    return {"history": True, "status": not b.is_st and not b.suspended,
            "listing_age": b.listed_days >= cfg.min_listed_days,
            "liquidity": mean(x.amount for x in bars[-20:]) >= cfg.min_amount,
            "above_ma50": b.adjusted() > m50, "ma_alignment": m50 > m120 > m200,
            "ma200_rising": m200 > ma(bars[:-20], 200),
            "relative_strength": relative_strength(bars, benchmark) > 0}


def eligible(bars, benchmark, cfg):
    return all(eligibility_checks(bars, benchmark, cfg).values())


def setup_metrics(bars):
    if len(bars) < 35:
        return None
    phases = (bars[-35:-15], bars[-15:-5], bars[-5:])
    widths = [(max(b.adjusted("high") for b in p) - min(b.adjusted("low") for b in p)) /
              max(b.adjusted("high") for b in p) for p in phases]
    volumes = [mean(b.volume / b.adj_factor for b in p) for p in phases]
    return {"window_active": not any(b.suspended for b in bars[-35:]),
            "width_20": widths[0], "width_10": widths[1], "width_5": widths[2],
            "volume_20": volumes[0], "volume_5": volumes[2],
            "resistance": max(b.adjusted("high") for b in bars[-35:]),
            "stop": min(b.adjusted("low") for b in phases[-1]) * .995}


def setup_checks(metrics, cfg):
    if metrics is None:
        return {"setup_history": False}
    m = metrics
    return {"window_active": m["window_active"], "first_width": 0 < m["width_20"] <= .30,
            "second_contraction": m["width_10"] <= m["width_20"] * cfg.contraction_ratio,
            "third_contraction": .008 <= m["width_5"] <= min(.08, m["width_10"] * cfg.contraction_ratio),
            "volume_dry": m["volume_5"] <= m["volume_20"] * cfg.dry_volume_ratio}


def setup(bars, cfg):
    """35 sessions split into non-overlapping 20/10/5 ranges, NOT swing detection."""
    metrics = setup_metrics(bars)
    if not all(setup_checks(metrics, cfg).values()):
        return None
    return metrics["resistance"], metrics["stop"]


def generate_signals(series, benchmark, cfg, trace=None, shape_evaluator=None, breakout_reason=None):
    signals = []
    for symbol, all_bars in sorted(series.items()):
        anchor = None
        for i in range(220, len(all_bars)):
            bars = all_bars[:i + 1]
            b = bars[-1]
            if anchor and i - anchor[0] > 15:
                anchor = None
            if anchor and b.adjusted() < anchor[1] * .97:
                anchor = None
            checks = eligibility_checks(bars, benchmark, cfg)
            qualifies = all(checks.values())
            if not qualifies and trace is None:
                continue
            score = relative_strength(bars, benchmark)
            if shape_evaluator is None:
                metrics = setup_metrics(bars[:-1])
                shape_checks = setup_checks(metrics, cfg)
            else:
                metrics, shape_checks = shape_evaluator(bars[:-1], cfg)
            checks.update(shape_checks)
            resistance, stop = metrics["resistance"], metrics["stop"]
            vol = mean(x.volume / x.adj_factor for x in bars[-21:-1])
            checks.update({"breakout_price": b.adjusted() > resistance,
                           "breakout_extension": b.adjusted() <= resistance * 1.05,
                           "breakout_volume": b.volume / b.adj_factor >= cfg.breakout_volume_ratio * vol})
            breakout = all(checks.values())
            pb_candidate = bool(qualifies and not breakout and anchor and 2 <= i - anchor[0] <= 15)
            pb_checks = {}
            if pb_candidate:
                support = anchor[1]
                pb_checks = {"support_touch": support * .98 <= b.adjusted("low") <= support * 1.02,
                             "hold_support": b.adjusted() >= support, "positive_candle": b.close > b.open,
                             "close_recovery": b.adjusted() > bars[-2].adjusted(),
                             "pullback_volume": b.volume / b.adj_factor < anchor[2] * .7}
            pullback = pb_candidate and all(pb_checks.values())
            if trace is not None:
                trace({"date": b.date, "symbol": symbol, "checks": checks, "metrics": metrics,
                       "relative_return_60": score,
                       "breakout_volume_ratio": b.volume / b.adj_factor / vol if vol else None,
                       "qualified": qualifies, "breakout": breakout, "pullback_candidate": pb_candidate,
                       "pullback_checks": pb_checks, "pullback": pullback})
            if breakout:
                signals.append(Signal(b.date, symbol, "breakout", b.adjusted(), stop, score,
                                      breakout_reason or "20/10/5窗口收缩；缩量后放量突破35日阻力"))
                anchor = (i, resistance, b.volume / b.adj_factor)
            elif pullback:
                stop = min(x.adjusted("low") for x in bars[-5:]) * .995
                signals.append(Signal(b.date, symbol, "pullback", b.adjusted(), stop, score,
                                      "已确认VCP突破后2至15日首次缩量回踩企稳"))
                anchor = None
    return sorted(signals, key=lambda s: (s.date, -s.score, s.symbol, s.strategy))
