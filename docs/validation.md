# Local validation

## Method and caveats

Docker was not available in the build environment, so the official
`node cli/makefun.mjs grade-local --kit . --bot <repo> --driver docker`
could not be run. Instead `tools/replay.py` (in this repo) replays the kit's
dev dataset through the bot over the real stdin/stdout protocol, approximating
the harness:

- one batch per slot that has events (63,369 batches over the 24h dev window);
- orders decided at slot `s` fill at `s + 2` using reserves after all events
  with slot <= `s + 2`, reported in the first batch after that;
- buy quote includes curve fees (125 bps of quote; the remainder enters the
  curve, constant-product on virtual reserves); sells receive gross CPMM out
  minus 125 bps; every order pays 105,000 lamports tx fee;
- the bot's own fills offset curve reserves on top of the recorded dataset;
- caps enforced: 5 open positions, buys per reply at most 1% of real reserve
  at decision time, 16 orders per reply; slippage checked against
  decision-time expected output;
- 2% of orders fail deterministically (hash of order counter), tx fee kept;
- curve completion closes the position; end of data flattens everything.

Fill timing inside the latency window and the exact fee split may differ from
the official harness, so treat these numbers as a sanity check on behaviour,
guardrails and determinism, not as the official dev score.

## What the dev data showed

- 128,058 events, 1,222 coins, 35 completions over 24h; 27 of 35 graduations
  completed in the creation slot, unreachable by any order.
- Generic families all lost money per trade in trade-level simulation:
  momentum chasing about -12% average return, reserve-crossing entries
  -4% to -11%, dip-buying -5%, graduation riding -16%, whale following -5%
  to -9%, hold-to-end -25% or worse. Long holds and position building
  (pyramiding, slice-by-slice accumulation) made results worse, not better.
- The final design (small-slice scalps on uncrowded dip-reclaim / momentum
  setups, +20% / -10% / 900-slot exits) was the least-bad configuration
  tested and the only one with a positive quarter.

## Results (local harness)

Dev window split into four 6h quarters (the final window is 6h), fresh bot
each quarter:

| Quarter | Net PnL (SOL) | Distinct coins >= 0.01 SOL | Max drawdown | Fills | Rejected | Failed |
|---|---|---|---|---|---|---|
| Q1 | +0.101 | 25 | 0.52% | 50 | 0 | 1 |
| Q2 | -0.136 | 32 | 1.87% | 70 | 1 | 1 |
| Q3 | -0.007 | 40 | 1.96% | 88 | 4 | 2 |
| Q4 | -0.113 | 38 | 1.61% | 86 | 3 | 1 |

Full 24h dev window, one run: net PnL -0.043 SOL, 60 distinct coins,
max drawdown 1.59%, 126 fills, 2 rejected, 3 failed, curve fees 0.100 SOL,
tx fees 0.014 SOL, 11 of 60 coins profitable, top-3 coins +0.159 SOL,
worst coin -0.025 SOL.

Guardrails: at least 20 round trips on distinct coins was met in every
quarter (25-40); max drawdown stayed far below the 50% limit.

Determinism: two independent full-window runs produced byte-identical reply
streams (sha256 d1d179b1adfffd31236e75552235c741093820d2035cbea72fd4f0e31d4042ac)
and identical net PnL.

Honest expectation: on this dev data the strategy is roughly breakeven to
slightly negative per 6h window, with quarter-to-quarter variance larger than
the mean. It is built to keep losses small, always meet the guardrails, and
take the positive side of the variance when a window offers it.
