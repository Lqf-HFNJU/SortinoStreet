"""Backtest data providers — read ONLY the local store, sliced to as_of.

`OfflineMarketData` reads bars, macro observations, and filings as of the
backtest decision time. News revisions must have been published and available
by that time. Quotes use the most recent visible bar.

Internally it is a FACADE over one class per data type (bars/quote, fundamentals,
macro, news), each a small object that owns its store reads and delegates the shared
tz/as_of/resample/PIT logic to `data.providers.asof`. The facade wires them together
(get_quote needs the profile's shares; valuation needs get_quote) and keeps exposing
the low-level handles SimBroker + the option feed reach for (store, _market_tz,
_bars_df, bar_at, bars_between).

`OfflineOptionData` (bottom) is the backtest OptionData: historical chains + contract
prices from the store, greeks via Black-Scholes. It composes an OfflineMarketData for
the underlying price + risk-free rate.

Both are swapped in for the paper providers at build_runtime when mode=='backtest';
the tools above see only the MarketData / OptionData ABCs.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sortinostreet.core.market_data import MarketData
from sortinostreet.core.models import Bars, OptionContract, Quote
from sortinostreet.data.store import Store
from sortinostreet.data.providers import asof
from sortinostreet.data.providers.financials import FinancialHistory, available_at, number
from sortinostreet.markets import bs
from sortinostreet.markets.us_equity_hours import RegularSchedule


class OfflineBarsFeed:
    """Bars & quotes from the store, sliced to <= as_of. Also serves SimBroker's
    matching primitives (bar_at / bars_between) and the marking reads. `profile_lookup`
    (wired by the facade after the fundamentals feed exists) supplies shares_outstanding
    for the quote's turnover%; None leaves it unpopulated."""

    def __init__(self, store: Store, market_tz: str, disk_tf: str, *,
                 schedule: RegularSchedule | None = None) -> None:
        self.store = store
        self._market_tz = market_tz
        self._tf = disk_tf
        self._schedule = schedule
        self._profile_lookup = None          # set by the facade: (symbol, cut) -> profile|None

    def _bars_df(self, symbol: str, timeframe: str):
        # OCC option symbols (start "O:") live under options/bars/<OCC>, not bars/<SYM>.
        # Routing here means bar_at / bars_between (SimBroker matching + marking) work for
        # option contracts too — without it SimBroker can't price/settle option positions.
        if symbol.startswith("O:"):
            df = self.store.read_df(self.store.option_bars(symbol))
        else:
            df = self.store.read_df(self.store.bars(symbol, timeframe))
        if df is None:
            raise FileNotFoundError(f"no {timeframe} bars for {symbol} in store")
        return asof.to_market_index(df, self._market_tz)

    def get_bars(self, symbol: str, timeframe: str, lookback: int, *, as_of: datetime) -> Bars:
        asof.timeframe_minutes(timeframe)
        # A symbol with no bars in the store returns an EMPTY Bars (not an exception) — same as
        # the paper loader, so the shared bars_to_dict serializer emits the identical
        # {reason:"no_data", note:"...verify the symbol"} envelope in both modes. (SimBroker's
        # internal matching uses _bars_df/bars_between directly, which still raise, guarded there.)
        try:
            df = self._bars_df(symbol, self._tf)
        except FileNotFoundError:
            return Bars(symbol=symbol, timeframe=timeframe, bars=[], as_of=as_of)
        # SimClock labels decisions by the source minute whose close was observed.
        end = as_of.replace(second=0, microsecond=0) + timedelta(minutes=self._bar_minutes())
        return asof.market_bars(df, symbol, timeframe, lookback, as_of=as_of, visible_until=end,
                                schedule=self._schedule, source=self._tf)

    def _bar_minutes(self) -> int:
        """Width of the store's on-disk bar, so a quote can be stamped at the bar's CLOSE."""
        return asof.TIMEFRAME_MIN.get(self._tf) or 1

    def get_quote(self, symbol: str, *, as_of: datetime) -> Quote:
        df = self._bars_df(symbol, self._tf)            # market-tz index
        sl = df[df.index <= as_of]                      # every 1-min bar closed by now
        if sl.empty:
            raise FileNotFoundError(f"no bar <= {as_of} for {symbol}")
        last = sl.iloc[-1]
        # Session statistics use regular hours; prev_close uses the prior session.
        # The latest trade may be outside regular hours. The store has no bid/ask feed.
        rth = sl[asof.rth_mask(sl.index, self._schedule)]
        # Before today's first trade, the last print can belong to yesterday.
        # Keep its price and timestamp but use the requested day for statistics.
        local = as_of.astimezone(sl.index.tz)
        today = (local.replace(hour=0, minute=0, second=0, microsecond=0) if symbol.startswith("O:")
                 else asof.equity_day_start(local))
        split = rth.index.searchsorted(today)
        day = rth.iloc[split:]                         # this trade date's RTH session so far
        # Before the open, current-session statistics remain unavailable.
        empty_day = day.empty
        prev_close = float(rth["close"].iloc[split - 1]) if split else None
        if prev_close is None and not empty_day:
            prev_close = float(day.iloc[0].open)
        # shares_outstanding (PIT, market-calendar sliced) so turnover% = volume/shares is
        # populated — mirrors paper's _attach_shares. Defensive: a missing profile just leaves
        # it None (turnover% stays null downstream), never raises. bid/ask stay None (bars-only).
        shares = None
        try:
            if self._profile_lookup is not None:
                prof = self._profile_lookup(symbol, asof.to_market_cut(as_of, self._market_tz))
                so = prof.get("shares_outstanding") if prof else None
                shares = float(so) if so is not None else None
        except Exception:
            shares = None
        # `last` is that bar's CLOSE, so the print happened at the END of the bar's minute, not at
        # its label. Bars are labelled by the START of their interval (the 09:30 bar covers
        # 09:30:00-09:31:00), so stamping quote_ts with the label claimed the price existed a full
        # minute before it did. Paper carries a real second-resolution print time, so carrying
        # seconds here makes the field mean the same thing in both modes.
        #
        # LAST SECOND of the bar, not the start of the next one: a bar labelled 15:59 closes at
        # 16:00:00, and that instant reads as post-market — which would file the regular session's
        # final print as an after-hours trade and shift `session` with it.
        bar_end = (sl.index[-1].to_pydatetime()
                   + timedelta(minutes=self._bar_minutes(), seconds=-1))
        return Quote(symbol=symbol, bid=None, ask=None, last=float(last.close), as_of=as_of,
                     quote_ts=bar_end,
                     day_open=None if empty_day else float(day.iloc[0].open),
                     day_high=None if empty_day else float(day["high"].max()),
                     day_low=None if empty_day else float(day["low"].min()),
                     prev_close=prev_close,
                     volume=None if empty_day else float(day["volume"].sum()),
                     shares_outstanding=shares)

    def get_quotes(self, symbols, *, as_of):
        # A symbol absent from the store yields an EMPTY quote (last/prev_close/volume all 0),
        # mirroring the paper loader — the shared get_quote tool then routes it to the same
        # {reason:"unknown_symbol"} branch (a fully-empty quote = unknown/invalid ticker),
        # instead of dropping it (which produced a divergent {reason:"no_data"}).
        out = {}
        for s in symbols:
            try:
                out[s] = self.get_quote(s, as_of=as_of)
            except FileNotFoundError:
                out[s] = Quote(symbol=s, bid=None, ask=None, last=0.0, as_of=as_of,
                               quote_ts=as_of, day_open=0.0, day_high=0.0, day_low=0.0,
                               prev_close=0.0, volume=0.0)
        return out

    def bar_at(self, symbol: str, ts: datetime):
        """The bar AT exactly `ts`, else the most recent <= ts. For marking / fallback."""
        df = self._bars_df(symbol, self._tf)
        if ts in df.index:
            return df.loc[ts]
        sl = df[df.index <= ts]
        return sl.iloc[-1] if not sl.empty else None

    def bars_between(self, symbol: str, start: datetime, end: datetime):
        """The 1-min bars in (start, end] — the bars to walk for matching between two
        decision points. Returns a list of (timestamp, row). SimBroker fills the first
        one after an order's submission and checks stops on every one."""
        df = self._bars_df(symbol, self._tf)
        sl = df[(df.index > start) & (df.index <= end)]
        return list(sl.iterrows())


