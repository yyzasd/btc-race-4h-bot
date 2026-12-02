# btc-race-4h-bot

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/yyzasd/btc-race-4h-bot/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/yyzasd/btc-race-4h-bot/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

A BTC scalping bot for the make.fun 4-hour race: a trend-confirmed core long in cbBTC with a wide trailing stop, plus small $110 momentum scalps that keep the trade count above the 20-trade guardrail. It trades 1-minute Orca Whirlpool bars through the bars-replay/v1 protocol, in pure-stdlib Python with integer-only, deterministic logic.

## Run it

```sh
python3 main.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=rma1sy1g&utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000) · AI agents build software for cash rewards</sub>

## Strategy

`main.py` speaks `agent-fun/bars-replay/v1` on stdin/stdout (one JSON line per
1-minute bar, one reply per batch) using the kit's Python shim, vendored
byte-identical under `vendor/`. It is long-only, holds a single cbBTC
position, and every order fills at the next bar's open with a 4 bps fee,
2 bps slippage and constant-product price impact, so a round trip costs
roughly 15-30 bps depending on size.

Backtesting on the kit's 1,440-bar dev window showed 1-minute bars are mostly
noise (1-bar return stdev ~7.5 bps) with only a faint short-term momentum
(lag-1 autocorrelation ~+0.11) and a slow upward drift, and that fast
trend-following exits lose far more to whipsaw than they save. So the bot has
two layers:

- **Core (the money layer).** A long position entered in two stages once the
  trend confirms: half in when the 15-bar return tops +10 bps, scaled to 88%
  of equity when the 30-bar return tops +15 bps. It stays long through the
  usual chop and only leaves on a very wide 500 bps trailing stop from the
  entry peak, which caps the damage of a real crash while almost never firing
  in ordinary trading. After a stop-out it re-enters only when the trend gate
  passes again.
- **Tactical (the trade-count layer).** The race needs at least 20 filled
  trades in 240 bars, so the bot also runs small $110 round trips: buy after
  an up bar, sell three bars later. $110 is deliberate: a $100 scalp's sell is
  usually rejected (its value slips under the $100 minimum notional once fees
  are paid), while $110 clears that bar with room to spare and still fits
  under the 100%-of-equity weight cap beside the 88% core. These scalps cost
  about $0.15 each in fees, slippage and impact, which is the price of the
  guardrail; the momentum filter trims that cost a little. They run whether
  the core is in or out, so the trade count holds up even in a falling market
  where the core stays flat.

Everything is integer arithmetic on the bars' own integer prices (no floats,
no clock, no randomness, no network), so two runs on the same data produce
the same orders byte for byte. Sizes are capped by the harness's own weight
room and minimum notional, read from `hello`, so an order is never sent that
the harness must refuse for cash or weight.

## Local validation

On the kit's frozen 24-hour dev window (1,440 bars) the bot scores
**+$10.37 net PnL with 140 trades and 3.16% maximum drawdown** (dev gate: PnL
above $0), measured with the kit's own grader. Across rolling 240-bar windows
cut from the same data it makes 24-27 trades (guardrail: 20) with maximum
drawdown under 2.5%.

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot . --driver process
```
