#!/usr/bin/env python3
"""Synthetic protocol test for main.py (agent-fun/bars-replay/v1).

Builds a hello / batch... / done stream from the protocol schema, drives the
bot as a subprocess exactly as the grader does (python3 -P -s main.py), applies
its orders at the next bar's open with a simple fill model, and checks:

  * one reply line per batch, each echoing its seq;
  * the two runs are byte-identical (determinism);
  * every order is a valid protocol order within the hello's caps;
  * a warm-up hello gets no orders on its warm-up batches;
  * the bot actually trades on the synthetic window.

Standard library only. Run: python3 test_protocol.py
"""

import json
import math
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BOT = os.path.join(HERE, "main.py")
USDC = 1_000_000
BPS = 10_000
STEP_MS = 3_600_000
FIRST_CLOSE_MS = 1_700_000_000_000 + STEP_MS
SYMBOLS = [
    {"symbol": "SOL", "mint": "So11111111111111111111111111111111111111112", "price_scale": 6, "qty_scale": 6, "base": 100.0},
    {"symbol": "JUP", "mint": "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN", "price_scale": 6, "qty_scale": 6, "base": 0.5},
    {"symbol": "BONK", "mint": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", "price_scale": 6, "qty_scale": 6, "base": 0.00002},
]
CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9-][A-Za-z0-9_-]{0,63}$")
U64_RE = re.compile(r"^(0|[1-9][0-9]{0,19})$")


def hello(warmup=None):
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "11",
        "symbols": [{"symbol": s["symbol"], "mint": s["mint"], "price_scale": s["price_scale"], "qty_scale": s["qty_scale"]} for s in SYMBOLS],
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": str(10_000 * USDC)},
        "bar_interval": "1h",
        "first_close_ms": FIRST_CLOSE_MS,
        "caps": {"max_open_positions": 4, "max_orders_per_bar": 8, "max_weight_bps": 5_000, "shorts": False, "leverage": False},
        "fees": {"fee_bps": 10, "slippage_bps": 5, "min_notional_quote_units": str(USDC)},
        "latency_bars": 1,
        **({"warmup_bars": warmup} if warmup is not None else {}),
    }


def price(symbol_index, bar_index):
    spec = SYMBOLS[symbol_index]
    wave = 1.0 + 0.06 * math.sin(bar_index / 4.0 + symbol_index) + 0.002 * bar_index
    return max(spec["base"] * wave, 1.0 / 10 ** spec["price_scale"])


