#!/usr/bin/env python3
"""Scalper cbBTC/USDC untuk lomba 4 jam: beli bertahap saat RSI mereda.

Bot ini membaca bar 1 menit CBBTC, hanya long, tanpa leverage, dari
modal kertas 1.000 USDC. Ia berbicara agent-fun/bars-replay/v1 lewat
NDJSON di stdin/stdout dan hanya memakai pustaka standar Python.
Tidak ada jam dinding, tidak ada acak, tidak ada jaringan, dan tidak
ada berkas di luar repo: semua keputusan lahir dari bar, fill, dan
akun yang dikirim harness.

Gagasan dagangnya, disetel pada jendela dev beku 24 jam (1.440 bar):
  * Masuk saat RSI(14) di bawah 52 sementara close berada di atas
    rata-rata 90 bar — gerbang tren yang menahan bot dari tren turun
    berkepanjangan, tempat beli-di-dip sebelumnya merugi di backtest.
  * Masuk bertahap: satu order beli 100 USDC per bar, satu order per
    balasan, sampai posisi mencapai 1.000 USDC (10 kaki). Kaki kecil
    menjaga dampak harga per fill di sekitar 2 bps, bukan ~16 bps
    kalau 1.000 USDC dibeli sekaligus.
  * Keluar bertahap satu kaki 100 USDC per bar begitu close naik
    +120 bps dari harga beli rata-rata, atau turun -60 bps, atau
    posisi sudah ditahan 60 bar. Kaki terakhir menjual seluruh sisa.
  * Setiap order membawa batas slippage 100 bps.

Hasil jendela dev pada replay lokal (matematika fill kit, cocok
sampai micro-USDC dengan grader kit pada buy-and-hold): PnL bersih
+4,56 USDC (+0,46%), 156 trade terisi (26,0 per 240 bar), 8 round
trip, drawdown maksimum 1,96%.
"""

import json
import sys

PROTOCOL_ID = "agent-fun/bars-replay/v1"
ASSET = "CBBTC"

# Ambang strategi (lihat docstring modul di atas).
RSI_LEN = 14
RSI_ENTRY_MAX = 52
TREND_LEN = 90
TAKE_BPS = 120
STOP_BPS = 60
HOLD_LIMIT = 60
LEG_USDC_UNITS = 100_000_000  # satu kaki = 100 USDC, notional beli minimum
LEGS_TARGET = 10  # bangun posisi sampai 1.000 USDC
SLIPPAGE_CAP_BPS = 100

# 1 USDC = 1.000.000 quote units; skala harga CBBTC 5, skala qty 8.
# nilai(qty, harga) dalam quote units = qty * harga // 10**7.
QTY_PRICE_DIVISOR = 10 ** 7


def wilder_rsi(history, length=RSI_LEN):
    """RSI Wilder(length) pada close terakhir, atau None bila belum terdefinisi.

    Diawali rata-rata sederhana n perubahan naik/turun pertama, lalu
    dihaluskan ala Wilder. Urutan operasi float dipertahankan sama
    dengan backtest agar bot dan backtest selalu sepakat.
    """
    if len(history) <= length:
        return None
    ups = [0.0] * len(history)
    downs = [0.0] * len(history)
    for idx in range(1, len(history)):
        delta = history[idx] - history[idx - 1]
        if delta > 0:
            ups[idx] = float(delta)
        elif delta < 0:
            downs[idx] = float(-delta)
    mean_up = sum(ups[1:length + 1]) / length
    mean_down = sum(downs[1:length + 1]) / length
    outcome = None
    for idx in range(length + 1, len(history)):
        mean_up = (mean_up * (length - 1) + ups[idx]) / length
        mean_down = (mean_down * (length - 1) + downs[idx]) / length
        if mean_down == 0:
            outcome = 100.0
        else:
            outcome = 100.0 - 100.0 / (1.0 + mean_up / mean_down)
    return outcome


def prior_mean(history, length=TREND_LEN):
    """Rata-rata length close sebelum close terakhir, atau None."""
    if len(history) <= length:
        return None
    return sum(history[len(history) - length - 1:len(history) - 1]) // length


