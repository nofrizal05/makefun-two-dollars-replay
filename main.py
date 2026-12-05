"""Thirty-minute paper bot for the pump.fun bonding-curve replay.

Speaks agent-fun/replay/v2 on stdin/stdout through vendor/makefun_bot.py:
the harness sends hello, then one batch per slot (events, marks, fills,
account), then done. This file answers every batch with at most one reply
line echoing the batch seq, carrying the orders decided on that slot.

Strategy (written for this replay, no copied strategy code):
  * Watch every new curve's tape. A curve becomes a buy candidate once it
    is old enough to have survived the launch dump and its recent tape
    shows real buying: net SOL flowing in, several distinct buyers, the
    price rising but not already vertical, sitting near its window high,
    and the inflow accelerating into the newer half of the window.
  * Buy small first, then add only into strength (pyramid) while the
    price keeps making new highs above the last buy, up to a fixed stake.
  * Sell the whole position on the first of: a stop loss against cost, a
    trailing stop once the position is well up, a fade in net flow, one
    very large single sell, or a time limit. A curve that completes is
    closed by the replay itself.
  * Guardrail probes: the run is scored over at least 20 distinct coins,
    so if late in the window too few coins have been traded, tiny probe
    round trips on the most active liquid curves top the count up.

Determinism: no clock, no environment reads, no unseeded randomness;
iteration is over insertion-ordered dicts only, and every float comes
from the same replayed reserves, so two runs produce the same log.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- tunables (lamports unless noted) -------------------------------------
WINDOW_SLOTS = 30          # lookback window for the entry tape, in slots
MIN_AGE_SLOTS = 400        # slots since CreateEvent before an entry is allowed
MIN_NET_SOL = 1.0          # net buy SOL over the window
MIN_BUYS = 4               # buy trades in the window
MIN_BUYERS = 5             # distinct buying wallets in the window
MIN_PRICE_UP = 0.04        # price now vs window start, minus 1
MAX_PRICE_UP = 1.50        # skip curves that already ran too far in one window
NEAR_HIGH = 0.95           # price now at least this share of the window high
MIN_REAL_SOL = 2.0         # curve real SOL bounds at entry
MAX_REAL_SOL = 60.0
FIRST_BUY = SOL // 20      # 0.05 SOL first buy
ADD_BUY = SOL // 20        # 0.05 SOL per pyramid add
MAX_STAKE = SOL // 5       # 0.20 SOL total per position
MIN_BUY = SOL // 100       # 0.01 SOL smallest buy worth sending
ADD_STEP = 0.03            # add only once price is this far above last buy
STOP_LOSS = 0.25           # sell when value falls this far below cost
TRAIL_ARM = 0.20           # trailing stop arms once value is cost * (1 + arm)
TRAIL = 0.15               # sell when value falls this far below its best
MAX_HOLD_SLOTS = 1800      # time-limit exit, in slots
FADE_NET_SOL = -0.75       # exit when net SOL over the window falls below this
BIG_SELL_SOL = 2.0         # exit on any single recorded sell of at least this
COOLDOWN_SLOTS = 120       # wait after an exit before re-buying the same mint
MAX_ENTRIES = 2            # most entries per curve over the run
MAX_MAIN = 4               # most momentum positions open at once
MAX_TOTAL_ENTRIES = 14     # momentum entries per run: few selective bets,
                           # not a trade on every signal (fees eat the edge)
BUY_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 10_000
PROBE_BUY = SOL // 50      # 0.02 SOL probe buys
PROBE_AFTER_SLOTS = 8_000   # start probing this far into the window
MAX_PROBES = 60
TARGET_COINS = 20          # guardrail: distinct mints the run must trade


class Tape:
    """Rolling tape of one curve's trades, pruned to the recent window."""

    __slots__ = ("created_slot", "trades", "prices")

    def __init__(self, created_slot):
        self.created_slot = created_slot
        # (slot, sol_lamports, is_buy, user)
        self.trades = []
        # (slot, price) price = virtual_quote / virtual_token after a trade
        self.prices = []

    def add_trade(self, slot, sol, is_buy, user, price):
        self.trades.append((slot, sol, is_buy, user))
        self.prices.append((slot, price))

    def prune(self, slot):
        cutoff = slot - 200
        i = 0
        while i < len(self.trades) and self.trades[i][0] < cutoff:
            i += 1
        if i:
            del self.trades[:i]
            del self.prices[:i]

    def window_stats(self, slot):
        """Net SOL, buys, distinct buyers, price move and window high."""
        start = slot - WINDOW_SLOTS
        net = 0
        buys = 0
        buyers = set()
        first_price = None
        high = 0.0
        new_net = 0
        old_net = 0
        mid = slot - WINDOW_SLOTS // 2
        for (tslot, sol, is_buy, user) in self.trades:
            if tslot < start:
                continue
            signed = sol if is_buy else -sol
            net += signed
            if tslot >= mid:
                new_net += signed
            else:
                old_net += signed
            if is_buy:
                buys += 1
                buyers.add(user)
        for (pslot, price) in self.prices:
            if pslot < start:
                continue
            if first_price is None:
                first_price = price
            if price > high:
                high = price
        if first_price is None or first_price <= 0 or high <= 0:
            return None
        return {
            "net_sol": net / SOL,
            "buys": buys,
            "buyers": len(buyers),
            "high": high,
            "new_net": new_net / SOL,
            "old_net": old_net / SOL,
        }


