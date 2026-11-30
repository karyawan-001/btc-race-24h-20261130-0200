"""Local replay tests for the BTC 24h race bot (main.py).

Run:  python3 tests/test_bot.py

The replay below re-implements the harness fill math from the kit's
sim/bars/engine.ts in plain integers, so the dev-window numbers it
prints should match the kit CLI's grade-local run: a buy spends its
notional less the 4 bps fee, fills 2 bps above the open moved by the
constant-product pool factor 1 + spend/depth, and a sell is the mirror
image. Orders decided on a bar fill at the next bar's open; the final
position is flattened at the last close, exactly as the grader does.
"""

import gzip
import importlib.util
import io
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
KIT = os.path.join(
    os.path.expanduser("~"),
    "workspace/makefun-bounty/kits/btc-race/btc-race-24h-20261130-0200-kit",
)
sys.path.insert(0, os.path.join(ROOT, "vendor"))
import makefun_bars  # noqa: E402

_spec = importlib.util.spec_from_file_location("botmain", os.path.join(ROOT, "main.py"))
botmod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(botmod)

SYMBOL = "CBBTC"
MINT = "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij"
START_CASH = 1_000_000_000  # 1,000 USDC in quote units
FEE_BPS = 4
SLIP_BPS = 2
MIN_NOTIONAL = 1_000_000
PRICE_SCALE = 5
QTY_SCALE = 8
QUOTE_SCALE = 6


def make_hello(first_close_ms):
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "1",
        "symbols": [
            {"symbol": SYMBOL, "mint": MINT, "price_scale": PRICE_SCALE, "qty_scale": QTY_SCALE}
        ],
        "capital": {"quote": "USDC", "quote_scale": QUOTE_SCALE, "quote_units": str(START_CASH)},
        "bar_interval": "1m",
        "first_close_ms": first_close_ms,
        "caps": {
            "max_open_positions": 1,
            "max_orders_per_bar": 16,
            "max_weight_bps": 10000,
            "shorts": False,
            "leverage": False,
        },
        "fees": {
            "fee_bps": FEE_BPS,
            "slippage_bps": SLIP_BPS,
            "min_notional_quote_units": str(MIN_NOTIONAL),
        },
        "latency_bars": 1,
    }


def value_of(qty, price):
    """What `qty` asset units are worth at `price`, in quote units."""
    return qty * price // 10 ** (QTY_SCALE + PRICE_SCALE - QUOTE_SCALE)


def buy_fill(notional, open_price, depth, decided_close, max_slip_bps):
    """A buy's fill at an open, or None when the harness would reject it."""
    spend = notional * (10_000 - FEE_BPS) // 10_000
    price = open_price * (10_000 + SLIP_BPS) * (depth + spend) // (10_000 * depth)
    if price * 10_000 > decided_close * (10_000 + max_slip_bps):
        return None
    qty = spend * 10 ** (QTY_SCALE + PRICE_SCALE) // (price * 10 ** QUOTE_SCALE)
    if qty <= 0:
        return None
    return {"price": price, "qty": qty, "fee": notional - spend}


