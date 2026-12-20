---
name: trading-costs
description: Check the configured fee schedule and preview stock, ETF and single-leg option costs before submitting an order.
modes: [paper, backtest]
---

# Trading costs

Call `get_account_status(view=["fees"])` to check the active model and rates.
Backtests book simulated fees in cash. Paper trading uses the broker's balances.
Account equity already reflects booked fees, so subtracting them again would
count them twice. A partial fill incurs fees only on the executed quantity.

## Preview a trade

Use `estimate_trade_cost` for a hypothetical order. The order tools can also
return an `estimated_cost` for a full fill. Neither preview debits the account.

For stocks and ETFs, use a ticker from `get_universe` and specify either shares
or a dollar amount. Supply `limit_price` to set the price assumption.

```python
estimate_trade_cost(symbol="AMD", side="sell", qty=100, limit_price=100.0)
estimate_trade_cost(symbol="AMD", side="buy", notional=5000)
```

For an option, use an OCC symbol from `query_options`, a whole number of
contracts and the per-share premium in USD. The contract's `last` price can
supply the premium when bid and ask are unavailable. Match `position_intent`
to the side and whether the order opens or closes a position.

```python
estimate_trade_cost(symbol="O:AMD261218C00100000", side="sell",
                    qty=2, premium=10.0, position_intent="sell_to_close")
```

The example assumes two contracts at a $10 premium. The premium exchanged is
2 × 100 × $10 = $2,000. Use `place_option_order` for each option leg or
`close_position` to reduce an existing position. Stock order types such as
OCO and trailing stops are unavailable for options.

## How the simulator settles fees

- **AlpacaFeeModel** (`alpaca_fees`) charges no commission in this universe.
  SEC and TAF apply to sales. CAT applies on both sides, with 100 equivalent
  shares per option contract. Options also incur ORF and OCC on both sides.
  OCC rounds up to the cent per fill. Each other fee type rounds up separately
  on its daily total. The preview rounds the combined fee once. With the
  example rates, the sale above previews at $0.13 and settles at $0.15 if it
  is the day's only fill.
- **USFixedFeeModel** (`us_fixed`) charges per fill. Share and contract fees
  differ, and commission minimums can matter for small orders. Option commission
  uses the lower tier for premiums at or below $0.10. The example sale costs
  $3.0644 under this model.
- **FlatFeeModel** (`flat_fee`) applies a fixed charge per trade.

Paper trading uses the configured model for estimates. The broker determines
the actual charges.
