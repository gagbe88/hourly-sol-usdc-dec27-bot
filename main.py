#!/usr/bin/env python3
"""Hourly SOL/USDC Paper Trading Dec 27 - mean-reversion bot.

Speaks make.fun's agent-fun/bars-replay/v1 line protocol directly: newline
delimited JSON on stdin (hello, batch..., done) and exactly one reply line per
batch on stdout, echoing the batch's seq.

Strategy: buy short-term dips (close at least 1.3 standard deviations below its
10-bar mean) with a trend gate that halves size below the 16-bar trend and with
a hard stop, a trailing stop and a time exit. When market breadth (the share of
names above their 16-bar mean) turns negative the book is liquidated to cash.
If the session has produced fewer than eight fills by bar 36, a tighter
fallback entry (a 0.3% one-bar pullback or a 0.6 sigma dip) with half size is
allowed so the entry still meets the contest's eight-trade minimum.

Standard library only, deterministic, no network, no clock, no randomness.
"""

import json
import math
import sys

BPS = 10_000
MAX_SLIPPAGE_BPS = 10_000

# Strategy parameters. Windows are in hourly bars.
MEAN_BARS = 10           # mean and standard deviation for the z-score
TREND_BARS = 16          # trend gate moving average
BREADTH_BARS = 16        # moving average for market breadth
VOL_BARS = 12            # realised-volatility window (validity check only)
Z_ENTRY = -1.3           # oversold threshold
Z_EXIT = 0.6             # reverted threshold
STOP_LOSS = 0.03         # hard stop from the average cost
TRAILING_STOP = 0.03     # trailing stop from the position's peak close
MAX_HOLD = 12            # hours before a time exit
TOP_N = 3                # concurrent positions
WEIGHT = 0.24            # per-position weight (the harness allows 25%)
BREADTH_MIN = 0.15       # below this share of names above trend, hold cash
TREND_SIZE = 0.30        # size multiplier below the trend
ENTRY_COOLDOWN = 2       # bars between entry batches

# Minimum-activity fallback.
RELAX_AFTER = 36         # bar after which the fallback may run
RELAX_TRADES = 8         # only while the session has fewer fills than this
RELAX_Z = -0.6           # looser oversold threshold
RELAX_DROP = 0.003       # or a one-bar pullback of this size
RELAX_SIZE = 0.50        # fallback positions are half size


