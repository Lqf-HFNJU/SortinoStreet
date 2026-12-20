"""Cost models for the simulator-owned cash ledger.

Registered models book execution or daily-settlement fees in simulated cash.
Paper brokers own their charges; these models supply disclosure and previews.

us_fixed uses Futu retail stock and option fees. alpaca_fees aggregates Alpaca
regulatory fees per day. flat_fee applies a fixed amount per trade."""
from __future__ import annotations

import math

from sortinostreet.core.cost import CostModel
from sortinostreet.core.models import Order, OrderIntent, Side
from sortinostreet.core.registry import COST_REGISTRY
from sortinostreet.core.symbols import normalize_symbol


def _is_option(intent: OrderIntent, fill: Order | None) -> bool:
    """Identify options by position intent or an OCC symbol on the order or fill."""
    return (intent.position_intent is not None
            or normalize_symbol(intent.symbol).startswith("O:")
            or (fill is not None and normalize_symbol(fill.symbol).startswith("O:")))


def _executed_qty_price(fill: Order | None) -> tuple[float, float] | None:
    """A zero-premium execution still incurs quantity-based fees."""
    if fill is None or not fill.filled_qty or fill.filled_avg_price is None:
        return None
    qty, price = float(fill.filled_qty), float(fill.filled_avg_price)
    if not math.isfinite(qty) or qty <= 0 or not math.isfinite(price) or price < 0:
        raise ValueError("fees require a positive filled quantity and finite nonnegative price")
    return qty, price


def _preview_price(intent: OrderIntent, fill: Order | None) -> float:
    price = (fill.filled_avg_price if fill is not None and fill.filled_avg_price is not None
             else intent.limit_price)
    return float(price) if price is not None else 0.0


def _qty_value(intent: OrderIntent, fill: Order | None,
               *, estimate: bool = False) -> tuple[float, float]:
    """Best available (shares, trade_value). BY DEFAULT counts only a real fill and returns (0, 0)
    otherwise: an unfilled/cancelled order must incur zero cost, and Alpaca matches asynchronously,
    so charging off the intent bills every unfilled limit order. `estimate=True` derives (shares,
    value) from the intent for *previewing* a hypothetical fill — no ledger write."""
    executed = _executed_qty_price(fill)
    if executed is not None:
        q, price = executed
        return q, q * price
    if not estimate:
        return 0.0, 0.0
    price = _preview_price(intent, fill)
    if intent.qty:
        return intent.qty, intent.qty * (price or 0.0)
    if intent.notional:
        val = float(intent.notional)
        return (val / price if price else 0.0), val
    return 0.0, 0.0


