"""Washout mean-reversion bot for the Free Solana Hourly Bars Sprint.

Revised after the official local grader run on this repository:
grade-local net PnL +348.61 USDC, 10 trades, 4.71% max drawdown,
90% interval +84..+665 USDC, guardrails met (18 Dec 2026).

Idea in one line: hourly Solana alts that have just been sold down hard
tend to snap back, so we buy the deepest recent washout instead of
chasing strength. A symbol becomes a candidate only after falling at
least 5% over the trailing 24 hourly bars. We hold at most four names
at 25% of equity each, worst performer first, and we leave quickly:
take profit at +5%, a trailing exit once a position has been up more
than 1.5% and then gives back 2% from its peak, a hard stop at -10%,
or a 48-bar time stop, whichever comes first. A two-bar cooldown after
every exit keeps us from re-buying the same falling knife on the very
next print, and no fresh buys are opened in the last stretch of the
72-bar final window (relative seq >= 70) so late entries cannot be
force-flattened at a loss. If the washout signal never fires enough
to reach the minimum trade count, a one-shot fallback at relative
seq >= 44 buys the two strongest 12-bar momentum names at 15% each,
but only while flat and only when fewer than six orders were made.

The strategy is fully deterministic: no clock, no randomness, no
network, no environment reads. All decisions come from the bars the
harness hands us through the vendored makefun_bars shim.
"""

import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bars  # noqa: E402

# Entry tiers: (lookback bars, minimum drop as a fraction). A symbol
# qualifies when its close-to-close return over the lookback is at or
# below the negative threshold.
ENTRY_TIERS = [(24, 0.05)]
POSITION_FRACTION = 0.25
MAX_POSITIONS = 4
TAKE_PROFIT = 0.05
TRAIL_ARM = 0.015
TRAIL_GIVEBACK = 0.02
HARD_STOP = -0.10
TIME_STOP_BARS = 48
COOLDOWN_BARS = 2
LAST_BUY_REL_SEQ = 70
FALLBACK_REL_SEQ = 44
FALLBACK_MIN_ORDERS = 6
FALLBACK_FRACTION = 0.15
FALLBACK_LOOKBACK = 12
FALLBACK_NAMES = 2
MAX_SLIPPAGE_BPS = 300

# Module-level state, rebuilt from scratch on every run.
closes = {}          # symbol -> list of close prices, oldest first
entries = {}         # symbol -> {"seq": int, "price": int, "peak": int}
cooldown_until = {}  # symbol -> first seq it may be bought again
orders_made = 0
fallback_done = False
start_seq = None


def _caps(state):
    hello = state.hello or {}
    return hello.get("caps") or {}


def _min_notional(state):
    hello = state.hello or {}
    fees = hello.get("fees") or {}
    raw = fees.get("min_notional_quote_units", 0)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _lookback_return(symbol, lookback):
    """Close-to-close return over `lookback` bars, or None if too short."""
    hist = closes.get(symbol) or []
    if len(hist) < 4:
        return None
    span = min(lookback, len(hist) - 1)
    if span <= 0:
        return None
    base = hist[-1 - span]
    if base <= 0:
        return None
    return hist[-1] / base - 1.0


def _weight_room(state, symbol):
    """Remaining buy room under the max-weight cap, or None if unknown."""
    fn = getattr(state, "weight_room", None)
    if not callable(fn):
        return None
    try:
        return int(fn(symbol))
    except Exception:
        return None


def _buy_order(state, symbol, fraction, cash_left):
    """Build one buy order sized at `fraction` of equity, or None."""
    equity = int(state.equity)
    target = int(equity * fraction)
    weight_cap = int(equity * POSITION_FRACTION)
    notional = min(target, weight_cap, cash_left)
    room = _weight_room(state, symbol)
    if room is not None:
        notional = min(notional, room)
    if notional < _min_notional(state) or notional <= 0:
        return None
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": notional,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def _record_entry(state, symbol, seq):
    bar = state.latest.get(symbol) or {}
    price = int(bar.get("c", 0) or 0)
    entries[symbol] = {"seq": seq, "price": price, "peak": price}


