# Meridian Options Desk — predicted-options-all-week-01

A conservative live options market-making bot for [predicted.gg](https://predicted.gg)
paper markets, entered in the make.fun competition
[`predicted-options-all-week-01`](https://make.fun/competitions/predicted-options-all-week-01).

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/fanfanintelligence/options-week-01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/fanfanintelligence/options-week-01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

## Strategy (Tick-Span Harvest)

`MPPM(gamma=10)` over five NYSE sessions rewards steady, low-variance round
trips and punishes swings, so the bot harvests small maker spans instead of
directional beta. Per contract in a two-per-underlying universe
(BTC_USDC / ETH_USDC Deribit options around the clock; AAPL / SPY listed
calls in the regular session only):

1. Read the public feed mid (Deribit ticker live; Yahoo delayed chain for US).
2. Rest a limit BUY ~2 price-ticks under the mid, floored at the feed bid —
   never chase above the ask.
3. When it fills, rest a limit SELL `entry + max(3 ticks, 0.8% of mid)`,
   clamped inside the book, so each round trip banks at least the span.
4. Withdraw and reprice any resting quote after 9 minutes or a 1.2% mid
   drift; never carry a listed option into expiry mid-race (US universe is
   expiry `>= 2027-01-12`, crypto `>= 2027-01-06`).

Risk rails: notional per leg ≤ 1% of equity, well under the venue's 25%
order cap; a realised-day −1.5% kill switch halts new entries; orders are
`time_in_force=day` and the loop re-arms them; the bot stops placing orders
at 2027-01-04T21:20Z, ten minutes ahead of the final order cutoff. The
venue's own `in_session` flag from `GET /v1/account` gates every US listed
placement, and only `asset_class: "option"` orders are ever sent, so
`out_of_class_fills` stays 0.

Every race order carries `client_order_id = mf1.<commit8>.<n>` with a
persisted monotonic counter. The far-below-touch `BTC-USD` bind order
(`mf1:<base32>` nonce, 24/7, never fills) is placed once at intake and the
bot never lists or cancels it.

## Layout

- `main.py` — sandbox entrypoint (Python 3.13): copies `PREDICTED.json` to
  `/output/PREDICTED.json` and sanity-checks it against the scorer caps.
- `bot/live_bot.py` — the live bot (Python 3 stdlib only; runs off-box with
  `CT_API_KEY` + `RACE_COMMIT8`; state lives outside the repo).
- `PREDICTED.json` — bind-by-receipt file (handle, resting bind order,
  signed predicted.gg receipt).
- `.makefun/owner.json` — claim file naming the entrant wallet.

## Run live

```bash
CT_API_KEY=*** RACE_COMMIT8=<sha8> python3 bot/live_bot.py
```