class MeanReversionBot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.spec = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.history = {symbol: [] for symbol in self.symbols}
        self.entry_price = {}
        self.peak = {}
        self.held_bars = {}
        self.last_entry = -10 ** 9
        self.filled = 0
        self.client_seq = 0

    # -- units -------------------------------------------------------------
    def order_id(self):
        self.client_seq += 1
        return "r%d" % self.client_seq

    # -- indicators --------------------------------------------------------
    def sma(self, symbol, bars):
        history = self.history[symbol]
        if len(history) < bars:
            return None
        return sum(history[-bars:]) / bars

    def zscore(self, symbol):
        history = self.history[symbol]
        if len(history) < MEAN_BARS:
            return None
        window = history[-MEAN_BARS:]
        mean = sum(window) / MEAN_BARS
        variance = sum((value - mean) ** 2 for value in window) / (MEAN_BARS - 1)
        if variance <= 0.0:
            return None
        return (history[-1] - mean) / math.sqrt(variance)

    def volatility(self, symbol):
        history = self.history[symbol]
        if len(history) < VOL_BARS + 1:
            return None
        returns = [history[i] / history[i - 1] - 1.0 for i in range(len(history) - VOL_BARS, len(history))]
        mean = sum(returns) / len(returns)
        variance = sum((r - mean) ** 2 for r in returns) / max(1, len(returns) - 1)
        return math.sqrt(variance) if variance > 0.0 else None

    def breadth(self, closes):
        above = 0
        counted = 0
        for symbol in self.symbols:
            average = self.sma(symbol, BREADTH_BARS)
            if average is None:
                continue
            counted += 1
            if closes[symbol] > average:
                above += 1
        return above / counted if counted else 1.0

    # -- orders ------------------------------------------------------------
    def buy(self, symbol, amount):
        return {
            "side": "buy",
            "client_id": self.order_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(amount)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def sell(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self.order_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def on_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.history:
                self.history[symbol].append(int(bar["c"]))
        seq = int(batch["seq"])
        if seq < self.warmup:
            return []

        closes = {bar["symbol"]: int(bar["c"]) for bar in batch["bars"]}
        for symbol in self.symbols:
            if symbol not in closes and self.history[symbol]:
                closes[symbol] = self.history[symbol][-1]
        account = batch["account"]
        positions = {p["symbol"]: int(p["qty"]) for p in account["positions"] if int(p["qty"]) > 0}
        self.filled += sum(
            1 for fill in batch["fills"]
            if fill.get("status") == "filled" and not str(fill.get("client_id", "")).startswith("_")
        )
        relaxed = self.filled < RELAX_TRADES and seq >= RELAX_AFTER

        # Exits: hard stop, trailing stop, reverted z-score, time stop.
        orders = []
        for symbol, qty in positions.items():
            if qty <= 0:
                continue
            price = closes[symbol]
            self.held_bars[symbol] = self.held_bars.get(symbol, 0) + 1
            self.peak[symbol] = max(self.peak.get(symbol, price), price)
            entry = self.entry_price.get(symbol, price)
            z = self.zscore(symbol)
            exit_now = False
            if price <= entry * (1.0 - STOP_LOSS):
                exit_now = True
            elif price <= self.peak[symbol] * (1.0 - TRAILING_STOP):
                exit_now = True
            elif z is not None and z >= Z_EXIT:
                exit_now = True
            elif self.held_bars[symbol] >= MAX_HOLD:
                exit_now = True
            if exit_now:
                orders.append(self.sell(symbol, qty))
                self.entry_price.pop(symbol, None)
                self.peak.pop(symbol, None)
                self.held_bars.pop(symbol, None)

        breadth = self.breadth(closes)
        held = {symbol for symbol, qty in positions.items() if qty > 0}
        selling = {order["symbol"] for order in orders}

        # Cash when breadth is negative (unless the activity fallback is on).
        if breadth < BREADTH_MIN and not relaxed:
            for symbol, qty in positions.items():
                if qty > 0 and symbol not in selling:
                    orders.append(self.sell(symbol, qty))
                    self.entry_price.pop(symbol, None)
                    self.peak.pop(symbol, None)
                    self.held_bars.pop(symbol, None)
            return orders[:self.max_orders]

        if len(held) - len(selling) >= TOP_N:
            return orders[:self.max_orders]
        if seq - self.last_entry < ENTRY_COOLDOWN:
            return orders[:self.max_orders]

        candidates = []
        for symbol in self.symbols:
            if symbol in held or symbol in selling:
                continue
            history = self.history[symbol]
            if len(history) < max(MEAN_BARS, TREND_BARS) + 1:
                continue
            average = self.sma(symbol, TREND_BARS)
            z = self.zscore(symbol)
            vol = self.volatility(symbol)
            if average is None or z is None or vol is None:
                continue
            entry_z = RELAX_Z if relaxed else Z_ENTRY
            drop = closes[symbol] / history[-2] - 1.0 if len(history) >= 2 else 0.0
            if z <= entry_z or (relaxed and drop <= -RELAX_DROP):
                size = 1.0 if closes[symbol] > average else TREND_SIZE
                if relaxed:
                    size *= RELAX_SIZE
                candidates.append((min(z, 0.0), vol, symbol, size))
        candidates.sort()

        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        slots = TOP_N - (len(held) - len(selling))
        bought = 0
        for _z, _vol, symbol, size in candidates[:max(0, slots)]:
            amount = int(min(WEIGHT * equity * size, cash))
            if amount >= self.min_notional:
                orders.append(self.buy(symbol, amount))
                cash -= amount
                bought += 1
                self.entry_price[symbol] = closes[symbol]
                self.peak[symbol] = closes[symbol]
                self.held_bars[symbol] = 0
        if bought:
            self.last_entry = seq
        return orders[:self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        message = json.loads(line.decode("utf-8"))
        kind = message.get("type")
        if kind == "hello":
            bot = MeanReversionBot(message)
        elif kind == "batch":
            orders = bot.on_batch(message) if bot is not None else []
            reply = {"type": "reply", "seq": message["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
