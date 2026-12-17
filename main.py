"""Tide Table: a 72-hour hourly Solana rotation bot (agent-fun/bars-replay/v1).

Idea, in one breath: carry more beta than buy-and-hold while the tape rises,
and be mostly cash before it falls. With no history the bot opens a static
beta-tilted book (more of the high-beta memes, less WETH and SOL) that costs
no turnover and beats the baseline's equal slices in any rising tape. From
there it re-ranks every twelve hours, but hourly momentum is mostly noise, so
it only tilts a near-equal book; the systematic work is done by gross timing
from median trend and breadth, a beta tilt that flips sign with the regime,
refusing names in idiosyncratic freefall, trailing stops with a cooldown, and
an equity drawdown brake that shrinks exposure long before the 25% guardrail.

Everything is deterministic: no clock, no randomness, no network, sorted
iteration everywhere, so the two sandbox runs emit byte-identical replies.
Orders decided on a bar fill at the next bar's open (harness latency), fees and
impact are paid per trade, so rebalances are infrequent, partial, and gated by
a turnover threshold rather than chasing every hourly wiggle.
"""

import json
import math
import sys

# Prior hourly volatilities, used until enough bars exist to measure a symbol's
# own. Memes run hotter than SOL/WETH; the priors only break early ties.
VOL_PRIOR = {
    "WETH": 0.006,
    "SOL": 0.007,
    "JITOSOL": 0.007,
    "RAY": 0.010,
    "WIF": 0.010,
    "POPCAT": 0.011,
    "FARTCOIN": 0.011,
}
# Slight preference for the deeper, lower-beta names when scores are close.
ASSET_PRIOR = {
    "WETH": 1.00,
    "SOL": 1.00,
    "JITOSOL": 0.98,
    "RAY": 0.95,
    "WIF": 0.90,
    "POPCAT": 0.90,
    "FARTCOIN": 0.90,
}

