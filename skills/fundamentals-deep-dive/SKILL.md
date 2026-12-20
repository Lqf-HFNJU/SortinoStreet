---
name: fundamentals-deep-dive
description: Reference for the DEEP get_fundamentals views — what each section contains and its fields — beyond the default key snapshot. Requires live data.
# Only paper: the DEEP views documented here read live provider sections that the
# offline dataset does not carry (they return {note: unavailable} in backtest).
modes: [paper]
---
# Fundamentals deep-dive — field reference

`get_fundamentals(symbol)` returns a LEAN key snapshot by default: `profile`,
`valuation`, `financials`, `analyst`, `ownership`, `calendar`. Seven DEEPER sections
are returned only when you name them in `view=[...]` (kept out of the default to save
context). This skill documents WHAT each deep view contains — request the ones a
thesis actually needs, e.g. `get_fundamentals(symbol, view=["estimates","insider"])`.

## Deep views and their fields

- **`estimates`** — forward analyst consensus. EPS & revenue for the current/next
  quarter and year: `avg` / `low` / `high` estimate and `num_analysts`, plus an
  estimate-revision trend (whether the consensus is being revised up or down).

- **`insider`** — insider activity. `mspr` = a monthly insider-sentiment index
  (roughly −100..+100); plus recent insider transactions (name, role, shares, date).

- **`earnings_history`** — multi-quarter EPS estimate-vs-actual track record: per
  past quarter the estimated EPS, actual EPS, and surprise. (The LATEST quarter's
  beat/miss is already in the default `financials.vs_estimate`; this is the trend.)

- **`analyst_changes`** — recent rating actions: per change the firm, action
  (upgrade/downgrade/initiate), rating from→to, and price-target move.

- **`institutional_holders`** — top institutional holders: holder name, shares held,
  and quarter-over-quarter % change in the position.

- **`research`** — third-party broker/analyst reports: rating and price target. Often
  sector-level rather than ticker-specific — treat as color, not a precise call.

- **`alt_data`** — aggregated alternative datasets: government-contract value
  (defense/gov suppliers), lobbying spend, H1B visa volume (a hiring proxy), and
  patent counts (an innovation proxy). Thematic signals a financial statement won't show.

## Field-shape notes
- `financials.vs_estimate` (in the DEFAULT snapshot) already carries the latest
  quarter's beat/miss — reach for `earnings_history` only when the multi-quarter
  *trend* matters.
- `adj_eps_*` fields are adjusted / non-GAAP (analyst basis); revenue is GAAP.
- Each deep section is best-effort: any view may return `{note: "unavailable"}` when
  the data isn't obtainable. Treat a missing view as "no data", not an error — read
  what you did get, or proceed on the key snapshot alone.
