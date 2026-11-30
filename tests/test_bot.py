"""Local replay tests for the BTC 24-hour race bot (main.py).

Run:  python3 tests/test_bot.py
Run with the kit dev window:  DEV_BARS=<path to CBBTC.ndjson.gz> python3 tests/test_bot.py

The replay uses the same integer fill math as the harness engine
(sim/bars/engine.ts): a buy pays the next bar's open slipped 2 bps and
moved by constant-product impact, less a 4 bps fee; a sell gets the
slipped open divided by impact, less the 4 bps fee. The dev-window test
is skipped when the kit dataset is not present; grade-local (the kit CLI)
is the authoritative dev check.

These tests prove, without the kit: reply shape + seq echo, determinism,
no-history behaviour, core entry / TP / stop paths, scalp stop path,
sell-the-actual-position, and at most one order per reply.
"""
import gzip
import importlib.util
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "vendor"))
import makefun_bars  # noqa: E402

_spec = importlib.util.spec_from_file_location("botmain", os.path.join(ROOT, "main.py"))
botmod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(botmod)

SYMBOL = "CBBTC"
CAPITAL = 1_000_000_000  # $1,000 in quote units
KIT_BARS = os.path.expanduser(
    "~/workspace/makefun-bounty/kits/btc-race/btc-race-24h-20261130-0200-kit"
    "/dataset/bars/CBBTC.ndjson.gz")

PASS = []
FAIL = []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("PASS " if ok else "FAIL ") + name + ((" -- " + str(detail)) if detail and not ok else ""))


# --- harness-shaped messages -----------------------------------------------
def hello():
    return {
        "type": "hello", "protocol": "agent-fun/bars-replay/v1", "seed": "383275912446665299",
        "symbols": [{"symbol": SYMBOL,
                     "mint": "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij",
                     "price_scale": 5, "qty_scale": 8}],
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": str(CAPITAL)},
        "caps": {"max_orders_per_bar": 16, "max_weight_bps": 10000,
                 "max_open_positions": 1},
    }


def batch(seq, close, fills=None, cash=CAPITAL, positions=None, open_=None):
    """One batch for a bar whose close is ``close`` (price units, scale 5).

    ``open_`` defaults to the close; depth is a flat $633bn pool, the dev
    window's order of magnitude, so fills are priced like the real pool.
    """
    depth = "633000000000"
    bar = {"symbol": SYMBOL, "o": str(open_ if open_ is not None else close),
           "c": str(close), "o_depth": [depth], "c_depth": [depth]}
    return {"type": "batch", "seq": seq, "t": 1795902540000 + seq * 60000,
            "bars": [bar], "fills": fills or [],
            "account": {"cash_quote_units": str(cash),
                        "equity_quote_units": str(cash),
                        "positions": positions or []}}


def run_bars(bot, closes, fills_fn=None):
    """Drive ``bot`` (a Bot instance) over synthetic closes through BarsState.

    Returns (orders_by_seq, state). Fills are simulated with the harness
    fill math; ``fills_fn`` is not needed: fills are built from the orders
    of the previous bar, exactly as the harness does.
    """
    state = makefun_bars.BarsState(hello())
    orders = []
    cash = CAPITAL
    qty = 0
    pending = None
    for i, close in enumerate(closes):
        fills = []
        if pending is not None:
            kind, amount, cid = pending
            if kind == "buy":
                q, spend, price = buy_fill(amount, close, 633_000_000_000)
                if q > 0:
                    qty += q
                    cash -= amount
                    fills.append({"client_id": cid, "side": "buy", "status": "filled",
                                  "qty": str(q), "price": str(price)})
            else:
                q = min(amount, qty)
                if q > 0:
                    proceeds, price = sell_fill(q, close, 633_000_000_000)
                    cash += proceeds
                    qty -= q
                    fills.append({"client_id": cid, "side": "sell", "status": "filled",
                                  "qty": str(q), "price": str(price)})
            pending = None
        b = batch(i, close, fills=fills, cash=cash,
                  positions=[{"symbol": SYMBOL, "qty": str(qty),
                              "cost_quote_units": "0"}] if qty else [])
        state.apply_batch(b)
        result = bot.decide(state, b)
        assert result is None or len(result) <= 1, "more than one order in a reply"
        orders.append(result or [])
        if result:
            o = result[0]
            pending = (o["side"],
                       int(o["notional_quote_units"]) if o["side"] == "buy" else int(o["qty"]),
                       o["client_id"])
    return orders, state


def buy_fill(notional, open_, depth):
    spend = notional * 9996 // 10000
    price = open_ * 10002 * (depth + spend) // (10000 * depth)
    qty = spend * 10 ** 7 // price
    return qty, spend, price


def sell_fill(qty, open_, depth):
    value = qty * open_ // 10 ** 7
    price = open_ * 9998 * depth // (10000 * (depth + value))
    gross = qty * price // 10 ** 7
    proceeds = gross * 9996 // 10000
    return proceeds, price