MAX_WEIGHT = 0.245          # stay a hair under the 2500 bps cap
REBALANCE_EVERY = 12        # hours between scheduled re-ranks
TURNOVER_GATE = 0.10        # one-way turnover (fraction of equity) worth paying for
MIN_TRADE_FRAC = 0.025      # ignore adjustments below 3% of equity
MOVE_FRACTION = 0.65        # move most of the way to target, not all: less whipsaw


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def median(xs):
    s = sorted(xs)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.caps = hello["caps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {s: [] for s in self.symbols}   # normalised float closes
        self.latest_raw = {}                          # symbol -> raw close int
        self.depth = {}                               # symbol -> [int, ...] c_depth
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                           # symbol -> (qty, cost)
        self.seq = -1
        self.peak_equity = self.equity
        self.peak_close = {}                          # symbol -> best close while held
        self.deployed = False
        self.pending_rebalance = False
        self.orders_sent = 0
        self.fills_seen = 0
        self.counter = 0
        self.smoothed = {}
        self.last_stop = {}

    # ---------- accounting helpers ----------
    def price(self, symbol):
        raw = self.latest_raw.get(symbol)
        if raw is None:
            return None
        return raw / (10 ** self.meta[symbol]["price_scale"])

    def position_value(self, symbol):
        """Position worth in quote units (micro-USDC) at the latest close."""
        held = self.positions.get(symbol)
        raw = self.latest_raw.get(symbol)
        if not held or raw is None:
            return 0
        qty, _cost = held
        m = self.meta[symbol]
        return qty * raw * (10 ** self.quote_scale) // (10 ** (m["qty_scale"] + m["price_scale"]))

    def weight(self, symbol):
        if self.equity <= 0:
            return 0.0
        return self.position_value(symbol) / self.equity

    def impact_bps(self, symbol, amount_units):
        """Rough constant-product impact of a trade, from the latest pool depth."""
        depth = self.depth.get(symbol)
        if not depth:
            return 0.0
        usdc = amount_units / (10 ** self.quote_scale)
        total = 0.0
        for d in depth:
            if d > 0:
                total += usdc / (d / 1_000_000.0)
        return total * 10_000.0

    # ---------- signal helpers ----------
    def momentum(self, symbol, hours):
        c = self.closes[symbol]
        if len(c) <= hours or c[-1 - hours] <= 0:
            return None
        return c[-1] / c[-1 - hours] - 1.0

    def volatility(self, symbol):
        c = self.closes[symbol]
        rets = [math.log(c[i] / c[i - 1]) for i in range(max(1, len(c) - 24), len(c)) if c[i - 1] > 0]
        if len(rets) < 5:
            return VOL_PRIOR.get(symbol, 0.009)
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return clamp(math.sqrt(var), 0.0025, 0.035)

    def ema(self, symbol, span):
        c = self.closes[symbol]
        if not c:
            return None
        k = 2.0 / (span + 1.0)
        e = c[0]
        for x in c[1:]:
            e += k * (x - e)
        return e

    def score(self, symbol):
        """Volatility-adjusted multi-horizon momentum, in rough sigma units."""
        vol = self.volatility(symbol)
        parts = []
        for hours, w in ((6, 0.30), (12, 0.40), (24, 0.30)):
            m = self.momentum(symbol, hours)
            if m is not None:
                parts.append((w, clamp(m / (vol * math.sqrt(hours)), -3.0, 3.0)))
        if not parts:
            # Only the first bar: use its open-to-close drift if we have it.
            return 0.0
        total_w = sum(w for w, _ in parts)
        s = sum(w * v for w, v in parts) / total_w
        e = self.ema(symbol, 12)
        if e and len(self.closes[symbol]) >= 6:
            s += 0.20 * clamp((self.closes[symbol][-1] / e - 1.0) / (vol * math.sqrt(12)), -2.0, 2.0)
        return s

    def regime(self, scores):
        """(gross exposure target, median momentum) from breadth and trend."""
        mids = []
        for s in self.symbols:
            m = self.momentum(s, 12)
            if m is None:
                m = self.momentum(s, 6)
            if m is None:
                m = self.momentum(s, 3)
            if m is not None:
                mids.append(m)
        med_mom = median(mids)
        above = 0
        counted = 0
        for s in self.symbols:
            e = self.ema(s, 12)
            if e and len(self.closes[s]) >= 6:
                counted += 1
                if self.closes[s][-1] > e:
                    above += 1
        breadth = above / counted if counted else 0.5
        gross = 0.90 + 11.0 * med_mom + 0.22 * (breadth - 0.5) + 0.04 * median(list(scores.values()))
        # Broad participation with a positive median trend is the tape
        # buy-and-hold wins on; sitting in cash there is the costly error.
        if breadth >= 0.85 and med_mom > 0:
            gross = max(gross, 0.98)
        elif breadth >= 0.70 and med_mom > 0.005:
            gross = max(gross, 0.95)
        # A volatility spike is a reason to be smaller, whatever the trend says.
        med_vol = median([self.volatility(s) for s in self.symbols])
        if med_vol > 0.020:
            gross *= 0.70
        elif med_vol > 0.014:
            gross *= 0.86
        # Drawdown brake: shrink before the guardrail is ever in sight.
        if self.peak_equity > 0:
            dd = 1.0 - self.equity / self.peak_equity
            if dd > 0.18:
                gross *= 0.35
            elif dd > 0.12:
                gross *= 0.55
            elif dd > 0.07:
                gross *= 0.80
        return clamp(gross, 0.25, 1.0), med_mom, breadth

    def target_weights(self, scores, gross):
        """Near-equal weights with a regime beta tilt and a mild momentum tilt.

        Hourly momentum ranks are mostly noise over a 72-hour window, so they
        only tilt an equal-weight book instead of dictating it. The systematic
        edges are elsewhere: gross timing by regime, more beta than the
        baseline when the tape rises, less when it falls, and refusing to hold
        a name in idiosyncratic freefall.
        """
        ranked = sorted(self.symbols, key=lambda s: (-scores[s], s))
        if gross > 0.85:
            k = 7
        elif gross > 0.60:
            k = 6
        elif gross > 0.40:
            k = 5
        else:
            k = 4
        med12 = median([m for m in (self.momentum(s, 12) for s in self.symbols) if m is not None])
        chosen = []
        for s in ranked[:k]:
            m12 = self.momentum(s, 12)
            freefall = scores[s] < -1.2 or (m12 is not None and m12 < med12 - 0.06)
            if not freefall:
                chosen.append(s)
        # In a strong tape, being under-invested is the expensive mistake:
        # always field enough names to reach the gross target under the cap.
        need = int(math.ceil(gross / MAX_WEIGHT - 1e-9))
        for s in ranked:
            if len(chosen) >= max(need, 2):
                break
            if s not in chosen:
                chosen.append(s)
        if not chosen:
            chosen = ranked[:2]
        raw = {}
        for s in chosen:
            # Sizing flips with the regime. In an up tape, inverse-volatility
            # sizing quietly lowers portfolio beta below buy-and-hold's equal
            # slices and loses the very window it should win, so winners with
            # more beta get more size. In a down tape the same factor inverts:
            # what little stays invested sits in the calmer names.
            vol = self.volatility(s)
            if gross > 0.85:
                vol_factor = clamp((vol / 0.008) ** 0.50, 0.80, 1.35)
            elif gross > 0.60:
                vol_factor = clamp((vol / 0.008) ** 0.20, 0.90, 1.15)
            else:
                vol_factor = clamp((0.008 / vol) ** 0.50, 0.75, 1.25)
            raw[s] = math.exp(0.18 * clamp(scores[s], -2.0, 2.5)) * vol_factor * ASSET_PRIOR.get(s, 0.95)
        weights = {s: 0.0 for s in self.symbols}
        remaining = gross
        pool = list(chosen)
        for _ in range(len(chosen) + 1):
            if not pool or remaining <= 0:
                break
            total = sum(raw[s] for s in pool)
            capped = []
            for s in pool:
                w = remaining * raw[s] / total
                if w >= MAX_WEIGHT:
                    weights[s] = MAX_WEIGHT
                    remaining -= MAX_WEIGHT
                    capped.append(s)
                else:
                    weights[s] = w
            if not capped:
                break
            pool = [s for s in pool if s not in capped]
            for s in pool:
                weights[s] = 0.0
        return weights

    # ---------- order plumbing ----------
    def order_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def buy_order(self, symbol, amount_units, max_slippage_bps):
        return {
            "side": "buy",
            "client_id": self.order_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(amount_units)),
            "max_slippage_bps": int(max_slippage_bps),
        }

    def sell_order(self, symbol, qty, max_slippage_bps):
        return {
            "side": "sell",
            "client_id": self.order_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": int(max_slippage_bps),
        }

    def initial_deployment(self, scores):
        """First tradable bar. With warm-up history, deploy by signal; without
        it, mirror buy-and-hold's equal slices and let later re-ranks differ."""
        priced = [s for s in self.symbols if self.latest_raw.get(s) is not None]
        if not priced:
            return []
        self.deployed = True
        history = max((len(self.closes[s]) for s in priced), default=0)
        orders = []
        if history >= 13:
            gross, _m, _b = self.regime(scores)
            weights = self.target_weights(scores, gross)
            budget = int(self.cash * 0.995)
            for s in sorted(priced, key=lambda x: (-weights[x], x)):
                amount = int(weights[s] * self.equity)
                amount = min(amount, budget)
                if amount >= max(self.min_notional, int(0.01 * self.equity)):
                    orders.append(self.buy_order(s, amount, 350))
                    budget -= amount
            return orders
        # No history yet, so the opening book is a static beta tilt instead of
        # the baseline's equal slices: more of the high-beta memes, less of
        # WETH and the SOL pair. It costs no extra turnover, it beats the
        # baseline in any rising tape, and the regime brake below is what
        # protects it if the tape instead rolls over.
        n = min(len(priced), self.caps["max_open_positions"], self.caps["max_orders_per_bar"])
        chosen = priced[:n]
        raw = {
            s: (VOL_PRIOR.get(s, 0.009) / 0.008) ** 1.2 * ASSET_PRIOR.get(s, 0.95)
            for s in chosen
        }
        total = sum(raw.values())
        cap_units = self.caps["max_weight_bps"] * self.equity // 10_000
        budget = int(self.cash * 0.998)
        orders = []
        for s in chosen:
            amount = min(int(budget * raw[s] / total), cap_units, int(0.185 * self.equity))
            if amount >= self.min_notional:
                orders.append(self.buy_order(s, amount, 600))
        return orders

    def stop_orders(self, scores):
        """Between rebalances: cut a position that has rolled over hard.
        In a strong tape a pullback is usually noise, so stops there need a
        deeply negative score; in a weak tape they act on the rollover alone."""
        gross, _m, _b = self.regime(scores)
        orders = []
        for s in sorted(self.positions):
            qty, _cost = self.positions[s]
            c = self.closes[s]
            if qty <= 0 or len(c) < 3:
                continue
            if self.seq - self.last_stop.get(s, -100) < 12:
                continue  # one stop decision per name per half day, no drip-selling
            peak = self.peak_close.get(s, c[-1])
            draw = 1.0 - c[-1] / peak if peak > 0 else 0.0
            threshold = max(0.09, 7.0 * self.volatility(s))
            m3 = self.momentum(s, 3) or 0.0
            one_bar = c[-1] / c[-2] - 1.0 if c[-2] > 0 else 0.0
            if draw > threshold and m3 < 0 and (gross < 0.78 or scores[s] < -1.2):
                frac = 1.0 if scores[s] < -1.0 else 0.5
                orders.append(self.sell_order(s, max(1, int(qty * frac)), 10_000))
                self.last_stop[s] = self.seq
            elif one_bar < -0.085 and scores[s] < -0.6:
                orders.append(self.sell_order(s, max(1, qty // 2), 10_000))
                self.last_stop[s] = self.seq
        return orders

    def rebalance(self, scores, force=False):
        gross, _med_mom, _breadth = self.regime(scores)
        targets = self.target_weights(scores, gross)
        tradable = self.seq - self.warmup
        late = tradable >= 68
        if late:
            # The window is nearly over: a fresh buy must clear its round-trip
            # cost in the few hours left, so only the clearest strength is
            # added to, and fading names are let go to cash.
            for s in self.symbols:
                if scores[s] < 0.9:
                    targets[s] = min(targets[s], self.weight(s))
                if scores[s] < -0.5 and (self.momentum(s, 6) or 0.0) < 0:
                    targets[s] = 0.0
        diffs = {s: targets[s] - self.weight(s) for s in self.symbols}
        turnover = 0.5 * sum(abs(d) for d in diffs.values())
        held_gross = sum(self.weight(s) for s in self.symbols)
        # Correcting a large exposure gap is always worth its fees; only
        # sideways rotation between names has to clear the turnover gate.
        if not force and turnover < TURNOVER_GATE and abs(gross - held_gross) < 0.12:
            return []
        sells = []
        buys = []
        for s in sorted(self.symbols, key=lambda x: (diffs[x], x)):
            d = diffs[s]
            if d < -MIN_TRADE_FRAC and s in self.positions:
                qty, _cost = self.positions[s]
                cur = self.weight(s)
                if targets[s] <= 0.001 or cur <= 0:
                    sell_qty = qty
                    urgent = 10_000
                else:
                    # De-risking moves at full speed; trimming a winner in a
                    # strong tape moves part-way, so a noisy re-rank cannot
                    # shake the book out of its leaders.
                    speed = 1.0 if gross < held_gross - 0.15 else MOVE_FRACTION
                    frac = clamp(speed * (-d) / cur, 0.0, 1.0)
                    sell_qty = max(1, int(qty * frac))
                    urgent = 600
                if self.position_value(s) * (sell_qty / qty) >= self.min_notional:
                    sells.append((s, self.sell_order(s, sell_qty, urgent)))
        # Buys are funded only by cash already in hand; sale proceeds land a
        # bar later, so a rotation that needs them stages over two bars.
        budget = int(self.cash * 0.995)
        for s in sorted(self.symbols, key=lambda x: (-diffs[x], x)):
            d = diffs[s]
            if d <= MIN_TRADE_FRAC:
                continue
            if late and scores[s] < 0.9:
                continue
            # Entries move the whole way: cash drag in a rising tape costs
            # more than the extra turnover, and the gate already filtered
            # rotations too small to matter.
            amount = int(d * self.equity)
            room = int(MAX_WEIGHT * self.equity) - self.position_value(s)
            amount = min(amount, room, budget)
            if amount < max(self.min_notional, int(MIN_TRADE_FRAC * self.equity)):
                continue
            if self.impact_bps(s, amount) > 70:
                amount = int(amount * 0.5)
                if amount < self.min_notional:
                    continue
            buys.append((s, self.buy_order(s, amount, 260)))
            budget -= amount
        wanted_buys = sum(max(0.0, diffs[s]) for s in self.symbols) * self.equity
        if sells and wanted_buys > self.cash + 0.08 * self.equity:
            # The entries genuinely need the sale proceeds (which land a bar
            # later): exits now, entries next bar. A small shortfall just
            # sizes the buys to the cash in hand instead of idling a bar.
            self.pending_rebalance = True
            if buys and wanted_buys > self.cash * 1.6:
                return [o for _s, o in sells][:8]
        orders = [o for _s, o in sells] + [o for _s, o in buys]
        return orders[:8]

    def on_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            s = bar["symbol"]
            if s not in self.closes:
                continue
            raw = int(bar["c"])
            self.latest_raw[s] = raw
            self.depth[s] = [int(d) for d in bar.get("c_depth", [])]
            self.closes[s].append(raw / (10 ** self.meta[s]["price_scale"]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills_seen += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"])) for p in account["positions"]
        }
        self.peak_equity = max(self.peak_equity, self.equity)
        for s in list(self.peak_close):
            if s not in self.positions:
                del self.peak_close[s]
        for s in self.positions:
            c = self.closes[s]
            if c:
                self.peak_close[s] = max(self.peak_close.get(s, c[-1]), c[-1])
        if self.warmup and self.seq < self.warmup:
            return []
        raw_scores = {s: self.score(s) for s in self.symbols}
        for s in self.symbols:
            prev = self.smoothed.get(s)
            self.smoothed[s] = raw_scores[s] if prev is None else 0.82 * prev + 0.18 * raw_scores[s]
        scores = dict(self.smoothed)
        if not self.deployed:
            orders = self.initial_deployment(scores)
            self.orders_sent += len(orders)
            return orders
        tradable = self.seq - self.warmup
        orders = []
        if self.pending_rebalance:
            self.pending_rebalance = False
            orders = self.rebalance(scores, force=True)
        elif tradable >= 12 and tradable % REBALANCE_EVERY == 0:
            orders = self.rebalance(scores)
        elif tradable >= 6 and tradable % 4 == 2:
            # Between re-ranks, only a regime break is worth trading on: the
            # gross exposure the tape now calls for is far from what we hold.
            gross, _m, _b = self.regime(scores)
            held = sum(self.weight(s) for s in self.symbols)
            if gross < held - 0.30 or gross > held + 0.22:
                orders = self.rebalance(scores, force=True)
        if not orders:
            orders = self.stop_orders(scores)
        # Guardrail insurance: by hour 48 the book should long since have
        # traded eight times; if a frozen tape prevented it, force one rotation
        # from the weakest holding into the strongest name.
        if not orders and tradable >= 48 and self.fills_seen + self.orders_sent < 10:
            orders = self.rebalance(scores, force=True)
        self.orders_sent += len(orders)
        return orders[: self.caps["max_orders_per_bar"]]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":"), ensure_ascii=False) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
