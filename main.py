"""Dip-reversion core + momentum scalp bot, tuned for the 24-hour BTC race.

Protocol: agent-fun/bars-replay/v1. The harness sends one ``hello`` message,
then one ``batch`` per minute. Each batch carries the closed 1-minute bar of
cbBTC (CBBTC) priced in USDC, the fills of the previous reply and the
account. The bot answers every batch with exactly one reply echoing its
``seq`` and at most one order. An order decided on a batch fills at the next
bar's open, so no order can react inside a minute.

Two tiers share one long-only position (no shorts, no leverage). They are
tracked as separate legs inside that one position, so a scalp can open and
close while a core leg rides, and a core leg can keep riding while scalps
churn:

* CORE (the money-maker): when the close sits far below its slow EMA (a
  deep dip, >= 90 bps under the 96-bar EMA) and the bar bounces (close
  above the previous close), buy up to three $300 slices, $900 in total,
  while the dip stays >= 80 bps deep, slices >= 2 bars apart. Exits in
  slices: 40% at +150 bps, half of what is left at +300 bps, the rest at
  +500 bps, on a -130 bps stop, or on a trailing stop (90 bps back from
  the peak once gains reached +60 bps). The wider take-profits (vs the 4h
  bot's 110/220/350) and the deeper dip filter (90 vs 70 bps) were picked
  by sweeping this competition's own 24h dev window: they lift the dev
  PnL from +$0.60 to +$6.97 (grade-local, 104 trades, max DD 1.21%) while
  cutting the trade count, and they also improve the earlier 4h window
  (+$1.92 -> +$7.09).
* SCALP (the trade counter): on a fast uptick -- the close crossing back
  above its 12-bar EMA, or an up bar right after a down bar, or a bounce
  off a dip >= 25 bps under the 12-bar EMA -- buy $120 and sell it all at
  +20 bps, -20 bps, or after 25 bars. The $120 size (not the $100
  minimum) keeps a scalp sell above the $100 minimum notional even after
  a -20 bps stop, so the exit is never refused for being dust. The 25-bar
  hold (vs 10 in the 4h bot) was picked by the same sweep: it lets
  winning scalps breathe a little longer instead of cutting them at the
  clock.

All decision math is integer arithmetic in basis points (1 bp = 1/10000).
The bot reads no clock, no environment, no network and no files; it keeps
its state only from the hello and batch messages it has been sent, so two
runs on the same data send the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- sizes (quote units; 1 USDC = 1_000_000) and caps -----------------------
MIN_NOTIONAL = 100_000_000          # $100: the smallest buy the replay takes
CORE_SLICE = 300_000_000            # $300 per core ladder slice
CORE_SLICES = 3                     # at most 3 slices = $900, ~90% of cash
SCALP_SIZE = 120_000_000            # $120 per scalp (see the note above)
MAX_SLIPPAGE_BPS = 150              # cap on fill price vs the latest close

# --- core tier (dip vs the slow EMA) ----------------------------------------
CORE_EMA_BARS = 96
CORE_START_BAR = 64                 # bars of history before the first core buy
CORE_DIP_BPS = 90                   # close this far under the slow EMA
CORE_DIP_KEEP_BPS = 80              # dip still this deep to add a ladder slice
CORE_LADDER_GAP = 2                 # bars between ladder slices
CORE_TP1_BPS = 150                  # sell 40% of the core leg
CORE_TP1_FRAC_BPS = 4000
CORE_TP2_BPS = 300                  # sell half of what is left
CORE_TP2_FRAC_BPS = 5000
CORE_TP3_BPS = 500                  # sell the rest
CORE_STOP_BPS = 130                 # hard stop, full exit of the core leg
CORE_TRAIL_START_BPS = 60           # trailing stop arms once gains reach this
CORE_TRAIL_BPS = 90                 # sell the rest this far back from the peak
CORE_MAX_HOLD = 600                 # bars; the dev window is 1440 bars

# --- scalp tier (fast uptick) ------------------------------------------------
SCALP_EMA_BARS = 12
SCALP_START_BAR = 12                # bars of history before the first scalp
SCALP_TRIGGERS = ("cross", "updown", "dip12")
SCALP_DIP12_BPS = 25                # dip12 trigger: close this far under the
                                    # 12-bar EMA and bouncing off it
SCALP_DIP12_BOUNCE_BPS = 0         # 0 = any up bar counts as a bounce
SCALP_TP_BPS = 20
SCALP_STOP_BPS = 20
SCALP_MAX_HOLD = 25                 # bars


def _ret_bps(avg, price):
    """Return of ``price`` vs the average fill ``avg``, in basis points."""
    return (price - avg) * 10000 // avg if avg else 0


def _ema(prev, bars, close):
    """One integer EMA step; ``prev`` None seeds the EMA at the first close."""
    if prev is None:
        return close
    return prev + (2 * (close - prev)) // (bars + 1)


def _bps_below(ref, price):
    """How far ``price`` sits below ``ref``, in basis points (<= 0 if above)."""
    return (ref - price) * 10000 // ref if ref else 0


class Bot:
    """One bot's state, built only from the hello and batch messages seen."""

    def __init__(self):
        self.seq = -1
        self.prev_close = None
        self.ema12 = None
        self.ema96 = None
        self.prev_ema12 = None
        self.closes = []            # closes, oldest first, raw price units
        # Sub-positions inside the one CBBTC position (qty_scale 8 units).
        self.core_qty = 0
        self.scalp_qty = 0
        self.core_avg = 0           # average fill price of the core leg
        self.scalp_avg = 0
        self.core_slices = 0        # core buy fills so far (ladder count)
        self.core_open_seq = -1     # batch seq of the first core fill
        self.scalp_open_seq = -1
        self.core_last_buy_seq = -10 ** 9
        self.sold_tp1 = False
        self.sold_tp2 = False
        self.peak_ret_bps = -10 ** 9
        self.next_core_id = 1
        self.next_scalp_id = 1

    # -- history ---------------------------------------------------------------
    def _note_bar(self, close):
        self.prev_close = self.closes[-1] if self.closes else close
        self.closes.append(close)
        self.prev_ema12 = self.ema12
        self.ema12 = _ema(self.ema12, SCALP_EMA_BARS, close)
        self.ema96 = _ema(self.ema96, CORE_EMA_BARS, close)

    # -- fills ------------------------------------------------------------------
    def _apply_fills(self, batch):
        """Fold this batch's fills into the core/scalp legs.

        Orders are tagged by client id: ``c<n>`` for core orders, ``s<n>``
        for scalp orders. A rejected fill changes nothing; the flatten
        fills at the end are not orders of ours and are ignored here because
        their client ids start with neither letter.
        """
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            cid = fill.get("client_id", "")
            if not cid or cid[0] not in ("c", "s"):
                continue
            qty = int(fill.get("qty", "0"))
            price = int(fill.get("price", "0"))
            if qty <= 0 or price <= 0:
                continue
            is_core = cid[0] == "c"
            if fill.get("side") == "buy":
                if is_core:
                    self.core_slices += 1
                    self.core_last_buy_seq = batch["seq"]
                    if self.core_qty == 0:
                        self.core_avg = price
                        self.core_open_seq = batch["seq"]
                    else:
                        self.core_avg = (self.core_avg * self.core_qty
                                         + price * qty) // (self.core_qty + qty)
                    self.core_qty += qty
                else:
                    if self.scalp_qty == 0:
                        self.scalp_avg = price
                        self.scalp_open_seq = batch["seq"]
                    else:
                        self.scalp_avg = (self.scalp_avg * self.scalp_qty
                                          + price * qty) // (self.scalp_qty + qty)
                    self.scalp_qty += qty
            else:  # sell
                if is_core:
                    self.core_qty = max(0, self.core_qty - qty)
                    if self.core_qty == 0:
                        self.core_avg = 0
                        self.core_slices = 0
                        self.sold_tp1 = False
                        self.sold_tp2 = False
                        self.peak_ret_bps = -10 ** 9
                else:
                    self.scalp_qty = max(0, self.scalp_qty - qty)
                    if self.scalp_qty == 0:
                        self.scalp_avg = 0

    # -- order construction ------------------------------------------------------
    def _order(self, side, amount, core):
        if core:
            cid = "c%d" % self.next_core_id
            self.next_core_id += 1
        else:
            cid = "s%d" % self.next_scalp_id
            self.next_scalp_id += 1
        if side == "buy":
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": int(amount),
                     "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}]
        return [{"side": "sell", "symbol": SYMBOL, "qty": int(amount),
                 "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}]

    # -- exits --------------------------------------------------------------------
    def _scalp_exit(self, close):
        """Sell the whole scalp leg when its take-profit, stop or clock hits."""
        if self.scalp_qty <= 0 or not self.scalp_avg:
            return None
        ret = _ret_bps(self.scalp_avg, close)
        hold = self.seq - self.scalp_open_seq
        if ret >= SCALP_TP_BPS or ret <= -SCALP_STOP_BPS or hold >= SCALP_MAX_HOLD:
            return self._order("sell", self.scalp_qty, core=False)
        return None

    def _core_exit(self, close):
        """Core leg exits: laddered take-profits, stop, trailing stop, clock."""
        if self.core_qty <= 0 or not self.core_avg:
            return None
        ret = _ret_bps(self.core_avg, close)
        if ret > self.peak_ret_bps:
            self.peak_ret_bps = ret
        hold = self.seq - self.core_open_seq
        if ret <= -CORE_STOP_BPS:
            return self._order("sell", self.core_qty, core=True)
        if not self.sold_tp1 and ret >= CORE_TP1_BPS:
            self.sold_tp1 = True
            return self._order("sell", self.core_qty * CORE_TP1_FRAC_BPS // 10000,
                               core=True)
        if not self.sold_tp2 and ret >= CORE_TP2_BPS:
            self.sold_tp2 = True
            return self._order("sell", self.core_qty * CORE_TP2_FRAC_BPS // 10000,
                               core=True)
        if ret >= CORE_TP3_BPS or hold >= CORE_MAX_HOLD:
            return self._order("sell", self.core_qty, core=True)
        if (self.peak_ret_bps >= CORE_TRAIL_START_BPS
                and ret <= self.peak_ret_bps - CORE_TRAIL_BPS):
            return self._order("sell", self.core_qty, core=True)
        return None

    # -- entries -------------------------------------------------------------------
    def _core_buy(self, state, close):
        """Deep-dip entry and ladder: buy while the dip persists."""
        dip96 = _bps_below(self.ema96, close)
        bounce = close > self.prev_close
        if state.cash < MIN_NOTIONAL:
            return None
        if self.core_qty == 0:
            if (self.seq >= CORE_START_BAR and dip96 >= CORE_DIP_BPS
                    and bounce):
                return self._order("buy", min(CORE_SLICE, state.cash), core=True)
            return None
        if (self.core_slices < CORE_SLICES
                and self.seq - self.core_last_buy_seq >= CORE_LADDER_GAP
                and dip96 >= CORE_DIP_KEEP_BPS):
            return self._order("buy", min(CORE_SLICE, state.cash), core=True)
        return None

    def _scalp_buy(self, state, close):
        """Fast-uptick entry: cross back over the 12-bar EMA, an up bar
        right after a down bar, or a bounce off a dip under the 12-bar
        EMA (the trigger that still fires in a falling market)."""
        if self.seq < SCALP_START_BAR or self.scalp_qty != 0:
            return None
        if state.cash < MIN_NOTIONAL:
            return None
        fire = False
        if "cross" in SCALP_TRIGGERS:
            fire = fire or (self.prev_ema12 is not None
                            and close > self.ema12
                            and self.prev_close <= self.prev_ema12)
        if "updown" in SCALP_TRIGGERS:
            fire = fire or (len(self.closes) >= 3
                            and close > self.prev_close
                            and self.prev_close < self.closes[-3])
        if "dip12" in SCALP_TRIGGERS:
            dip12 = _bps_below(self.ema12, close)
            bounce12 = ((close - self.prev_close) * 10000 // self.prev_close
                        if self.prev_close else 0)
            fire = fire or (dip12 >= SCALP_DIP12_BPS
                            and bounce12 >= SCALP_DIP12_BOUNCE_BPS)
        if fire:
            return self._order("buy", min(SCALP_SIZE, state.cash), core=False)
        return None

    # -- the decision --------------------------------------------------------------
    def decide(self, state, batch):
        self.seq = state.seq
        self._apply_fills(batch)
        close = state.close(SYMBOL)
        if close is None:
            return []
        self._note_bar(close)
        if state.warming_up:
            return []
        order = self._scalp_exit(close)
        if order is not None:
            return order
        order = self._core_exit(close)
        if order is not None:
            return order
        order = self._core_buy(state, close)
        if order is not None:
            return order
        order = self._scalp_buy(state, close)
        if order is not None:
            return order
        return []


_BOT = Bot()


def on_batch(state, batch):
    return _BOT.decide(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