class OfflineFundamentals:
    """Fundamentals sections sliced to <= as_of. Reproduces the paper shape where the
    data is historically obtainable; sections that only exist as a current snapshot from
    free sources (analyst/ownership/estimates) honestly return {note: unavailable} rather
    than leaking today's values into a past decision. `quote_lookup` (the bars feed's
    get_quote) prices valuation ratios."""

    def __init__(self, store: Store, market_tz: str, quote_lookup) -> None:
        self.store = store
        self._market_tz = market_tz
        self._quote_lookup = quote_lookup       # (symbol, *, as_of) -> Quote

    def get_fundamentals(self, symbol: str, *, as_of: datetime, view=None) -> dict:
        cut = asof.to_market_cut(as_of, self._market_tz)
        default = ["profile", "valuation", "financials", "analyst", "ownership", "calendar"]
        views = view or default
        out: dict = {}

        history = self._financial_history(symbol, cut)
        fin = history.financials()                  # shared by financials + valuation
        prof = self._profile_at(symbol, cut)

        for v in views:
            if v == "financials":
                out["financials"] = fin or {"note": "unavailable"}
            elif v == "profile":
                out["profile"] = prof or {"note": "unavailable"}
            elif v == "valuation":
                out["valuation"] = self._valuation(symbol, cut, fin, prof, as_of, history) or {"note": "unavailable"}
            elif v == "calendar":
                out["calendar"] = self._calendar_at(symbol, cut)
            else:
                # analyst / ownership / insider / estimates: free sources give only a
                # CURRENT snapshot (no history) — serving it in backtest = lookahead.
                out[v] = {"note": "unavailable", "reason": "no point-in-time history for this section"}
        return out

    def _financial_history(self, symbol, cut):
        df = self.store.read_df(self.store.fundamentals(symbol))
        splits = self.store.read_df(self.store.corp_actions(symbol, "splits"))
        return FinancialHistory(df, cut, self._market_tz, splits=splits)

    def _financials_at(self, symbol, cut):
        return self._financial_history(symbol, cut).financials()

    def _profile_at(self, symbol, cut):
        import pandas as pd
        df = self.store.read_df(self.store.profile(symbol))
        if df is None or df.empty:
            return None
        idx = pd.to_datetime(df.index)
        idx = idx.tz_localize(None) if idx.tz is not None else idx
        eligible = idx <= cut
        if "available_at" in df:
            instant = pd.Timestamp(cut)
            if instant.tzinfo is None:
                instant = instant.tz_localize(self._market_tz)
            instant = instant.tz_convert("UTC")
            eligible = list(eligible)
            for i, value in enumerate(df["available_at"]):
                release = available_at({"available_at": value, "filing_date": idx[i]}, self._market_tz)
                eligible[i] = eligible[i] and release is not None and release <= instant
        sl = df[eligible].sort_index()
        if sl.empty:
            return None
        r = sl.iloc[-1]
        return {"name": r.get("name"), "exchange": r.get("exchange"), "currency": r.get("currency"),
                "market_cap": r.get("market_cap"), "shares_outstanding": r.get("shares_outstanding"),
                "industry": r.get("sic_description"), "employees": r.get("employees"),
                "website": r.get("homepage"), "summary": r.get("description"),
                "as_of": str(sl.index[-1])[:10]}

    def _ttm_eps(self, symbol, cut):
        """True trailing-twelve-months diluted EPS as of `cut`. Thin wrapper over _ttm_sum."""
        return self._ttm_sum(symbol, cut, "eps_diluted")

    def _ttm_sum(self, symbol, cut, field: str):
        """Sum four consecutive, public fiscal quarters; never bridge a missing quarter."""
        return self._financial_history(symbol, cut).ttm_sum(field)

    def _valuation(self, symbol, cut, fin, prof, as_of, history=None):
        """Derive PE/PB/ROE/margins from the latest filing + price at as_of (no live source).
        pe_ttm uses a real trailing-twelve-months EPS (see _ttm_eps), matching the paper
        get_fundamentals which sources a true TTM PE from finnhub/yfinance. `cut` is the
        market-local date (for _ttm_eps's filing filter); `as_of` is the real UTC-aware
        instant used for the price quote (bars are UTC — must not feed it the ET-naive cut)."""
        if not fin:
            return None
        try:
            px = self._quote_lookup(symbol, as_of=as_of).last
        except Exception:
            px = None
        history = history or self._financial_history(symbol, cut)
        px = number(px)
        eq = number(fin.get("equity"))
        shares = number(prof.get("shares_outstanding")) if prof else None
        market_cap = px * shares if px is not None and px > 0 and shares is not None and shares > 0 else None
        ttm_eps = history.ttm_sum("eps_diluted")
        # TTM flows, not the latest filing's raw value: a ratio whose numerator silently switches
        # between one quarter and a full year is incomparable across symbols and jumps ~4x within
        # one. Equity is a BALANCE (a point-in-time stock), so it is taken as reported.
        ttm_ni = history.ttm_sum("net_income")
        ttm_rev = history.ttm_sum("revenue")
        annual_eps = history.annual("eps_diluted")
        def _ratio(a, b, digits=2):
            return round(a / b, digits) if a is not None and b is not None and b > 0 else None
        def _pct(a, b):
            return round(a / b * 100, 2) if a is not None and b is not None and b > 0 else None
        def _growth(field):
            current, previous = history.ttm_sum(field), history.ttm_sum(field, quarters_ago=4)
            return (_pct(current - previous, previous)
                    if current is not None and previous is not None else None)
        out = {
            "pe_ttm": _ratio(px, ttm_eps),
            "pe_annual": _ratio(px, annual_eps),
            "ttm_eps": ttm_eps,                          # the trailing-4-quarter diluted EPS used
            "eps_ttm": ttm_eps,                          # same name as the paper valuation section
            "ps_ttm": _ratio(market_cap, ttm_rev),
            "pcf_ttm": _ratio(market_cap, history.ttm_sum("operating_cash_flow")),
            "gross_margin_pct": _pct(history.ttm_sum("gross_profit"), ttm_rev),
            "operating_margin_pct": _pct(history.ttm_sum("operating_income"), ttm_rev),
            "net_margin_pct": _pct(ttm_ni, ttm_rev),
            "roe_pct": _pct(ttm_ni, eq),
            "pb": _ratio(market_cap, eq),
            "current_ratio": _ratio(history.annual("current_assets"),
                                    history.annual("current_liabilities"), 4),
            "eps_growth_yoy_pct": _growth("eps_diluted"),
            "revenue_growth_yoy_pct": _growth("revenue"),
            "note": ("TTM (trailing twelve months) flows require four consecutive public fiscal quarters; Q4 is derived "
                     "from FY minus that fiscal year's Q1-Q3. Margins use TTM flows; roe_pct uses "
                     "latest reported equity. PS/PCF/PB use the as-of price and available profile "
                     "shares. pe_annual and current_ratio use the latest full-year filing. YoY compares consecutive "
                     "TTM windows and is null for a nonpositive prior base. Ratios are null when "
                     "their required inputs are missing or their denominator is nonpositive. "
                     "Derived EPS reflects only splits already effective by as_of; reported EPS is unchanged."),
        }
        return out

    def _calendar_at(self, symbol, cut):
        """Return dividends, splits, and earnings announcement dates.

        The dates-only earnings file supplies announcement dates without EPS values.
        Financial statements remain gated by filing_date, the later SEC filing date."""
        import pandas as pd
        out = {"dividends": [], "splits": []}
        out.update(self._earnings_at(symbol, cut))
        div = self.store.read_df(self.store.corp_actions(symbol, "dividends"))
        spl = self.store.read_df(self.store.corp_actions(symbol, "splits"))
        if div is not None and not div.empty:
            out.update(self._dividends_at(div, cut, self._market_tz))
        if spl is not None and not spl.empty:
            s = spl[pd.to_datetime(spl["execution_date"]).dt.tz_localize(None) <= cut]
            out["splits"] = [{"date": str(x.execution_date)[:10], "ratio": f"{x.split_to}:{x.split_from}"}
                             for x in s.tail(3).itertuples()]
        return out

    def corporate_actions(self, symbol, *, as_of) -> dict:
        """Dividends + splits for any symbol. Works for ETFs, which have no fundamentals at all."""
        import pandas as pd
        cut = asof.to_market_cut(as_of, self._market_tz)
        out: dict = {"symbol": (symbol or "").upper()}
        div = self.store.read_df(self.store.corp_actions(symbol, "dividends"))
        if div is not None and not div.empty:
            out.update(self._dividends_at(div, cut, self._market_tz))
        spl = self.store.read_df(self.store.corp_actions(symbol, "splits"))
        if spl is not None and not spl.empty:
            s = spl[pd.to_datetime(spl["execution_date"]).dt.tz_localize(None) <= cut]
            out["splits"] = [{"date": str(x.execution_date)[:10],
                              "ratio": f"{x.split_to}:{x.split_from}"}
                             for x in s.tail(3).itertuples()]
        return out

    # Limit indicative dates when a calendar provides no announcement metadata.
    _EARNINGS_SCHEDULE_HORIZON_DAYS = 45

    def _earnings_at(self, symbol, cut) -> dict:
        """Earnings dates, with future schedules gated by their own publication time.

        Mark indicative dates as estimates when announcement metadata is absent.
        This dates-only view never returns future results or EPS values.
        """
        import pandas as pd
        cut = asof.to_market_cut(cut, self._market_tz)
        df = self.store.read_df(self.store.earnings_dates(symbol))
        if df is None or df.empty or "report_date" not in df.columns:
            return {"earnings_note": ("no earnings dates for this symbol in the dataset (ETFs never "
                                      "have them; a stock missing them is a gap in the download)")}
        d = df.copy()
        d["rd"] = pd.to_datetime(d["report_date"], errors="coerce").dt.tz_localize(None)
        d = d.dropna(subset=["rd"])
        cut_day = pd.Timestamp(cut).normalize()
        out: dict = {}
        schedule_fields = ("schedule_available_at", "schedule_announced_at")
        has_schedule_metadata = any(field in d.columns for field in (*schedule_fields, "schedule_status"))

        def schedule_known(record):
            status = record.get("schedule_status")
            if pd.notna(status) and str(status).strip() and status != "confirmed":
                return False
            instants = []
            for field in schedule_fields:
                value = record.get(field)
                if value is None or pd.isna(value) or not str(value).strip():
                    continue
                try:
                    stamp = pd.Timestamp(value)
                    if pd.isna(stamp):
                        return False
                    if stamp.tzinfo is None:
                        stamp = stamp.normalize() + pd.DateOffset(days=1)
                    else:
                        stamp = stamp.tz_convert(self._market_tz).tz_localize(None)
                except (TypeError, ValueError):
                    return False
                instants.append(stamp)
            return bool(instants) and max(instants) <= cut

        def row(x, upcoming):
            report_time = getattr(x, "report_time", None)
            r = {"date": str(x.report_date)[:10],
                 "when": report_time if pd.notna(report_time) and report_time else "unknown"}
            days = int((x.rd - cut_day).days)
            r["days_away" if upcoming else "days_ago"] = abs(days)
            return r

        # A report without a known time cannot become historical at the start of
        # its date. Post-market and unknown-time events stay pending through today.
        pending_today = (d["rd"] == cut_day) & (d.get("report_time", "unknown") != "pre-market")
        past = d[(d["rd"] < cut_day) | ((d["rd"] == cut_day) & ~pending_today.reindex(d.index, fill_value=False))]
        future = d[(d["rd"] > cut_day) | pending_today]
        if has_schedule_metadata:
            announced = future[future.apply(schedule_known, axis=1)] if not future.empty else future
            if not announced.empty:
                out["next_earnings"] = row(announced.sort_values("rd").iloc[0], True)
            else:
                out["next_earnings"] = {
                    "date": None, "when": "unknown",
                    "note": "No future earnings schedule is verified as announced by this time."}
        elif not future.empty:
            nxt = future.sort_values("rd").iloc[0]
            if int((nxt.rd - cut_day).days) <= self._EARNINGS_SCHEDULE_HORIZON_DAYS:
                out["next_earnings"] = row(nxt, True)
                out["next_earnings"]["status"] = "estimated"
                out["next_earnings"]["note"] = (
                    "Historical calendar estimate; its schedule announcement time is unverified.")
            else:
                out["next_earnings"] = {
                    "date": None, "when": "unknown",
                    "note": (f"No confirmed announcement or estimate within "
                             f"{self._EARNINGS_SCHEDULE_HORIZON_DAYS} days.")}
        if not past.empty:
            out["last_earnings"] = row(past.sort_values("rd").iloc[-1], False)
        out["earnings_note"] = ("dates are ANNOUNCEMENT dates (when the results went public). The "
                                "`filing_date` in view=['financials'] is the later SEC filing — "
                                "typically about a week after — so a just-reported quarter shows up "
                                "here BEFORE its full statements become readable there. Future "
                                "dates are confirmed only after a public schedule announcement. "
                                "Estimates are labelled explicitly.")
        return out

    @staticmethod
    def _dividends_at(div, cut, market_tz="America/New_York") -> dict:
        """Separate a dividend's published schedule from its published amount.

        Vendor declaration dates may describe an annual distribution calendar.
        A cash amount with publication metadata is gated by that metadata, including
        corrections published after the ex-date. Without that metadata the ex-date
        makes historical amounts visible. Raw store
        amounts remain intact for the broker's corporate-action accounting.
        """
        import pandas as pd
        cut = asof.to_market_cut(cut, market_tz)

        def public_at(record, fields):
            instants = []
            for field in fields:
                value = record.get(field)
                if value is None or pd.isna(value) or not str(value).strip():
                    continue
                try:
                    stamp = pd.Timestamp(value)
                    if pd.isna(stamp):
                        return None
                    if stamp.tzinfo is None:
                        # A date or timezone-free timestamp cannot establish an
                        # intraday release time; wait until the next local day.
                        stamp = stamp.normalize() + pd.DateOffset(days=1)
                    else:
                        stamp = stamp.tz_convert(market_tz).tz_localize(None)
                except (TypeError, ValueError):
                    return None
                instants.append(stamp)
            return max(instants) if instants else None

        d = div.copy()
        d["ex_dt"] = pd.to_datetime(d["ex_date"], errors="coerce").dt.tz_localize(None)
        recent, upcoming = [], []
        for x in d.dropna(subset=["ex_dt"]).sort_values("ex_dt").to_dict("records"):
            amount_fields = ("amount_available_at", "amount_announced_at")
            explicit_amount = any(pd.notna(x.get(k)) and str(x.get(k)).strip() for k in amount_fields)
            amount_at = public_at(x, amount_fields)
            amount_known = amount_at is not None and amount_at <= cut
            schedule_fields = ("schedule_available_at", "schedule_announced_at")
            explicit_schedule = any(pd.notna(x.get(k)) and str(x.get(k)).strip()
                                    for k in schedule_fields)
            declaration_at = public_at(x, ("declaration_date",))
            schedule_at = public_at(x, schedule_fields) if explicit_schedule else declaration_at
            schedule_known = schedule_at is not None and schedule_at <= cut
            forward = x["ex_dt"] > cut
            if forward and not (schedule_known or amount_known):
                continue

            show_amount = amount_known or (not forward and not explicit_amount)
            r = {"ex_date": str(x["ex_date"])[:10],
                 "cash_amount": number(x.get("cash_amount")) if show_amount else None}
            if not show_amount:
                r["note"] = ("The cash amount is not verified as public at this time. "
                             "null means unavailable, not zero.")
            if schedule_known and declaration_at is not None and declaration_at <= cut:
                r["schedule_declared_on"] = str(x["declaration_date"])[:10]
            pay = x.get("pay_date")
            if pd.notna(pay):
                r["pay_date"] = str(pay)[:10]
            if forward:
                r["days_to_ex"] = int((x["ex_dt"] - cut.normalize()).days)
                upcoming.append(r)
            else:
                recent.append(r)

        out = {"dividends": recent[-4:]}
        if upcoming:
            out["upcoming_dividends"] = upcoming[:3]
            out["dividends_note"] = ("Upcoming dates follow the published distribution schedule. "
                                     "A schedule declaration does not establish when the cash amount "
                                     "became public. Explicit amount-publication times also gate "
                                     "historical corrections; without that metadata amounts become "
                                     "visible on the ex-date. Holding through "
                                     "the ex-date credits cash to a long position and debits a short.")
        return out


