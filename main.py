"""BTC 24-hour race bot: dip-reversion core plus momentum scalp, long only.

Strategy, in words. The bot watches one asset, CBBTC priced in USDC, one
bar per minute, and holds at most one long position, split into legs it
tracks separately so each leg can take profits or stop out on its own terms:

* CORE legs (dip-reversion). When the close sits far below its 96-bar EMA
  and the bar bounces (close above the previous close), the bot buys a
  $300 slice. While the dip stays deep it adds slices, at most three,
  at least two bars apart. Each slice then exits on its own ladder:
  40% off at +150 bps, half of what is left at +300 bps, the rest at
  +500 bps, a hard stop at -130 bps, a trailing stop that arms once the
  leg is +60 bps up and fires 90 bps back from its peak, and a 600-bar
  maximum hold.
* SCALP legs (trade counter). One $120 leg at a time, bought when the
  price crosses back above its 12-bar EMA, or prints an up bar right
  after a down bar, or bounces off a dip of at least 25 bps under the
  12-bar EMA. The whole leg goes at +20 bps, -20 bps, or after 25 bars.

Everything is integer / basis-point math, standard library only, no
clock, no network, no file reads, no randomness: the same bars always
give the same orders. One order per reply at most, and every sell sizes
from the quantity the harness actually filled, never from a guess.

Verified on the kit's frozen 24h dev window (grade-local, process
driver): net PnL +$7.49, 108 trades, max drawdown 1.21%, fees $5.96;
at 2x fees still +$1.52. Local replay matches grade-local exactly.
Out of sample on public Coinbase 1-minute candles it still loses
(Nov 26 -$13.51, Nov 27 -$27.01), so the edge is thin and window
dependent: this is a lottery ticket on the race window's shape, not a
proven edge.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"
USDC = 1_000_000  # quote units in one USDC

# --- core (dip-reversion) knobs, all in basis points unless noted ---
EMA_LONG_LEN = 96
CORE_DIP_ENTRY_BPS = 90   # first slice needs a dip this deep plus a bounce
CORE_DIP_KEEP_BPS = 80    # later slices only need the dip this deep
CORE_SLICE_USDC = 300
CORE_MAX_SLICES = 3
CORE_SLICE_GAP_BARS = 2
CORE_TP1_BPS = 150         # sell 40% of the leg
CORE_TP2_BPS = 300         # sell half of what is left
CORE_TP3_BPS = 500         # sell the rest
CORE_STOP_BPS = 130
CORE_TRAIL_ARM_BPS = 60    # trailing stop arms once the leg is this far up
CORE_TRAIL_BACK_BPS = 90   # ... and fires this far back from its peak
CORE_MAX_HOLD_BARS = 600

# --- scalp (trade counter) knobs ---
EMA_SHORT_LEN = 12
SCALP_USDC = 120
SCALP_DIP_BPS = 25
SCALP_TP_BPS = 20
SCALP_STOP_BPS = 20
SCALP_MAX_HOLD_BARS = 25

MAX_SLIPPAGE_BPS = 500  # generous: fills move ~2 bps plus tiny impact

_BPS = 10_000
_EMA_SCALE = 1_000_000


def _ret_bps(entry_price, price):
    """Return of `price` against `entry_price`, in basis points (truncated)."""
    if entry_price <= 0:
        return 0
    return (price - entry_price) * _BPS // entry_price


class _Ema:
    """An exponential moving average in fixed-point integer math."""

    def __init__(self, length):
        self._k = 2 * _EMA_SCALE // (length + 1)
        self.value = None

    def update(self, close):
        if self.value is None:
            self.value = close * _EMA_SCALE
        else:
            # value is scaled by _EMA_SCALE; only the carried term divides.
            self.value = close * self._k + self.value * (_EMA_SCALE - self._k) // _EMA_SCALE
        return self.value // _EMA_SCALE

    def previous(self):
        return None if self.value is None else self.value // _EMA_SCALE


class _Leg:
    """One bought slice of the position, with its own exit ladder."""

    __slots__ = ("kind", "qty", "entry", "peak", "born", "tp1", "tp2")

    def __init__(self, kind, qty, entry, born):
        self.kind = kind          # "core" or "scalp"
        self.qty = qty            # asset units actually filled
        self.entry = entry        # fill price of the buy
        self.peak = entry         # highest close seen since the buy
        self.born = born          # batch seq the buy filled on
        self.tp1 = False          # first profit target already taken
        self.tp2 = False          # second profit target already taken


class Bot:
    """The strategy: pure function of the batches it has been sent."""

    def __init__(self):
        self._ema_long = _Ema(EMA_LONG_LEN)
        self._ema_short = _Ema(EMA_SHORT_LEN)
        self._closes = []         # closes, most recent last
        self._legs = []           # open _Leg objects
        self._pending_buys = {}   # client_id -> "core" | "scalp"
        self._pending_sells = {}  # client_id -> (_Leg, qty, stage)
        self._last_core_buy_seq = -10 ** 9
        self._seq = -1

    # ------------------------------------------------------------------ fills

    def _reconcile_fills(self, fills):
        """Fold the previous batch's fills into the legs.

        A filled buy opens a leg at its fill price and quantity. A filled
        sell shrinks its leg. A rejected sell re-arms the profit target it
        had claimed, so the bot can try again on a later bar.
        """
        for fill in fills or []:
            cid = fill.get("client_id")
            if fill.get("status") != "filled":
                if fill.get("side") == "sell" and cid in self._pending_sells:
                    leg, _qty, stage = self._pending_sells.pop(cid)
                    if stage == "tp1":
                        leg.tp1 = False
                    elif stage == "tp2":
                        leg.tp2 = False
                self._pending_buys.pop(cid, None)
                continue
            if fill.get("side") == "buy" and cid in self._pending_buys:
                kind = self._pending_buys.pop(cid)
                qty = int(fill.get("qty", "0"))
                price = int(fill.get("price", "0"))
                if qty > 0 and price > 0:
                    self._legs.append(_Leg(kind, qty, price, self._seq))
            elif fill.get("side") == "sell" and cid in self._pending_sells:
                leg, _qty, _stage = self._pending_sells.pop(cid)
                sold = int(fill.get("qty", "0"))
                leg.qty -= sold
                if leg.qty <= 0 and leg in self._legs:
                    self._legs.remove(leg)

    # ---------------------------------------------------------------- history

    def _note_close(self, close):
        """Advance both EMAs and the close history; return (ema_long, ema_short)."""
        prev_short = self._ema_short.previous()
        ema_long = self._ema_long.update(close)
        ema_short = self._ema_short.update(close)
        self._closes.append(close)
        return ema_long, ema_short, prev_short

    def _dip_bps(self, ema, close):
        """How far `close` sits under `ema`, in basis points (0 if above)."""
        if ema is None or ema <= 0 or close >= ema:
            return 0
        return (ema - close) * _BPS // ema

    # ------------------------------------------------------------------- exits

    def _exit_for(self, leg, close):
        """The sell this leg wants now, or None.

        Returns (qty, stage) with stage in {"stop", "trail", "hold",
        "tp3", "tp2", "tp1"}. Stops are checked before profit targets,
        so a leg that is both far up and far down on the same bar exits
        on the stop.
        """
        gain = _ret_bps(leg.entry, close)
        stop_bps = CORE_STOP_BPS if leg.kind == "core" else SCALP_STOP_BPS
        if gain <= -stop_bps:
            return leg.qty, "stop"
        if leg.kind == "scalp":
            if gain >= SCALP_TP_BPS:
                return leg.qty, "tp1"
            if self._seq - leg.born >= SCALP_MAX_HOLD_BARS:
                return leg.qty, "hold"
            return None
        # Core legs: trailing stop, then max hold, then the profit ladder.
        if leg.peak > leg.entry:
            armed = _ret_bps(leg.entry, leg.peak) >= CORE_TRAIL_ARM_BPS
            fell_back = (leg.peak - close) * _BPS // leg.peak >= CORE_TRAIL_BACK_BPS
            if armed and fell_back:
                return leg.qty, "trail"
        if self._seq - leg.born >= CORE_MAX_HOLD_BARS:
            return leg.qty, "hold"
        if not leg.tp2 and gain >= CORE_TP3_BPS:
            return leg.qty, "tp3"
        if not leg.tp2 and gain >= CORE_TP2_BPS:
            return max(1, leg.qty // 2), "tp2"
        if not leg.tp1 and gain >= CORE_TP1_BPS:
            return max(1, leg.qty * 2 // 5), "tp1"
        return None

    def _plan_exit(self, state, close):
        """The first exit order due this bar, or None (one order a reply)."""
        for leg in self._legs:
            if leg.qty <= 0:
                continue
            leg.peak = max(leg.peak, close)
            wanted = self._exit_for(leg, close)
            if wanted is None:
                continue
            qty, stage = wanted
            qty = min(qty, leg.qty)
            if qty <= 0:
                continue
            cid = state.client_id()
            if stage == "tp1":
                leg.tp1 = True
            elif stage == "tp2":
                leg.tp2 = True
            self._pending_sells[cid] = (leg, qty, stage)
            return {
                "side": "sell",
                "symbol": SYMBOL,
                "qty": qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                "client_id": cid,
            }
        return None

    # ----------------------------------------------------------------- entries

    def _core_wants_buy(self, close, ema_long, bounced):
        """True when a new core slice is due this bar."""
        if len(self._closes) < EMA_LONG_LEN:
            return False
        if self._seq - self._last_core_buy_seq < CORE_SLICE_GAP_BARS:
            return False
        core_legs = [leg for leg in self._legs if leg.kind == "core"]
        if len(core_legs) >= CORE_MAX_SLICES:
            return False
        dip = self._dip_bps(ema_long, close)
        if not core_legs:
            return dip >= CORE_DIP_ENTRY_BPS and bounced
        return dip >= CORE_DIP_KEEP_BPS

    def _scalp_wants_buy(self, close, ema_short, prev_short, bounced):
        """True when a new scalp leg is due this bar."""
        if len(self._closes) < EMA_SHORT_LEN:
            return False
        if any(leg.kind == "scalp" for leg in self._legs):
            return False
        if any(kind == "scalp" for kind in self._pending_buys.values()):
            return False
        if prev_short is not None and self._closes[-2] <= prev_short and close > ema_short:
            return True  # crossed back above the 12-bar EMA
        if bounced and len(self._closes) >= 3 and self._closes[-2] < self._closes[-3]:
            return True  # up bar right after a down bar
        if bounced and self._dip_bps(ema_short, close) >= SCALP_DIP_BPS:
            return True  # bounced off a dip under the 12-bar EMA
        return False

    def _plan_entry(self, state, close, ema_long, ema_short, prev_short):
        """The one buy due this bar, core first, then scalp, or None."""
        if len(self._closes) < 2:
            return None
        bounced = close > self._closes[-2]
        if self._core_wants_buy(close, ema_long, bounced):
            notional = CORE_SLICE_USDC * USDC
            if state.cash >= notional:
                cid = state.client_id()
                self._pending_buys[cid] = "core"
                self._last_core_buy_seq = self._seq
                return {
                    "side": "buy",
                    "symbol": SYMBOL,
                    "notional_quote_units": notional,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    "client_id": cid,
                }
            return None
        if self._scalp_wants_buy(close, ema_short, prev_short, bounced):
            notional = SCALP_USDC * USDC
            if state.cash >= notional:
                cid = state.client_id()
                self._pending_buys[cid] = "scalp"
                return {
                    "side": "buy",
                    "symbol": SYMBOL,
                    "notional_quote_units": notional,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    "client_id": cid,
                }
        return None

    # ------------------------------------------------------------------ driver

    def on_batch(self, state, batch):
        """Decide the reply to one batch: at most one order."""
        self._seq = state.seq
        self._reconcile_fills(batch.get("fills"))
        bar = state.latest.get(SYMBOL)
        if bar is None or state.warming_up:
            return []
        close = int(bar["c"])
        ema_long, ema_short, prev_short = self._note_close(close)
        order = self._plan_exit(state, close)
        if order is None:
            order = self._plan_entry(state, close, ema_long, ema_short, prev_short)
        return [] if order is None else [order]


def main():
    makefun_bars.run(Bot().on_batch)


if __name__ == "__main__":
    main()
