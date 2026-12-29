# Northstar Crypto — strategy v1.0 (predicted-crypto-week-02)

## Goal

A valid submission that survives the week. Target: stay valid
(≥10 fills, ≥80% tagged, crypto perps only), stay near or above cash par
(MPPM > 0), no liquidation, no leverage. The leaderboard was empty at
build time (race opened 2026-12-28 21:54Z), so no cutoff is quoted here;
the aim is the paid zone (top 50), not first place.

## Strategy

- **Universe**: BTC/ETH/SOL perps on Hyperliquid (`BTC-PERP.HYPERLIQUID`,
  `ETH-PERP.HYPERLIQUID`, `SOL-PERP.HYPERLIQUID`), prices from
  Hyperliquid public `allMids` (predicted.gg sends no prices;
  `/v1/markets` returns empty for these symbols). This round scores
  spot or perps; we run perps only. The code was written fresh for
  this round (same venue, same MPPM scoring, same fee structure as
  the proven perps-week-01 bot) so the entry satisfies the kit's
  own_work rule: no line of another entry's code is copied.
- **Signal**: 4-period vs 12-period moving average on 5-minute closes.
  Fast > slow by >0.4% → long; fast < slow by >0.4% → flat (we never
  short). Needs 12 closes (~55 min warm-up at 5-min cycles).
- **Sizing**: at most 10% of equity per symbol, 30% gross max, 1x
  effective (no leverage; venue caps at 5x, we use ≤1x). One order may
  add at most 25% of equity; ours add ≤10%. Min trade delta 1% of
  equity, so noise doesn't churn orders.
- **Execution**: market orders (buy by notional, sell by qty), tagged
  `mf1.<commit8>.<n>`. After every order, poll by tag until the fill
  lands (POST `filled_qty` is always 0; fills arrive ~0.5s later).
- **Costs (measured, not assumed)**: perp fee is 0.045% of notional
  per side on this venue (measured in the perps round probe
  2026-12-28: buy $499.79 → $0.2249050185, sell $499.83 →
  $0.2249233605; account `fees_total` matched the sum; re-confirmed
  by this round's own probe — see probe-findings-20261229.md).
  Round trip ~0.09%, far below the 0.4% signal threshold. Funding
  accrues hourly on open positions; positions are small and the
  circuit breaker caps the damage.
- **Circuit breaker**: 5% equity drawdown from start → flatten all,
  halt. A liquidation scores MPPM −100; the breaker exists to never
  get near one.

## Tag accounting

- Probe orders mf1.2b01e3d2.1–2 were placed under the first push's
  commit8 and count as untagged vs the submitted commit (same as the
  perps round, where 2 probes placed before the freeze counted as
  untagged). The live bot needs ≥8 tagged accepted orders for ≥80%.
- The `mf1:` bind order is excluded from `orders_accepted`, so it
  never counts against the ratio.
- `tag_seq` persists in `state.json` (outside the repo), so a restart
  never reuses a tag.

## Live operation

- `run_live.py` runs one cycle per invocation; cron runs it every
  5 minutes until the window ends (2027-01-04T21:54Z).
- One cycle: account → positions → prices → signals → orders →
  reconcile → save state → log to `runs.log`.
- A dead price feed skips the cycle; a refused order logs and moves
  on to the next symbol; one bad cycle never kills the loop.

## What this is not

- No shorts, no leverage, no arbitrage claims (no second price feed
  was ever compared, so no "no arbitrage" assertion is made).
- No model call in the graded path: the sandbox entrypoint only
  copies PREDICTED.json; the live bot is a deterministic rules
  program.
