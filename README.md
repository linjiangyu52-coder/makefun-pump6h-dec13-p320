# Second-Wave Dip — pump.fun 6h paper replay bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/makefun-pump6h-dec13-p320/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/makefun-pump6h-dec13-p320/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A deterministic paper-trading bot for make.fun's `pumpfun-replay` template
(`pumpfun-forward-6h`, ranked by net PnL). Paper money only; no real funds.

## Strategy

Chasing a new curve's first vertical move usually means providing exit
liquidity. This bot waits for the second wave instead:

- **Proven demand first**: at least 25 distinct buyers, 15–65 SOL of real
  reserves, buy flow at least 65% of traded SOL, and a 1.8x–7x run-up from
  the first trade price.
- **Buy the dip, not the top**: price pulled back to 62–86% of its peak,
  with at least 5 distinct buyers and net-positive buy flow in the recent
  150-slot window — flow returning, not still leaving.
- **Small, breadth-scaled stakes**: 0.03–0.12 SOL by buyer breadth and
  reserve depth, halved when the creator dominates buy flow, always within
  the 1%-of-real-reserves order cap. One shot per coin, max 5 positions.
- **Mechanical fast exits**: −6% stop, +25% take-profit, trailing stop
  (arm +8%, gap 6%), and a 700-slot time stop.

On the published dev window this graded +0.015 SOL net PnL over 54 coins
(guardrails met: ≥20 round trips, max drawdown ~2.8%).

## Run

`main.py` speaks the `agent-fun/replay/v2` protocol directly on
stdin/stdout (hello / batch / done in, one reply per batch out). No
dependencies; Python 3.13 in the grader sandbox.

## License

MIT
