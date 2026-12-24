# Uncrowded Scalp - Pump.fun 6H Paper Sprint bot

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/xiaoxiao87ns/makefun-pumpfun-6h-dec24/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/xiaoxiao87ns/makefun-pumpfun-6h-dec24/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)

A deterministic paper-trading bot for make.fun's `pumpfun-replay/v2` harness
(10 SOL paper capital, 6-hour final window, ranked by net PnL). Entry point is
`main.ts` (Node 22, no dependencies; the SDK shim is vendored at
`vendor/makefun-bot.ts`).

## Strategy note

Research on the kit's dev window (24h, 128k events, 1,222 coins; details in
`docs/validation.md`) showed a brutal market: most launches die, 27 of 35
graduations completed inside the creation slot where no order can reach them,
and round-trip curve fees are about 2.5%. Momentum chasing, early crossing,
graduation riding, whale following, pyramiding into winners, and building
large positions slice by slice all lost more than they made in local replay.
The least-bad entries were short scalps on coins that had attracted some real
size but were not yet crowded, exited fast. That is what this bot does:

- **Entries** (single slice, `min(0.25 SOL, 97% of the 1%-of-real-reserve
  per-reply cap)`):
  - *Dip-reclaim*: peak real reserve 8-15 SOL, price at least 25% below its
    peak, net buying with 4+ distinct buyers in the last ~350 slots.
  - *Momentum*: real reserve 1.5-55 SOL, 6+ distinct buyers and 10+ buys in
    the last ~700 slots, sells under 35% of buys, no single buyer over 55% of
    buy volume, price up 8%-220% over the window, still net buying in the last
    ~210 slots - skipped when already crowded (10+ SOL reserve, 10+ buyers,
    little selling), which was adverse selection in the dev window.
  - Creator-sold coins are never touched; at most 2 entries per coin with a
    700-slot cooldown. If distinct-coin pace falls behind the 20 round-trip
    guardrail, momentum thresholds relax in two steps late in the window.
- **Exits**: take-profit +20%, stop -10%, 900-slot time stop, stall exit when
  a coin stops trading, exit at 80+ SOL reserve before graduation. Sell
  slippage is wide; buy slippage is 9% so a coin that ran away during the
  2-slot latency is refused rather than chased.
- **Tournament rule**: prizes need net PnL > 0, so if equity is above
  10.15 SOL after 60k slots and the guardrail is already met, the bot stops
  opening positions and protects the positive score.

Determinism: decisions use only event slots, reserves and fills - no clock,
no environment, no randomness. Candidate ordering is by score, then mint.

## Local validation

Docker was not available in the build environment, so the official
`grade-local --driver docker` could not be run. `tools/replay.py` is a local
harness approximating the protocol (latency, fees, caps, slippage, failed
txs, complete/flatten); results and model caveats are in
`docs/validation.md`. Headline: dev quarters (6h each) net PnL
+0.101 / -0.136 / -0.007 / -0.113 SOL, 25-40 distinct coins per quarter
(guardrail needs 20), max drawdown at most 2.0%, and two full-window runs
produced byte-identical replies.