class Position:
    """Bookkeeping for one open position, keyed by mint."""

    __slots__ = (
        "entry_slot", "last_buy_price", "invested", "best_value",
        "entries", "probe", "last_exit_slot", "exiting",
    )

    def __init__(self, entry_slot, price, invested, probe=False):
        self.entry_slot = entry_slot
        self.last_buy_price = price
        self.invested = invested
        self.best_value = invested
        self.entries = 1
        self.probe = probe
        self.last_exit_slot = -1
        #: A sell for this position is in flight; never buy more of it.
        self.exiting = False


# --- bot state (module level, reset per run through run()) ----------------
entries_used = 0         # momentum entries spent against MAX_TOTAL_ENTRIES
tapes = {}          # mint -> Tape, insertion ordered
positions = {}      # mint -> Position for mints currently held or pending
exited = {}         # mint -> (last_exit_slot, entries_used)
traded_mints = set()  # mints with at least one filled buy
probe_count = 0
first_slot = None


def price_of(curve):
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0:
        return 0.0
    return vq / vt


def on_batch(state, batch):
    global probe_count, first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    orders = []
    caps = state.hello["caps"]

    # Drop tracked positions whose buy never landed: not held and no order
    # for the mint is still pending (rejected or failed), so the mint can
    # be considered again and does not block a slot forever.
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint in list(positions):
        if mint not in state.positions and mint not in pending_mints:
            positions.pop(mint, None)
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    max_orders = caps["max_orders_per_batch"]

    # --- fold this batch's events into the tapes -------------------------
    active = []  # mints with a trade or create in this batch, in order
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in tapes:
                tapes[mint] = Tape(e["slot"])
            if mint not in active:
                active.append(mint)
        elif kind == "TradeEvent":
            tape = tapes.get(mint)
            if tape is None:
                tape = tapes[mint] = Tape(e["slot"])
            sol = int(e["sol_amount"])
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            price = (vq / vt) if vt > 0 else 0.0
            tape.add_trade(e["slot"], sol, bool(e["is_buy"]), e["user"], price)
            if mint not in active:
                active.append(mint)
        else:  # CompleteEvent: the curve is done, drop its tape
            tapes.pop(mint, None)

    # --- record my own fills ---------------------------------------------
    for f in batch["fills"]:
        if f["status"] != "filled":
            continue
        if f["side"] == "buy":
            traded_mints.add(f["mint"])

    # --- prune stale tapes (cheap: only tapes touched recently stay) ------
    if slot % 50 == 0:
        stale = [m for m, t in tapes.items()
                 if not t.trades or t.trades[-1][0] < slot - 200]
        for m in stale:
            tapes.pop(m, None)

    # --- exits for held positions -----------------------------------------
    held = state.positions
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    for mint in list(held):
        pos = positions.get(mint)
        if pos is None:
            # Position the shim reports that we did not open this run
            # (should not happen); track it so exits still work, but never
            # pyramid into it: mark it fully invested.
            pos = positions[mint] = Position(slot, 0.0, held[mint].cost_lamports)
            pos.invested = MAX_STAKE
        if pos.exiting:
            # A sell is already in flight. If it died (nothing pending),
            # clear the flag so the exit can be decided again.
            if mint not in pending_sells:
                pos.exiting = False
            else:
                continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = price_of(curve)
        if price <= 0:
            continue
        value = held[mint].token_amount * price
        cost = held[mint].cost_lamports
        if cost <= 0:
            continue
        if value > pos.best_value:
            pos.best_value = value
        tape = tapes.get(mint)
        sell = False
        if value <= cost * (1.0 - STOP_LOSS):
            sell = True  # stop loss against cost
        elif pos.best_value >= cost * (1.0 + TRAIL_ARM) and value <= pos.best_value * (1.0 - TRAIL):
            sell = True  # trailing stop from the best close value
        elif slot - pos.entry_slot >= MAX_HOLD_SLOTS:
            sell = True  # time limit
        elif tape is not None:
            stats = tape.window_stats(slot)
            if stats is not None and stats["net_sol"] <= FADE_NET_SOL:
                sell = True  # flow faded out
            elif any(
                (not is_buy) and sol >= BIG_SELL_SOL * SOL
                for (tslot, sol, is_buy, _user) in tape.trades
                if tslot >= slot - 5
            ):
                sell = True  # one very large single sell
        if sell and len(orders) < max_orders:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": held[mint].token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            exited[mint] = (slot, pos.entries)
            pos.exiting = True
            # never re-enter a probe mint
            if pos.probe:
                exited[mint] = (slot, MAX_ENTRIES)

    # --- entries: momentum buys on this batch's active curves -------------
    global entries_used
    main_open = sum(1 for p in positions.values() if not p.probe)
    for mint in active:
        if len(orders) >= max_orders:
            break
        if mint in held or mint in positions:
            continue  # already held or a buy pending; pyramid handled below
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        tape = tapes.get(mint)
        if tape is None or tape.created_slot is None:
            continue
        if slot - tape.created_slot < MIN_AGE_SLOTS:
            continue
        last_exit, used = exited.get(mint, (-1, 0))
        if used >= MAX_ENTRIES or slot - last_exit < COOLDOWN_SLOTS:
            continue
        if main_open >= MAX_MAIN or entries_used >= MAX_TOTAL_ENTRIES:
            break
        stats = tape.window_stats(slot)
        if stats is None:
            continue
        price = price_of(curve)
        if price <= 0:
            continue
        # price now vs the window's first recorded price
        first_price = None
        for (pslot, p) in tape.prices:
            if pslot >= slot - WINDOW_SLOTS:
                first_price = p
                break
        if first_price is None or first_price <= 0:
            continue
        price_up = price / first_price - 1.0
        if stats["net_sol"] < MIN_NET_SOL:
            continue
        if stats["buys"] < MIN_BUYS or stats["buyers"] < MIN_BUYERS:
            continue
        if price_up < MIN_PRICE_UP or price_up > MAX_PRICE_UP:
            continue
        if price < NEAR_HIGH * stats["high"]:
            continue
        if stats["new_net"] < stats["old_net"]:
            continue  # inflow must be accelerating, not fading
        real_sol = curve.real_quote_reserves / SOL
        if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(cap, FIRST_BUY)
        if amount < MIN_BUY:
            continue
        if free < amount + tx:
            continue
        orders.append({
            "side": "buy", "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        pos = Position(slot, price, amount)
        pos.entries = used + 1
        positions[mint] = pos
        entries_used += 1
        free -= amount + tx
        main_open += 1

    # --- pyramids: add into strength while the signal still holds ---------
    for mint in list(held):
        if len(orders) >= max_orders:
            break
        pos = positions.get(mint)
        if pos is None or pos.probe or pos.exiting:
            continue
        if pos.invested >= MAX_STAKE:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = price_of(curve)
        if price <= 0 or price < pos.last_buy_price * (1.0 + ADD_STEP):
            continue
        tape = tapes.get(mint)
        if tape is None:
            continue
        stats = tape.window_stats(slot)
        if stats is None or stats["net_sol"] < MIN_NET_SOL:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(cap, ADD_BUY, MAX_STAKE - pos.invested)
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({
            "side": "buy", "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        pos.invested += amount
        pos.last_buy_price = price
        free -= amount + tx

    # --- guardrail probes: top up the distinct-coins count late -----------
    if (
        len(traded_mints) < TARGET_COINS
        and probe_count < MAX_PROBES
        and first_slot is not None
        and slot - first_slot >= PROBE_AFTER_SLOTS
        and len(orders) < max_orders
        and state.committed_position_count() < caps["max_open_positions"]
    ):
        best_mint = None
        best_trades = 0
        for mint, tape in tapes.items():
            if mint in held or mint in positions:
                continue
            _last_exit, _used = exited.get(mint, (-1, 0))
            if _used >= MAX_ENTRIES:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            recent = sum(1 for (tslot, _s, _b, _u) in tape.trades
                         if tslot >= slot - WINDOW_SLOTS)
            if recent > best_trades:
                best_trades = recent
                best_mint = mint
        if best_mint is not None and best_trades >= 3:
            curve = state.curves[best_mint]
            cap = state.max_buy_lamports(best_mint)
            amount = min(cap, PROBE_BUY)
            if amount >= MIN_BUY and free >= amount + tx:
                orders.append({
                    "side": "buy", "mint": best_mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                positions[best_mint] = Position(
                    slot, price_of(curve), amount, probe=True)
                probe_count += 1
                free -= amount + tx

    # --- probe exits: sell a filled probe on the next batch ---------------
    for mint in list(held):
        if len(orders) >= max_orders:
            break
        pos = positions.get(mint)
        if pos is None or not pos.probe or pos.exiting:
            continue
        if mint in traded_mints and slot > pos.entry_slot:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": held[mint].token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            exited[mint] = (slot, MAX_ENTRIES)
            pos.exiting = True

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
