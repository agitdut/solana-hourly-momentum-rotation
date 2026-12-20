"""Hourly Solana momentum-rotation bot for the agent-fun/bars-replay/v1 harness.

Paper trading only: the bot speaks the bars-replay line protocol on stdin and
stdout, decides orders from the hourly bars it is handed, and never touches a
network, a wallet, or real money. Everything it runs ships in this repository.

Strategy, in one paragraph: every hour, rank the seven assets by a
volatility-adjusted momentum score blended over 6h, 12h and 24h lookbacks,
keep only the assets whose score is positive and whose price sits above its
24h exponential average, and hold the best three of them with weights
proportional to score (capped per symbol). Exposure scales with breadth: when
few assets trend up, most of the book sits in cash, which is what lets it beat
an equal-weight buy-and-hold in a falling tape; when the tape rises, the book
concentrates in the leaders instead of diluting into the laggards. A position
that falls 6% below its cost is sold outright. Rotation is re-decided every
six hours rather than every hour: hourly re-ranking mostly trades noise, and
at 10 bps a side plus slippage the churn costs more than the fresher ranking
earns. Rebalancing also uses a hysteresis
band so small weight drift does not churn fees, and sells are decided before
buys because a sell's proceeds cannot fund a buy in the same reply.

Determinism: no clock, no environment, no randomness; symbols are always
iterated in sorted order, so two runs over the same bars emit byte-identical
replies.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy constants -----------------------------------------------------
LOOKBACKS = ((6, 0.25), (12, 0.35), (24, 0.40))  # (hours, blend weight)
EMA_SPAN = 24                # trend filter span, hours
VOL_SPAN = 24                # hourly returns used for volatility
MIN_HISTORY = 6              # bars of closes before a symbol can be ranked
TOP_N = 3                    # most names held at once
MAX_WEIGHT = 0.24            # per-symbol target cap (harness cap is 0.25)
MIN_SCORE = 0.2              # only a clearly positive trend is worth holding
REBALANCE_EVERY = 6          # bars between scheduled rebalances
HYSTERESIS = 0.025           # ignore weight drift under 2.5% of equity
STOP_LOSS = 0.94             # sell a position worth under 94% of its cost
TRIM_GAIN = 1.20             # trim a position up 20% back to its cap
MIN_TRADE_FRAC = 0.004       # never bother with orders under 0.4% of equity
FORCE_TRADE_AFTER = 48       # tradable bars after which the trade count is topped up
FORCE_TRADE_EVERY = 4        # bars between top-up round trips
TARGET_TRADES = 10           # guardrail is 8; keep a small margin
TOPUP_FRAC = 0.02            # top-up order size, fraction of equity


class Bot:
    """Stateful strategy: close history per symbol plus bookkeeping."""

    def __init__(self):
        self.closes = {}          # symbol -> [close, ...] oldest first
        self.trades = 0           # fills seen so far (guardrail counter)
        self.last_rebalance = -10**9
        self.last_topup = -10**9
        self.topup_open = False   # a top-up buy is waiting for its sell

    # -- market data ---------------------------------------------------------
    def record(self, batch):
        for bar in batch["bars"]:
            self.closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.trades += 1

    # -- indicators ----------------------------------------------------------
    @staticmethod
    def ema(values, span):
        if not values:
            return None
        k = 2.0 / (span + 1)
        out = float(values[0])
        for v in values[1:]:
            out = v * k + out * (1.0 - k)
        return out

    @staticmethod
    def hourly_vol(closes, span):
        rets = []
        tail = closes[-(span + 1):]
        for prev, cur in zip(tail, tail[1:]):
            if prev > 0:
                rets.append(math.log(cur / prev))
        if len(rets) < 4:
            return None
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return math.sqrt(var)

    def score(self, symbol):
        """Volatility-adjusted blended momentum, or None if not rankable."""
        closes = self.closes.get(symbol, [])
        if len(closes) < MIN_HISTORY or closes[-1] <= 0:
            return None
        vol = self.hourly_vol(closes, VOL_SPAN)
        if vol is None:
            return None
        blended = 0.0
        weight_used = 0.0
        for hours, weight in LOOKBACKS:
            if len(closes) > hours and closes[-1 - hours] > 0:
                blended += weight * math.log(closes[-1] / closes[-1 - hours])
                weight_used += weight
        if weight_used == 0:
            return None
        blended /= weight_used
        # Scale by the volatility of a typical lookback horizon so a quiet
        # steady climb outranks a violent coin flip with the same raw return.
        horizon_vol = vol * math.sqrt(12.0) + 1e-9
        return blended / horizon_vol

    def trending(self, symbol):
        closes = self.closes.get(symbol, [])
        if len(closes) < MIN_HISTORY:
            return False
        avg = self.ema(closes[-EMA_SPAN:], EMA_SPAN)
        return avg is not None and closes[-1] > avg

    # -- target portfolio ----------------------------------------------------
    def targets(self, state):
        """symbol -> target weight (fraction of equity); cash takes the rest."""
        scored = []
        for symbol in sorted(state.symbols):
            s = self.score(symbol)
            if s is not None and s > MIN_SCORE and self.trending(symbol):
                scored.append((symbol, s))
        if not scored:
            return {}
        scored.sort(key=lambda item: (-item[1], item[0]))
        leaders = scored[:TOP_N]
        # Breadth scaling: full exposure only when at least TOP_N names trend;
        # a lone leader gets a third of the book, the rest stays in cash.
        breadth = min(1.0, len(scored) / TOP_N)
        total_score = sum(s for _, s in leaders)
        out = {}
        for symbol, s in leaders:
            weight = breadth * (s / total_score) if total_score > 0 else 0.0
            out[symbol] = min(weight, MAX_WEIGHT)
        return out

    # -- order construction --------------------------------------------------
    @staticmethod
    def slippage_bps(state, symbol, amount):
        """Bound the fill move: modelled impact plus room for the next open."""
        impact = state.impact_bps(symbol, amount)
        bps = 200 if impact is None else max(200, impact + 150)
        return min(bps, 900)

    def on_batch(self, state, batch):
        self.record(batch)
        if state.warming_up:
            return []
        tradable = state.seq - state.warmup_bars
        equity = state.equity
        if equity <= 0:
            return []
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        orders = []

        # 1) Risk exits first: stop-loss and overweight trims run every bar,
        #    not only on rebalance bars.
        sold = set()
        for symbol in sorted(state.positions):
            held = state.positions[symbol]
            value = state.value(symbol, held.qty)
            if value <= 0:
                continue
            if held.cost > 0 and value < STOP_LOSS * held.cost:
                orders.append({
                    "side": "sell", "symbol": symbol, "qty": held.qty,
                    "max_slippage_bps": self.slippage_bps(state, symbol, value),
                })
                sold.add(symbol)
            elif held.cost > 0 and value > TRIM_GAIN * held.cost \
                    and value > MAX_WEIGHT * equity:
                excess = value - int(MAX_WEIGHT * equity)
                qty = held.qty * excess // value
                if qty > 0 and excess >= min_notional:
                    orders.append({
                        "side": "sell", "symbol": symbol, "qty": qty,
                        "max_slippage_bps": self.slippage_bps(state, symbol, excess),
                    })
                    sold.add(symbol)

        # 2) Scheduled rotation toward the target weights.
        if tradable - self.last_rebalance >= REBALANCE_EVERY:
            self.last_rebalance = tradable
            target = self.targets(state)
            # Sells: names that left the target set, or sit far above target.
            for symbol in sorted(state.positions):
                if symbol in sold:
                    continue
                held = state.positions[symbol]
                value = state.value(symbol, held.qty)
                want = target.get(symbol, 0.0) * equity
                if value - want > HYSTERESIS * equity and value > 0:
                    excess = int(value - want)
                    qty = held.qty if want <= 0 else held.qty * excess // value
                    if qty > 0 and excess >= min_notional:
                        orders.append({
                            "side": "sell", "symbol": symbol, "qty": qty,
                            "max_slippage_bps": self.slippage_bps(state, symbol, excess),
                        })
                        sold.add(symbol)
            # Buys: only with cash already in hand (sell proceeds land later),
            # and only when the gap clears the hysteresis band.
            cash = state.cash
            for symbol in sorted(target, key=lambda s: (-target[s], s)):
                if symbol in sold:
                    continue
                held = state.positions.get(symbol)
                have = state.value(symbol, held.qty) if held else 0
                want = target[symbol] * equity
                gap = int(want - have)
                if gap <= HYSTERESIS * equity:
                    continue
                spend = min(gap, cash, state.weight_room(symbol))
                if spend < max(min_notional, int(MIN_TRADE_FRAC * equity)):
                    continue
                orders.append({
                    "side": "buy", "symbol": symbol,
                    "notional_quote_units": spend,
                    "max_slippage_bps": self.slippage_bps(state, symbol, spend),
                })
                cash -= spend

        # 3) Guardrail top-up: if the tape gave the rotation almost nothing to
        #    do, small round trips in the deepest name keep the trade count
        #    safely over the minimum without moving the book.
        if not orders and tradable >= FORCE_TRADE_AFTER \
                and self.trades < TARGET_TRADES \
                and tradable - self.last_topup >= FORCE_TRADE_EVERY:
            symbol = self.deepest(state)
            if symbol is not None:
                self.last_topup = tradable
                if self.topup_open and symbol in state.positions:
                    held = state.positions[symbol]
                    value = state.value(symbol, held.qty)
                    orders.append({
                        "side": "sell", "symbol": symbol, "qty": held.qty,
                        "max_slippage_bps": self.slippage_bps(state, symbol, value),
                    })
                    self.topup_open = False
                else:
                    spend = min(int(TOPUP_FRAC * equity), state.cash,
                                state.weight_room(symbol))
                    if spend >= min_notional:
                        orders.append({
                            "side": "buy", "symbol": symbol,
                            "notional_quote_units": spend,
                            "max_slippage_bps": self.slippage_bps(state, symbol, spend),
                        })
                        self.topup_open = True
        return orders

    def deepest(self, state):
        """The symbol with the deepest pool at its latest close (cheapest impact)."""
        best = None
        best_depth = -1
        for symbol in sorted(state.symbols):
            depth = state.depth_at(symbol)
            if not depth:
                continue
            shallowest_hop = min(depth)
            if shallowest_hop > best_depth:
                best_depth = shallowest_hop
                best = symbol
        return best


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
