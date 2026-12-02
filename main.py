"""BTC scalp race bot: trades Coinbase Wrapped BTC (cbBTC) on 1-minute bars.

Protocol: agent-fun/bars-replay/v1 (see vendor/makefun_bars.py). Long only, one
position, orders fill at the next bar's open, 4 bps fee + 2 bps slippage + pool
price impact per fill, so a full round trip costs roughly 15-30 bps depending
on size. 1-minute bars are mostly noise (1-bar return stdev ~7.5 bps) with only
a faint short-term momentum (lag-1 autocorrelation ~+0.11) and a slow upward
drift, so the bot is built around two layers:

Core (the money layer): a long position in cbBTC, entered in two stages once
the trend confirms (first half when the 15-bar return tops +10 bps, scaled to
88% of equity when the 30-bar return tops +15 bps). It stays long through the
usual 1-minute chop -- exits on a fast trend signal were tested and lose far
more to whipsaw than they save -- and only leaves on a very wide 500 bps
trailing stop from the entry peak, which caps the damage of a real crash while
almost never firing in ordinary trading. After a stop-out it re-enters only
when the trend gate passes again.

Tactical (the trade-count layer): the race needs at least 20 filled trades in
240 bars, so the bot also runs small $110 round trips: buy after an up bar,
sell three bars later. $110 is deliberate: a $100 scalp's sell is usually
rejected (its value slips under the $100 minimum notional once fees are paid),
while $110 clears that bar with room to spare, and $110 still fits under the
100%-of-equity weight cap beside the 88% core. These scalps cost about
$0.15-$0.16 each in fees, slippage and impact, which is the price of the
guardrail; the momentum filter (buy only after an up bar) trims that cost a
little. They run whether the core is in or out, so the trade count holds up
even in a falling market where the core stays flat.

Everything is integer arithmetic on the bars' own integer prices (no floats,
no clock, no randomness, no network), so two runs on the same data produce
the same orders byte for byte. Sizes are capped by the harness's own weight
room and minimum notional, read from hello, so an order is never sent that the
harness must refuse for cash or weight.
"""

import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bars

# --- strategy constants (all in integer units; bps = 1/100 of 1%) ---
CORE_FULL_PCT = 88        # core target: % of equity held once fully in
CORE_HALF_PCT = 50        # first-stage core size: % of cash
GATE1_BARS = 15           # first-stage gate: 15-bar return must top ...
GATE1_BPS = 10            # ... +10 bps
GATE2_BARS = 30           # scale-up gate: 30-bar return must top ...
GATE2_BPS = 15            # ... +15 bps
STOP_BPS = 500            # trailing stop: exit if close falls 500 bps off peak
REENTER_COOLDOWN = 10     # bars to wait after a stop-out before re-entering
SCALP_NOTIONAL = 110_000_000   # $110 in micro-USDC: clears the $100 min notional
SCALP_EVERY = 20          # bars between scalp buys
SCALP_HOLD = 3            # bars to hold a scalp before selling it
MAX_SLIPPAGE_BPS = 100    # a fill 100+ bps off the latest close is refused
ENTER_FROM_BAR = 15       # first bar the core may enter on


