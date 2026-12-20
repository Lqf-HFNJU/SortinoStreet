---
name: options-strategies
description: Common option strategies for US stocks — directional, defined-risk, income, and volatility plays, PLUS stock+option combinations that use options as a tool to enter/exit/protect a stock position (cash-secured put to acquire stock cheaper, covered call for income, collar, protective put, the wheel). Covers long call/put, vertical/calendar spreads, straddle/strangle, iron condor/butterfly. Pick a structure to match your view on DIRECTION and VOLATILITY (or your stock-ownership intent), then build it from single-leg orders. Discover contracts via get_derivatives → query_options; place each leg with place_option_order.
modes: [paper, backtest]
---
# Options strategies playbook

Options let you express a view on **direction AND volatility** with defined risk,
leverage, or income — far beyond long/short stock. This playbook is a menu of the
common structures, when each fits, and how to build it with the tools you have.

## Mechanics you must know (applies to ALL strategies)
- **Only single-leg orders exist** (`place_option_order`). Every multi-leg structure
  below is assembled from SEVERAL single-leg orders — there is NO broker-native atomic
  spread. So there is **legging risk**: if one leg fills and another doesn't, you're
  briefly exposed to a different (often riskier) position than intended.
- **Use LIMIT orders on every leg.** Market orders on options give up large edge (wide
  spreads) and worsen legging risk.
- Option orders accept only `time_in_force="day"` (default) or `"gtc"`.
- **`position_intent` is required and meaningful**: `buy_to_open` / `sell_to_open` open a
  leg; `buy_to_close` / `sell_to_close` close one. Selling-to-open (short options) is
  allowed but the broker enforces margin/assignment risk.
- **1 contract = 100 shares.** Max-loss/gain figures below are per spread; ×100×N for dollars.
- **Expiry is automatic — you WILL be exercised/assigned if in-the-money.** At expiration
  (4:00 PM ET on the expiry date), any option still held that is **in-the-money by ≥ $0.01
  settles automatically** (the "exercise-by-exception" rule), converting into a STOCK
  position — you do not push a button, and a short option **cannot refuse assignment**:
  - **long call ITM** → you BUY 100×N shares at the strike (cash debited).
  - **long put ITM** → you SELL 100×N shares at the strike (cash credited; goes short if you held none).
  - **short call ITM** (assigned) → you DELIVER 100×N shares at the strike (goes short if you held none).
  - **short put ITM** (assigned) → you BUY 100×N shares at the strike (cash debited — this is the cash-secured-put acquisition).
  - **OTM at expiry** → expires worthless, position simply disappears (a short keeps the full premium).
  Assignment can drive cash negative / into margin if you can't cover — so on a short leg,
  either hold the cash/shares to honor it or CLOSE the option before expiry. This makes
  stock+option strategies (CSP → own stock → covered call, i.e. the wheel) actually complete.
- **Discover then price**: `get_derivatives(symbol)` gives `spot`, the strike grid
  (`below_spot`/`near_spot`/`above_spot`, just numbers) and `expiries`. Then
  `query_options(underlying=symbol, expiry="YYYY-MM-DD", option_type=call|put, strike=K or [lo,hi])`
  returns each contract's OCC symbol + bid/ask/mid + greeks (greeks populate for
  near-the-money, non-0DTE contracts; deep-ITM/0DTE may be null).

## Choosing a structure — match it to your two views

| Your view on DIRECTION | Your view on VOLATILITY | Consider |
|---|---|---|
| Up (moderate) | — | **Bull-call spread** (defined risk, cheaper than long call) |
| Down (moderate) | — | **Bear-put spread** |
| Up (strong) | rising | **Long call** |
| Down (strong) | rising | **Long put** |
| Up + already own 100 shares | flat/falling | **Covered call** (income, caps upside) |
| Up, willing to own at lower price | flat/falling | **Cash-secured put** (income, or get assigned cheaper) |
| Big move either way (event) | rising | **Long straddle / strangle** |
| Range-bound, nothing happens | falling | **Iron condor / iron butterfly** (premium harvest) |
| Up, but soon vs later | — | **Calendar spread** (sell near, buy far) |

Or start from your **stock intent** — use options as the entry/exit/insurance tool:

| Your stock intent | Consider |
|---|---|
| Want to BUY a name, but cheaper than now | **Cash-secured put** — get paid to wait; assigned at the strike if it dips |
| OWN it, want income + willing to sell higher | **Covered call** — sell an OTM call for premium, capped above the strike |
| OWN it, want downside insurance | **Protective put** — buy an OTM put; a floor at the strike (costs premium) |
| OWN it, want cheap/free insurance, OK capping upside | **Collar** — protective put funded by a covered call |
| Want to systematically own + harvest premium on a name | **The wheel** — CSP → assigned → covered call → called away → repeat |

## The strategies

### Single-leg
- **Long call / long put** — pure directional, defined risk (max loss = premium paid),
  leveraged, decays with time (theta). Best when you expect a sharp move AND rising IV.
  Build: `query_options` → `place_option_order(buy, position_intent=buy_to_open, limit)`.
