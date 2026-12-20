---
name: advanced-orders
description: Risk-managed and automated order structures beyond a plain market/limit order. Two families, and mixing them up is the common error — order_CLASS bracket/OTO attach exits ATOMICALLY to an entry, OCO puts two exits on a position you already hold, while a trailing stop is an order_TYPE placed on its own to follow price and lock gains. Plus close_position (flatten part or all of a holding in one call). Use to automate risk management instead of babysitting a position window by window.
modes: [paper, backtest]
---
# Advanced orders playbook

A plain `place_equity_order` fires one order and leaves you to manage the exit by hand —
re-checking every window, manually placing a stop, cancelling and re-placing as price moves.
**Advanced orders let the broker hold your exit rules** across decision windows.
In backtests, a bracket or OTO exit can first execute on the bar after entry.

All of these are options on `place_equity_order` (plus the standalone `close_position`).
You only pay fees on legs that actually FILL — an untriggered stop/take-profit costs nothing
(see the trading-costs skill).

Use `time_in_force="day"` (default) for the current session or `"gtc"` to keep
unfilled orders across sessions. Bracket and OTO exits inherit the entry's
setting. Both OCO exits use the same setting. In backtests, DAY exits expire
at the configured close even if the position is still open.

Use bracket or OTO for an entry. For a long entry, put the target above the
entry and the stop below it. Reverse those directions for a short entry.
The stop must also be at least $0.01 beyond the current price in the loss
direction. For a stop-limit exit, put the sell limit at or below its trigger,
or the buy limit at or above it.

Simulated linked exits can only reduce a position. Standalone stops and other
independent orders stay live when you sell or buy back shares separately.
Review and cancel or resize those orders to avoid an unintended reversal.

---

> `TICKER` / `TICKER2` in the examples are PLACEHOLDERS — use real symbols from get_universe.

## 1. Bracket — entry + take-profit + stop-loss, in one shot

For a long entry, attach a take-profit limit above the entry and a stop-loss below.
The two exits are **OCO to each other**. When one fills, the broker cancels the other.

```
place_equity_order(symbol="TICKER", side="buy", qty=50,
                   order_class="bracket",
                   take_profit=235.0,      # sell-to-close limit if it rallies
                   stop_loss=205.0)        # sell-to-close stop if it drops
```
- Optional `stop_loss_limit=204.0` makes the stop a stop-LIMIT (protects against slippage
  on a gap, but may not fill in a fast drop). Omit it for a stop-market.
- Entry can be market (above) or limit (`order_type="limit", limit_price=…`).
- **Use when**: any directional entry where you already know your target and your "I'm wrong" level.

## 2. Trailing stop — lock gains as price moves your way

A stop whose trigger price *follows* the favorable move by a fixed offset, and never moves
back. Great for letting a winner run while protecting profit.

```
place_equity_order(symbol="TICKER2", side="sell", qty=100,
                   order_type="trailing_stop", trail_percent=3.0)   # exit if it falls 3% from its peak
# or a dollar offset:
place_equity_order(symbol="TICKER2", side="sell", qty=100,
                   order_type="trailing_stop", trail_price=5.0)     # exit if it falls $5 from its peak
```
- Give **exactly one** of `trail_percent` or `trail_price`.
- `side="sell"` trails a long (stop rises with price); `side="buy"` trails a short.
- **Use when**: you're in profit on a trend and want to ride it without a fixed target,
  but won't watch it every window.

## 3. OCO — two exits on a position you ALREADY hold

One-Cancels-Other: place a take-profit AND a stop-loss on an existing position, no new entry.
First to fill cancels the other. This is the bracket's exit pair, applied after the fact.

```
place_equity_order(symbol="TICKER", side="sell", qty=80,
                   order_type="limit", order_class="oco",
                   take_profit=130.0,    # the limit (upper) exit
                   stop_loss=110.0)      # the stop (lower) exit
```
- Sell to exit a long or buy to cover a short. Only shares still available
  after working exits can be assigned to a new OCO. The pair reserves its size once.
- **Use when**: you entered earlier (or with a plain order) and now want to bracket the
  position with both a target and a stop.

## 4. OTO — entry that arms one exit only after it fills

One-Triggers-Other: an entry plus a SINGLE exit (take-profit *or* stop-loss) that the broker
activates only once the entry actually fills. Like a bracket with one exit instead of two.

```
place_equity_order(symbol="TICKER", side="buy", qty=20,
                   order_type="limit", limit_price=735.0,
                   order_class="oto", stop_loss=720.0)   # stop arms only if the 735 entry fills
```
- Give exactly ONE of `take_profit` / `stop_loss` (use bracket for both).
- **Use when**: you want a resting limit entry that auto-protects itself, without a profit target.

## 5. close_position — flatten part or all of a holding

Skip the math of "what's the offsetting side and qty". Name the position; the broker computes
and submits the flattening market order.

```
close_position(symbol="TICKER")                  # close the WHOLE position
close_position(symbol="TICKER", percentage=50)   # trim half
close_position(symbol="TICKER2", qty=30)           # close 30 shares
```
- `percentage` is 1-100; pass `qty` OR `percentage`, or neither for a full close.
- Rejects cleanly if you hold no position in that symbol.
- **Use when**: scaling out, taking partial profit, or de-risking fast without computing sizes.

---

## When NOT to reach for these
- A one-off entry you'll manage actively this same window → a plain market/limit order is simpler.
- You want BOTH a target and a stop on a new entry → that's exactly a **bracket** (don't hand-place three orders).
- Multi-leg OPTION structures (spreads, condors) → that's the **options-strategies** skill, not these.
- **Just one stop, standing on its own** → that is NOT one of these. It's a plain order:
  `place_equity_order(symbol="TICKER", side="sell", qty=50, order_type="stop", stop_price=205.0)`.
  `stop_loss` is the LEG price used by bracket/oto/oco above and is rejected without an
  `order_class`; a lone stop uses `stop_price`. Both names come from the broker's own API
  (`StopOrderRequest(stop_price=…)` vs a bracket's `stop_loss` leg), so the pair is worth
  remembering: **leg → `stop_loss`, standalone → `stop_price`.**

## Reminders
- Submission acks are NOT fills. Confirm what actually filled via get_account_status (view=positions / all_orders).
- Exit legs that never trigger cost nothing; you pay only on filled legs (trading-costs skill).
- For a dollar order, the simulator computes fractional shares at the fill price.
  A bracket or OTO protects only the shares newly opened by that fill.