class Bot:
    """Fill-driven state machine. `mode` only changes when a fill confirms it,
    so a rejected order can never leave the books believing a trade happened."""

    def __init__(self):
        self.symbol = None
        self.min_notional = 100_000_000
        self.closes = []          # latest close per batch, by seq
        self.mode = "flat"        # flat | entering | long | exiting
        self.stage = 0            # 0 = no core, 1 = half in, 2 = fully in
        self.peak = 0             # highest close since the core entry
        self.last_exit = -10 ** 9
        self.tact_qty = 0         # qty of the open scalp (0 when none)
        self.tact_k = -10 ** 9    # seq the scalp buy was decided on
        self.last_scalp = -10 ** 9
        self.pending = {}         # client_id -> (kind, info)
        self.filled = 0
        self.rejected = 0

    # -- hello -----------------------------------------------------------
    def on_hello(self, state):
        hello = state.hello
        self.symbol = hello["symbols"][0]["symbol"]
        fees = hello.get("fees", {})
        if fees.get("min_notional_quote_units") is not None:
            self.min_notional = int(fees["min_notional_quote_units"])
        print(
            "[bot] hello symbol=%s capital=%s warmup_bars=%d min_notional=%d"
            % (
                self.symbol,
                hello["capital"]["quote_units"],
                state.warmup_bars,
                self.min_notional,
            ),
            file=sys.stderr,
        )

    # -- fills -----------------------------------------------------------
    def _apply_fills(self, batch):
        for fill in batch.get("fills", []):
            cid = fill.get("client_id")
            if cid is None or cid.startswith("_"):
                continue  # harness flatten closes, not ours
            kind, info = self.pending.pop(cid, (None, None))
            if kind is None:
                continue
            if fill.get("status") != "filled":
                self.rejected += 1
                if kind == "core-buy":
                    self.mode = "flat"
                elif kind == "core-scale":
                    pass  # still long, still half in: retry the scale-up
                elif kind == "core-sell":
                    self.mode = "long"  # still holding: retry the exit
                elif kind == "scalp-buy":
                    pass  # tact_qty stays 0; next scalp waits out the timer
                elif kind == "scalp-sell":
                    pass  # tact_qty stays set: retry the sell next bar
                continue
            self.filled += 1
            qty = int(fill.get("qty", "0"))
            if kind == "core-buy":
                self.mode = "long"
                self.stage = info["stage"]
                self.peak = info["entry_close"]
            elif kind == "core-scale":
                # Still long; only the stage advances, and the peak never
                # moves down to the scale-up price.
                self.mode = "long"
                self.stage = 2
                if info["entry_close"] > self.peak:
                    self.peak = info["entry_close"]
            elif kind == "core-sell":
                self.mode = "flat"
                self.stage = 0
                self.tact_qty = 0
                self.last_exit = info["seq"]
            elif kind == "scalp-buy":
                self.tact_qty = qty
            elif kind == "scalp-sell":
                self.tact_qty = 0

    # -- helpers ---------------------------------------------------------
    def _gate(self, k, bars, bps):
        """True when the return over the last `bars` bars tops `bps` (exact
        integer cross-multiplication, no floats)."""
        if k < bars:
            return False
        then = self.closes[k - bars]
        now = self.closes[k]
        return (now - then) * 10000 > bps * then

    def _held_qty(self, state):
        pos = state.positions.get(self.symbol)
        return pos.qty if pos is not None else 0

    def _buy(self, state, notional, kind, info):
        """A buy order, capped by cash, the weight room and the min notional.
        Returns the order dict, or None when no legal buy of that size fits."""
        room = state.weight_room(self.symbol)
        notional = min(notional, state.cash, room)
        if notional < self.min_notional:
            return None
        cid = state.client_id()
        self.pending[cid] = (kind, info)
        return {
            "side": "buy",
            "client_id": cid,
            "symbol": self.symbol,
            "notional_quote_units": notional,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    # -- main decision ---------------------------------------------------
    def on_batch(self, state, batch):
        self._apply_fills(batch)
        close = state.close(self.symbol)
        if close is None:
            return []
        self.closes.append(close)
        k = state.seq
        if state.warming_up:
            return []

        # Core exit: 500 bps trailing stop off the entry peak. Sells the whole
        # position (core plus any open scalp) and waits for the fill to
        # confirm before believing it is flat.
        if self.mode == "long" and close > self.peak:
            self.peak = close
        if self.mode == "long" and close * 10000 < self.peak * (10000 - STOP_BPS):
            qty = self._held_qty(state)
            if qty > 0:
                cid = state.client_id()
                self.pending[cid] = ("core-sell", {"seq": k})
                self.mode = "exiting"
                self.tact_qty = 0
                return [
                    {
                        "side": "sell",
                        "client_id": cid,
                        "symbol": self.symbol,
                        "qty": qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                ]
            self.mode = "flat"
            self.stage = 0

        # Scalp exit: the hold is up, so close the scalp. If the harness
        # refuses it (below the min notional after a fall), tact_qty stays set
        # and the next batch retries with a fresh client id.
        if self.tact_qty > 0 and k - self.tact_k >= SCALP_HOLD:
            cid = state.client_id()
            self.pending[cid] = ("scalp-sell", {"seq": k})
            return [
                {
                    "side": "sell",
                    "client_id": cid,
                    "symbol": self.symbol,
                    "qty": self.tact_qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            ]

        # Core entry, first stage: half in once the short trend confirms.
        if (
            self.mode == "flat"
            and self.stage == 0
            and k >= ENTER_FROM_BAR
            and k - self.last_exit >= REENTER_COOLDOWN
            and self._gate(k, GATE1_BARS, GATE1_BPS)
        ):
            order = self._buy(
                state,
                state.cash * CORE_HALF_PCT // 100,
                "core-buy",
                {"stage": 1, "entry_close": close},
            )
            if order is not None:
                self.mode = "entering"
                return [order]

        # Core entry, second stage: scale to the full target once the longer
        # trend confirms too.
        if self.mode == "long" and self.stage == 1 and self._gate(
            k, GATE2_BARS, GATE2_BPS
        ):
            room = state.equity * CORE_FULL_PCT // 100 - state.value(
                self.symbol, self._held_qty(state)
            )
            order = self._buy(
                state,
                min(state.cash * 90 // 100, room),
                "core-scale",
                {"stage": 2, "entry_close": close},
            )
            if order is not None:
                return [order]

        # Scalp entry: a small $110 long after an up bar, at most one every
        # SCALP_EVERY bars, flat or long. The up-bar filter leans on the faint
        # 1-bar momentum in the data and trims the round-trip cost a little.
        if (
            self.tact_qty == 0
            and k - self.last_scalp >= SCALP_EVERY
            and len(self.closes) >= 2
            and self.closes[-1] > self.closes[-2]
        ):
            order = self._buy(
                state, SCALP_NOTIONAL, "scalp-buy", {"seq": k}
            )
            if order is not None:
                self.tact_k = k
                self.last_scalp = k
                return [order]

        return []

    def on_done(self, state, done):
        print(
            "[bot] done cash=%d equity=%d filled=%d rejected=%d"
            % (state.cash, state.equity, self.filled, self.rejected),
            file=sys.stderr,
        )


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello, on_done=bot.on_done)


if __name__ == "__main__":
    main()