- **Covered call** — you HOLD ≥100 shares of the underlying; sell 1 OTM call against each
  100 shares for income. Caps upside above the strike; cushions small downside by the
  premium. If it finishes ITM you're assigned and your shares are **sold at the strike**
  (that's the intended exit). Build: `place_option_order(sell, position_intent=sell_to_open, <OTM call>)`.
- **Cash-secured put** — sell an OTM put while holding cash to buy the shares if assigned.
  Income if it expires worthless; otherwise you're **assigned and buy the stock at the
  strike** (effective cost = strike − premium) — only do it on a name you're happy to own.
  This is a stock-ACQUISITION tool, not just income. Build: `sell_to_open` an OTM put.

### Stock + option combinations (you hold, or will hold, the underlying)
- **Protective put** (married put) — you HOLD ≥100 shares; buy 1 OTM (or ATM) put per 100
  shares as insurance. Sets a hard floor: below the strike, put gains offset stock losses;
  cost = premium (a drag if the stock rises). If ITM at expiry the put exercises and your
  shares are sold at the strike. Build: `place_option_order(buy, position_intent=buy_to_open, <put>)`.
- **Collar** — you HOLD ≥100 shares; BUY a protective put AND SELL an OTM call (same expiry,
  per 100 shares). The call premium funds (or fully pays for) the put → cheap/zero-cost
  downside protection, in exchange for capping upside at the call strike. Great for holding
  a gain you don't want to give back. Two legs: `buy_to_open` the put + `sell_to_open` the
  call; both limit. At expiry: below put strike → shares sold at put strike (protected);
  above call strike → shares called away at call strike (capped).
- **The wheel** — a repeating income+ownership cycle on a name you're happy to own:
  1. **Cash-secured put** on it. If it expires OTM, keep the premium and repeat.
  2. If assigned, you now **own 100×N shares** at the strike (cost basis = strike − premium).
  3. Sell a **covered call** against those shares for more premium. If OTM, keep premium and
     re-sell; if ITM, shares are **called away** at the call strike (ideally above your basis).
  4. Back to cash → repeat from step 1. Each leg is a single `place_option_order`; the
     assignment/called-away steps happen automatically at expiry (you don't place them).

### Two-leg — directional, defined risk (vertical spreads)
- **Bull-call**: buy a lower-strike call, sell a higher-strike call, SAME expiry.
  Net DEBIT. Max loss = net debit; max gain = (strike width − net debit).
- **Bear-put**: buy a higher-strike put, sell a lower-strike put, same expiry.
  Net debit; symmetric math. Use for a moderate down view with capped risk.
  Build both: long leg `buy_to_open`, short leg `sell_to_open`, SAME qty/expiry/type, both limit.

### Two-leg — volatility
- **Long straddle**: buy a call AND a put at the SAME strike (ATM) & expiry. Profits from
  a big move EITHER way; max loss = total premium if it sits still. For events (earnings)
  when you expect volatility but not direction — but you pay rich IV, so the move must beat it.
- **Long strangle**: same idea, OTM call + OTM put (different strikes). Cheaper than a
  straddle, needs a bigger move to pay off.
- **Calendar (horizontal) spread**: sell a near-expiry option, buy a far-expiry option at
  the SAME strike/type. Profits from near-term time decay + a later move; nuanced — size small.

### Multi-leg — range-bound income (four legs)
- **Iron condor**: sell an OTM put spread AND an OTM call spread (4 legs, same expiry) —
  i.e. sell a put, buy a further-OTM put, sell a call, buy a further-OTM call. Net CREDIT;
  max gain = credit (if price stays between the short strikes); max loss = wider wing width
  − credit. Use when you expect the stock to go NOWHERE and IV to fall.
- **Iron butterfly**: like a condor but the short put & short call share the ATM strike
  (tighter, bigger credit, narrower profit zone).
  Submit four separate `place_option_order` legs using `buy_to_open` and `sell_to_open`.
  Each leg fills independently. If a short leg fills before its protective long leg,
  the short can be uncovered. Prefer filling the protective legs first.

## Steps (any multi-leg build)
1. Form BOTH views: direction and volatility. Pick a structure from the table.
2. `get_derivatives(symbol)` → choose an expiry + the strikes the structure needs.
3. `query_options(...)` on those strikes → record each OCC symbol + mid + (if present) delta/IV.
4. Compute the structure's net debit/credit, max loss, max gain BEFORE placing anything.
5. Place each leg with `place_option_order(..., order_type=limit)`; for credit structures
   fill the protective long legs first to avoid a naked-short window.
6. In your rationale, name the structure, the net debit/credit, max-loss / max-gain, and
   your invalidation. Plan to manage/close before expiry — don't hold blindly into 0-DTE.

## Risk notes
- **Legging risk is real** here (no atomic spreads) — always limit, and watch fills with
  get_account_status before assuming a structure is complete.
- **Short options carry assignment + margin risk**; a naked short leg (from a failed
  multi-leg fill) can lose far more than a debit spread. Verify all legs filled.
- **Expiry is automatic and not optional.** Anything ITM by ≥ $0.01 at the 4:00 PM close
  is exercised/assigned into a stock position — a short leg you forgot about can hand you
  an unwanted 100×N-share position and drive cash negative. Before each expiry date, decide
  per leg: let it settle (you want/can fund the stock outcome) or CLOSE it beforehand. For
  a *spread* you did NOT intend to convert to stock, close it before expiry — don't let one
  leg assign while the other expires.
- **Greeks may be null** on deep-ITM or 0-DTE contracts; lean on near-the-money, non-expiry-day
  contracts when you need delta/IV to reason.
- Options trade in WHOLE contracts only (no fractional, no notional).
