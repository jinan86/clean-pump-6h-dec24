"""Clean pump.fun 6h paper bot: flow-confirmed momentum, small capped stakes.

Idea, in one paragraph: most fresh bonding curves die, and the curve fee
(~1.25% a side) plus slippage punishes churn, so this bot only buys a coin
once, only after strangers have already pushed real SOL into it, and only
while recent order flow is still one-sided. It watches every TradeEvent,
keeps a short rolling window of buy/sell volume and distinct buyers per
mint, and enters when (a) the real reserve is deep enough that the 1%-of-
reserve order cap still allows a meaningful stake, (b) net buy flow over
the window is strong with many distinct buyers and no single whale
dominating, and (c) price has risen moderately -- proof of demand, but not
yet a vertical blow-off that usually mean-reverts into the fee. Exits are
mechanical: take-profit, stop-loss, a trailing stop once a trade has run,
and time stops so a position slot is never parked in a dead coin. Stakes
are capped well below the 10 SOL paper capital and at most five positions
are open, so even a string of total losses cannot approach the 50%
drawdown guardrail; a drawdown brake shrinks stakes further if equity
slides. If coverage (distinct round-tripped coins) is behind schedule
late in the window, the flow thresholds relax in steps and stakes shrink
to the guardrail minimum, trading a little expected value for the
20-coin requirement. Everything is a pure function of the event stream:
no clock, no randomness, no network, sorted tie-breaks everywhere.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing / risk -------------------------------------------------------
MAX_STAKE = 60 * SOL // 100          # 0.60 SOL ceiling per coin (cap usually binds first)
MIN_STAKE = 15 * SOL // 1000         # 0.015 SOL: above the 0.01 round-trip floor
COVERAGE_STAKE = 15 * SOL // 1000    # 0.015 SOL late-window coverage buys
MIN_REAL_RESERVE = 15 * SOL // 10    # 1.5 SOL; cap is 1% of real reserve -> >=0.015 SOL
MAX_REAL_RESERVE = 90 * SOL          # skip near-graduation curves (thin upside)
BUY_SLIPPAGE_BPS = 900
SELL_SLIPPAGE_BPS = 2500

# --- flow window ---------------------------------------------------------
WINDOW_SLOTS = 375                   # ~2.5 minutes of slots
MIN_NET_FLOW = 12 * SOL // 10        # >=1.2 SOL net buys in window
MIN_BUYERS = 7                       # distinct buyers in window
MIN_TRADES = 12
MAX_WHALE_SHARE = 0.55               # one buyer may not dominate buy volume
MIN_PRICE_RISE = 0.04                # demand confirmed...
MAX_PRICE_RISE = 1.10                # ...but not a vertical blow-off
MIN_AGE_SLOTS = 25                   # let the first sniper burst settle
MAX_AGE_SLOTS = 20000                # stale curves rarely restart cleanly

# --- exits ---------------------------------------------------------------
TAKE_PROFIT = 0.25                   # +25% over cost: bank it, pumps fade fast
STOP_LOSS = -0.12                    # -12%: thesis dead, fees make waiting worse
TRAIL_ARM = 0.12                     # trailing stop arms after +12%...
TRAIL_DROP = 0.08                    # ...and fires 8% below the peak mark
SOFT_TIME_STOP = 1800                # ~12 min: exit unless clearly working
HARD_TIME_STOP = 4500                # ~30 min: exit regardless
SOFT_MIN_GAIN = 0.10

# --- pacing --------------------------------------------------------------
WINDOW_TOTAL_SLOTS = 54000           # 6 hours at ~400ms slots
TARGET_COINS = 26                    # buffer over the 20-coin guardrail
LATE_FRACTION = 0.55                 # relax thresholds after this point
END_FRACTION = 0.965                 # flatten / stop entering near the end


class Flow:
    """Rolling per-mint order-flow summary over the last WINDOW_SLOTS."""

    __slots__ = ("trades", "buy_vol", "sell_vol", "buyers", "prices", "first_slot")

    def __init__(self, slot):
        self.trades = deque()        # (slot, is_buy, sol_lamports, user)
        self.buy_vol = 0
        self.sell_vol = 0
        self.buyers = {}             # user -> buy lamports inside window
        self.prices = deque()        # (slot, price) sampled, for rise checks
        self.first_slot = slot

    def add(self, slot, is_buy, sol, user, price):
        self.trades.append((slot, is_buy, sol, user))
        if is_buy:
            self.buy_vol += sol
            self.buyers[user] = self.buyers.get(user, 0) + sol
        else:
            self.sell_vol += sol
        if not self.prices or slot - self.prices[-1][0] >= 40:
            self.prices.append((slot, price))
        self.prune(slot)

    def prune(self, slot):
        cutoff = slot - WINDOW_SLOTS
        while self.trades and self.trades[0][0] < cutoff:
            _, is_buy, sol, user = self.trades.popleft()
            if is_buy:
                self.buy_vol -= sol
                left = self.buyers.get(user, 0) - sol
                if left > 0:
                    self.buyers[user] = left
                else:
                    self.buyers.pop(user, None)
            else:
                self.sell_vol -= sol
        while len(self.prices) > 2 and self.prices[0][0] < cutoff:
            self.prices.popleft()

    def price_rise(self, price):
        if not self.prices or self.prices[0][1] <= 0:
            return 0.0
        return price / self.prices[0][1] - 1.0

    def whale_share(self):
        if self.buy_vol <= 0 or not self.buyers:
            return 1.0
        return max(self.buyers.values()) / self.buy_vol


class Bot:
    def __init__(self):
        self.flows = {}              # mint -> Flow
        self.attempted = set()       # mints we already ordered (one shot each)
        self.retries = {}            # mint -> rejected-buy count
        self.entered = {}            # mint -> entry slot (position seen)
        self.peak_gain = {}          # mint -> best mark gain since entry
        self.sold = set()            # mints with a filled sell (round trips)
        self.bought = set()          # mints with a filled buy >= guardrail size
        self.start_slot = None
        self.peak_equity = None
        self.pending_sell = set()

    # -- helpers -----------------------------------------------------------
    def price(self, curve):
        if curve.virtual_token_reserves <= 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def mark_value(self, state, mint, holding):
        curve = state.curves.get(mint)
        if curve is None:
            return holding.cost_lamports
        return int(holding.token_amount * self.price(curve))

    def equity(self, state):
        total = state.cash
        for mint, holding in state.positions.items():
            total += self.mark_value(state, mint, holding)
        return total

    def elapsed_fraction(self, slot):
        if self.start_slot is None:
            return 0.0
        return max(0.0, min(1.0, (slot - self.start_slot) / WINDOW_TOTAL_SLOTS))

    def coverage(self):
        return len(self.bought & self.sold) + len(self.entered)

    # -- main callback -----------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.start_slot is None:
            self.start_slot = slot
            self.peak_equity = state.cash

        # Learn from fills: which round trips completed, which buys to retry.
        for f in batch["fills"]:
            mint = f["mint"]
            if f["status"] == "filled":
                if f["side"] == "buy" and int(f["quote_lamports"]) >= SOL // 100:
                    self.bought.add(mint)
                if f["side"] == "sell":
                    self.sold.add(mint)
                    self.pending_sell.discard(mint)
            elif f["side"] == "buy" and mint not in self.bought:
                # A rejected/failed buy never opened a position: allow a
                # couple of retries, then give the coin up for good.
                self.retries[mint] = self.retries.get(mint, 0) + 1
                if self.retries[mint] <= 2:
                    self.attempted.discard(mint)
            elif f["side"] == "sell":
                self.pending_sell.discard(mint)

        # Fold this batch's trades into the flow windows.
        touched = []
        seen_touched = set()
        for e in batch["events"]:
            if e["event"] != "TradeEvent":
                continue
            mint = e["mint"]
            curve = state.curves.get(mint)
            price = self.price(curve) if curve else 0.0
            flow = self.flows.get(mint)
            if flow is None:
                flow = self.flows[mint] = Flow(e["slot"])
            flow.add(e["slot"], bool(e["is_buy"]), int(e["sol_amount"]),
                     e["user"], price)
            if mint not in seen_touched:
                seen_touched.add(mint)
                touched.append(mint)

        # Register newly visible positions (entry slot for time stops).
        for mint in state.positions:
            if mint not in self.entered:
                self.entered[mint] = slot
                self.peak_gain[mint] = 0.0
        for mint in list(self.entered):
            if mint not in state.positions and mint not in self.pending_sell:
                # Closed by us, completion, or flatten: free the slot.
                if not any(p.order["mint"] == mint for p in state.pending.values()):
                    del self.entered[mint]
                    self.peak_gain.pop(mint, None)

        equity = self.equity(state)
        if equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 0.0
        if self.peak_equity:
            drawdown = 1.0 - equity / self.peak_equity

        orders = []
        max_orders = state.hello["caps"]["max_orders_per_batch"]
        frac = self.elapsed_fraction(slot)

        # ---- exits first: freeing a slot matters more than a new entry --
        for mint in sorted(state.positions):
            if len(orders) >= max_orders or mint in self.pending_sell:
                continue
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            if curve is not None and curve.complete:
                continue  # harness closes completed curves itself
            cost = max(1, holding.cost_lamports)
            gain = self.mark_value(state, mint, holding) / cost - 1.0
            if gain > self.peak_gain.get(mint, 0.0):
                self.peak_gain[mint] = gain
            held = slot - self.entered.get(mint, slot)
            flow = self.flows.get(mint)
            flow_dead = (
                flow is not None and held > 600
                and flow.sell_vol > flow.buy_vol * 1.6
                and flow.sell_vol > SOL // 2 and gain < 0.05
            )
            should_sell = (
                gain >= TAKE_PROFIT
                or gain <= STOP_LOSS
                or (self.peak_gain.get(mint, 0.0) >= TRAIL_ARM
                    and gain <= self.peak_gain[mint] - TRAIL_DROP)
                or (held >= SOFT_TIME_STOP and gain < SOFT_MIN_GAIN)
                or held >= HARD_TIME_STOP
                or flow_dead
                or frac >= END_FRACTION
            )
            if should_sell:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                self.pending_sell.add(mint)

        # ---- entries -----------------------------------------------------
        if frac >= END_FRACTION or drawdown > 0.30:
            return orders
        slots_free = (state.hello["caps"]["max_open_positions"]
                      - state.committed_position_count())
        # A sell sent this batch frees its slot only once filled, so do
        # not count it here; the harness cap would reject the extra buy.
        if slots_free <= 0:
            return orders

        behind = self.coverage() < TARGET_COINS * max(frac, 0.15)
        late = frac >= LATE_FRACTION and self.coverage() < TARGET_COINS
        # Thresholds relax in one step when coverage is at risk; stakes
        # shrink at the same time so the relaxed buys cost little.
        min_flow = MIN_NET_FLOW // 3 if late else MIN_NET_FLOW
        min_buyers = 4 if late else MIN_BUYERS
        min_trades = 7 if late else MIN_TRADES
        stake_cap = COVERAGE_STAKE if late else MAX_STAKE
        if drawdown > 0.12:
            stake_cap //= 2
        if behind and not late:
            min_flow = MIN_NET_FLOW * 2 // 3

        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        for o in orders:
            free -= tx

        candidates = []
        for mint in touched:
            if mint in self.attempted or mint in state.positions:
                continue
            curve = state.curves.get(mint)
            flow = self.flows.get(mint)
            if curve is None or flow is None or curve.complete:
                continue
            if not (MIN_REAL_RESERVE <= curve.real_quote_reserves
                    <= MAX_REAL_RESERVE):
                continue
            created = curve.created_slot
            if created is not None:
                age = slot - created
                if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
                    continue
            flow.prune(slot)
            net = flow.buy_vol - flow.sell_vol
            if net < min_flow or flow.buy_vol <= 0:
                continue
            if flow.sell_vol > flow.buy_vol * 0.45:
                continue  # two-sided churn, not accumulation
            if len(flow.buyers) < min_buyers or len(flow.trades) < min_trades:
                continue
            if flow.whale_share() > MAX_WHALE_SHARE:
                continue
            rise = flow.price_rise(self.price(curve))
            if not (MIN_PRICE_RISE <= rise <= MAX_PRICE_RISE):
                continue
            cap = state.max_buy_lamports(mint)
            stake = min(stake_cap, cap)
            if stake < (COVERAGE_STAKE if late else MIN_STAKE):
                continue
            # Score: net flow per SOL of reserve, breadth of buyers, and a
            # preference for rises that are firm but not vertical.
            score = (net / max(1, curve.real_quote_reserves)
                     + 0.02 * len(flow.buyers)
                     - 0.25 * abs(rise - 0.30))
            candidates.append((-score, mint, stake))

        candidates.sort()  # deterministic: score desc, then mint asc
        for _, mint, stake in candidates:
            if slots_free <= 0 or len(orders) >= max_orders:
                break
            if free < stake + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": stake,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.attempted.add(mint)
            free -= stake + tx
            slots_free -= 1
        return orders


_bot = Bot()

if __name__ == "__main__":
    makefun_bot.run(_bot.on_batch)
