# BTC scalp bot for make.fun btc-race-4h-20261201-1000.
#
# Protocol: agent-fun/bars-replay/v1. The bot reads one closed 1-minute bar
# of CBBTC per batch (the hello handshake, then one batch per bar, then done)
# and answers each batch with buy/sell orders that fill at the next bar's
# open. All amounts are integer quote units (1 USDC = 1,000,000 units).
#
# Idea (measured on the published dev window, not tuned to its noise):
# BTC's 1-minute returns carry almost no signal except a slow upward drift,
# while a full-size round trip costs ~26-35 bps in fee, slippage and price
# impact. So the bot stays long a core position to ride the drift, and
# trades small tranches around it: it sells a tranche after a 25 bps rise
# from its last sell and buys one back after a 25 bps dip from the running
# peak. A gentle pacemaker guarantees the race guardrail (>= 20 trades per
# 240-bar window): if 12 bars pass with no trade, it trades a small tranche
# toward a 65% position weight. Tranche sizes sit just above the 100 USDC
# minimum notional so fills never truncate below it. Everything is
# deterministic: no clock, no randomness, no network; the same bars give the
# same orders every run. Floats are float64 IEEE 754 only, as the kit's own
# baselines do.
#
# Parameters (USDC, bps):
#   CORE_FRAC  0.70  first buy: 70% of cash, the rest stays free for dip-buys
#   TRANCHE    150   natural churn tranche
#   STEP       25    rise vs last sell / dip vs peak that triggers a trade
#                 (measured: 25 bps beats 12/15/18/20 on the dev window and
#                 on its down-trend mirror, with the same worst-slice trade
#                 count; larger steps mean fewer, better-selected trades
#                 while the pacemaker does the counting work)
#   QUIET      20/4  after 20 quiet bars the step drops to 4 bps
#   FLOOR      200   never sell the position below this value
#   PACE       12    max bars without a trade before the pacemaker fires
#   PACE_TRANCHE 110 pacemaker tranche; PACE_W 0.65 target weight

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"
CORE_NUM = 70  # buy 70% of cash on the first tradeable bar
CORE_DEN = 100
TRANCHE = 150_000_000  # 150 USDC in quote units
STEP_BPS = 25
QUIET_BARS = 20
QUIET_STEP_BPS = 4
FLOOR = 200_000_000  # 200 USDC: never sell below this position value
MIN_SELL_VALUE = 105_000_000  # 105 USDC: margin above the 100 USDC minimum
PACE_BARS = 12
PACE_TRANCHE = 110_000_000  # 110 USDC
PACE_FLOOR = 100_000_000  # 100 USDC
PACE_W_NUM = 65
PACE_W_DEN = 100
MAX_SLIPPAGE_BPS = 100  # 1%: 1-minute moves stay far below this


class Scalper:
    """The strategy state. All decisions read the latest close only."""

    def __init__(self):
        self.sell_ref = None  # close at the last sell (or entry)
        self.peak = None  # highest close since the last trade
        self.since = 0  # bars since the last natural trade
        self.pace_since = 0  # bars since any trade

    def on_batch(self, state, batch):
        # A batch with no CBBTC bar carries no new price: hold still.
        if not any(b.get("symbol") == SYMBOL for b in batch.get("bars", [])):
            return []
        px = state.close(SYMBOL)
        if px is None:
            return []
        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding else 0

        if state.warming_up:
            # Build references from warm-up bars, send no orders.
            if self.sell_ref is None:
                self.sell_ref = px
            if self.peak is None or px > self.peak:
                self.peak = px
            return []

        if qty == 0:
            if state.cash >= 100_000_000:
                amt = state.cash * CORE_NUM // CORE_DEN
                if amt >= 100_000_000:
                    self.sell_ref = px
                    self.peak = px
                    self.since = 0
                    self.pace_since = 0
                    return [self._buy(amt)]
            return []

        self.since += 1
        self.pace_since += 1
        if self.sell_ref is None:
            self.sell_ref = px
        if self.peak is None or px > self.peak:
            self.peak = px

        pos_v = state.value(SYMBOL, qty, px)
        step = STEP_BPS if self.since < QUIET_BARS else QUIET_STEP_BPS
        up_bps = (px - self.sell_ref) * 10000.0 / self.sell_ref
        dip_bps = (self.peak - px) * 10000.0 / self.peak

        # Natural churn: sell a tranche into a rise, buy one back on a dip.
        if up_bps >= step and pos_v - TRANCHE > FLOOR:
            sell_qty = qty * TRANCHE // pos_v
            if sell_qty > 0 and state.value(SYMBOL, sell_qty, px) >= MIN_SELL_VALUE:
                self.sell_ref = px
                self.peak = px
                self.since = 0
                self.pace_since = 0
                return [self._sell(sell_qty)]
        elif dip_bps >= step and state.cash >= TRANCHE:
            self.peak = px
            self.since = 0
            self.pace_since = 0
            return [self._buy(min(TRANCHE, state.cash))]

        # Pacemaker: never go longer than PACE_BARS without a trade, so the
        # race window always clears the 20-trade guardrail. Trade a small
        # tranche toward a 65% position weight.
        if self.pace_since >= PACE_BARS:
            eq = state.equity
            if eq > 0 and pos_v * PACE_W_DEN > PACE_W_NUM * eq:
                if pos_v - PACE_TRANCHE > PACE_FLOOR:
                    sell_qty = qty * PACE_TRANCHE // pos_v
                    if sell_qty > 0 and state.value(SYMBOL, sell_qty, px) >= MIN_SELL_VALUE:
                        self.pace_since = 0
                        return [self._sell(sell_qty)]
            elif state.cash >= PACE_TRANCHE:
                self.pace_since = 0
                return [self._buy(min(PACE_TRANCHE, state.cash))]
        return []

    @staticmethod
    def _buy(notional):
        return {
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": int(notional),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    @staticmethod
    def _sell(qty):
        return {
            "side": "sell",
            "symbol": SYMBOL,
            "qty": int(qty),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }


def main():
    bot = Scalper()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