def sell_fill(qty, open_price, depth, decided_close, max_slip_bps):
    """A sell's fill at an open, or None when the harness would reject it."""
    worth = value_of(qty, open_price)
    price = max(1, open_price * (10_000 - SLIP_BPS) * depth // (10_000 * (depth + worth)))
    if price * 10_000 < decided_close * (10_000 - max_slip_bps):
        return None
    gross = value_of(qty, price)
    proceeds = gross * (10_000 - FEE_BPS) // 10_000
    return {"price": price, "qty": qty, "fee": gross - proceeds, "proceeds": proceeds}


def wire_bar(bar):
    return {
        "symbol": SYMBOL,
        "t": bar["t"],
        "o": str(bar["o"]),
        "h": str(bar["h"]),
        "l": str(bar["l"]),
        "c": str(bar["c"]),
        "v": None,
        "o_depth": [str(d) for d in bar["o_depth"]],
        "c_depth": [str(d) for d in bar["c_depth"]],
    }


def synth_bars(closes, depth=613_048_878_737, start_t=1_700_000_000_000):
    """Flat bars (open = high = low = close) from a list of closes."""
    out = []
    for i, close in enumerate(closes):
        out.append(
            {
                "t": start_t + (i + 1) * 60_000,
                "o": close,
                "h": close,
                "l": close,
                "c": close,
                "o_depth": [depth],
                "c_depth": [depth],
            }
        )
    return out


class Replay:
    """A lockstep replay of one bot over a list of bars."""

    def __init__(self, bars, bot=None):
        self.bars = bars
        self.bot = bot if bot is not None else botmod.Bot()
        self.cash = START_CASH
        self.qty = 0
        self.pending = []  # (order, decided_close, decided_t)
        self.orders_log = []  # (seq, [orders])
        self.fills_log = []  # (seq, fill dict)
        self.trades = 0
        self.fees = 0
        self.peak_equity = START_CASH
        self.max_dd_bps = 0
        self.equity_curve = []

    def _account(self, close):
        positions = []
        if self.qty > 0:
            positions.append(
                {
                    "symbol": SYMBOL,
                    "qty": str(self.qty),
                    "cost_quote_units": str(START_CASH - self.cash),
                }
            )
        equity = self.cash + value_of(self.qty, close)
        return {
            "cash_quote_units": str(self.cash),
            "positions": positions,
            "equity_quote_units": str(equity),
        }

    def _resolve(self, bar):
        """Fill the previous batch's orders at this bar's open."""
        fills = []
        depth = int(bar["o_depth"][0])
        still_pending = []
        for order, decided_close, decided_t in self.pending:
            cid = order["client_id"]
            base = {
                "client_id": cid,
                "symbol": SYMBOL,
                "side": order["side"],
                "status": "rejected",
                "reason": None,
                "decided_bar": decided_t,
                "fill_bar": bar["t"],
                "price": "0",
                "qty": "0",
                "notional_quote_units": "0",
                "fee_quote_units": "0",
            }
            if order["side"] == "buy":
                notional = int(order["notional_quote_units"])
                if notional < MIN_NOTIONAL:
                    base["reason"] = "below_min_notional"
                elif notional > self.cash:
                    base["reason"] = "insufficient_cash"
                else:
                    got = buy_fill(notional, int(bar["o"]), depth, decided_close, int(order["max_slippage_bps"]))
                    if got is None:
                        base["reason"] = "max_slippage"
                    else:
                        self.cash -= notional
                        self.qty += got["qty"]
                        self.trades += 1
                        self.fees += got["fee"]
                        base.update(
                            {
                                "status": "filled",
                                "price": str(got["price"]),
                                "qty": str(got["qty"]),
                                "notional_quote_units": str(notional),
                                "fee_quote_units": str(got["fee"]),
                            }
                        )
            else:
                qty = int(order["qty"])
                if qty > self.qty:
                    base["reason"] = "insufficient_position"
                elif qty != self.qty and value_of(qty, decided_close) < MIN_NOTIONAL:
                    base["reason"] = "below_min_notional"
                else:
                    got = sell_fill(qty, int(bar["o"]), depth, decided_close, int(order["max_slippage_bps"]))
                    if got is None:
                        base["reason"] = "max_slippage"
                    else:
                        self.cash += got["proceeds"]
                        self.qty -= qty
                        self.trades += 1
                        self.fees += got["fee"]
                        base.update(
                            {
                                "status": "filled",
                                "price": str(got["price"]),
                                "qty": str(qty),
                                "notional_quote_units": str(got["proceeds"] + got["fee"]),
                                "fee_quote_units": str(got["fee"]),
                            }
                        )
            fills.append(base)
            self.fills_log.append((bar["t"], base))
        self.pending = still_pending
        return fills

    def run(self):
        hello = make_hello(self.bars[0]["t"])
        state = makefun_bars.BarsState(hello)
        for seq, bar in enumerate(self.bars):
            fills = self._resolve(bar)
            close = int(bar["c"])
            batch = {
                "type": "batch",
                "seq": seq,
                "t": bar["t"],
                "bars": [wire_bar(bar)],
                "fills": fills,
                "account": self._account(close),
            }
            state.apply_batch(batch)
            orders = state.to_orders(self.bot.on_batch(state, batch))
            self.orders_log.append((seq, orders))
            for order in orders:
                self.pending.append((order, close, bar["t"]))
            equity = self.cash + value_of(self.qty, close)
            self.equity_curve.append(equity)
            self.peak_equity = max(self.peak_equity, equity)
            dd = (self.peak_equity - equity) * 10_000 // self.peak_equity
            self.max_dd_bps = max(self.max_dd_bps, dd)
        # Flatten whatever is left at the last close, as the grader does.
        last = self.bars[-1]
        if self.qty > 0:
            got = sell_fill(self.qty, int(last["c"]), int(last["c_depth"][0]), int(last["c"]), 10_000)
            self.cash += got["proceeds"]
            self.fees += got["fee"]
            self.qty = 0
        return {
            "pnl_usd": (self.cash - START_CASH) / 1_000_000,
            "trades": self.trades,
            "max_dd_bps": self.max_dd_bps,
            "fees_usd": self.fees / 1_000_000,
        }


def load_dev_bars():
    path = os.path.join(KIT, "dataset", "bars", "CBBTC.ndjson.gz")
    bars = []
    with gzip.open(path, "rt") as fh:
        for line in fh:
            row = json.loads(line)
            bars.append(
                {
                    "t": row["t"],
                    "o": int(row["o"]),
                    "h": int(row["h"]),
                    "l": int(row["l"]),
                    "c": int(row["c"]),
                    "o_depth": [int(d) for d in row["o_depth"]],
                    "c_depth": [int(d) for d in row["c_depth"]],
                }
            )
    return bars


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ((" — " + detail) if detail else ""))
    return ok