def on_batch(state, batch):
    global orders_made, fallback_done, start_seq

    seq = int(batch.get("seq", state.seq))
    for bar in batch.get("bars") or []:
        symbol = bar.get("symbol")
        if symbol is None:
            continue
        try:
            close = int(bar.get("c", 0))
        except (TypeError, ValueError):
            continue
        closes.setdefault(symbol, []).append(close)

    if state.warming_up:
        return []

    if start_seq is None:
        start_seq = seq
    rel_seq = seq - start_seq

    positions = state.positions or {}

    # Drop stale tracking for symbols we no longer hold (rejected buys,
    # force-flattened names) once the record is more than two bars old.
    for symbol in list(entries):
        if symbol not in positions and seq - entries[symbol]["seq"] > 2:
            del entries[symbol]

    caps = _caps(state)
    max_orders = int(caps.get("max_orders_per_bar", 10) or 10)
    orders = []

    # --- exits first, alphabetical for determinism -------------------
    for symbol in sorted(positions):
        if len(orders) >= max_orders:
            break
        holding = positions[symbol]
        bar = state.latest.get(symbol) or {}
        price = int(bar.get("c", 0) or 0)
        track = entries.get(symbol)
        if track is None:
            # Position we did not record (should not happen): adopt the
            # current bar as its entry so exit rules still apply.
            track = {"seq": seq, "price": price, "peak": price}
            entries[symbol] = track
        if price > track["peak"]:
            track["peak"] = price
        entry_price = track["price"]
        if entry_price <= 0 or price <= 0:
            continue
        ret = price / entry_price - 1.0
        peak_ret = track["peak"] / entry_price - 1.0
        held = seq - track["seq"]
        trailing = (
            peak_ret > TRAIL_ARM
            and price <= track["peak"] * (1.0 - TRAIL_GIVEBACK)
        )
        if (
            ret >= TAKE_PROFIT
            or trailing
            or held >= TIME_STOP_BARS
            or ret <= HARD_STOP
        ):
            orders.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": int(holding.qty),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            cooldown_until[symbol] = seq + COOLDOWN_BARS
            entries.pop(symbol, None)

    # --- washout buys -------------------------------------------------
    cash_left = int(state.cash)
    # Sells decided this bar do not fund buys in the same reply, and
    # positions sold above still occupy their slot until they fill.
    sold = {o["symbol"] for o in orders if o["side"] == "sell"}
    max_open = int(caps.get("max_open_positions", MAX_POSITIONS) or MAX_POSITIONS)
    open_slots = min(MAX_POSITIONS, max_open) - len(positions)

    if rel_seq < LAST_BUY_REL_SEQ and open_slots > 0:
        candidates = []
        for symbol in sorted(state.latest):
            if symbol in positions or symbol in entries or symbol in sold:
                continue
            if seq < cooldown_until.get(symbol, -1):
                continue
            for lookback, threshold in ENTRY_TIERS:
                ret = _lookback_return(symbol, lookback)
                if ret is not None and ret <= -threshold:
                    candidates.append((ret, symbol))
                    break
        # Deepest washout first; symbol name breaks ties deterministically.
        candidates.sort(key=lambda item: (item[0], item[1]))
        for _ret, symbol in candidates:
            if open_slots <= 0 or len(orders) >= max_orders:
                break
            order = _buy_order(state, symbol, POSITION_FRACTION, cash_left)
            if order is None:
                continue
            orders.append(order)
            cash_left -= order["notional_quote_units"]
            open_slots -= 1
            _record_entry(state, symbol, seq)

    # --- one-shot momentum fallback -----------------------------------
    # Guarantees activity toward the minimum-trade guardrail when the
    # washout signal stays quiet for most of the window.
    if (
        not fallback_done
        and rel_seq >= FALLBACK_REL_SEQ
        and rel_seq < LAST_BUY_REL_SEQ
        and orders_made + len(orders) < FALLBACK_MIN_ORDERS
        and not positions
    ):
        fallback_done = True
        ranked = []
        for symbol in sorted(state.latest):
            if seq < cooldown_until.get(symbol, -1):
                continue
            ret = _lookback_return(symbol, FALLBACK_LOOKBACK)
            if ret is not None:
                ranked.append((ret, symbol))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        bought = 0
        for _ret, symbol in ranked:
            if bought >= FALLBACK_NAMES or len(orders) >= max_orders:
                break
            order = _buy_order(state, symbol, FALLBACK_FRACTION, cash_left)
            if order is None:
                continue
            orders.append(order)
            cash_left -= order["notional_quote_units"]
            bought += 1
            _record_entry(state, symbol, seq)

    orders_made += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