class Scalper:
    def __init__(self, greeting):
        self.greeting = greeting
        self.warmup = greeting.get("warmup_bars", 0)
        self.sequence = -1
        self.history = []
        self.cash_units = int(greeting["capital"]["quote_units"])
        self.holding_qty = 0
        self.phase = "flat"  # flat | building | holding | exiting
        self.legs_remaining = 0
        self.bars_held = 0
        self.entry_price = 0  # harga fill beli rata-rata (skala harga)
        self.order_counter = 1
        self.awaiting = None  # (client_id, side) order dari batch lalu

    def value_now(self, close):
        return self.holding_qty * close // QTY_PRICE_DIVISOR

    def chunk_qty(self, close):
        """Qty yang nilainya minimal satu kaki 100 USDC pada close (dibulatkan ke atas)."""
        wanted = (LEG_USDC_UNITS * QTY_PRICE_DIVISOR + close - 1) // close
        return wanted if wanted < self.holding_qty else self.holding_qty

    def place_buy(self):
        tag = "o%d" % self.order_counter
        self.order_counter += 1
        self.awaiting = (tag, "buy")
        return {"side": "buy", "client_id": tag, "symbol": ASSET,
                "notional_quote_units": str(LEG_USDC_UNITS),
                "max_slippage_bps": SLIPPAGE_CAP_BPS}

    def place_sell(self, qty):
        tag = "o%d" % self.order_counter
        self.order_counter += 1
        self.awaiting = (tag, "sell")
        return {"side": "sell", "client_id": tag, "symbol": ASSET,
                "qty": str(qty),
                "max_slippage_bps": SLIPPAGE_CAP_BPS}

    def settle_fills(self, fills):
        """Lipat fill batch sebelumnya ke dalam state (harga rata-rata, kaki, fase)."""
        if self.awaiting is None:
            return
        tag, side = self.awaiting
        self.awaiting = None
        for fill in fills:
            if fill.get("client_id") != tag:
                continue
            if fill.get("status") != "filled":
                return  # ditolak: ulangi langkah yang sama di batch berikut
            if side == "buy":
                price = int(fill["price"])
                filled_qty = int(fill["qty"])
                # self.holding_qty di sini masih qty sebelum fill
                # (sync_account baru jalan sesudah settle_fills).
                qty_before = self.holding_qty
                if qty_before > 0:
                    self.entry_price = (self.entry_price * qty_before + price * filled_qty) // (qty_before + filled_qty)
                else:
                    self.entry_price = price
                self.legs_remaining -= 1
                if self.legs_remaining <= 0 and self.phase == "building":
                    self.phase = "holding"
                    self.bars_held = 0
            else:
                filled_qty = int(fill["qty"])
                qty_after = self.holding_qty - filled_qty
                self.legs_remaining -= 1
                if qty_after <= 0 or self.legs_remaining <= 0:
                    self.phase = "flat"
                    self.entry_price = 0
            return

    def sync_account(self, account):
        self.cash_units = int(account["cash_quote_units"])
        qty = 0
        for pos in account.get("positions", []):
            if pos.get("symbol") == ASSET:
                qty = int(pos["qty"])
        self.holding_qty = qty
        if qty == 0:
            self.entry_price = 0
            if self.phase in ("holding", "exiting"):
                self.phase = "flat"

    def decide(self, batch):
        self.sequence = batch["seq"]
        self.settle_fills(batch.get("fills", []))
        self.sync_account(batch["account"])
        bars = [b for b in batch.get("bars", []) if b.get("symbol") == ASSET]
        if not bars:
            return []
        bar = bars[0]
        close = int(bar["c"])
        self.history.append(close)
        if self.sequence < self.warmup:
            return []  # pemanasan: bangun riwayat, jangan kirim apa pun
        if self.awaiting is not None:
            return []  # paling banyak satu order mengambang; selesai di batch berikut
        if self.phase == "flat":
            rsi = wilder_rsi(self.history)
            trend = prior_mean(self.history)
            if (rsi is not None and rsi < RSI_ENTRY_MAX and trend is not None
                    and close > trend and self.cash_units >= LEG_USDC_UNITS):
                self.phase = "building"
                self.legs_remaining = LEGS_TARGET
                return [self.place_buy()]
            return []
        if self.phase == "building":
            if self.legs_remaining <= 0:
                self.phase = "holding"
                self.bars_held = 0
                return []
            if self.cash_units >= LEG_USDC_UNITS:
                return [self.place_buy()]
            # Kas tak cukup untuk satu kaki penuh 100 USDC lagi: tahan yang sudah terbangun.
            self.phase = "holding"
            self.bars_held = 0
            return []
        if self.phase == "holding":
            self.bars_held += 1
            if self.holding_qty > 0 and self.entry_price:
                gain = (close - self.entry_price) * 10000 // self.entry_price
                if gain >= TAKE_BPS or gain <= -STOP_BPS or self.bars_held >= HOLD_LIMIT:
                    pos_val = self.value_now(close)
                    self.legs_remaining = pos_val // LEG_USDC_UNITS
                    if self.legs_remaining < 1:
                        self.legs_remaining = 1
                    self.phase = "exiting"
                    if self.legs_remaining <= 1:
                        return [self.place_sell(self.holding_qty)]
                    return [self.place_sell(self.chunk_qty(close))]
            return []
        if self.phase == "exiting":
            if self.holding_qty > 0 and self.legs_remaining > 0:
                if self.legs_remaining <= 1:
                    return [self.place_sell(self.holding_qty)]
                return [self.place_sell(self.chunk_qty(close))]
            if self.holding_qty == 0:
                self.phase = "flat"
                self.entry_price = 0
            return []
        return []


def serve():
    source = sys.stdin.buffer
    sink = sys.stdout
    trader = None
    while True:
        raw = source.readline()
        if not raw:
            return
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL_ID:
                raise SystemExit("unsupported protocol: %r" % (msg.get("protocol"),))
            trader = Scalper(msg)
        elif kind == "batch":
            orders = trader.decide(msg)
            sink.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                   "orders": orders},
                                  separators=(",", ":"), ensure_ascii=False) + "\n")
            sink.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    serve()