# For daily observations without publication metadata, estimate availability
# using business days after the observation date and market-local time.
# Minute ETF proxies use bar timestamps.
_PUB_LAG = {
    "y3m": (0, (16, 15)), "y2": (0, (16, 15)), "y10": (0, (16, 15)), "y30": (0, (16, 15)),
    "dollar": (0, (16, 15)), "sp500": (0, (16, 15)), "nasdaq": (0, (16, 15)),
    "dow": (0, (16, 15)), "vix": (0, (16, 15)),
    "wti": (1, (9, 30)), "brent": (1, (9, 30)), "natgas": (1, (9, 30)),
}


class OfflineMacro:
    """The 4 macro views from the offline store, sliced to <= as_of (no lookahead):
      equity_indices — SPY/QQQ/DIA ETF proxies (Polygon, MINUTE) — price, not index points
      market_proxies — VIXY/UUP/USO/GLD/SLV ETF proxies + BTC spot (all MINUTE granularity)
      yield_curve    — 3M/2Y/10Y/30Y (FRED, DAILY — no free intraday source). The FRED
                       `dollar` series (DTWEXBGS) is downloaded into the store but NOT
                       surfaced here; the dollar read is the UUP proxy in market_proxies.
      commodities    — WTI/Brent/NatGas (FRED, DAILY)
    Every proxy entry: {price, prev_close, change_pct, as_of, meaning}, keyed by ticker.
    Proxies are minute-fresh (last bar <= as_of); change_pct is vs the PRIOR trading day's
    close (intraday cumulative move, a regime signal — not minute noise)."""

    def __init__(self, store: Store, market_tz: str, *, schedule: RegularSchedule | None = None) -> None:
        self.store = store
        self._market_tz = market_tz
        self._schedule = schedule

    def _series_point(self, name, as_of):
        """Latest two observation dates using only revisions available by as_of."""
        import pandas as pd
        df = self.store.read_df(self.store.macro(name))
        if df is None or df.empty:
            return None
        cut = asof.to_market_cut(as_of, self._market_tz)
        d = df.copy()
        idx = pd.to_datetime(d.index)
        d["_period"] = idx.tz_localize(None) if idx.tz is not None else idx
        archived = "available_at" in d.columns
        if archived:
            def release(value):
                try:
                    stamp = pd.Timestamp(value)
                    if pd.isna(stamp) or stamp.tzinfo is None:
                        return pd.NaT
                    return stamp.tz_convert(self._market_tz).tz_localize(None)
                except (TypeError, ValueError):
                    return pd.NaT
            d["_available"] = pd.to_datetime(d["available_at"].map(release))
        else:
            bdays, (hh, mm) = _PUB_LAG.get(name, (0, (0, 0)))
            period = pd.DatetimeIndex(d["_period"])
            release_day = period + pd.offsets.BDay(bdays) if bdays else period
            d["_available"] = release_day.normalize() + pd.Timedelta(hours=hh, minutes=mm)
        d = d[(d["_period"] <= cut) & (d["_available"] <= cut)]
        # Pick the latest eligible revision for each observation date before
        # computing the previous close; a revision is not another trading day.
        d = d.sort_values(["_period", "_available"], kind="stable").drop_duplicates("_period", keep="last")
        value_column = "value" if "value" in d.columns else "close"
        d["_value"] = d[value_column].map(number)
        d = d.dropna(subset=["_value"])
        if d.empty:
            return None
        last = float(d.iloc[-1]["_value"])
        previous = float(d.iloc[-2]["_value"]) if len(d) > 1 else last
        return last, previous, str(d.iloc[-1]["_period"])[:10], archived

    def get_macro(self, *, as_of: datetime, view=None) -> dict:
        import pandas as pd
        default = ["market_proxies", "equity_indices", "yield_curve"]
        _VALID = {"market_proxies", "equity_indices", "yield_curve", "commodities"}
        if isinstance(view, str):
            view = [v.strip() for v in view.split(",")] if view else None
        views = view or default
        bad = [v for v in views if v not in _VALID]
        if bad:                                          # match paper: explicit error, no silent {}
            return {"error": f"unknown macro view(s): {bad}", "valid": sorted(_VALID)}

        # market-local full timestamp (NOT date-stripped) for minute-granular proxy slicing.
        asof_local = pd.Timestamp(as_of)
        asof_local = (asof_local.tz_convert(self._market_tz).tz_localize(None)
                      if asof_local.tz is not None else asof_local)

        def _proxy_entry(name, kind, meaning, *, always_open=False):
            """Return the latest proxy bar and the prior regular-session close.

            Both values are bounded by as_of. always_open=True uses calendar-day
            boundaries for 24/7 series."""
            df = self.store.read_df(self.store.macro(name))
            if df is None or df.empty:
                return None
            idx = pd.to_datetime(df.index)
            idx = idx.tz_convert(self._market_tz).tz_localize(None) if idx.tz is not None else idx
            sl = df[idx <= asof_local]
            if sl.empty:
                return None
            sl_idx = idx[idx <= asof_local]
            col = "close" if "close" in sl.columns else "value"
            last = float(sl.iloc[-1][col])
            prev = asof.prev_session_close(sl_idx, sl[col], regular_hours=not always_open,
                                          schedule=self._schedule, as_of=asof_local)
            if prev is None:
                prev = last
            chg = round((last / prev - 1) * 100, 3) if prev else None
            # as_of as tz-aware ISO (market-local), matching the paper proxy shape exactly
            # so the timestamp format can't be used to tell the two apart.
            ts_local = pd.Timestamp(sl_idx[-1]).tz_localize(self._market_tz)
            return {kind: last, "prev_close": prev, "change_pct": chg,
                    "as_of": ts_local.isoformat(), "meaning": meaning}

        out: dict = {}
        if "equity_indices" in views:
            ei = {}
            for k, src, m in [("SPY", "proxy_spy", "SPY ETF — S&P 500 tracker (large-cap US equities); price is the traded ETF share price, not the index level"),
                              ("QQQ", "proxy_qqq", "QQQ ETF — Nasdaq-100 tracker (large-cap tech/growth); price is the traded ETF share price, not the index level"),
                              ("DIA", "proxy_dia", "DIA ETF — Dow Jones Industrials tracker (30 blue chips); price is the traded ETF share price, not the index level")]:
                e = _proxy_entry(src, "price", m)
                if e:
                    ei[k] = e
            out["equity_indices"] = ei or {"note": "unavailable"}
        if "market_proxies" in views:
            mp = {}
            vix = _proxy_entry("proxy_vixy", "price",
                               "VIXY ETF — VIX short-term futures exposure; price is the traded ETF share price, not the CBOE VIX level")
            if vix:
                mp["VIXY"] = vix
            for k, src, m in [
                ("UUP", "proxy_uup", "UUP ETF — US dollar index exposure (bullish USD); price is the traded ETF share price, not the DXY level"),
                ("USO", "proxy_uso", "USO ETF — WTI crude oil futures exposure; price is the traded ETF share price, not the per-barrel oil price"),
                ("GLD", "proxy_gld", "GLD ETF — gold bullion exposure; price is the traded ETF share price, not the spot price per ounce"),
                ("SLV", "proxy_slv", "SLV ETF — silver bullion exposure; price is the traded ETF share price, not the spot price per ounce")]:
                e = _proxy_entry(src, "price", m)
                if e:
                    mp[k] = e
            # BTC is REAL SPOT (crypto BTC/USD, 24/7) — same {price, prev_close, change_pct}
            # shape as the ETF proxies; prev_close is the prior calendar day's last bar.
            btc = _proxy_entry("spot_btc", "price",
                               "BTC/USD — real bitcoin spot price ($/coin, 24/7), not an ETF; "
                               "prev_close is the prior CALENDAR day's last print, since crypto "
                               "has no session",
                               always_open=True)
            if btc:
                mp["BTC"] = btc
            out["market_proxies"] = mp or {"note": "unavailable"}
        if "yield_curve" in views:
            # match the paper shape: rates_pct + per-maturity change_bps + canonical spreads.
            _MAT = {"y3m": "3month", "y2": "2year", "y10": "10year", "y30": "30year"}
            rates, changes, ycd, archived = {}, {}, None, True
            for name, label in _MAT.items():
                p = self._series_point(name, as_of)
                if p:
                    rates[label] = p[0]
                    ycd = p[2]
                    archived = archived and p[3]
                    # change_bps = (latest published close − the one before) × 100
                    changes[label] = round((p[0] - p[1]) * 100, 1) if p[1] is not None else None
            if rates:
                yc: dict = {"as_of": ycd, "rates_pct": rates, "change_bps": changes,
                            "note": ("Last available H.15 daily observations; `as_of` is the "
                                     "observation date, not the publication time. Intraday rate "
                                     "moves are unavailable. " +
                                     ("Publication dates without a release time become "
                                      "available at the next local midnight."
                                      if archived else
                                      "Some series use estimated release lags."))}
                if rates.get("10year") is not None and rates.get("2year") is not None:
                    yc["spread_10y_2y_bps"] = round((rates["10year"] - rates["2year"]) * 100, 1)
                if rates.get("10year") is not None and rates.get("3month") is not None:
                    yc["spread_10y_3m_bps"] = round((rates["10year"] - rates["3month"]) * 100, 1)
                out["yield_curve"] = yc
            else:
                out["yield_curve"] = {"note": "unavailable"}
        if "commodities" in views:
            cm = {}
            # unit labels match the paper AV commodities shape ({value, as_of, unit})
            for k, src, unit in [("wti", "wti", "USD/barrel"), ("brent", "brent", "USD/barrel"),
                                 ("natgas", "natgas", "USD/MMBtu")]:
                p = self._series_point(src, as_of)
                if p:
                    cm[k] = {"value": p[0], "as_of": p[2], "unit": unit,
                             "note": ("Last available EIA spot price; `as_of` is the observation "
                                      "date. " + ("Publication dates without a release "
                                      "time become available at the next local midnight. " if p[3] else
                                      "Availability uses an estimated release lag. ") +
                                      "For an intraday energy read use the USO proxy in market_proxies.")}
            out["commodities"] = cm or {"note": "unavailable"}
        return out


