"""Black-Scholes implied volatility and Greeks for backtest options.

The caller supplies the latest available option trade, underlying price,
strike, time to expiry and risk-free rate. If the solver cannot infer
volatility, greeks_from_price returns None for each field.
"""
from __future__ import annotations

import math

_SQRT2PI = math.sqrt(2 * math.pi)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / _SQRT2PI


def _d1_d2(S, K, T, r, sigma):
    if sigma <= 0 or T <= 0 or S <= 0 or K <= 0:
        return None, None
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    return d1, d2


def bs_price(S, K, T, r, sigma, is_call: bool) -> float | None:
    d1, d2 = _d1_d2(S, K, T, r, sigma)
    if d1 is None:
        return None
    if is_call:
        return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def implied_vol(price, S, K, T, r, is_call: bool, *, lo=1e-4, hi=5.0, tol=1e-4, iters=60) -> float | None:
    """Back out sigma from the observed option `price`. Newton with bisection fallback."""
    if not (price and price > 0 and S > 0 and K > 0 and T > 0):
        return None
    # intrinsic floor — if price <= intrinsic, vol is undefined/~0 (undiscounted approx)
    intrinsic = max(0.0, (S - K) if is_call else (K - S))
    if price <= intrinsic * 0.999:
        return None
    sigma = 0.3
    for _ in range(iters):
        p = bs_price(S, K, T, r, sigma, is_call)
        if p is None:
            break
        diff = p - price
        if abs(diff) < tol:
            return sigma
        v = _vega_raw(S, K, T, r, sigma)
        if v < 1e-8:
            break
        sigma -= diff / v
        if sigma <= lo or sigma >= hi:
            break
    # bisection fallback
    a, b = lo, hi
    pa = (bs_price(S, K, T, r, a, is_call) or 0) - price
    for _ in range(80):
        m = (a + b) / 2
        pm = (bs_price(S, K, T, r, m, is_call) or 0) - price
        if abs(pm) < tol:
            return m
        if (pa < 0) == (pm < 0):
            a, pa = m, pm
        else:
            b = m
    return None


def _vega_raw(S, K, T, r, sigma) -> float:
    d1, _ = _d1_d2(S, K, T, r, sigma)
    if d1 is None:
        return 0.0
    return S * _norm_pdf(d1) * math.sqrt(T)


def greeks(S, K, T, r, sigma, is_call: bool) -> dict:
    """delta/gamma/theta/vega from closed-form BS. theta per-day, vega per 1 vol-point."""
    d1, d2 = _d1_d2(S, K, T, r, sigma)
    if d1 is None:
        return {"delta": None, "gamma": None, "theta": None, "vega": None}
    pdf = _norm_pdf(d1)
    delta = _norm_cdf(d1) if is_call else _norm_cdf(d1) - 1
    gamma = pdf / (S * sigma * math.sqrt(T))
    vega = S * pdf * math.sqrt(T) / 100.0
    disc = math.exp(-r * T)
    if is_call:
        theta = (-S * pdf * sigma / (2 * math.sqrt(T)) - r * K * disc * _norm_cdf(d2)) / 365.0
    else:
        theta = (-S * pdf * sigma / (2 * math.sqrt(T)) + r * K * disc * _norm_cdf(-d2)) / 365.0
    return {"delta": round(delta, 4), "gamma": round(gamma, 6),
            "theta": round(theta, 4), "vega": round(vega, 4)}


def greeks_from_price(mid, S, K, T, r, is_call: bool) -> dict:
    """Full path: imply vol from `mid`, then greeks. iv + greeks (all None if unsolvable)."""
    iv = implied_vol(mid, S, K, T, r, is_call)
    if iv is None:
        return {"implied_volatility": None, "delta": None, "gamma": None, "theta": None, "vega": None}
    g = greeks(S, K, T, r, iv, is_call)
    g["implied_volatility"] = round(iv, 4)
    return g
