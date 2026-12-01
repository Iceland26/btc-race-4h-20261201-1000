"""cbBTC/USDC grid-scalp bot for the make.fun btc-race-4h-20261201-1000 race.

Strategy (deterministic, standard library only):

- Open with a core position of about 60% of the starting cash so the bot is
  exposed to the market's drift from the first tradable bar.
- Run a price ladder around an anchor (the close at the last ladder trade):
  every fall of LADDER_BPS or more from the anchor buys one more tranche,
  every rise of LADDER_BPS or more sells one tranche back -- but a sell never
  takes the position under CORE_FLOOR_BPS of equity, so the core keeps
  riding while the ladder harvests the minute-to-minute oscillation.
  The floor sits at half of equity: with a 60% opening buy, ladder sells
  can only ever spend the float above the core, never the core itself --
  a lower floor let sells eat into the core and forced costlier rebuys
  on the next dip, which the dev-window replay showed cost more than
  the extra harvesting earned.
- A pacemaker forces a small trade whenever too many bars pass without one,
  so even a quiet 4-hour race window clears the 20-trade guardrail.

One round trip on a tranche costs roughly 16 bps (4 bps fee + 2 bps slippage
+ a couple of bps of price impact each way at this pool's depth), and the
ladder step is 18 bps in each direction, so a completed up-and-down cycle
clears its costs. No clock, no environment, no randomness: the same bars
always produce the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"

USDC = 1_000_000  # quote units per USDC (quote_scale 6)
OPENING_BUY = 600 * USDC  # first position: core plus ladder float
TRANCHE = 150 * USDC  # one ladder step, in quote units
PACE_TRANCHE = 100 * USDC  # pacemaker trade size (the minimum buy)
LADDER_BPS = 18  # anchor move that triggers one ladder step
CORE_FLOOR_BPS = 5_000  # sells never take the position under 50% of equity
PACE_BARS = 12  # bars without a trade before the pacemaker fires
MAX_SLIPPAGE_BPS = 200  # fills sit ~4 bps from the close; 200 is ample room

_anchor = None  # close at the last ladder/pacemaker trade (raw price units)
_opened = False  # the opening buy has been sent
_idle_bars = 0  # batches since the last order was sent


def _position_value(state):
    held = state.positions.get(SYMBOL)
    if held is None or held.qty <= 0:
        return 0, 0
    return held.qty, state.value(SYMBOL, held.qty)


def _qty_for_value(state, value, price):
    """Base-unit quantity worth about ``value`` quote units at ``price``."""
    sym = state.symbols[SYMBOL]
    scale = 10 ** (sym["qty_scale"] + sym["price_scale"] - state.hello["capital"]["quote_scale"])
    return value * scale // price


def _buy(state, amount):
    amount = min(amount, state.cash, state.weight_room(SYMBOL))
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    if amount < min_notional:
        return None
    return {"side": "buy", "symbol": SYMBOL, "notional_quote_units": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def _sell(state, value):
    qty, pos_value = _position_value(state)
    if qty <= 0:
        return None
    price = state.close(SYMBOL)
    sell_qty = qty if value >= pos_value else _qty_for_value(state, value, price)
    if sell_qty <= 0:
        return None
    sell_qty = min(sell_qty, qty)
    # A partial sell must itself clear the minimum notional; emptying is fine.
    if sell_qty < qty and state.value(SYMBOL, sell_qty) < int(state.hello["fees"]["min_notional_quote_units"]):
        return None
    return {"side": "sell", "symbol": SYMBOL, "qty": sell_qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def on_batch(state, batch):
    global _anchor, _opened, _idle_bars
    if state.warming_up:
        return []
    price = state.close(SYMBOL)
    if price is None:
        return []
    if _anchor is None:
        _anchor = price

    order = None
    if not _opened:
        order = _buy(state, OPENING_BUY)
        if order is not None:
            _opened = True
            _anchor = price
    else:
        qty, pos_value = _position_value(state)
        move_bps = (price - _anchor) * 10_000 // _anchor
        floor_value = state.equity * CORE_FLOOR_BPS // 10_000
        if move_bps <= -LADDER_BPS:
            order = _buy(state, TRANCHE)
            if order is not None:
                _anchor = price
        elif move_bps >= LADDER_BPS and pos_value - floor_value >= PACE_TRANCHE:
            order = _sell(state, min(TRANCHE, pos_value - floor_value))
            if order is not None:
                _anchor = price
        if order is None and _idle_bars >= PACE_BARS:
            # Pacemaker: keep the trade count climbing on quiet stretches.
            if pos_value - floor_value >= PACE_TRANCHE:
                order = _sell(state, PACE_TRANCHE)
            elif state.cash >= PACE_TRANCHE:
                order = _buy(state, PACE_TRANCHE)
            if order is not None:
                _anchor = price

    if order is None:
        _idle_bars += 1
        return []
    _idle_bars = 0
    return [order]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
