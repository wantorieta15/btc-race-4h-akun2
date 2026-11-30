#!/usr/bin/env python3
"""BTC scalp race bot (4h): laddered RSI dip-buy with a trend gate.

Trades Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute bars, long
only, no leverage, starting from 1,000 USDC of paper money. Speaks
agent-fun/bars-replay/v1 (newline-delimited JSON on stdin/stdout) with
only the Python standard library. Deterministic: every decision comes
from the bars, fills and account the harness sends; no clock, no
randomness, no network, no files outside the repository.

Strategy (tuned on the kit's frozen 24h dev window, 1,440 bars):
  * Entry: RSI(14) < 52 while the close is above its 90-bar moving
    average (the trend gate: it keeps the bot out of sustained
    downtrends, where dip-buying bled money in backtests).
  * Scale-in: buy 100 USDC per bar, one order per reply, until the
    position reaches 1,000 USDC (10 legs). Each buy is 100 USDC, so the
    per-fill price impact stays near 2 bps instead of ~16 bps for a
    single 1,000 USDC order.
  * Exit: sell the position back out one 100 USDC leg per bar when the
    close is +120 bps above the average fill price, or -60 bps below
    it, or after holding 60 bars. The last leg sells everything left.
  * Max slippage 100 bps on every order.

Dev-window backtest (local replay implementing the kit's fill math,
validated to the micro-USDC against the kit grader on buy-and-hold):
net PnL +4.56 USDC (+0.46%), 156 filled trades (26.0 per 240 bars),
8 round trips, max drawdown 1.96%.
"""

import json
import os
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
SYMBOL = "CBBTC"

# Strategy parameters (see the module docstring).
RSI_N = 14
RSI_BUY = 52
MA_N = 90
TP_BPS = 120
SL_BPS = 60
MAX_HOLD = 60
LEG_QUOTE_UNITS = 100_000_000  # 100 USDC, the minimum buy notional
TARGET_LEGS = 10  # build up to 1,000 USDC
MAX_SLIPPAGE_BPS = 100

# quote units per USDC (6 decimals); price scale of CBBTC is 5, qty scale 8.
# value(qty, price) in quote units = qty * price // 10**7.
VALUE_DIV = 10 ** 7


def rsi_last(closes, n=RSI_N):
    """Wilder RSI(n) of the latest close, or None before it is defined.

    Seeded with the simple average of the first n one-bar gains/losses,
    then Wilder-smoothed. Mirrors the backtest exactly (same float
    operations in the same order, so the bot and the backtest agree).
    """
    if len(closes) <= n:
        return None
    gains = [0.0] * len(closes)
    losses = [0.0] * len(closes)
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        if d > 0:
            gains[i] = float(d)
        elif d < 0:
            losses[i] = float(-d)
    avg_gain = sum(gains[1:n + 1]) / n
    avg_loss = sum(losses[1:n + 1]) / n
    rsi = None
    for i in range(n + 1, len(closes)):
        avg_gain = (avg_gain * (n - 1) + gains[i]) / n
        avg_loss = (avg_loss * (n - 1) + losses[i]) / n
        if avg_loss == 0:
            rsi = 100.0
        else:
            rsi = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    return rsi