def flat_closes(n, price=5_900_000_000, wiggle=2_000_000):
    """n closes that wiggle a few bps around ``price`` (price scale 5)."""
    out = []
    for i in range(n):
        out.append(price + (wiggle if i % 2 else -wiggle))
    return out


# --- 1. reply shape + seq echo (through the real shim, subprocess) ----------
def test_protocol():
    closes = flat_closes(20)
    lines = [json.dumps(hello())]
    for i, c in enumerate(closes):
        lines.append(json.dumps(batch(i, c)))
    lines.append(json.dumps({"type": "done", "seq": len(closes),
                             "account": {"cash_quote_units": str(CAPITAL),
                                         "equity_quote_units": str(CAPITAL),
                                         "positions": []}}))
    proc = subprocess.run([sys.executable, os.path.join(ROOT, "main.py")],
                          input="\n".join(lines) + "\n", capture_output=True,
                          text=True, timeout=60)
    check("protocol: process exits 0", proc.returncode == 0, proc.stderr[-500:])
    replies = [json.loads(l) for l in proc.stdout.strip().splitlines()] if proc.stdout.strip() else []
    check("protocol: one reply per batch", len(replies) == len(closes), len(replies))
    ok = all(r.get("type") == "reply" and r.get("seq") == i for i, r in enumerate(replies))
    check("protocol: replies echo seq in order", ok)
    ok = True
    for r in replies:
        for o in r.get("orders", []):
            if o["side"] == "buy":
                ok = ok and set(o) == {"side", "client_id", "symbol",
                                       "notional_quote_units", "max_slippage_bps"}
            else:
                ok = ok and set(o) == {"side", "client_id", "symbol",
                                       "qty", "max_slippage_bps"}
    check("protocol: order shapes are exactly the wire keys", ok)


# --- 2. no-history behaviour -------------------------------------------------
def test_no_history():
    bot = botmod.Bot()
    orders, _ = run_bars(bot, flat_closes(12))
    check("no-history: no orders in the first 12 bars",
          all(o == [] for o in orders), [o for o in orders if o])


# --- 3. determinism ------------------------------------------------------------
def test_determinism():
    closes = flat_closes(200)
    closes[100:110] = [5_900_000_000 - i * 30_000_000 for i in range(10)]  # dip
    closes[110] = 5_900_000_000
    a, _ = run_bars(botmod.Bot(), closes)
    b, _ = run_bars(botmod.Bot(), closes)
    check("determinism: two runs send byte-identical order streams",
          json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True))


# --- 4. core entry / TP1 / stop ------------------------------------------------
def test_core_paths():
    # 100 flat bars, then a 10-bar slide to ~-200 bps, then a bounce: the
    # core should buy the dip (dip >= 90 bps under the 96-bar EMA).
    base = 5_900_000_000
    slide = [base - (i + 1) * 12_000_000 for i in range(10)]  # ~-20 bps/bar
    bounce = slide[-1] + 5_000_000
    rally = [bounce + int(bounce * bps / 10000) for bps in (60, 120, 180, 240, 300, 320, 340, 400, 460, 520)]
    closes = flat_closes(100) + slide + [bounce] + rally
    bot = botmod.Bot()
    orders, _ = run_bars(bot, closes)
    buys = [(i, o) for i, os_ in enumerate(orders) for o in os_ if o["side"] == "buy"]
    core_buys = [b for b in buys if b[1]["client_id"].startswith("c")]
    check("core: buys the deep dip on the bounce", len(core_buys) >= 1, buys)
    sells = [(i, o) for i, os_ in enumerate(orders) for o in os_ if o["side"] == "sell"]
    core_sells = [s for s in sells if s[1]["client_id"].startswith("c")]
    check("core: sells into the recovery (TP ladder)", len(core_sells) >= 1, sells)
    # Stop path: same dip, then keep falling -400 bps instead of rallying.
    crash = [bounce - int(bounce * bps / 10000) for bps in (50, 100, 150, 200, 250, 300, 350, 400)]
    closes2 = flat_closes(100) + slide + [bounce] + crash
    bot2 = botmod.Bot()
    orders2, _ = run_bars(bot2, closes2)
    sells2 = [o for os_ in orders2 for o in os_ if o["side"] == "sell"]
    core_sells2 = [o for o in sells2 if o["client_id"].startswith("c")]
    check("core: stop exits the leg when the dip keeps falling", len(core_sells2) >= 1, sells2)


# --- 5. scalp stop ---------------------------------------------------------------
def test_scalp_stop():
    # Flat, then a cross-up (scalp buy), then a sharp -40 bps drop, all in
    # one run so the buy order's fill is seen by the bot.
    closes = flat_closes(30)
    closes.append(closes[-1] + 20_000_000)   # cross up over EMA12
    top = closes[-1]
    closes += [top - int(top * bps / 10000) for bps in (10, 25, 45)]
    bot = botmod.Bot()
    orders, _ = run_bars(bot, closes)
    buys = [o for os_ in orders for o in os_ if o["side"] == "buy"]
    check("scalp: buys the cross-up", len(buys) >= 1, buys)
    sells = [o for os_ in orders for o in os_ if o["side"] == "sell"]
    check("scalp: stop sells the leg after the drop", len(sells) >= 1, sells)