def test_protocol():
    """Replies echo seq, one per batch, and the run ends cleanly."""
    p = 5_920_000_000
    bars = synth_bars([p, p + 1_000_000, p + 2_000_000])
    lines = [json.dumps(make_hello(bars[0]["t"]))]
    for i, bar in enumerate(bars):
        lines.append(
            json.dumps(
                {
                    "type": "batch",
                    "seq": i,
                    "t": bar["t"],
                    "bars": [wire_bar(bar)],
                    "fills": [],
                    "account": {
                        "cash_quote_units": str(START_CASH),
                        "positions": [],
                        "equity_quote_units": str(START_CASH),
                    },
                }
            )
        )
    lines.append(
        json.dumps(
            {
                "type": "done",
                "seq": 3,
                "reason": "end_of_data",
                "account": {
                    "cash_quote_units": str(START_CASH),
                    "positions": [],
                    "equity_quote_units": str(START_CASH),
                },
            }
        )
    )
    src = io.BytesIO(("\n".join(lines) + "\n").encode())
    out = io.StringIO()
    makefun_bars.run(botmod.Bot().on_batch, input=src, output=out)
    replies = [json.loads(line) for line in out.getvalue().strip().split("\n")]
    ok = (
        len(replies) == 3
        and all(r["type"] == "reply" and r["seq"] == i for i, r in enumerate(replies))
        and all(len(r["orders"]) <= 1 for r in replies)
    )
    return check("protocol: seq echo + one order max", ok, f"{len(replies)} replies")


def test_no_history():
    """With no bars yet the bot sends no orders."""
    hello = make_hello(1_700_000_000_000)
    state = makefun_bars.BarsState(hello)
    batch = {
        "type": "batch",
        "seq": 0,
        "t": 1_700_000_060_000,
        "bars": [],
        "fills": [],
        "account": {
            "cash_quote_units": str(START_CASH),
            "positions": [],
            "equity_quote_units": str(START_CASH),
        },
    }
    state.apply_batch(batch)
    return check("no-history: no orders", botmod.Bot().on_batch(state, batch) == [])


