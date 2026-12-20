"""Scorer — daily equity curve -> risk and trade metrics. Pure math, zero LLM-judge.

Input is the DAILY curve (evaluation.equity.daily_curve): the declared starting capital
followed by each trading day's last observed net equity. N days give N+1 points, so the first
day's own return is inside the result. Stdlib only: the run card's numbers are a deterministic
function of the recorded curve, fills and inventory actions.

A ratio whose denominator is zero is unavailable, not zero: Sortino without a downside day
and Sharpe without return variance are None plus a status naming the case. Denominators are
published at full precision. Annualized ratios are computed for all sample lengths when
defined, with annualization_short_sample marking fewer than 30 daily returns. Max drawdown
is a positive loss magnitude; Calmar uses geometric annualized return."""
from __future__ import annotations

import math
import statistics


# Short samples retain annualized metrics, but carry an explicit reliability flag.
MIN_ANNUALIZATION_DAYS = 30


def _returns(equity: list[float]) -> list[float]:
    return [cur / prev - 1.0 for prev, cur in zip(equity, equity[1:])]


def _max_drawdown(equity: list[float]) -> float:
    """Largest peak-to-trough loss as a nonnegative fraction of peak equity."""
    peak = equity[0] if equity else 0.0
    mdd = 0.0
    for value in equity:
        peak = max(peak, value)
        if peak > 0:
            mdd = max(mdd, 1.0 - value / peak)
    return mdd


def _downside_dev(rets: list[float], target: float = 0.0) -> float:
    """Downside deviation: RMS of returns below `target` (0 = MAR of no loss), denominator = ALL
    periods — the Sortino/CFA convention is n, NOT the ddof=1 used for the Sharpe std. Zero when
    nothing is below target."""
    return math.sqrt(math.fsum(min(r - target, 0.0) ** 2 for r in rets) / len(rets)) if rets else 0.0


def score(equity_curve: list[float], *, num_trades: int = 0,
          periods_per_year: float | None = 252, trades: dict | None = None,
          fill_activity_count: int | None = None,
          average_gross_exposure: float | None = None) -> dict:
    """Metrics from the daily net equity curve: baseline point first, then one per trading day.

    `trades` is the round-trip block from evaluation.trades.trade_stats. `num_trades` counts
    filled orders; `fill_activity_count` separately counts partial-fill activities.

    The initial equity must be positive. Non-finite inputs/results and zero return denominators
    are rejected. A final zero equity is valid; negative terminal equity leaves the geometric
    annualized return and Calmar unavailable. Annualization defaults to 252 sessions, including
    when passed None. Short samples are flagged rather than excluded from annualized ratios."""
    annualization = 252 if periods_per_year is None else periods_per_year
    try:
        if any(isinstance(v, bool) or not math.isfinite(v) for v in equity_curve):
            raise ValueError("equity_curve must contain finite numeric values")
        if isinstance(annualization, bool) or not math.isfinite(annualization) or annualization <= 0:
            raise ValueError("periods_per_year must be finite and positive")
        if average_gross_exposure is not None and (
                isinstance(average_gross_exposure, bool)
                or not math.isfinite(average_gross_exposure) or average_gross_exposure < 0):
            raise ValueError("average_gross_exposure must be finite and nonnegative")
    except (TypeError, OverflowError) as exc:
        raise ValueError("scoring inputs must be finite numeric values") from exc
    if equity_curve and equity_curve[0] <= 0:
        raise ValueError("initial equity must be positive")
    if any(value == 0 for value in equity_curve[:-1]):
        raise ValueError("cannot calculate a daily return from zero equity")
    if type(num_trades) is not int or num_trades < 0:
        raise ValueError("num_trades must be a nonnegative integer count of filled orders")
    if fill_activity_count is not None and (type(fill_activity_count) is not int or fill_activity_count < num_trades):
        raise ValueError("fill_activity_count must be an integer no smaller than filled orders")
    if trades is not None and not isinstance(trades, dict):
        raise ValueError("trades must be the trade_stats mapping")

    try:
        metrics = _metrics(equity_curve, num_trades=num_trades,
                           periods_per_year=annualization)
        metrics["fill_activity_count"] = fill_activity_count
        metrics["average_gross_exposure"] = average_gross_exposure
        metrics["exposure_status"] = "ok" if average_gross_exposure is not None else "valuation_intervals_unavailable"
        metrics["return_per_exposure"] = (
            metrics["total_return"] / average_gross_exposure
            if average_gross_exposure and metrics["total_return"] is not None else None)
    except OverflowError as exc:
        raise ValueError("scoring exceeds the finite numeric range") from exc
    if trades is not None:
        overlap = set(trades) & set(metrics)
        if overlap:
            raise ValueError(f"trade statistics collide with scored metrics: {sorted(overlap)}")
        metrics.update(trades)
    if any(isinstance(v, (int, float)) and not isinstance(v, bool) and not math.isfinite(v)
           for v in metrics.values()):
        raise ValueError("scoring produced a non-finite metric")
    return metrics


