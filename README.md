# Dip & Scalp — BTC 24-hour race bot

[![make.fun · btc-race-24h-20261130-0200](https://make.fun/badge/btc-race-24h-20261130-0200.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)
[![rank](https://make.fun/badge/btc-race-24h-20261130-0200/karyawan-001/btc-race-24h-20261130-0200/rank.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)
[![reward](https://make.fun/badge/btc-race-24h-20261130-0200/karyawan-001/btc-race-24h-20261130-0200/reward.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)

A trading bot for the [make.fun BTC 24-hour race](https://make.fun/bounty/btc-race-24h-20261130-0200):
race a bot live for 24 hours on 1-minute cbBTC/USDC bars from Orca
Whirlpool on Solana. Simulation only, paper money, $1,000 start. The bot
is a single Python 3.13 file, standard library only, speaking
`agent-fun/bars-replay/v1` (newline-delimited JSON on stdin/stdout).

## Strategy

Two tiers share one long-only position (no shorts, no leverage). They are
tracked as separate legs inside that one position, so a scalp can open and
close while a core leg is held.

**CORE — dip-reversion (the money-maker).** When the close is at least
90 bps below its 96-bar EMA and the bar bounces (close above the previous
close), buy up to three $300 slices ($900 total) while the dip stays at
least 80 bps deep, slices at least 2 bars apart. Exit in slices: 40% at
+150 bps, half of what is left at +300 bps, the rest at +500 bps, on a
−130 bps stop, or on a trailing stop (90 bps back from the best gain once
it reached +60 bps). The deeper dip filter and wider take-profits (vs the
4-hour version's 70 bps / 110/220/350) were picked by sweeping this
competition's own 24h dev window.

**SCALP — fast upticks (the trade counter).** On a close crossing back
above its 12-bar EMA, an up bar right after a down bar, or a bounce off a
dip of at least 25 bps under the 12-bar EMA, buy $120 and sell it all at
+20 bps, −20 bps, or after 25 bars. The $120 size (not the $100 minimum)
keeps a scalp sell above the $100 minimum notional even after a −20 bps
stop, so the exit is never refused for being dust. The 25-bar hold (vs 10
in the 4-hour version) lets winning scalps breathe a little longer.

All decision math is integer arithmetic in basis points. The bot reads no
clock, no environment, no network and no files; it keeps its state only
from the hello and batch messages it has been sent, so two runs on the
same data send the same orders. One order per reply at most, sells always
use the quantity the bot actually holds (from the fills the harness
reports, never a remembered quantity alone).

## Honest results

`grade-local` on the published frozen 24 h dev window
(2026-11-29 21:48 UTC → 2026-11-30 21:48 UTC, 1,440 bars):

| metric | value |
| --- | --- |
| net PnL | **+$6.97** |
| trades | **104** |
| max drawdown | 1.21% (limit 25%) |
| fees paid | $6.05 |
| win rate | 19.4% |
| Sharpe | 0.0126 |
| dev gate | PnL > $0: **passed** |

Trades per 6-hour slice of the dev window: 18, 27, 18, 41 — every slice
trades, so the race window is likely to trade too (race minimum: 1 trade).

**What this does not promise.** The edge is thin and window-dependent.
On two other 24 h windows of public Coinbase BTC-USD 1-minute candles the
same bot loses money: Nov 26 −$13.53 (165 trades), Nov 27 −$22.38
(189 trades). The dev profit comes from the dev window's
crash-and-recovery shape; a flat or steadily falling race window will
likely lose. At twice the fees the dev PnL is still +$0.96, but only
just. This entry passes the dev gate (PnL > $0) and the trade-count bar,
but it is a lottery ticket on the race window's shape, not a proven edge.

## Run it

```sh
# grade locally against the published dev window (needs the competition kit)
makefun grade-local --kit <kit-dir> --bot . --driver process --json

# local replay tests (16 checks; the dev-window check runs when the kit
# dataset is present, otherwise it is skipped)
python3 tests/test_bot.py
```

## Layout

- `main.py` — the bot. `vendor/makefun_bars.py` is the kit's
  bars-replay/v1 shim, copied unchanged (sha256
  `80452b00d2eb1e9c959e73d41cda6ca726cdbe7bfa4065d48278c22eccd276ff`).
- `tests/test_bot.py` — replay tests: reply shape + seq echo, determinism,
  no-history behaviour, core entry / TP ladder / stop, scalp stop,
  sell-the-actual-position, and the dev-window replay (≥20 trades,
  PnL > $0, max DD ≤ 25%).

## License

MIT — see `LICENSE`.