def bars_at(bar_index):
    out = []
    for index, spec in enumerate(SYMBOLS):
        close = int(price(index, bar_index) * 10 ** spec["price_scale"])
        open_ = int(price(index, bar_index - 1) * 10 ** spec["price_scale"]) if bar_index > 0 else close
        high = max(open_, close) * 1001 // 1000
        low = max(1, min(open_, close) * 999 // 1000)
        depth = str(5_000_000 * USDC)
        out.append({
            "symbol": spec["symbol"], "t": FIRST_CLOSE_MS + bar_index * STEP_MS,
            "o": str(open_), "h": str(high), "l": str(low), "c": str(close), "v": None,
            "o_depth": [depth], "c_depth": [depth],
        })
    return out


def account(cash, positions, bar_index):
    out = []
    total = cash
    for symbol, (qty, cost) in positions.items():
        if qty <= 0:
            continue
        spec = next(s for s in SYMBOLS if s["symbol"] == symbol)
        price_now = int(price([s["symbol"] for s in SYMBOLS].index(symbol), bar_index) * 10 ** spec["price_scale"])
        total += qty * price_now * 10 ** 6 // 10 ** (spec["qty_scale"] + spec["price_scale"])
        out.append({"symbol": symbol, "qty": str(qty), "cost_quote_units": str(cost)})
    return {"cash_quote_units": str(cash), "positions": out, "equity_quote_units": str(total)}


def apply_orders(orders, bar_index, cash, positions):
    """Apply the previous batch's orders at this bar's open (simple fill model)."""
    fills = []
    bars = {bar["symbol"]: bar for bar in bars_at(bar_index)}
    for order in orders:
        symbol = order["symbol"]
        spec = next(s for s in SYMBOLS if s["symbol"] == symbol)
        open_price = int(bars[symbol]["o"])
        if order["side"] == "buy":
            notional = int(order["notional_quote_units"])
            qty = notional * (BPS - 10) // BPS * 10 ** (spec["qty_scale"] + spec["price_scale"]) // (open_price * 10 ** 6)
            old_qty, old_cost = positions.get(symbol, (0, 0))
            positions[symbol] = (old_qty + qty, old_cost + notional)
            fills.append({"client_id": order["client_id"], "symbol": symbol, "side": "buy", "status": "filled",
                          "reason": None, "decided_bar": FIRST_CLOSE_MS + (bar_index - 1) * STEP_MS,
                          "fill_bar": FIRST_CLOSE_MS + bar_index * STEP_MS, "price": str(open_price),
                          "qty": str(qty), "notional_quote_units": str(notional), "fee_quote_units": "0"})
        else:
            qty = int(order["qty"])
            held, cost = positions.get(symbol, (0, 0))
            qty = min(qty, held)
            if qty <= 0:
                continue
            gross = qty * open_price * 10 ** 6 // 10 ** (spec["qty_scale"] + spec["price_scale"])
            proceeds = gross * (BPS - 10) // BPS
            new_cost = cost * (held - qty) // held if held else 0
            positions[symbol] = (held - qty, new_cost)
            fills.append({"client_id": order["client_id"], "symbol": symbol, "side": "sell", "status": "filled",
                          "reason": None, "decided_bar": FIRST_CLOSE_MS + (bar_index - 1) * STEP_MS,
                          "fill_bar": FIRST_CLOSE_MS + bar_index * STEP_MS, "price": str(open_price),
                          "qty": str(qty), "notional_quote_units": str(proceeds), "fee_quote_units": str(gross - proceeds)})
    return fills


def run_bot(lines):
    data = b"".join((json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8") for message in lines)
    proc = subprocess.run([sys.executable, "-P", "-s", BOT], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    return proc.returncode, proc.stdout, proc.stderr


def drive(bars_count=40, warmup=None):
    """Run the bot against a synthetic stream, applying its orders, and return the replies."""
    proc = subprocess.Popen([sys.executable, "-P", "-s", BOT], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, bufsize=1)
    proc.stdin.write(json.dumps(hello(warmup), separators=(",", ":")) + "\n")
    proc.stdin.flush()
    cash = 10_000 * USDC
    positions = {}
    pending = []
    replies = []
    for index in range(bars_count):
        fills = apply_orders(pending, index, cash, positions) if index > 0 else []
        if index > 0:
            for fill in fills:
                if fill["side"] == "buy":
                    cash -= int(fill["notional_quote_units"])
                else:
                    cash += int(fill["notional_quote_units"])
        pending = []
        batch = {"type": "batch", "seq": index, "t": FIRST_CLOSE_MS + index * STEP_MS,
                 "bars": bars_at(index), "fills": fills, "account": account(cash, positions, index)}
        proc.stdin.write(json.dumps(batch, separators=(",", ":")) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise AssertionError("bot stopped at seq %d: %s" % (index, proc.stderr.read()))
        reply = json.loads(line)
        replies.append(reply)
        pending = reply["orders"]
    proc.stdin.write(json.dumps({"type": "done", "seq": bars_count, "reason": "end_of_data",
                                 "account": account(cash, positions, bars_count - 1)}, separators=(",", ":")) + "\n")
    proc.stdin.flush()
    proc.stdin.close()
    proc.wait(timeout=30)
    stderr = proc.stderr.read()
    if stderr.strip():
        raise AssertionError("bot wrote to stderr: %s" % stderr[:1000])
    return replies


def check_orders(replies, bars_count, warmup):
    seen = set()
    total = 0
    for index, reply in enumerate(replies):
        assert reply["type"] == "reply", reply
        assert reply["seq"] == index, (index, reply["seq"])
        orders = reply["orders"]
        assert isinstance(orders, list)
        assert len(orders) <= 8, len(orders)
        if warmup is not None and index < warmup:
            assert orders == [], ("warm-up order", index, orders)
        for order in orders:
            assert order["side"] in ("buy", "sell")
            assert order["symbol"] in {s["symbol"] for s in SYMBOLS}
            assert CLIENT_ID_RE.match(order["client_id"]), order["client_id"]
            assert order["client_id"] not in seen, order["client_id"]
            seen.add(order["client_id"])
            assert 0 <= order["max_slippage_bps"] <= 10_000
            if order["side"] == "buy":
                assert set(order) == {"side", "client_id", "symbol", "notional_quote_units", "max_slippage_bps"}
                assert U64_RE.match(order["notional_quote_units"])
                assert int(order["notional_quote_units"]) > 0
            else:
                assert set(order) == {"side", "client_id", "symbol", "qty", "max_slippage_bps"}
                assert U64_RE.match(order["qty"])
                assert int(order["qty"]) > 0
            total += 1
    return total


def main():
    first = drive(40)
    second = drive(40)
    assert first == second, "two runs differ"
    total = check_orders(first, 40, None)
    assert total > 0, "bot never traded on the synthetic window"
    warm = drive(20, warmup=5)
    check_orders(warm, 20, 5)
    # same bytes on stdout for identical input
    lines = [hello()]
    for index in range(3):
        lines.append({"type": "batch", "seq": index, "t": FIRST_CLOSE_MS + index * STEP_MS,
                      "bars": bars_at(index), "fills": [], "account": account(10_000 * USDC, {}, index)})
    lines.append({"type": "done", "seq": 3, "reason": "end_of_data", "account": account(10_000 * USDC, {}, 2)})
    code_a, out_a, _ = run_bot(lines)
    code_b, out_b, _ = run_bot(lines)
    assert code_a == 0 and code_b == 0
    assert out_a == out_b, "determinism failed"
    assert len(out_a.splitlines()) == 3, out_a
    print("synthetic protocol test passed: %d orders over 40 bars, warm-up and determinism checks ok" % total)


if __name__ == "__main__":
    main()
