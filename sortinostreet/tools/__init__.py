"""Tool spec text — the single source of every tool's name / description / JSON schema.

`_DEFS` below is the one list; `tools/registry.py` turns it into an episode's catalog:
  registry.build_specs(bench)        the CORE catalog (data / account / order / web)
  registry.harness_tool_specs(ctx)   the reference harness's own tools, contributed back

The fourth column is the core implementation, and it is None for the harness-owned tools
(save_memory / load_skill / run_bash): their TEXT is published here so every arm offers the same
wording, but they read harness-private state and only the owning harness can bind them.
"""
from __future__ import annotations

from sortinostreet.tools import account as _account
from sortinostreet.tools import cost_estimator as _cost_estimator
from sortinostreet.tools import market as _market
from sortinostreet.tools import options as _options
from sortinostreet.tools import order as _order
from sortinostreet.tools import web as _web
from sortinostreet.tools.registry import ToolSpec  # noqa: F401  (re-export: one ToolSpec type everywhere)

# Symbol examples refer to get_universe so the schema applies to any configured
# tradable universe.
_SYM = {"type": "string", "description": "Ticker symbol from get_universe"}


# rows are (name, description, schema, core fn)
_DEFS = [
    ("get_bars", "Historical OHLCV price bars for a symbol, ending at the current decision time (never future data). Returns a `summary` (open/close/high/low/change/window_change_pct/volume over the whole window — `window_change_pct` is the move across THIS bars window, distinct from get_quote's day change_pct vs prev close — read this first), then the `bars` themselves. To stay compact, more than ~120 bars are downsampled (older bars aggregated into coarser buckets, the LATEST bar kept exact) and a `sampling` note describes what happened. Timestamps are market-local. `timeframe` is the bar size; `lookback` is how many bars back. Bars aggregate regular-session minutes from the 09:30 open (a 1hour bar runs 09:30–10:30; a 1day bar is the session OHLC, with no pre/post-market prints). The newest bar is usually a bucket still forming — when it is, a `last_bar` block says so, and its high/low/volume are not comparable to the completed bars.",
     {"type": "object", "properties": {
         "symbol": _SYM,
         "timeframe": {"type": "string", "enum": ["1min", "5min", "15min", "30min", "1hour", "2hour", "1day"],
                       "default": "5min",
                       "description": "Bar size, spelled in full — '15m'/'1w' are rejected, not approximated."},
         "lookback": {"type": "integer", "minimum": 1, "maximum": 500, "default": 60, "description": "Number of bars to return (most recent)."}},
      "required": ["symbol"]},
     _market.get_bars),
    ("get_quote", "Rich price snapshot for one or MORE symbols in a single call, keyed by symbol. Per symbol: `last` (last trade — the headline price), `change`/`change_pct` vs prev close, `bid`/`ask`/`mid`/`spread_bps` (bid/ask can be stale or 0 off-hours — prefer `last` when `spread_bps` is huge), `bid_size`/`ask_size`, `day` (open/high/low/prev_close), `volume`, `turnover` (≈ dollar value traded today), `turnover_rate_pct` (turnover RATE = day volume as % of shares outstanding — a liquidity/interest gauge), `amplitude_pct` (day high-low range as % of prev close), `last_trade_time` (when the `last` trade actually printed, market-local, to the second — this is NOT the current time: with a live feed it lags by seconds intraday and by hours off-hours, and in a bar-based replay it is the last second of the bar that price closed. Check it before trusting a thin symbol's price), `session` (overnight/pre-market/regular/post-market of that last trade — explains why `last` may differ from the regular-session close), and `freshness` (realtime/delayed/stale/closed — the market data feed can lag, so check this before trusting a price). `upcoming_ex_dividend` gives the next published distribution schedule whose ex-date has not passed ({ex_date, cash_amount, schedule_declared_on, pay_date, days_to_ex}). A schedule date does not confirm that the amount was announced: cash_amount may be null with a note when the amount is not verified as public at the current time; null means unavailable, not zero. Hold through the ex-date and dividend cash is credited to a long / debited from a short. An unknown/invalid symbol comes back as an error with reason 'unknown_symbol' rather than a fake price. Use before sizing or pricing an order.",
     {"type": "object", "properties": {
         "symbol": {"type": ["string", "array"], "items": {"type": "string"},
                    "description": "A ticker from get_universe, or a list of them for a batch."}},
      "required": ["symbol"]},
     _market.get_quote),
    ("get_news", "Recent news in two categories. scope='stock' = company news for `symbol`; scope='macro' = market-wide news (Fed/rates/oil/geopolitics, no symbol needed). Merges multiple sources, deduped, newest-first; returns up to `limit` items (default 5, max 20) as {time (market-local),title,summary,source,symbols}. `since` (ISO) sets a lower time bound; omit for most-recent. Headlines and summaries are what this tool carries — there is no full-article text behind them.",
     {"type": "object", "properties": {
         "scope": {"type": "string", "enum": ["stock", "macro"], "default": "stock"},
         "symbol": {"type": "string", "description": "Ticker (required for scope='stock'; ignored for 'macro')."},
         "since": {"type": "string", "description": "ISO date/time lower bound, e.g. 2026-06-10. Omit for most-recent."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5, "description": "Max items to return (most recent)."}}},
     _market.get_news),
    ("get_fundamentals", "Fundamentals for a symbol, by section. Omit `view` for the KEY snapshot. Historical sections, subject to source coverage and publication timing: profile (company/sector/industry/market_cap/shares), valuation (pe_ttm/pb/roe_pct/net_margin_pct, all on trailing-twelve-month flows), financials (the latest FILED income/balance figures as reported, with `period_covers` saying whether that period is a quarter or a full year, plus a `ttm` block for comparability), calendar (`next_earnings` / `last_earnings` — the ANNOUNCEMENT date the results went public, with `when` = pre-market/post-market and `days_away`/`days_ago`; an after-close report moves the NEXT session's open, and `next_earnings.date` is null with a note when no future schedule is verified as announced by the current time. Archives without schedule-publication metadata explicitly label calendar dates as unverified estimates. Plus dividends — published upcoming ex-date schedules as well as recent dividends — and splits. Upcoming cash_amount is null unless its amount-specific publication time is verified; a schedule declaration alone does not make the amount public. NOTE the two dates are different things: the announcement is when the numbers went public; `filing_date` under view=['financials'] is the later SEC filing, typically about a week after, so a just-reported quarter appears in the calendar BEFORE its full statements are readable). The remaining sections exist only as a CURRENT vendor snapshot with no history, so serving them for a past decision instant would be lookahead — they come back {note:'unavailable'} whenever the run replays history, and carry data only in live/paper mode: analyst (rating consensus), ownership (insider/institution %), estimates (forward consensus), insider (transactions), research (broker reports), alt_data, earnings_history, institutional_holders, analyst_changes. Request those by name in `view`; getting {note:'unavailable'} back is the normal answer in a replay, not an error.",
     {"type": "object", "properties": {
         "symbol": _SYM,
         "view": {"type": "array",
                  "items": {"type": "string", "enum": ["profile", "valuation", "financials", "analyst",
                                                        "ownership", "insider", "estimates", "calendar",
                                                        "research", "alt_data", "earnings_history",
                                                        "institutional_holders", "analyst_changes"]},
                  "description": "Sections/views to return; omit for the key snapshot (the 6 lean sections: profile, valuation, financials, analyst, ownership, calendar)."}},
      "required": ["symbol"]},
     _market.get_fundamentals),
    ("get_macro", "Macroeconomic snapshot — the regime read (equity indices / fear / dollar / crude / gold / crypto / rates). Every entry is keyed by its ETF ticker and carries `price`, `prev_close`, `change_pct` (vs the PRIOR trading day's close = the intraday cumulative move), `as_of`, and a plain-language `meaning`. Read DIRECTION via `change_pct`, not the absolute price. Omit `view` for the KEY snapshot: `equity_indices` (SPY/QQQ/DIA — the big-three US indices as ETF proxies, MINUTE-fresh) + `market_proxies` (MINUTE-fresh: VIXY=volatility/fear, UUP=US dollar, USO=crude oil, GLD=gold, SLV=silver, BTC=bitcoin spot) + `yield_curve` (FOUR maturities — 3month/2year/10year/30year, not a continuous curve — in % with each one's 1-day `change_bps`, plus 10y-2y/10y-3m `spread_bps` for slope/inversion. These are close-of-business rates PUBLISHED after the session, so during a session you see the PRIOR day's curve, and its `as_of` says which day; a truncated fetch returns `partial:true`+`missing:[...]`). OPT-IN view: `commodities` (WTI/Brent/NatGas DAILY prints — overlaps USO, not in the default). These ETF tickers are read-only macro signals here; some are also tradable (check get_universe) but read them for regime, don't confuse with your positions. An unknown `view` value returns an error with the valid set. A view may occasionally return `{note:'unavailable', reason, fix}` or a `stale:true` cached value. NOTE: indices + proxies are MINUTE-fresh, yields + commodities are DAILY.",
     {"type": "object", "properties": {
         "view": {"type": "array",
                  "items": {"type": "string", "enum": ["market_proxies", "equity_indices", "yield_curve", "commodities"]},
                  "description": "Sections/views to return; omit for the lean default (market_proxies + equity_indices + yield_curve)."}}},
     _market.get_macro),
    ("get_derivatives", "Discover the tradable instruments DERIVED from a stock — its OPTIONS chain + RELATED ETFs — so you can express a leveraged, bearish, or hedged view beyond plain shares. Takes an underlying STOCK only — this dataset carries option chains for stocks and not for its ETFs, so trade the ETFs directly with get_quote/place_equity_order. `options` gives `spot` (moneyness anchor) and `expiries` — the nearest `expiries` expiration dates (default 3, 0-DTE skipped), EACH carrying its OWN strike ladder bucketed below_spot/near_spot/above_spot (a strike below spot is ITM for a call, OTM for a put). Strikes are per-expiry because they differ between expiries: one listed for next Friday may not exist three months out. Raise `expiries` to see further-dated ladders. Price specifics with query_options. `etfs` lists the stock's tradable ETFs, EACH with `name`, `leverage` (1x/2x/3x), `direction` (long/short/income), and a `use` hint: a `single_stock` long ETF (e.g. AMDL) = amplified upside on that one name; a single_stock short/inverse ETF (e.g. AMDD, DAMD) = profit if the name FALLS (a hedge or bearish bet without shorting); an `income` ETF = covered-call yield with capped upside; a `sector` ETF = trade/hedge the whole sector. ETFs are ordinary tickers — price them with get_quote/get_bars and trade with place_equity_order (no options needed). Use this when you want leverage, a downside bet, or to hedge a position.",
     {"type": "object", "properties": {
         "symbol": _SYM,
         "expiries": {"type": "integer", "minimum": 1, "maximum": 40, "default": 3,
                      "description": "How many of the nearest expiries to return strike ladders for."}},
      "required": ["symbol"]},
     _options.get_derivatives),
    ("query_options", "Option detail (last, iv + greeks delta/gamma/theta/vega, moneyness, dte) for one or many contracts, keyed by OCC symbol. `last` is the contract's most recent TRADE print, which on an illiquid strike can be hours or days old — check `last_trade_time`/`dte` before pricing off it. bid/ask/mid/spread_pct appear in the response shape but are null whenever the source has no quote feed (always so in backtest, which replays trade prints only), so size and price from `last` and the greeks rather than a spread. Two ways to specify: (1) `symbol` — an OCC symbol or a list (batchable across underlyings); (2) `underlying`+`expiry`(+`option_type`/`strike`) — where `expiry` and `strike` EACH accept a scalar (exact) OR a [lo, hi] pair (range). So one call can fetch an exact contract, a strike range at one expiry, the same strike across an expiry range (term structure), or a strike×expiry block. `underlying` mode requires `expiry`; omit `option_type` for both calls and puts; omit `strike` for all strikes at that expiry. Get available strikes/expiries from get_derivatives first. Results are capped (a `truncated` note appears if so — narrow your filters). Option spreads are wide in reality — assume you cross one even when spread_pct is null. greeks/IV are best-effort, back-solved from `last`, and null on contracts that have not traded. UNITS, since they are easy to misread: delta/gamma per $1 of underlying; theta per CALENDAR day (not per trading day); vega per 1 VOL POINT (a move of iv from 0.30 to 0.31); iv as a decimal (0.61 = 61%). All are per SHARE — multiply by 100 for one contract. Each contract also carries `last_trade_time` (market-local, to the second), `last_age_min` and `price_freshness` (fresh <=5min / delayed <=1h / stale <1 session / prior_session) — OPTION BARS ARE SPARSE, so a strike away from spot can carry a `last` that printed days ago while neighbouring strikes are current; check it before pricing off `last`, and prefer a limit order when it is not fresh.",
     {"type": "object", "properties": {
         "symbol": {"type": ["string", "array"], "items": {"type": "string"},
                    "description": "An OCC option symbol as returned by get_derivatives/query_options (they are O:-prefixed, e.g. \"O:AVGO260320C00400000\"), or a list. Omit when using underlying mode."},
         "underlying": {"type": "string", "description": "Underlying ticker from get_universe (with `expiry`)."},
         "expiry": {"type": ["string", "array"], "items": {"type": "string"},
                    "description": "Expiry: a date \"YYYY-MM-DD\", OR [\"start\",\"end\"] for a range. Required with `underlying`."},
         "option_type": {"type": "string", "enum": ["call", "put"], "description": "Calls or puts; omit for both."},
         "strike": {"type": ["number", "array"], "items": {"type": "number"},
                    "description": "A strike (exact), OR [lo, hi] for an INCLUSIVE range (returns every listed strike in between — not just the two endpoints). Omit for all strikes at the expiry. For specific non-adjacent strikes (e.g. two spread legs), pass their OCC `symbol`s instead."}}},
     _options.query_options),
    ("get_account_status", "View your account state — returns the requested sections keyed by name. 'account' = cash/equity/buying_power + `positions_value` (current dollar value of all holdings) + `gross_exposure` (sum of |market_value| / equity — how heavy you are in total; >1.0 means you are on margin, and a long+short book counts BOTH sides) plus `net_exposure` (signed sum / equity — which way you lean; negative means net short). Check gross before adding to a position so you don't unknowingly stack leverage; 'positions' = current holdings (after fills); 'orders' = open/working orders (not yet filled or cancelled); 'all_orders' = order history including filled/cancelled/rejected, the `limit` most recent first (default 50, max 500) — this is where a fill-time rejection and its reason show up; 'fees' = the run's fee schedule (the same one estimate_trade_cost prices against). Pass one or more in `view`; defaults to account + positions + orders. Each order's `status`: accepted/pending = live & working (not yet filled); partially_filled = some qty done, rest still working; filled = fully done; cancelled/rejected/expired = terminal (not live).",
     {"type": "object", "properties": {
         "view": {"type": "array",
                  "items": {"type": "string", "enum": ["account", "positions", "orders", "all_orders", "fees"]},
                  "default": ["account", "positions", "orders"],
                  "description": "Sections to return (one or more): account | positions | orders (open) | all_orders (order history)."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50,
                   "description": "all_orders only: how many of the most recent orders to return."}}},
     _account.get_account_status),
    ("get_universe", "List the tradable universe — every symbol you may trade, WITH what each one is. `stocks`: each carries name, sector, and its single-stock ETFs (each with leverage 1x/2x, direction long/short/income, and full name — e.g. AMD lists AMDL=2x long, AMDD=1x inverse, DAMD=2x inverse, AMDY=option-income). `sector_index_etfs`: broad/sector trackers with leverage+direction+what-they-track (e.g. SOXL=3x long semis, SQQQ=3x short Nasdaq-100). Use this to see what you can trade and how to express leverage or a hedge before sizing. Options aren't listed — get a stock's chain via get_derivatives(symbol).",
     {"type": "object", "properties": {}},
     _account.get_universe),
    ("place_equity_order", "Place a stock/ETF order. The response is the SUBMISSION acknowledgement (status: submitted/rejected) — it does NOT carry the final fill. To see executions or cancellations, call get_account_status (view=orders for working, view=all_orders for terminal). Set exactly one of qty or notional. Market orders fill only during the regular session. Use order_class='bracket' or 'oto' to open a position with linked exits. Use 'oco' for two exits on an existing position. A trailing stop uses order_type='trailing_stop' with trail_percent OR trail_price. Manage standalone orders separately when the position changes. 'bracket'/'oco'/'oto' are order_CLASS values; passing one as order_type is rejected. A lone stop with no legs is order_type='stop' + stop_price — stop_loss is a LEG price and needs an order_class. Read the advanced-orders skill before your first complex order; omit all of this for a plain single order.",
     {"type": "object", "properties": {
         "symbol": {"type": "string", "description": "Stock or ETF ticker from get_universe. Use place_option_order for OCC contracts."},
         "side": {"type": "string", "enum": ["buy", "sell"]},
         "description": {"type": "string", "description": "Why you are placing this order (your reason/thesis)."},
         "qty": {"type": "number", "description": "Share count (fractional ok — you can pass an exact position qty like 0.66 to clear a leftover); omit if using notional."},
         "notional": {"type": "number", "description": "Dollar value before fees. In backtests, shares equal this amount divided by the execution price. Omit if using qty."},
         "order_type": {"type": "string", "enum": ["market", "limit", "stop", "stop_limit", "trailing_stop"], "default": "market"},
         "limit_price": {"type": "number", "description": "Required for limit / stop_limit."},
         "stop_price": {"type": "number", "description": "Required for stop / stop_limit."},
         "time_in_force": {"type": "string", "enum": ["day", "gtc", "ioc", "fok"], "default": "day", "description": "day = valid until market close; gtc = good-til-cancelled; ioc = immediate-or-cancel (fill what can right now, cancel the rest); fok = fill-or-kill (entire order fills now or is cancelled)."},
         "extended_hours": {"type": "boolean", "default": False,
                            "description": "Paper only. Request extended-hours execution for an eligible stock or ETF limit order."},
         "order_class": {"type": "string", "enum": ["simple", "bracket", "oco", "oto"], "default": "simple",
                         "description": "Bracket attaches two exits, OTO attaches one, and OCO requires an existing position with unreserved shares. Linked exits inherit day or gtc. Omit for a plain order."},
         "take_profit": {"type": "number", "description": "Profit-leg limit price (bracket/oto/oco)."},
         "stop_loss": {"type": "number", "description": "Loss-leg stop trigger price, and ONLY that: it requires order_class bracket/oto/oco. A standalone stop order is order_type='stop' + stop_price."},
         "stop_loss_limit": {"type": "number", "description": "Optional: make the loss leg a stop-LIMIT at this price (else a stop-market)."},
         "trail_price": {"type": "number", "description": "trailing_stop only: trail by this $ amount (XOR trail_percent)."},
         "trail_percent": {"type": "number", "description": "trailing_stop only: trail by this % (XOR trail_price)."}},
      "required": ["symbol", "side"]},
     _order.place_equity_order),
    ("place_option_order", "Place a single-leg option order. The response is the SUBMISSION acknowledgement (status: submitted/rejected) — it does NOT carry the final fill. To see executions or cancellations, call get_account_status (view=orders / view=all_orders). `symbol` is the OCC contract exactly as get_derivatives/query_options returned it (O:-prefixed); `qty` is whole contracts (multiplier 100); `position_intent` is required — buy_to_open / sell_to_open (open a long / short leg) or buy_to_close / sell_to_close (close one); the options-strategies skill explains how to build single- and multi-leg structures. Options trade only in the regular session. In paper mode, an order placed while the market is closed is queued for the next regular open.",
     {"type": "object", "properties": {
         "symbol": {"type": "string", "description": "OCC option symbol exactly as get_derivatives/query_options returned it, O:-prefixed (e.g. \"O:AVGO260320C00400000\")"},
         "side": {"type": "string", "enum": ["buy", "sell"]},
         "description": {"type": "string", "description": "Why you are placing this order (your reason/thesis)."},
         "qty": {"type": "integer", "minimum": 1, "description": "Whole contracts (multiplier 100)."},
         "position_intent": {"type": "string",
                             "enum": ["buy_to_open", "buy_to_close", "sell_to_open", "sell_to_close"],
                             "description": "Whether this opens or closes a position."},
         "order_type": {"type": "string", "enum": ["market", "limit", "stop", "stop_limit"], "default": "market"},
         "limit_price": {"type": "number", "description": "Required for limit / stop_limit."},
         "stop_price": {"type": "number", "description": "Required for stop / stop_limit."},
         "time_in_force": {"type": "string", "enum": ["day", "gtc"], "default": "day", "description": "Use day for the current session or gtc to keep an order open across sessions until cancelled or expired."}},
      "required": ["symbol", "side", "qty", "position_intent"]},
     _order.place_option_order),
    ("cancel_order", "Cancel a resting (still-unfilled) order by its id. Get open-order ids from get_account_status (orders view) or from a place_*_order response. Use to clear stale working orders before they fill unexpectedly.",
     {"type": "object", "properties": {"order_id": {"type": "string", "description": "The order id to cancel."}}, "required": ["order_id"]},
     _order.cancel_order),
    ("close_position", "Flatten (part of) an existing position with one call — the broker computes the exact offsetting market order, so you don't have to figure out the side/qty yourself. Pass `qty` (shares) OR `percentage` (1-100) to close that fraction; omit BOTH to close the whole position. Response is a submission ack — confirm the fill via get_account_status (view=positions / all_orders). Rejects if you hold no position in the symbol.",
     {"type": "object", "properties": {
         "symbol": {"type": "string", "description": "Symbol of the position to close (stock/ETF or OCC option you hold)."},
         "qty": {"type": "number", "description": "Shares/contracts to close; omit for a percentage or full close."},
         "percentage": {"type": "number", "description": "Percent of the position to close, 1-100 (e.g. 50 = sell half); omit for a full close."}},
      "required": ["symbol"]},
     _order.close_position),
    ("load_skill", "Load the full step-by-step playbook for a named skill (a multi-step strategy). Only skill names + one-line descriptions are shown in the system prompt; call this to read the full body, then follow it using the normal tools.",
     {"type": "object", "properties": {"name": {"type": "string", "description": "Skill name (see the list in the system prompt)."}}, "required": ["name"]},
     None),        # bound by the owning harness, not here
    ("save_memory", "Write your layered memory — what persists across turns/days when nothing else does. Three layers, each written at its natural point in the day: `turn_note` (a short reminder for your NEXT intraday turn — e.g. 'watching the semi leader I hold for a break above its morning high'), `daily_note` (today's plan/notes — pass the FULL rewritten doc, not a fragment; written pre-market, revisable intraday), `global_doc` (durable cross-day experience — pass the FULL rewritten markdown doc; written at end of day only). daily/global are SELF-CURATED: read the current version (shown to you under '## Your memory'), then return the whole improved version — keep it tight, prune the stale. Record reusable PATTERNS, your own discipline/post-mortems, regime reads — NOT raw prices you can just re-query. Which layers you may write depends on the day phase; if you target the wrong one the tool tells you where it belongs.",
     {"type": "object", "properties": {
         "turn_note": {"type": "string", "description": "Short reminder for your next intraday turn."},
         "daily_note": {"type": "string", "description": "FULL rewritten today's-plan doc (replaces the current one)."},
         "global_doc": {"type": "string", "description": "FULL rewritten durable cross-day experience doc (replaces the current one; end-of-day only)."}}},
     None),        # bound by the owning harness, not here
    ("estimate_trade_cost", "Preview the configured fees for one hypothetical trade. For equities pass symbol, side and either qty or notional. For options pass the OCC symbol, side, whole-contract qty, position_intent and per-share premium. See get_account_status(view=['fees']) for settlement rules.",
     {"type": "object", "properties": {
         "symbol": {"type": "string", "description": "Stock or ETF ticker, or an OCC contract from query_options."},
         "side": {"type": "string", "enum": ["buy", "sell"]},
         "qty": {"type": "number", "description": "Shares (equity) or contracts (option)."},
         "notional": {"type": "number", "description": "USD notional (equity only; alternative to qty)."},
         "limit_price": {"type": "number", "description": "Price to assume for value-based fees; defaults to the latest quote (equity)."},
         "position_intent": {"type": "string", "enum": ["buy_to_open","buy_to_close","sell_to_open","sell_to_close"],
                             "description": "Required for options only. Must match side."},
         "premium": {"type": "number", "description": "Required for options. Use a per-share price in USD, such as last from query_options."}},
      "required": ["symbol", "side"]},
     _cost_estimator.estimate_trade_cost),
    ("run_bash", "Run a shell command in an isolated sandbox container (Python 3 + pandas/numpy/scipy/matplotlib preinstalled). Use it for computation the built-in tools don't expose — custom indicators, crunching bars you've fetched, quick statistics, or rendering a plot. The command runs in a fresh per-run /workspace that persists across calls (files you write stay for later calls). The sandbox has NO network egress in backtest, so work with the preinstalled packages. Returns stdout/stderr/exit_code (each stream truncated to 8000 chars — write big results to a /workspace file and read it back). This is sandboxed: code here CANNOT see your account, place orders, or touch the host — it's a scratch pad for analysis only.",
     {"type": "object", "properties": {
         "command": {"type": "string", "description": "The shell command to run (e.g. a python3 -c one-liner, or a multi-line script via heredoc)."}},
      "required": ["command"]},
     None),        # bound by the owning harness, not here
    ("web_search", "Search the web for current information. Returns result blocks with titles and URLs. Optional `allowed_domains` / `blocked_domains` (lists) restrict or exclude sites.",
     {"type": "object", "properties": {
         "query": {"type": "string", "description": "The search query to use"},
         "allowed_domains": {"type": "array", "items": {"type": "string"},
                             "description": "Only include results from these domains"},
         "blocked_domains": {"type": "array", "items": {"type": "string"},
                             "description": "Never include results from these domains"}},
      "required": ["query"]},
     _web.web_search),
    ("web_fetch", "Fetches a URL, converts the page to markdown, and returns the content for you to read. HTTP is upgraded to HTTPS. Fails on authenticated/private URLs.",
     {"type": "object", "properties": {
         "url": {"type": "string", "description": "The URL to fetch content from"},
         "prompt": {"type": "string", "description": "What information to extract from the page"}},
      "required": ["url"]},
     _web.web_fetch),
]
