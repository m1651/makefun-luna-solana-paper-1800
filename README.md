# Clean Hourly Solana Paper Bot

[![make.fun competition](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)
[![make.fun rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/m1651/makefun-luna-solana-paper-1800/rank.svg)](https://make.fun/leaderboard)
[![make.fun reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/m1651/makefun-luna-solana-paper-1800/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)

A deterministic, long-only paper-trading bot for the make.fun
`agent-fun/bars-replay/v1` hourly Solana benchmark. Paper money only:
no network, no credentials, no real orders. `main.py` reads the harness
`hello` / `batch` / `done` lines on stdin and answers each batch with
one reply line of orders.

## Strategy

- Every symbol is scored on its 3h / 6h / 12h / 24h returns, normalised
  by its own hourly volatility, plus a slow-EMA trend term.
- The best five positive scores are held at near-equal weights,
  water-filled to a total exposure that scales with market breadth, so
  a broad sell-off parks most capital in cash while a broad uptrend is
  fully invested under the 25% per-symbol cap.
- Fresh entries are refused after a vertical blowoff move; held
  positions ride it instead.
- Exits come from a trailing stop off the peak close, a loss stop
  versus cost, or a collapsed score. Stops widen in a broad uptrend so
  winners are not shaken out on pullbacks, and stay tight otherwise.
- Order size is capped against the pool depth printed on each bar, so
  thin pools are entered in slices. Wide rebalance bands and a
  per-symbol cooldown keep hourly churn (and fees) down.
- Late in the 72-hour window no fresh positions are opened, and a
  trade-count guard loosens entry thresholds if the bot has been too
  quiet to clear the minimum-trades guardrail.

## Run

The harness runs `main.py` with Python 3.13 and speaks the line
protocol over stdin/stdout. There are no dependencies beyond the
standard library.