def ma_last(closes, n=MA_N):
    """Mean of the n closes before the latest one, or None."""
    if len(closes) <= n:
        return None
    return sum(closes[len(closes) - n - 1:len(closes) - 1]) // n


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.seq = -1
        self.closes = []
        self.cash = int(hello["capital"]["quote_units"])
        self.qty = 0
        self.mode = "flat"  # flat | building | holding | exiting
        self.legs_left = 0
        self.hold = 0
        self.avg_cost = 0  # average buy fill price (price-scale units)
        self.next_client = 1
        self.pending = None  # (client_id, side) of the order sent last batch

    def position_value(self, close):
        return self.qty * close // VALUE_DIV

    def leg_qty(self, close):
        """Quantity worth at least one 100 USDC leg at the close (round up)."""
        q = (LEG_QUOTE_UNITS * VALUE_DIV + close - 1) // close
        return q if q < self.qty else self.qty

    def buy_order(self):
        cid = "o%d" % self.next_client
        self.next_client += 1
        self.pending = (cid, "buy")
        return {"side": "buy", "client_id": cid, "symbol": SYMBOL,
                "notional_quote_units": str(LEG_QUOTE_UNITS),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_order(self, qty):
        cid = "o%d" % self.next_client
        self.next_client += 1
        self.pending = (cid, "sell")
        return {"side": "sell", "client_id": cid, "symbol": SYMBOL,
                "qty": str(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def apply_fills(self, fills):
        """Fold the previous batch's fills in (avg cost, legs, mode)."""
        if self.pending is None:
            return
        cid, side = self.pending
        self.pending = None
        for f in fills:
            if f.get("client_id") != cid:
                continue
            if f.get("status") != "filled":
                return  # rejected: retry the same step next batch
            if side == "buy":
                price = int(f["price"])
                fq = int(f["qty"])
                # self.qty is still the pre-fill quantity here
                # (apply_account runs after apply_fills).
                qty_before = self.qty
                if qty_before > 0:
                    self.avg_cost = (self.avg_cost * qty_before + price * fq) // (qty_before + fq)
                else:
                    self.avg_cost = price
                self.legs_left -= 1
                if self.legs_left <= 0 and self.mode == "building":
                    self.mode = "holding"
                    self.hold = 0
            else:
                fq = int(f["qty"])
                qty_after = self.qty - fq
                self.legs_left -= 1
                if qty_after <= 0 or self.legs_left <= 0:
                    self.mode = "flat"
                    self.avg_cost = 0
            return

    def apply_account(self, account):
        self.cash = int(account["cash_quote_units"])
        qty = 0
        for p in account.get("positions", []):
            if p.get("symbol") == SYMBOL:
                qty = int(p["qty"])
        self.qty = qty
        if qty == 0:
            self.avg_cost = 0
            if self.mode in ("holding", "exiting"):
                self.mode = "flat"

    def on_batch(self, batch):
        self.seq = batch["seq"]
        self.apply_fills(batch.get("fills", []))
        self.apply_account(batch["account"])
        bars = [b for b in batch.get("bars", []) if b.get("symbol") == SYMBOL]
        if not bars:
            return []
        bar = bars[0]
        close = int(bar["c"])
        self.closes.append(close)
        if self.seq < self.warmup_bars:
            return []  # warm-up: build history, send nothing
        if self.pending is not None:
            return []  # one order in flight at most; it resolves next batch
        if self.mode == "flat":
            rsi = rsi_last(self.closes)
            ma = ma_last(self.closes)
            if (rsi is not None and rsi < RSI_BUY and ma is not None
                    and close > ma and self.cash >= LEG_QUOTE_UNITS):
                self.mode = "building"
                self.legs_left = TARGET_LEGS
                return [self.buy_order()]
            return []
        if self.mode == "building":
            if self.legs_left <= 0:
                self.mode = "holding"
                self.hold = 0
                return []
            if self.cash >= LEG_QUOTE_UNITS:
                return [self.buy_order()]
            # Cannot fund another full 100 USDC leg: hold what was built.
            self.mode = "holding"
            self.hold = 0
            return []
        if self.mode == "holding":
            self.hold += 1
            if self.qty > 0 and self.avg_cost:
                gain = (close - self.avg_cost) * 10000 // self.avg_cost
                if gain >= TP_BPS or gain <= -SL_BPS or self.hold >= MAX_HOLD:
                    pos_val = self.position_value(close)
                    self.legs_left = pos_val // LEG_QUOTE_UNITS
                    if self.legs_left < 1:
                        self.legs_left = 1
                    self.mode = "exiting"
                    if self.legs_left <= 1:
                        return [self.sell_order(self.qty)]
                    return [self.sell_order(self.leg_qty(close))]
            return []
        if self.mode == "exiting":
            if self.qty > 0 and self.legs_left > 0:
                if self.legs_left <= 1:
                    return [self.sell_order(self.qty)]
                return [self.sell_order(self.leg_qty(close))]
            if self.qty == 0:
                self.mode = "flat"
                self.avg_cost = 0
            return []
        return []


def run():
    src = sys.stdin.buffer
    out = sys.stdout
    bot = None
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unsupported protocol: %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":"), ensure_ascii=False) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    run()