def _metrics(equity_curve: list[float], *, num_trades: int,
             periods_per_year: float) -> dict:
    rets = _returns(equity_curve)
    if not all(math.isfinite(value) for value in rets):
        raise ValueError("daily returns exceed the finite numeric range")
    n = len(rets)
    mean_r = statistics.fmean(rets) if rets else 0.0
    # Sample std (ddof=1) for Sharpe; downside deviation uses all N periods.
    std_r = statistics.stdev(rets) if n > 1 else 0.0
    downside = _downside_dev(rets)
    downside_days = sum(r < 0 for r in rets)
    mdd = _max_drawdown(equity_curve) if equity_curve else None
    start = equity_curve[0] if equity_curve else None
    end = equity_curve[-1] if equity_curve else None
    # Use the declared baseline so a restart cannot silently rebase starting capital.
    total_return = end / start - 1.0 if start is not None else None
    # Sample stdev needs two returns; classify on the unrounded denominators.
    if n < 2:
        sharpe_status = "insufficient_data" if not n else "insufficient_variance"
    elif std_r:
        sharpe_status = "ok"
    else:
        sharpe_status = "no_return_variance" if any(rets) else "flat_returns"
    sortino_status = ("insufficient_data" if not n else "ok" if downside_days else
                      "no_downside_observations" if any(rets) else "flat_returns")
    sharpe = mean_r / std_r if sharpe_status == "ok" else None
    sortino = mean_r / downside if downside_days else None
    # Geometric annualization is undefined for negative terminal equity.
    annual_return = ((end / start) ** (periods_per_year / n) - 1.0
                     if n and end >= 0 else None)
    annual_scale = math.sqrt(periods_per_year)
    calmar = annual_return / mdd if mdd and annual_return is not None else None
    metrics = {
        # Count daily returns, never individual decision windows.
        "trading_days": n, "equity_points": len(equity_curve),
        "daily_return_samples": n, "downside_days": downside_days,
        "total_return": total_return, "mean_daily_return": mean_r,
        "volatility_daily": std_r, "downside_dev_daily": downside,
        "sharpe_daily": sharpe, "sharpe_status": sharpe_status,
        "sortino_daily": sortino, "sortino_status": sortino_status,
        "max_drawdown": mdd,
        # Winning days differ from the closed-FIFO-match trade win rate.
        "daily_win_rate": sum(r > 0 for r in rets) / n if n else None,
        "num_trades": num_trades,
        "annualization_factor": periods_per_year,
        "annualization_short_sample": n < MIN_ANNUALIZATION_DAYS,
        "annualized_volatility": std_r * annual_scale if n > 1 else None,
        "sharpe_annualized": sharpe * annual_scale if sharpe is not None else None,
        "sortino_annualized": sortino * annual_scale if sortino is not None else None,
        "annualized_return": annual_return,
        "annualized_return_status": "ok" if annual_return is not None else "insufficient_data" if not n else "negative_terminal_equity",
        "calmar": calmar, "calmar_ratio": calmar,
        "calmar_status": "ok" if calmar is not None else "no_drawdown" if mdd == 0 else "annualized_return_unavailable",
    }
    if equity_curve:
        metrics.update(start_equity=start, end_equity=end)
    return metrics