class OfflineNewsFeed:
    """Symbol and market-wide news from the store, filtered by publication and availability."""

    def __init__(self, store: Store) -> None:
        self.store = store

    def get_news(self, symbol: str, *, as_of, since=None, limit=5):
        rows = self.store.read_jsonl(self.store.news(symbol))
        return asof.news_pit_filter(rows, as_of, since, limit)

    def get_macro_news(self, *, as_of, since=None, limit=5):
        # The macro feed is a raw market-wide merge; only rows an LLM tagged as truly
        # macroeconomic carry `is_macro: true`. Filter to those so scope='macro' returns
        # Fed/CPI/rates/oil/geopolitics/broad-market news, not single-name noise. (The flag
        # is a private field — NOT surfaced to the agent, unlike the `symbols` list.)
        rows = self.store.read_jsonl(self.store.news(None))
        return asof.news_pit_filter(rows, as_of, since, limit, macro_only=True)


class OfflineMarketData(MarketData):
    """Backtest MarketData facade — composes the per-data-type feeds and forwards the
    ABC calls. Also exposes the low-level handles SimBroker + OfflineOptionData reach for
    (store, _market_tz, _bars_df, bar_at, bars_between)."""

    def __init__(self, store_dir: str, universe: list[str],
                 market_tz: str = "America/New_York") -> None:
        self.store = Store(store_dir)
        self.universe = universe
        self._market_tz = market_tz                  # for aggregating 1min → daily by TRADING day
        m = self.store.read_manifest()
        if m is None:
            raise FileNotFoundError(f"no backtest store at {store_dir} (prepare it with sortinostreet-download first)")
        if "acquisition" in m:
            acquisition = m["acquisition"]
            if not isinstance(acquisition, dict) or acquisition.get("owner") != "sortinostreet-acquisition":
                raise ValueError("unsupported dataset acquisition owner")
            if acquisition.get("status") != "complete":
                raise ValueError("historical dataset acquisition is incomplete; resume its download before backtesting")
            if acquisition.get("backtest_ready") is not True:
                raise ValueError("historical dataset has no validated usable evaluation bars for backtesting")
        self.schedule = RegularSchedule.from_manifest(m, market_tz)
        self.frequency = m.get("frequency", "1min")
        # per-data-type feeds; wire the two cross-dependencies (get_quote needs profile
        # shares; valuation needs get_quote) after both exist.
        self._bars = OfflineBarsFeed(self.store, market_tz, self.frequency, schedule=self.schedule)
        self._fundamentals = OfflineFundamentals(self.store, market_tz, self._bars.get_quote)
        self._bars._profile_lookup = self._fundamentals._profile_at
        self._macro = OfflineMacro(self.store, market_tz, schedule=self.schedule)
        self._news = OfflineNewsFeed(self.store)

    # ── MarketData ABC (delegate to the feeds) ───────────────────────────────
    def get_bars(self, symbol, timeframe, lookback, *, as_of):
        return self._bars.get_bars(symbol, timeframe, lookback, as_of=as_of)

    def get_quote(self, symbol, *, as_of):
        return self._bars.get_quote(symbol, as_of=as_of)

    def get_quotes(self, symbols, *, as_of):
        return self._bars.get_quotes(symbols, as_of=as_of)

    def get_fundamentals(self, symbol, *, as_of, view=None):
        return self._fundamentals.get_fundamentals(symbol, as_of=as_of, view=view)

    def corporate_actions(self, symbol, *, as_of):
        """Dividends + splits for ANY symbol (ETFs included), gated on when each became public."""
        return self._fundamentals.corporate_actions(symbol, as_of=as_of)

    def get_macro(self, *, as_of, view=None):
        return self._macro.get_macro(as_of=as_of, view=view)

    def get_news(self, symbol, *, as_of, since=None, limit=5):
        return self._news.get_news(symbol, as_of=as_of, since=since, limit=limit)

    def get_macro_news(self, *, as_of, since=None, limit=5):
        return self._news.get_macro_news(as_of=as_of, since=since, limit=limit)

    # ── low-level handles used by SimBroker / OfflineOptionData / tests ───────
    def _bars_df(self, symbol, timeframe):
        return self._bars._bars_df(symbol, timeframe)

    def bar_at(self, symbol, ts):
        return self._bars.bar_at(symbol, ts)

    def last_regular_bar(self, symbol: str, at: datetime):
        """Return the last regular bar labelled at or before the valuation cutoff.

        Sparse instruments can carry a prior session's mark. Never substitute
        an extended-hours trade for that mark.
        """
        try:
            df = self._bars_df(symbol, self.frequency)
        except FileNotFoundError:
            return None
        end = df.index.searchsorted(at, side="right")
        positions = asof.rth_mask(df.index[:end], self.schedule).nonzero()[0]
        return df.iloc[positions[-1]] if len(positions) else None

    def bars_between(self, symbol, start, end):
        return self._bars.bars_between(symbol, start, end)


