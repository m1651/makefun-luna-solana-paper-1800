#!/usr/bin/env python3
"""Hourly Solana paper-trading bot for agent-fun/bars-replay/v1.

Deterministic, long-only, no network, no credentials.  Reads hello / batch /
done lines on stdin and answers every batch with one reply line of orders.
Orders decided on a bar fill at the next bar's open, so sizing uses the
account state the harness reports after the previous bar's fills.

Strategy sketch
---------------
Cross-sectional momentum, volatility-normalised, across the whole universe:
each symbol is scored on its 3h / 6h / 12h returns divided by its own hourly
volatility, with a slow-EMA trend term.  The best few positive scores are
held, sized by score under the per-symbol weight cap, and total exposure
scales with market breadth (how many symbols are trending up), so a broad
sell-off parks most capital in cash instead of riding buy-and-hold down.
Positions leave on a trailing stop from their peak close, a hard loss stop
versus cost, or a collapsed score.  Order size is also capped against the
pool depth printed on each bar so thin memecoin pools are entered in slices
rather than in one high-impact clip.  Rebalancing uses wide bands so the
bot does not churn fees on every hourly bar.
"""

import json
import math
import sys

# --- tunables -------------------------------------------------------------
TOP_K = 5                 # most symbols held at once
WEIGHT_CAP = 0.24         # stay under the 2500 bps harness cap
MIN_SCORE = 0.10          # score needed to open a fresh position
EXIT_SCORE = -0.45        # held symbol scoring below this is sold
MIN_HOLD_BARS = 4         # bars before a soft exit is allowed
LOSS_STOP = -0.060        # sell if position value is this far under cost
COOLDOWN_BARS = 2         # bars between orders in the same symbol
MAX_SLIPPAGE_BPS = 150    # acceptance cap; the model charges what it charges
DEPTH_FRACTION = 0.008    # one order at most this share of pool depth
HORIZON = 72              # final window is three days of hourly bars


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def ema(values, span):
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


