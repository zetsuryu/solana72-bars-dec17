# Tide Table — ride the beta, bail before the rip

[![make.fun](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/c/u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/zetsuryu/solana72-bars-dec17/rank.svg)](https://make.fun/c/u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/zetsuryu/solana72-bars-dec17/reward.svg)](https://make.fun/c/u-tidy-panda-57-1115-free-solana-e325f39e)

A deterministic hourly trading bot for the make.fun bounty
[Free Solana Hourly Bars Sprint: 72h Net PnL (Top 10 Paid)](https://make.fun/c/u-tidy-panda-57-1115-free-solana-e325f39e),
speaking the `agent-fun/bars-replay/v1` line protocol from a single
standard-library Python file (`main.py`).

## How it trades

The prize needs net PnL above the house buy-and-hold baseline, so the bot is
built around where that baseline is beatable:

- **Opening beta tilt.** With no history, it buys all seven assets but weights
  the high-beta memes above WETH and the SOL pair instead of equal slices.
  That costs no extra turnover and wins in any rising tape.
- **Gross timing.** Total exposure follows the median 12-hour trend and market
  breadth: fully invested when most assets trend up, roughly a quarter
  invested in a strong downtrend, with a volatility-spike haircut and an
  equity-drawdown brake on top.
- **Regime-flipping beta tilt.** Rebalances every twelve hours keep a
  near-equal book (hourly momentum ranks are mostly noise, so they only tilt
  it), leaning into beta in an up tape and into calmer names in a down tape.
- **Freefall refusal and stops.** A name crashing far harder than the median
  asset is dropped, and trailing stops with a twelve-hour cooldown cut
  positions that roll over between rebalances without drip-selling.
- **Fee discipline.** Orders fill at the next bar's open and pay fees,
  slippage and pool impact, so rotations must clear a turnover gate, small
  adjustments are ignored, and entries move at full speed while trims of
  winners move part-way.

No clock, no randomness, no network: the two sandbox runs emit byte-identical
replies. Positions are capped below the 25% weight limit, and the book trades
well past the eight-trade minimum while keeping drawdown far from 25% in
local dev-window and synthetic stress tests (trend up/down, chop, crash,
gap, volatility spike and rotation scenarios).

## License

MIT — see `LICENSE`.