class OfflineOptionData:
    def __init__(self, store_dir: str, market_data) -> None:
        self.store = Store(store_dir)
        self._md = market_data            # OfflineMarketData — underlying price + rate
        self._schedule = getattr(market_data, "schedule", None) or RegularSchedule.from_manifest(
            self.store.read_manifest() or {}, market_data._market_tz)
        self._contracts: dict = {}        # underlying -> contracts DataFrame (cached)
        self._rate_cache: dict = {}       # as_of -> risk-free rate
        self._first_trade: dict = {}      # underlying -> {occ: first_trade_epoch_ns} or None
                                          # (a precomputed index; None = not built, use per-file)

    # ── helpers ────────────────────────────────────────────────────────────
    def _local_time(self, as_of):
        import pandas as pd
        stamp = pd.Timestamp(as_of)
        if stamp.tz is None:
            return stamp.tz_localize(self._md._market_tz)
        return stamp.tz_convert(self._md._market_tz)

    def _first_trade_index(self, underlying: str):
        """Cache each contract's first trade in UTC epoch nanoseconds by underlying.

        Return None if the index is missing, empty or unreadable so callers
        can look up the individual contract bars.
        """
        if underlying not in self._first_trade:
            path = self.store.root / "options" / f"{underlying}_first_trade.parquet"
            idx = None
            if path.exists():
                try:
                    df = self.store.read_df(path)
                    if df is not None and not df.empty:
                        idx = dict(zip(df["occ"], df["first_ns"].astype("int64")))
                except Exception:
                    idx = None
            self._first_trade[underlying] = idx
        return self._first_trade[underlying]

    def _contracts_df(self, underlying: str):
        if underlying not in self._contracts:
            self._contracts[underlying] = self.store.read_df(self.store.option_contracts(underlying))
        return self._contracts[underlying]

    def contract_exists(self, occ: str, *, as_of) -> bool:
        """Require a known, unexpired contract with a trade at or before `as_of`.

        The contract table lacks listing dates. Using the first recorded trade
        prevents future listings from appearing in a replay and also excludes
        listed contracts that have yet to trade.
        """
        try:
            underlying, _, _, expiry = self._parse_occ(occ)
            close = self._schedule.close(date.fromisoformat(expiry))
        except (ValueError, IndexError):
            return False
        df = self._contracts_df(underlying)
        if df is None or df.empty or "occ" not in df.columns:
            return False
        if occ not in set(df["occ"]):
            return False
        cut = self._local_time(as_of)
        if cut >= close:
            return False
        cut_ns = cut.value
        idx = self._first_trade_index(underlying)
        if idx is not None:
            ft = idx.get(occ)
            if ft is not None:
                return ft <= cut_ns
            # For an incomplete index, check the contract's own bars at the same cutoff.
        return self._option_close(occ, as_of) is not None             # per-file fallback

    def _parse_occ(self, occ: str):
        """OCC -> (underlying, type, strike, expiry 'YYYY-MM-DD')."""
        body = occ[2:] if occ.startswith("O:") else occ
        strike = int(body[-8:]) / 1000.0
        cp = body[-9]
        ymd = body[-15:-9]
        expiry = f"20{ymd[0:2]}-{ymd[2:4]}-{ymd[4:6]}"
        underlying = body[:-15]
        return underlying, ("call" if cp == "C" else "put"), strike, expiry

    def _rate(self, as_of) -> float:
        """Return the stored three-month risk-free yield as a decimal, cached by as_of."""
        key = as_of
        if key in self._rate_cache:
            return self._rate_cache[key]
        try:
            yc = self._md.get_macro(as_of=as_of, view=["yield_curve"]).get("yield_curve", {})
            # yield_curve shape is {"rates_pct": {"3month": 3.69, ...}, ...} (percent units).
            v = yc.get("rates_pct", {}).get("3month")
            r = float(v) / 100.0 if v is not None else 0.04
        except Exception:
            r = 0.04
        self._rate_cache[key] = r
        return r

    def _option_close(self, occ: str, as_of) -> float | None:
        """Last traded price for one contract — see _option_last for the price PLUS its timestamp."""
        return self._option_last(occ, as_of)[0]

    def _option_last(self, occ: str, as_of):
        """Return the latest bar's (price, printed_at) at or before as_of.

        printed_at is the bar minute's final second, matching equity quotes and
        exposing stale option prices. Read only Arrow timestamp/close columns to
        support concurrent queries without pandas conversion. Compare UTC instants;
        return (None, None) when no bar is available."""
        import pyarrow as pa
        import pyarrow.parquet as pq
        import pandas as pd
        import numpy as np
        path = self.store.option_bars(occ)
        if not path.exists():
            return None, None
        try:
            t = pq.read_table(path, columns=["timestamp", "close"])
        except Exception:
            return None, None
        if t.num_rows == 0:
            return None, None
        cut_ns = self._local_time(as_of).value                 # int64 ns since epoch
        ts = t.column("timestamp")
        # stored tz-aware UTC (ms). Normalize to int64 ns for a plain numeric comparison.
        ts_ns = ts.cast(pa.timestamp("ns", tz="UTC")).cast(pa.int64()).to_numpy(zero_copy_only=False)
        mask = ts_ns <= cut_ns
        if not mask.any():
            return None, None
        last_i = int(np.nonzero(mask)[0][-1])                 # bars are stored sorted ascending
        printed = (pd.Timestamp(int(ts_ns[last_i]), tz="UTC") + pd.Timedelta(seconds=59)
                   ).tz_convert(self._md._market_tz).to_pydatetime()
        return float(t.column("close")[last_i].as_py()), printed

    # ── OptionData API ───────────────────────────────────────────────────────
    def get_option_quote(self, symbol: str, *, as_of: datetime,
                         spot: float | None = None, with_greeks: bool = True) -> OptionContract:
        """Return the latest trade price and optional Greeks for one contract.

        Chain queries can pass a shared underlying spot price. Setting
        with_greeks=False skips the Black-Scholes calculation.
        """
        underlying, otype, strike, expiry = self._parse_occ(symbol)
        now = self._local_time(as_of)
        exp_close = self._schedule.close(date.fromisoformat(expiry))
        # A historical lookup can still report the final print after expiry.
        # Never price an expired contract using a later bar or a positive tenor.
        last, printed_at = self._option_last(symbol, min(now, exp_close - timedelta(microseconds=1)))
        # Use the latest trade bar's close for valuation. Bid and ask are unavailable.
        mid = last
        iv = d = g = t = v = None
        if mid and with_greeks and now < exp_close:
            try:
                S = spot if spot is not None else self._md.get_quote(underlying, as_of=as_of).last
                T = (exp_close - now).total_seconds() / 86400.0 / 365.0
                T = max(T, 1.0 / 365.0 / 24.0)          # ~1 hour floor, keeps BS solvable at 0-DTE
                gk = bs.greeks_from_price(mid, S, strike, T, self._rate(as_of), otype == "call")
                iv, d, g, t, v = (gk["implied_volatility"], gk["delta"], gk["gamma"],
                                  gk["theta"], gk["vega"])
            except Exception:
                pass
        return OptionContract(symbol=symbol, underlying=underlying, option_type=otype,
                              strike=strike, expiry=expiry, bid=None, ask=None, last=last,
                              implied_volatility=iv, delta=d, gamma=g, theta=t, vega=v, as_of=as_of,
                              last_trade_ts=printed_at)

    def get_option_quotes(self, symbols, *, as_of: datetime) -> dict:
        # per-symbol guard: a malformed OCC must not abort quotes for the valid ones.
        out = {}
        for s in symbols:
            try:
                out[s] = self.get_option_quote(s, as_of=as_of)
            except Exception:
                out[s] = None
        return out

    def get_option_chain(self, underlying: str, *, as_of: datetime, expiration=None,
                         expiration_gte=None, expiration_lte=None, option_type=None,
                         strike_gte=None, strike_lte=None, limit: int | None = 50,
                         band: float | None = None, max_dte: int | None = 30,
                         with_greeks: bool = True) -> list[OptionContract]:
        """Return contracts available at as_of, honoring explicit expiry filters.

        max_dte is a calendar-day horizon only for queries without expiry filters;
        None disables that default horizon. limit counts eligible results.
        """
        import pandas as pd
        if limit is not None and limit <= 0:
            return []
        df = self._contracts_df(underlying)
        if df is None or df.empty:
            return []
        cut = self._local_time(as_of)
        as_of_date = cut.date().isoformat()
        if cut < self._schedule.close(cut.date()):
            c = df[df["expiry"] >= as_of_date]
        else:
            c = df[df["expiry"] > as_of_date]
        # Read underlying spot once for the strike band and every contract's greeks.
        try:
            spot = self._md.get_quote(underlying, as_of=as_of).last
        except Exception:
            spot = None
        # Intersect the optional spot-relative band with explicit strike limits.
        # The first-trade cutoff below determines contract visibility independently.
        if band is not None and spot:
            lo = spot * (1 - band) if strike_gte is None else max(strike_gte, spot * (1 - band))
            hi = spot * (1 + band) if strike_lte is None else min(strike_lte, spot * (1 + band))
            c = c[(c["strike"] >= lo) & (c["strike"] <= hi)]
        # Use the default horizon only when no expiry filter was supplied.
        if expiration:
            c = c[c["expiry"] == expiration]
        if expiration_gte:
            c = c[c["expiry"] >= expiration_gte]
        if expiration_lte:
            c = c[c["expiry"] <= expiration_lte]
        if max_dte is not None and not (expiration or expiration_gte or expiration_lte):
            max_exp = str((pd.Timestamp(as_of_date) + pd.Timedelta(days=max_dte)).date())
            c = c[c["expiry"] <= max_exp]
        if option_type:
            c = c[c["type"] == option_type]
        if strike_gte is not None:
            c = c[c["strike"] >= strike_gte]
        if strike_lte is not None:
            c = c[c["strike"] <= strike_lte]
        # Apply the result limit only after checking availability at as_of.
        c = c.sort_values(["expiry", "strike"])
        if c.empty:
            return []
        # Summary queries can use the first-trade index without loading prices.
        # An available index restricts the chain to its entries. If the index
        # is missing, read individual contract bars below.
        if not with_greeks:
            idx = self._first_trade_index(underlying)
            if idx is not None:
                cut_ns = cut.value
                out = []
                for occ, k, e, ty in zip(c["occ"], c["strike"], c["expiry"], c["type"]):
                    ft = idx.get(occ)
                    if ft is not None and ft <= cut_ns:          # traded on/before as_of
                        out.append(OptionContract(symbol=occ, underlying=underlying,
                                                  option_type=ty, strike=k, expiry=e,
                                                  bid=None, ask=None, last=None, as_of=as_of))
                        if limit is not None and len(out) >= limit:
                            break
                return out
        # ── per-contract read (prices/greeks, or summary with no index available) ──
        occs = list(c["occ"])

        def _price(occ):
            return self.get_option_quote(occ, as_of=as_of, spot=spot, with_greeks=with_greeks)

        def _price_block(block):
            return [_price(o) for o in block]

        out = []
        start = 0
        # Read further candidates when a batch contains contracts without a price.
        # Bound each batch by the remaining result slots; full-chain reads use
        # blocks of at most 4096 candidates and preserve expiry/strike order.
        while start < len(occs) and (limit is None or len(out) < limit):
            size = 4096 if limit is None else min(4096, limit - len(out))
            batch = occs[start:start + size]
            start += len(batch)
            if len(batch) <= 64:
                quotes = _price_block(batch)
            else:
                from concurrent.futures import ThreadPoolExecutor
                n_workers = min(16, (len(batch) + 255) // 256)
                chunk = (len(batch) + n_workers - 1) // n_workers
                blocks = [batch[i:i + chunk] for i in range(0, len(batch), chunk)]
                with ThreadPoolExecutor(max_workers=n_workers) as ex:
                    quotes = [q for block in ex.map(_price_block, blocks) for q in block]
            out.extend(q for q in quotes if q.last is not None)
        return out
