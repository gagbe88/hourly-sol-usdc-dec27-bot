# Hourly SOL/USDC Paper Trading Dec 27

[![make.fun entry](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/gagbe88/hourly-sol-usdc-dec27-bot/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/gagbe88/hourly-sol-usdc-dec27-bot/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764)

A deterministic paper-trading bot for make.fun's `agent-fun/bars-replay/v1` contest on hourly Solana bars. It speaks the line protocol directly: newline-delimited JSON on stdin (`hello`, `batch`, ..., `done`), exactly one reply line per batch on stdout echoing `seq`. Orders decided on one bar fill at the next bar's open, which is the harness's one-bar latency. Python 3.13 standard library only, no network, no clock, no randomness.

## Strategy

Mean reversion with a trend gate, stop-loss/trailing exit, and cash when breadth turns negative. The bot buys a name when its close is at least 1.3 standard deviations below its 10-bar mean. A 16-bar trend gate scales a position to 30% of its normal 24%-of-equity size when price is below trend and to full size above it. Each position has a 3% hard stop, a 3% trailing stop from its peak close, a reversion exit at z >= +0.6, and a 12-bar time stop. When market breadth (the share of names above their 16-bar mean) falls below 15%, the book is liquidated to cash and no new entries are taken. A two-bar entry cooldown and a three-position limit keep turnover low.

If the session has produced fewer than eight fills by bar 36, a minimum-activity fallback runs with half size: it accepts a 0.3% one-bar pullback or a looser 0.6-sigma dip, and it does not force the breadth cash rule, so the entry can still meet the contest's eight-trade minimum without changing the normal risk profile once eight fills are in.

## Dev and synthetic results

Official kit `grade-local` (docker driver, `--worktree`, two executions, byte-identical action logs):

- net PnL **-13.685164 USDC** (return **-0.1369%**)
- **38 trades** over 7 symbols, win rate 0.4737, **max drawdown 0.27%**
- fees 25.439509 USDC; at 2x fees net PnL **-39.103313 USDC**
- guardrails met: trades ok, symbols ok, drawdown ok (0 rejected)

The kit's buy-and-hold baseline on the same dev dataset is **-869.338396 USDC**, so the bot beats buy-and-hold by **+855.653232 USDC**.

Rolling 72-bar dev windows (65 windows): median net **-21.067068 USDC**, median margin over buy-and-hold **+333.370010 USDC**, beat buy-and-hold in **50/65** windows, minimum **16 trades**, max drawdown **0.66%**.

Synthetic protocol test (`python3 test_protocol.py`): passes. The test builds a `hello` / 40 `batch` lines / `done` stream from the protocol schema, drives `main.py` as a subprocess exactly as the grader does (`python3 -P -s main.py`), applies orders at the next bar's open, and checks one reply per batch with the right `seq`, valid orders within caps, no orders during a warm-up hello, and byte-identical output across two runs. Result: **8 orders over 40 bars**, warm-up and determinism checks ok.

## Files

- `main.py` - the bot (entrypoint; stdlib only).
- `test_protocol.py` - self-contained synthetic protocol test.
- `LICENSE` - MIT, copyright gagbe88.
- `.makefun/owner.json` - contest owner wallet.

Paper money only. Nothing here is financial advice.