@COST_REGISTRY.register("us_fixed")
class USFixedFeeModel(CostModel):
    """Futu-schedule retail fees, US stocks/ETFs and US single-leg options. Rates are the named
    constants below and are published verbatim by fee_schedule().

    Stocks/ETFs: per-share commission + platform (each with an order minimum and a 0.5%-of-value
    cap), settlement and CAT on both sides; SELL additionally pays FINRA TAF (floored and capped)
    and SEC §31 on value. Options: per-CONTRACT commission (a cheaper rate at/below $0.10 premium,
    plus an order minimum), platform, ORF, OCC (capped per order), settlement and CAT on both
    sides; SELL additionally pays TAF per contract and SEC §31 on notional.
    """
    # ── stock/ETF rates ─────────────────────────────────────────────────────
    commission_per_share = 0.0049
    commission_min = 0.99
    commission_max_pct = 0.005
    platform_per_share = 0.005
    platform_min = 1.0
    platform_max_pct = 0.005
    settlement_per_share = 0.003
    taf_per_share = 0.000195
    taf_min = 0.01
    taf_max = 9.79
    sec_fee_rate = 0.0000206
    sec_fee_min = 0.01
    cat_per_share = 0.000003

    # ── option rates (Futu, single-leg) ─────────────────────────────────────
    opt_comm_per_contract_high = 0.65   # premium > $0.10
    opt_comm_per_contract_low = 0.15    # premium ≤ $0.10
    opt_comm_min_order = 1.99
    opt_platform_per_contract = 0.30
    opt_orf_per_contract = 0.013        # options regulatory fee
    opt_occ_per_contract = 0.02
    opt_occ_max_order = 55.0
    opt_settlement_per_contract = 0.18
    opt_cat_per_contract = 0.0003
    opt_taf_per_contract = 0.00329      # stock options; index options = 0
    opt_taf_index = 0.0
    OPT_MULTIPLIER = 100

    # ── public API ──────────────────────────────────────────────────────────
    def fee_schedule(self) -> dict:
        """Return the rates published in EpisodeSpec and the account's fees view."""
        return {
            "currency": "USD",
            "equity": {
                "commission_per_share": self.commission_per_share,
                "commission_min": self.commission_min,
                "commission_max_pct_of_value": self.commission_max_pct,
                "platform_per_share": self.platform_per_share,
                "platform_min": self.platform_min,
                "platform_max_pct_of_value": self.platform_max_pct,
                "settlement_per_share": self.settlement_per_share,
                "cat_per_share": self.cat_per_share,
                "taf_per_share_sell": self.taf_per_share,
                "taf_min": self.taf_min, "taf_max": self.taf_max,
                "sec_fee_rate_sell": self.sec_fee_rate, "sec_fee_min": self.sec_fee_min,
            },
            "option": {
                "commission_per_contract": self.opt_comm_per_contract_high,
                "commission_per_contract_cheap_premium": self.opt_comm_per_contract_low,
                "cheap_premium_threshold": 0.10,
                "commission_min_per_order": self.opt_comm_min_order,
                "platform_per_contract": self.opt_platform_per_contract,
                "orf_per_contract": self.opt_orf_per_contract,
                "occ_per_contract": self.opt_occ_per_contract,
                "occ_max_per_order": self.opt_occ_max_order,
                "settlement_per_contract": self.opt_settlement_per_contract,
                "sec_fee_rate_sell": self.sec_fee_rate,
            },
            "notes": ("charged on FILLED qty only — unfilled/cancelled orders cost nothing; "
                      "exercise/assignment delivery is commission-free"),
        }

    def charge(self, intent: OrderIntent, fill: Order | None) -> float:
        return self._compute(intent, fill, estimate=False)["total"]

    def estimate(self, intent: OrderIntent, fill: Order | None = None) -> float:
        """Preview cost for a hypothetical full fill (no ledger write)."""
        return self._compute(intent, fill, estimate=True)["total"]

    def breakdown(self, intent: OrderIntent, fill: Order | None = None,
                  *, estimate: bool = True) -> dict:
        """Item-level breakdown {commission, platform, ..., total, asset_class}; previews a full
        fill by default. One source of truth for estimate_trade_cost and the order tool's
        `estimated_cost`."""
        return self._compute(intent, fill, estimate=estimate)

    def describe(self) -> str:
        return "us_fixed (retail schedule: stocks per-share, options per-contract; sell adds TAF+SEC)"

    # ── routing ─────────────────────────────────────────────────────────────
    def _compute(self, intent: OrderIntent, fill: Order | None, *, estimate: bool) -> dict:
        if _is_option(intent, fill):
            return self._compute_option(intent, fill, estimate=estimate)
        return self._compute_equity(intent, fill, estimate=estimate)

    # ── stock/ETF ───────────────────────────────────────────────────────────
    def _compute_equity(self, intent: OrderIntent, fill: Order | None, *, estimate: bool) -> dict:
        size, value = _qty_value(intent, fill, estimate=estimate)
        if size <= 0 and value <= 0:
            return {"asset_class": "equity", "qty": 0.0, "value": 0.0, "total": 0.0}
        commission = min(max(size * self.commission_per_share, self.commission_min),
                         max(value * self.commission_max_pct, self.commission_min))
        platform = min(max(size * self.platform_per_share, self.platform_min),
                       max(value * self.platform_max_pct, self.platform_min))
        settlement = size * self.settlement_per_share
        cat = size * self.cat_per_share
        taf = sec = 0.0
        if intent.side is Side.SELL:
            taf = min(max(size * self.taf_per_share, self.taf_min), self.taf_max)
            sec = max(value * self.sec_fee_rate, self.sec_fee_min)
        total = round(commission + platform + settlement + cat + taf + sec, 4)
        return {
            "asset_class": "equity", "qty": size, "value": round(value, 2),
            "commission": round(commission, 4), "platform": round(platform, 4),
            "settlement": round(settlement, 4), "cat": round(cat, 6),
            "taf": round(taf, 4), "sec": round(sec, 4), "total": total,
        }

    # ── option ──────────────────────────────────────────────────────────────
    def _compute_option(self, intent: OrderIntent, fill: Order | None, *, estimate: bool) -> dict:
        executed = _executed_qty_price(fill)
        if executed is not None:
            contracts, premium = executed
        elif estimate:
            contracts = float(intent.qty or 0.0)
            premium = _preview_price(intent, fill)
        else:
            return {"asset_class": "option", "contracts": 0.0, "notional": 0.0, "total": 0.0}
        if contracts <= 0:
            return {"asset_class": "option", "contracts": 0.0, "notional": 0.0, "total": 0.0}
        notional = premium * contracts * self.OPT_MULTIPLIER
        per_contract_comm = (self.opt_comm_per_contract_high if premium > 0.10
                             else self.opt_comm_per_contract_low)
        commission = max(per_contract_comm * contracts, self.opt_comm_min_order)
        platform = self.opt_platform_per_contract * contracts
        orf = self.opt_orf_per_contract * contracts
        occ = min(self.opt_occ_per_contract * contracts, self.opt_occ_max_order)
        settlement = self.opt_settlement_per_contract * contracts
        cat = self.opt_cat_per_contract * contracts
        taf = sec = 0.0
        if intent.side is Side.SELL:
            taf_rate = self.opt_taf_index if self._is_index_option(intent.symbol) else self.opt_taf_per_contract
            taf = taf_rate * contracts
            sec = max(self.sec_fee_rate * notional, self.sec_fee_min)
        total = round(commission + platform + orf + occ + settlement + cat + taf + sec, 4)
        return {
            "asset_class": "option", "contracts": contracts, "premium": round(premium, 4),
            "notional": round(notional, 2),
            "commission": round(commission, 4), "platform": round(platform, 4),
            "orf": round(orf, 4), "occ": round(occ, 4),
            "settlement": round(settlement, 4), "cat": round(cat, 6),
            "taf": round(taf, 4), "sec": round(sec, 4), "total": total,
        }

    @staticmethod
    def _is_index_option(symbol: str) -> bool:
        """Stub: always False. Index options (cash-settled roots SPX/NDX/RUT/VIX) pay TAF=0 instead
        of $0.00329/contract, but the universe holds no index options — OCC ETF symbols
        (SPY/QQQ/IWM/VIXY) are stock options. Needs a curated root list before it can return True."""
        return False