# --- 6. sell the actual position -------------------------------------------------
def test_sell_actual_position():
    closes = flat_closes(100)
    base = 5_900_000_000
    for i in range(10):
        closes.append(base - (i + 1) * 12_000_000)
    closes.append(closes[-1] + 5_000_000)
    closes += [closes[-1] + int(closes[-1] * bps / 10000) for bps in (60, 120, 180, 240, 300, 400, 520)]
    bot = botmod.Bot()
    orders, state = run_bars(bot, closes)
    # Re-drive with accounting: every sell qty must be <= the qty actually held.
    cash = CAPITAL
    qty = 0
    pending = None
    ok = True
    for i, close in enumerate(closes):
        if pending is not None:
            kind, amount, cid = pending
            if kind == "buy":
                q, _, _ = buy_fill(amount, close, 633_000_000_000)
                qty += q
                cash -= amount
            else:
                if amount > qty:
                    ok = False
                q = min(amount, qty)
                proceeds, _ = sell_fill(q, close, 633_000_000_000)
                cash += proceeds
                qty -= q
            pending = None
        if orders[i]:
            o = orders[i][0]
            pending = (o["side"],
                       int(o["notional_quote_units"]) if o["side"] == "buy" else int(o["qty"]),
                       o["client_id"])
    check("sell-actual-position: no sell ever exceeds the held quantity", ok)
    check("sell-actual-position: position never goes negative", qty >= 0, qty)


# --- 7. dev-window replay (>=20 trades, PnL > 0) ------------------------------
def load_dev_bars(path):
    rows = [json.loads(l) for l in gzip.open(path, "rt")]
    return [{"t": int(r["t"]), "o": int(r["o"]), "c": int(r["c"]),
             "od": int(r["o_depth"][0]), "cd": int(r["c_depth"][0])} for r in rows]


def replay_dev(bars):
    bot = botmod.Bot()
    state = makefun_bars.BarsState(hello())
    cash = CAPITAL
    qty = 0
    trades = 0
    pending = None
    peak = cash
    maxdd = 0
    for i, b in enumerate(bars):
        fills = []
        if pending is not None:
            kind, amount, cid = pending
            if kind == "buy":
                q, spend, price = buy_fill(amount, b["o"], b["od"])
                if q > 0:
                    qty += q
                    cash -= amount
                    trades += 1
                    fills.append({"client_id": cid, "side": "buy", "status": "filled",
                                  "qty": str(q), "price": str(price)})
            else:
                q = min(amount, qty)
                if q > 0:
                    proceeds, price = sell_fill(q, b["o"], b["od"])
                    cash += proceeds
                    qty -= q
                    trades += 1
                    fills.append({"client_id": cid, "side": "sell", "status": "filled",
                                  "qty": str(q), "price": str(price)})
            pending = None
        eq = cash + (qty * b["c"] // 10 ** 7 if qty else 0)
        peak = max(peak, eq)
        maxdd = max(maxdd, (peak - eq) * 10000 // peak if peak else 0)
        if i == len(bars) - 1:
            break
        depth = str(b["cd"])
        bar = {"symbol": SYMBOL, "o": str(b["o"]), "c": str(b["c"]),
               "o_depth": [str(b["od"])], "c_depth": [depth]}
        batch_msg = {"type": "batch", "seq": i, "t": b["t"], "bars": [bar],
                     "fills": fills,
                     "account": {"cash_quote_units": str(cash),
                                 "equity_quote_units": str(eq),
                                 "positions": [{"symbol": SYMBOL, "qty": str(qty),
                                                "cost_quote_units": "0"}] if qty else []}}
        state.apply_batch(batch_msg)
        result = bot.decide(state, batch_msg)
        if result:
            o = result[0]
            pending = (o["side"],
                       int(o["notional_quote_units"]) if o["side"] == "buy" else int(o["qty"]),
                       o["client_id"])
    if qty > 0:
        proceeds, _ = sell_fill(qty, bars[-1]["c"], bars[-1]["cd"])
        cash += proceeds
    return {"pnl_usd": round((cash - CAPITAL) / 1e6, 2), "trades": trades,
            "max_dd_bps": maxdd}


def test_dev_window():
    path = os.environ.get("DEV_BARS", KIT_BARS)
    if not os.path.exists(path):
        print("SKIP dev-window replay: dataset not found at " + path)
        return
    bars = load_dev_bars(path)
    r = replay_dev(bars)
    check("dev-window: >= 20 trades", r["trades"] >= 20, r)
    check("dev-window: net PnL > $0", r["pnl_usd"] > 0, r)
    check("dev-window: max drawdown <= 25%", r["max_dd_bps"] <= 2500, r)
    print("dev-window replay: " + json.dumps(r))


if __name__ == "__main__":
    test_protocol()
    test_no_history()
    test_determinism()
    test_core_paths()
    test_scalp_stop()
    test_sell_actual_position()
    test_dev_window()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("FAILED: " + ", ".join(FAIL))
        sys.exit(1)