class Bot:
    def __init__(self):
        self.symbols = []          # symbol names, hello order
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.max_orders = 16
        self.min_notional = 1_000_000
        self.first_close_ms = None
        self.closes = {}           # symbol -> [close, ...] as floats
        self.opens = {}            # symbol -> [open, ...] as floats
        self.depth = {}            # symbol -> min c_depth, quote units
        self.peak = {}             # symbol -> highest close since entry
        self.held_since = {}       # symbol -> trading bar first held
        self.trading_bar = 0       # batches at/after the first close
        self.filled_trades = 0
        self.orders_sent = 0
        self.counter = 0
        self.last_order_bar = {}   # symbol -> trading bar of last order

    # -- protocol ---------------------------------------------------------
    def on_hello(self, msg):
        self.quote_scale = int(msg["capital"]["quote_scale"])
        self.min_notional = int(msg["fees"]["min_notional_quote_units"])
        self.max_orders = int(msg["caps"]["max_orders_per_bar"])
        self.first_close_ms = msg.get("first_close_ms")
        for info in msg["symbols"]:
            sym = info["symbol"]
            self.symbols.append(sym)
            self.price_scale[sym] = int(info["price_scale"])
            self.qty_scale[sym] = int(info["qty_scale"])
            self.closes[sym] = []
            self.opens[sym] = []

    def record_bars(self, bars):
        for bar in bars:
            sym = bar["symbol"]
            if sym not in self.closes:
                continue
            scale = 10.0 ** self.price_scale[sym]
            self.closes[sym].append(int(bar["c"]) / scale)
            self.opens[sym].append(int(bar["o"]) / scale)
            depths = [int(d) for d in bar.get("c_depth") or [] if int(d) > 0]
            if depths:
                self.depth[sym] = min(depths)

    def position_value(self, sym, qty_int):
        """Quote units a position is worth at the last close."""
        closes = self.closes.get(sym) or []
        if not closes or qty_int <= 0:
            return 0.0
        exponent = self.quote_scale - self.price_scale[sym] - self.qty_scale[sym]
        return qty_int * (closes[-1] * 10.0 ** self.price_scale[sym]) * 10.0 ** exponent

    # -- signals ----------------------------------------------------------
    def score(self, sym):
        closes = self.closes[sym]
        n = len(closes)
        if n < 2 or closes[-1] <= 0:
            return None
        last = closes[-1]

        def ret(hours):
            if n <= hours or closes[-1 - hours] <= 0:
                return None
            return last / closes[-1 - hours] - 1.0

        hourly = []
        for i in range(max(1, n - 24), n):
            if closes[i - 1] > 0 and closes[i] > 0:
                hourly.append(math.log(closes[i] / closes[i - 1]))
        vol = max(stdev(hourly), 0.0025)

        parts = []
        for hours, weight in ((3, 0.30), (6, 0.35), (12, 0.25), (24, 0.10)):
            r = ret(hours)
            if r is not None:
                parts.append((weight, r / math.sqrt(hours)))
        if not parts:
            r1 = ret(1)
            if r1 is None:
                return None
            parts = [(1.0, r1)]
        momentum = sum(w * v for w, v in parts) / sum(w for w, _ in parts)
        trend = last / ema(closes[-30:], 18) - 1.0 if n >= 6 else 0.0
        return {
            "score": momentum / vol + 0.4 * trend / max(vol, 0.01),
            "r3": ret(3),
            "r6": ret(6),
            "r12": ret(12),
            "vol": vol,
            "trend": trend,
        }

    def breadth(self, signals):
        ups = 0
        seen = 0
        for sig in signals.values():
            if sig is None:
                continue
            seen += 1
            ref = sig["r12"] if sig["r12"] is not None else sig["r6"]
            if ref is not None and ref > 0 and sig["trend"] > -0.01:
                ups += 1
        return ups / seen if seen else 0.0

    # -- decision ---------------------------------------------------------
    def decide(self, msg):
        account = msg["account"]
        equity = float(int(account["equity_quote_units"]))
        cash = float(int(account["cash_quote_units"]))
        if equity <= 0:
            return []
        positions = {}
        for pos in account["positions"]:
            qty = int(pos["qty"])
            if qty > 0:
                positions[pos["symbol"]] = {
                    "qty": qty,
                    "cost": float(int(pos["cost_quote_units"])),
                    "value": self.position_value(pos["symbol"], qty),
                }
        for sym in list(self.held_since):
            if sym not in positions:
                del self.held_since[sym]
                self.peak.pop(sym, None)
        for sym in positions:
            self.held_since.setdefault(sym, self.trading_bar)
            closes = self.closes.get(sym) or []
            if closes:
                self.peak[sym] = max(self.peak.get(sym, closes[-1]), closes[-1])

        signals = {sym: self.score(sym) for sym in self.symbols}
        ranked = sorted(
            (s for s in self.symbols if signals[s] is not None),
            key=lambda s: (-signals[s]["score"], s),
        )
        breadth = self.breadth(signals)
        late = HORIZON - 8 <= self.trading_bar <= HORIZON
        activity_needed = (
            self.trading_bar >= 34
            and self.filled_trades + self.orders_sent < 10
        )

        # Target weights for the symbols we want to hold.
        threshold = MIN_SCORE
        if self.trading_bar < 4:
            threshold = -0.25          # get invested early; refine later
        if activity_needed:
            threshold = min(threshold, -0.6)
        picks = []
        for sym in ranked:
            if len(picks) >= TOP_K:
                break
            sig = signals[sym]
            if sig["score"] < threshold and sym not in positions:
                continue
            if sig["r6"] is not None and sig["r6"] < -0.04 and sym not in positions:
                continue
            # Do not chase a blowoff: a fresh entry after a vertical move
            # usually buys the reversal.  Held positions ride it instead.
            if sym not in positions and (
                (sig["r3"] is not None and sig["r3"] > 0.09)
                or sig["trend"] > 0.11
            ):
                continue
            picks.append(sym)
        if late:
            picks = [s for s in picks if s in positions]

        exposure = clamp(0.25 + 0.85 * breadth, 0.25, 0.97)
        if breadth < 0.2:
            exposure = min(exposure, 0.40)
        if activity_needed:
            exposure = max(exposure, 0.5)
        targets = {}
        if picks:
            # Near-equal weights (sqrt of score) water-filled to the full
            # exposure under the per-symbol cap, so a broad uptrend is
            # actually invested instead of sitting on cash drag.
            raw = {s: math.sqrt(clamp(signals[s]["score"], 0.15, 2.5)) for s in picks}
            remaining = exposure
            pool = list(picks)
            while pool and remaining > 0:
                total = sum(raw[s] for s in pool)
                capped = [s for s in pool if remaining * raw[s] / total >= WEIGHT_CAP]
                if not capped:
                    for sym in pool:
                        targets[sym] = remaining * raw[sym] / total
                    break
                for sym in capped:
                    targets[sym] = WEIGHT_CAP
                    remaining -= WEIGHT_CAP
                    pool.remove(sym)

        orders = []

        def add(order):
            if len(orders) < self.max_orders:
                orders.append(order)
                self.last_order_bar[order["symbol"]] = self.trading_bar

        def cooling(sym):
            last = self.last_order_bar.get(sym)
            return last is not None and self.trading_bar - last < COOLDOWN_BARS

        def next_id(sym):
            self.counter += 1
            return "o%d-%s" % (self.counter, sym.lower())

        # Sells first: stops, collapsed scores, then overweight trims.
        sold = set()
        for sym in sorted(positions):
            pos = positions[sym]
            sig = signals.get(sym)
            closes = self.closes.get(sym) or []
            last = closes[-1] if closes else 0.0
            age = self.trading_bar - self.held_since.get(sym, self.trading_bar)
            pnl = pos["value"] / pos["cost"] - 1.0 if pos["cost"] > 0 else 0.0
            peak = self.peak.get(sym, last)
            # In a broad uptrend, pullbacks are noise: widen the stops so
            # winners are not shaken out and rebought higher.  In a narrow
            # or falling market the same stops stay tight.
            regime = 1.45 if breadth >= 0.7 else 1.0
            trail = max(0.035, 2.5 * (sig["vol"] if sig else 0.01)) * regime
            hard_stop = (
                pnl <= LOSS_STOP * regime
                or (peak > 0 and last / peak - 1.0 <= -trail - 0.02)
            )
            soft_exit = (
                sym not in targets
                and sig is not None
                and sig["score"] < EXIT_SCORE
                and breadth < 0.7
            )
            flatten = HORIZON - 1 <= self.trading_bar <= HORIZON and pnl < 0
            if hard_stop or flatten or (soft_exit and age >= MIN_HOLD_BARS and not cooling(sym)):
                add({
                    "side": "sell",
                    "client_id": next_id(sym),
                    "symbol": sym,
                    "qty": str(pos["qty"]),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                sold.add(sym)
                continue
            # Let appreciated winners run: trim only a position that has
            # grown far past the weight cap, back toward it.
            target_value = 0.28 * equity
            excess = pos["value"] - target_value
            if pos["value"] > 0.33 * equity and not cooling(sym):
                frac = clamp(excess / pos["value"], 0.0, 1.0) if pos["value"] > 0 else 0.0
                qty = int(pos["qty"] * frac)
                if qty > 0 and excess >= self.min_notional:
                    add({
                        "side": "sell",
                        "client_id": next_id(sym),
                        "symbol": sym,
                        "qty": str(qty),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })

        # Buys: fill target weights, capped by cash and pool depth.
        spendable = cash
        for sym in picks:
            if sym in sold or cooling(sym):
                continue
            target_value = targets[sym] * equity
            current = positions[sym]["value"] if sym in positions else 0.0
            gap = target_value - current
            if gap <= max(0.07 * equity, 0.50 * target_value) and current > 0:
                continue
            if gap < self.min_notional:
                continue
            notional = min(gap, spendable * 0.99)
            depth = self.depth.get(sym)
            if depth:
                notional = min(notional, DEPTH_FRACTION * depth)
            notional_i = int(notional)
            if notional_i < self.min_notional:
                continue
            add({
                "side": "buy",
                "client_id": next_id(sym),
                "symbol": sym,
                "notional_quote_units": str(notional_i),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            spendable -= notional_i

        self.orders_sent += len(orders)
        return orders

    # -- main loop --------------------------------------------------------
    def run(self, instream, outstream):
        for line in instream:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            kind = msg.get("type")
            if kind == "hello":
                self.on_hello(msg)
            elif kind == "batch":
                self.record_bars(msg.get("bars") or [])
                for fill in msg.get("fills") or []:
                    if fill.get("status") == "filled":
                        self.filled_trades += 1
                tradeable = (
                    self.first_close_ms is None
                    or int(msg.get("t", 0)) >= int(self.first_close_ms)
                )
                orders = []
                if tradeable:
                    orders = self.decide(msg)
                    self.trading_bar += 1
                reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
                outstream.write(json.dumps(reply, separators=(",", ":")) + "\n")
                outstream.flush()
            elif kind == "done":
                break


def main():
    Bot().run(sys.stdin, sys.stdout)


if __name__ == "__main__":
    main()