def _ceil_cent(x: float) -> float:
    """Round UP to the cent, the way a broker bills a daily fee total.

    `round(x, 10)` first because a sum of per-share rates lands on values like 0.010000000000000002,
    and ceiling that raw would bill two cents for a one-cent fee."""
    return math.ceil(round(x, 10) * 100) / 100 if x > 0 else 0.0


@COST_REGISTRY.register("alpaca_fees")
class AlpacaFeeModel(CostModel):
    """Accrue Alpaca regulatory fees for daily settlement.

    Rates follow the published Brokerage Fee Schedule dated 2026-09-01.
    SEC and TAF apply to sales. CAT applies to both sides. Round OCC up per
    fill and round the other fees up separately on their daily totals.

    For options, TAF is uncapped, SEC uses premium notional and CAT counts
    100 equivalent shares per contract. Index options, professional routing
    and the Elite Smart Router are outside the model.
    """
    # Equities and ETFs
    commission = 0.0
    sec_fee_rate = 0.0000206             # SEC §31, per $ of SELL principal (rate as of 2026-04-04)
    taf_per_share = 0.000195             # FINRA TAF, per SELL share
    taf_max_per_trade = 9.79             # per TRADE, so it is applied before the daily sum
    cat_per_share = 0.000003             # CAT, per executed equivalent share, BOTH sides

    # US equity options
    opt_orf_per_contract = 0.015         # both sides
    opt_occ_per_contract = 0.025         # both sides; the schedule states no per-trade cap
    opt_taf_per_contract = 0.00329       # SELL only. NO cap: the equity row spells out
                                         # "Max of $9.79 per trade", the option row does not.
    OPT_MULTIPLIER = 100                 # also the CAT basis: 1 contract = 100 equivalent shares

    def __init__(self) -> None:
        self._reset_day()

    def _reset_day(self) -> None:
        self._sell_value = 0.0      # SEC §31 basis: the day's SELL principal
        self._taf_accrued = 0.0     # TAF is capped per TRADE, so summed rather than re-derived
        self._cat_units = 0.0       # executed equivalent shares, both sides
        self._orf_accrued = 0.0     # ORF: aggregated across the day, one ceil at settle
        self._occ_ceiled = 0.0      # OCC: ceiled PER TRADE (see settle_day), summed already-rounded
        self._fills = 0

    # ── accrual ─────────────────────────────────────────────────────────────
    def charge(self, intent: OrderIntent, fill: Order | None) -> float:
        """Record the fill and defer the cash charge until settle_day()."""
        d = self._compute(intent, fill, estimate=False)
        if not d["_accrued"]:
            return 0.0
        self._sell_value += d["_sell_value"]
        self._taf_accrued += d["taf"]
        self._cat_units += d["_cat_units"]
        self._orf_accrued += d["_orf"]
        # OCC rounds up to the cent on each fill before entering the daily total.
        self._occ_ceiled += _ceil_cent(d["_occ"])
        self._fills += 1
        return 0.0

    def settle_day(self) -> float:
        """Round daily fees separately, add the pre-rounded OCC total and reset accruals."""
        sec = _ceil_cent(self._sell_value * self.sec_fee_rate)
        taf = _ceil_cent(self._taf_accrued)
        cat = _ceil_cent(self._cat_units * self.cat_per_share)
        orf = _ceil_cent(self._orf_accrued)
        occ = round(self._occ_ceiled, 2)
        self._reset_day()
        return round(sec + taf + cat + orf + occ, 4)

    def day_accrual(self) -> dict:
        """Return unsettled fees so checkpoints can preserve a partial trading day."""
        return {"sell_value": self._sell_value, "taf_accrued": self._taf_accrued,
                "cat_units": self._cat_units, "orf_accrued": self._orf_accrued,
                "occ_ceiled": self._occ_ceiled, "fills": self._fills}

    def restore_accrual(self, state: dict | None) -> None:
        """Reinstate buckets saved by day_accrual(). A run resumed mid-session would otherwise bill
        only the fills that came after the restart."""
        s = state or {}
        self._sell_value = float(s.get("sell_value", 0.0))
        self._taf_accrued = float(s.get("taf_accrued", 0.0))
        self._cat_units = float(s.get("cat_units", 0.0))
        self._orf_accrued = float(s.get("orf_accrued", 0.0))
        self._occ_ceiled = float(s.get("occ_ceiled", 0.0))
        self._fills = int(s.get("fills", 0))

    # ── preview ─────────────────────────────────────────────────────────────
    def estimate(self, intent: OrderIntent, fill: Order | None = None) -> float:
        """Round the combined preview once. Settlement rounds fee types separately."""
        return self._compute(intent, fill, estimate=True)["total"]

    def breakdown(self, intent: OrderIntent, fill: Order | None = None,
                  *, estimate: bool = True) -> dict:
        return self._compute(intent, fill, estimate=estimate)

    def describe(self) -> str:
        return "alpaca_fees (Alpaca's own schedule: $0 commission, SEC+TAF+CAT, settled daily)"

    def fee_schedule(self) -> dict:
        return {
            "currency": "USD",
            "equity": {
                "commission": self.commission,
                "sec_fee_rate_sell": self.sec_fee_rate,
                "taf_per_share_sell": self.taf_per_share,
                "taf_max_per_trade": self.taf_max_per_trade,
                "cat_per_share_both_sides": self.cat_per_share,
            },
            "option": {
                "commission_per_contract": 0.0,
                "orf_per_contract_both_sides": self.opt_orf_per_contract,
                "occ_per_contract_both_sides": self.opt_occ_per_contract,
                "taf_per_contract_sell": self.opt_taf_per_contract,
                "taf_max_per_trade": None,
                "cat_per_contract_both_sides": self.cat_per_share * self.OPT_MULTIPLIER,
                "sec_fee_rate_sell": self.sec_fee_rate,
                "sec_fee_basis": "premium notional (contracts x premium x 100), not strike notional",
                "verification": ("Rates follow Alpaca's published schedule. Option charges have "
                                 "not been reconciled against broker billing. Index options "
                                 "(SPX/XSP/DJX/VIX) additionally "
                                 "pay per-symbol exchange fees and a commission this model does "
                                 "not charge; the universe holds no index roots."),
            },
            "notes": ("The simulator charges no commission on US stocks, ETFs or equity options. "
                      "SEC and TAF apply to sales. CAT applies to all fills. Options also incur "
                      "ORF and OCC on both sides. OCC rounds up to cents per fill. Other fees "
                      "round up separately by type each day. Previews round the combined cost "
                      "once, so settlement can be higher or lower."),
        }

    # ── routing ─────────────────────────────────────────────────────────────
    def _compute(self, intent: OrderIntent, fill: Order | None, *, estimate: bool) -> dict:
        if _is_option(intent, fill):
            return self._compute_option(intent, fill, estimate=estimate)
        return self._compute_equity(intent, fill, estimate=estimate)

    def _compute_equity(self, intent: OrderIntent, fill: Order | None, *, estimate: bool) -> dict:
        size, value = _qty_value(intent, fill, estimate=estimate)
        if size <= 0 and value <= 0:
            return {"asset_class": "equity", "qty": 0.0, "value": 0.0, "total": 0.0, "taf": 0.0,
                    "_sell_value": 0.0, "_cat_units": 0.0, "_orf": 0.0, "_occ": 0.0, "_accrued": False}
        cat_units = size
        sell_value = value if intent.side is Side.SELL else 0.0
        taf = 0.0
        if intent.side is Side.SELL:
            # The cap is per TRADE while the sum is per day, so it must bite here — capping the
            # daily total instead would let a single 60k-share sell escape the $9.79 ceiling.
            taf = min(size * self.taf_per_share, self.taf_max_per_trade)
        sec = sell_value * self.sec_fee_rate
        cat = cat_units * self.cat_per_share
        return {
            "asset_class": "equity", "qty": size, "value": round(value, 2),
            "commission": self.commission,
            "sec": round(sec, 6), "taf": round(taf, 6), "cat": round(cat, 6),
            "total": _ceil_cent(sec + taf + cat),
            "_sell_value": sell_value, "_cat_units": cat_units, "_orf": 0.0, "_occ": 0.0,
            "_accrued": True,
        }

    def _compute_option(self, intent: OrderIntent, fill: Order | None, *, estimate: bool) -> dict:
        executed = _executed_qty_price(fill)
        if executed is not None:
            contracts, premium = executed
        elif estimate:
            contracts = float(intent.qty or 0.0)
            premium = _preview_price(intent, fill)
        else:
            contracts = premium = 0.0
        if contracts <= 0:
            return {"asset_class": "option", "contracts": 0.0, "notional": 0.0, "total": 0.0,
                    "taf": 0.0, "_sell_value": 0.0, "_cat_units": 0.0, "_orf": 0.0, "_occ": 0.0,
                    "_accrued": False}
        # SEC §31 is charged on "Trade Value" — the PREMIUM notional, which is what changes hands,
        # not the strike/underlying notional the contract controls.
        notional = premium * contracts * self.OPT_MULTIPLIER
        orf = self.opt_orf_per_contract * contracts
        occ = self.opt_occ_per_contract * contracts
        cat_units = contracts * self.OPT_MULTIPLIER      # 1 contract = 100 executed equiv. shares
        sell_value = notional if intent.side is Side.SELL else 0.0
        taf = self.opt_taf_per_contract * contracts if intent.side is Side.SELL else 0.0
        sec = sell_value * self.sec_fee_rate
        cat = cat_units * self.cat_per_share
        return {
            "asset_class": "option", "contracts": contracts, "premium": round(premium, 4),
            "notional": round(notional, 2), "commission": 0.0,
            "orf": round(orf, 4), "occ": round(occ, 4),
            "sec": round(sec, 6), "taf": round(taf, 6), "cat": round(cat, 6),
            "total": _ceil_cent(orf + occ + sec + taf + cat),
            # Keep ORF and OCC separate for daily and per-fill rounding, respectively.
            "_sell_value": sell_value, "_cat_units": cat_units,
            "_orf": orf, "_occ": occ, "_accrued": True,
        }


@COST_REGISTRY.register("flat_fee")
class FlatFeeModel(CostModel):
    """Flat per-trade commission — simple cross-market benchmarking default."""

    def __init__(self, per_trade: float = 1.0) -> None:
        self._per_trade = per_trade

    def charge(self, intent: OrderIntent, fill: Order | None) -> float:
        return float(self._per_trade)

    def describe(self) -> str:
        return f"flat_fee (${self._per_trade:.2f}/trade)"