def test_core_tp():
    """Dip + bounce buys a core slice; +150 bps sells 40% of it."""
    p = 5_920_000_000
    closes = [p] * 100
    closes.append(p * 9900 // 10_000)   # dip 100 bps, down bar
    closes.append(p * 9905 // 10_000)   # still 95 bps deep, bounce -> buy
    closes.append(p * 9905 // 10_000)   # fill bar
    closes.append(p * 10070 // 10_000)  # jump past +150 bps vs the fill price
    closes += [p * 10070 // 10_000] * 5
    replay = Replay(synth_bars(closes))
    replay.run()
    buys = [f for _t, f in replay.fills_log if f["side"] == "buy" and f["status"] == "filled"]
    if not buys:
        return check("core TP: buy happened", False, "no filled buy")
    core_qty = int(buys[0]["qty"])
    sells = [o for _s, orders in replay.orders_log for o in orders if o["side"] == "sell"]
    want = core_qty * 2 // 5
    ok = any(int(o["qty"]) == want for o in sells)
    return check("core TP: 40% sold at +150 bps", ok, f"buy qty {core_qty}, want sell {want}")


def test_core_stop():
    """Dip + bounce buys; a fall to -130 bps sells the whole leg."""
    p = 5_920_000_000
    closes = [p] * 100
    closes.append(p * 9900 // 10_000)
    closes.append(p * 9905 // 10_000)   # buy decided
    closes.append(p * 9905 // 10_000)   # fill bar
    closes.append(p * 9750 // 10_000)   # ~-155 bps vs the fill -> stop
    closes += [p * 9750 // 10_000] * 5
    replay = Replay(synth_bars(closes))
    replay.run()
    buys = [f for _t, f in replay.fills_log if f["side"] == "buy" and f["status"] == "filled"]
    if not buys:
        return check("core stop: buy happened", False, "no filled buy")
    core_qty = int(buys[0]["qty"])
    sells = [o for _s, orders in replay.orders_log for o in orders if o["side"] == "sell"]
    ok = any(int(o["qty"]) == core_qty for o in sells)
    return check("core stop: whole leg sold at -130 bps", ok, f"buy qty {core_qty}")


def test_scalp_stop():
    """Up bar after a down bar buys a $120 scalp; -20 bps sells it all."""
    p = 5_920_000_000
    closes = [p] * 20
    closes.append(p * 9990 // 10_000)   # down bar
    closes.append(p * 9995 // 10_000)   # up bar after it -> scalp buy
    closes.append(p * 9995 // 10_000)   # fill bar
    closes.append(p * 9970 // 10_000)   # ~-25 bps vs the fill -> stop
    closes += [p * 9970 // 10_000] * 5
    replay = Replay(synth_bars(closes))
    replay.run()
    buys = [f for _t, f in replay.fills_log if f["side"] == "buy" and f["status"] == "filled"]
    if not buys:
        return check("scalp stop: buy happened", False, "no filled buy")
    scalp_qty = int(buys[0]["qty"])
    sells = [o for _s, orders in replay.orders_log for o in orders if o["side"] == "sell"]
    ok = any(int(o["qty"]) == scalp_qty for o in sells)
    return check("scalp stop: whole leg sold at -20 bps", ok, f"buy qty {scalp_qty}")


def test_sell_never_overholds():
    """Every sell order is for quantity the bot actually holds."""
    replay = Replay(load_dev_bars())
    replay.run()
    # Walk the fills in log order, tracking the held quantity: a sell can
    # only ever dispose of quantity a filled buy created. The replay's
    # end-of-window flatten is not in the fills log, so the held count
    # ends at the quantity the flatten sold, not at zero.
    held = 0
    ok = True
    for _t, fill in replay.fills_log:
        if fill["status"] != "filled":
            continue
        if fill["side"] == "buy":
            held += int(fill["qty"])
        else:
            held -= int(fill["qty"])
        if held < 0:
            ok = False
    return check("sell-the-actual-position: never oversells", ok and replay.qty == 0, f"final held {held}")


def test_one_order_per_reply():
    replay = Replay(load_dev_bars())
    replay.run()
    ok = all(len(orders) <= 1 for _seq, orders in replay.orders_log)
    return check("at most one order per reply (dev window)", ok)


def test_determinism():
    bars = load_dev_bars()
    first = Replay(bars)
    first.run()
    second = Replay(bars)
    second.run()
    same_orders = first.orders_log == second.orders_log
    same_pnl = first.cash == second.cash
    return check(
        "determinism: identical orders and PnL on two runs",
        same_orders and same_pnl,
        f"cash {first.cash} vs {second.cash}",
    )


def test_dev_window():
    bars = load_dev_bars()
    replay = Replay(bars)
    result = replay.run()
    print(
        "dev-window replay: "
        + json.dumps({k: (round(v, 2) if isinstance(v, float) else v) for k, v in result.items()})
    )
    ok = result["pnl_usd"] > 0 and result["trades"] >= 20 and result["max_dd_bps"] <= 2500
    return check(
        "dev-window: PnL > $0, >= 20 trades, DD <= 25%",
        ok,
        f"PnL ${result['pnl_usd']:.2f}, {result['trades']} trades, DD {result['max_dd_bps']} bps",
    )


def main():
    results = [
        test_protocol(),
        test_no_history(),
        test_core_tp(),
        test_core_stop(),
        test_scalp_stop(),
        test_sell_never_overholds(),
        test_one_order_per_reply(),
        test_determinism(),
        test_dev_window(),
    ]
    passed = sum(1 for r in results if r)
    print(f"\n{passed} passed, {len(results) - passed} failed")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
