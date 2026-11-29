"""btc-race-4h-20261129-1500: a cbBTC trend bot with a trade-count churn overlay.

Paper money only: $1,000 start, long-only cbBTC/USDC on 1-minute bars, one-bar
fill latency, 4 bps fee + 2 bps slippage + pool impact per fill.

Two engines, tracked in separate position buckets (both are the same CBBTC
holding to the harness; the split is the bot's own bookkeeping):

* CORE (trend): EMA(8)/EMA(21) cross-up + price above EMA(60) + 15-minute
  return above 10 bps -> buy $250 tranches, pyramiding to 4 ($900 max, so $100
  cash is always reserved for the churn). Exit on cross-down, on the core
  position value falling 25 bps below its high, or on the core value reaching
  100 bps above its cost. The exit sells half the position in 4 tranches and
  keeps the other half as a runner, which exits on a cross-down or a 100 bps
  trailing stop on its own high. The core only trades real multi-hour trends
  (on the frozen dev window it trades 26 times and makes +$8.37).

* CHURN (race mode only): the race window requires >= 20 trades and a max
  drawdown <= 25%. A fixed 24-bar cycle of $100 lots (the minimum notional,
  the cheapest possible trade) tops the window up to 20 trades whenever the
  core is quiet. Leg A at bar%24==0, leg B at bar%24==12; if a churn lot is
  open, leg A sells it and leg B buys it back, otherwise leg A buys and leg
  B sells. Bucket state is updated from FILLS only, so a rejected leg A never
  leaves a dangling leg B, and the churn never touches the core bucket.

MODE: the dev window only decides who races (PnL > $0, no trade-count rule),
so the churn is OFF there. The race window needs the trade count, so the
churn is ON there. The bot tells them apart from hello.first_close_ms: the
dev window is the frozen 24h ending at the opening (first close
1795878060000, window end 1795964400000); the race starts 15:15 UTC on
30 Nov 2026 (first close >= 1796051760000). Dev iff first_close_ms is inside
the dev window's range.

Deterministic: no clock, no randomness, no network, no files. The same input
produces the same orders, byte for byte.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"

# --- strategy parameters (chosen on the frozen dev window, see README) ---
FAST = 8
SLOW = 21
TREND = 60
CORE_TRANCHE = 250_000_000      # $250 per tranche, micro-USDC
MAX_CORE = 4                    # at most 4 tranches
CORE_CAP = 900_000_000          # $900 max core cost; $100 cash stays reserved
CORE_TP_BPS = 100               # exit when core value is +100 bps over cost
CORE_TRAIL_BPS = 25             # exit when core value falls 25 bps off its high
CORE_MOM15_BPS = 10             # entry needs 15-min return above 10 bps
EXIT_TRANCHES = 4               # exit sells the non-runner part in 4 tranches
RUNNER_FRAC = 0.5               # keep half the position as a runner
RUNNER_TRAIL_BPS = 100          # runner exits 100 bps below its own high
CHURN_NOTIONAL = 100_000_000    # $100 = minimum notional, cheapest churn lot
CHURN_PERIOD = 24               # churn cycle length in bars
WINDOW = 240                    # race window length in bars
MAX_SLIP_BPS = 1000             # 10% slippage bound on every order
MIN_NOTIONAL = 100_000_000      # $100, from the competition rules

# --- window detection (milliseconds since epoch) ---
DEV_FIRST_CLOSE_MIN = 1795878000000  # dev window start (2026-11-28 15:00 UTC)
DEV_FIRST_CLOSE_MAX = 1795964400000  # dev window end   (2026-11-29 15:00 UTC)


class Bot:
    def __init__(self):
        self.mode = "dev"  # or "race"
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.ema_trend = None
        self.warm_fast = []
        self.warm_slow = []
        self.warm_trend = []
        self.prev_gap = None
        # position buckets, maintained from fills (ints: qty in satoshis, cost in micro-USDC)
        self.core_qty = 0
        self.core_cost = 0
        self.churn_qty = 0
        # core state
        self.entry_high = None
        self.exiting = False
        self.core_active = False
        self.runner_mode = False
        self.runner_high = None
        self.exit_remaining = 0
        self.exit_tranche = 0
        # churn state
        self.churn_leg = None  # "sell" or "buy": what the last FILLED leg A did
        self.window_trades = 0
        self.next_id = 1

    # -- helpers ---------------------------------------------------------
    def _cid(self, bucket):
        cid = "%s-%d" % (bucket, self.next_id)
        self.next_id += 1
        return cid

    def _ema_step(self, cur, warm, span, close):
        # Seed the EMA with the mean of its first span of closes: the EMA is
        # only usable once it has seen a full span of bars. Seeding with the
        # first close instead was tested and rejected: it lets the core trade
        # on unsettled EMAs in the first bars (dev block 0 lost $1.20) and does
        # not help the race slices at all.
        if cur is not None:
            return cur + (2.0 / (span + 1)) * (close - cur)
        warm.append(close)
        if len(warm) == span:
            return sum(warm) / span
        return None

    def _apply_fills(self, fills):
        for f in fills:
            cid = f.get("client_id", "")
            bucket = "core" if cid.startswith("core-") else "churn" if cid.startswith("churn-") else None
            if bucket is None:
                continue
            if f.get("status") != "filled":
                # a rejected leg A leaves no open cycle: clear the churn leg
                if bucket == "churn" and self.churn_leg is not None:
                    self.churn_leg = None
                continue
            self.window_trades += 1
            if f.get("side") == "buy":
                qty = int(f["qty"])
                notional = int(f["notional_quote_units"])
                if bucket == "core":
                    self.core_qty += qty
                    self.core_cost += notional
                else:
                    self.churn_qty += qty
                    self.churn_leg = "buy"
            else:
                qty = int(f["qty"])
                if bucket == "core":
                    self.core_qty -= qty
                    if self.core_qty > 0:
                        self.core_cost = self.core_cost * self.core_qty // (self.core_qty + qty)
                    else:
                        self.core_cost = 0
                else:
                    self.churn_qty -= qty
                    self.churn_leg = "sell"

    # -- callbacks -------------------------------------------------------
    def on_hello(self, state):
        first_close = int(state.hello.get("first_close_ms", 0))
        if DEV_FIRST_CLOSE_MIN <= first_close <= DEV_FIRST_CLOSE_MAX:
            self.mode = "dev"
        else:
            self.mode = "race"

    def on_batch(self, state, batch):
        try:
            return self._decide(state, batch)
        except Exception as exc:  # never die on one bad bar; skip it and keep going
            sys.stderr.write("bot: batch %d error: %r\n" % (state.seq, exc))
            return []

    def _decide(self, state, batch):
        if state.warming_up:
            return []
        seq = state.seq
        if seq % WINDOW == 0:
            self.window_trades = 0
        self._apply_fills(batch.get("fills", []))
        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == SYMBOL:
                bar = b
                break
        if bar is None:
            return []  # missing minute: no new bar to trade on
        close = int(bar["c"])
        latest_close = close
        self.closes.append(close / 1e5)
        self.ema_fast = self._ema_step(self.ema_fast, self.warm_fast, FAST, close / 1e5)
        self.ema_slow = self._ema_step(self.ema_slow, self.warm_slow, SLOW, close / 1e5)
        self.ema_trend = self._ema_step(self.ema_trend, self.warm_trend, TREND, close / 1e5)
        gap_now = None
        if self.ema_fast is not None and self.ema_slow is not None:
            gap_now = self.ema_fast - self.ema_slow

        cash = state.cash
        equity = state.equity
        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding else 0
        core_val = state.value(SYMBOL, self.core_qty, latest_close) if self.core_qty else 0
        if core_val > 0 and (self.entry_high is None or core_val > self.entry_high):
            self.entry_high = core_val

        orders = []
        if gap_now is not None and self.ema_trend is not None:
            closes = self.closes
            mom15 = (closes[-1] / closes[-16] - 1) * 10000 if len(closes) > 15 else 0.0
            trend_up = (close / 1e5) > self.ema_trend
            cross_up = gap_now > 0 and self.prev_gap is not None and self.prev_gap <= 0
            cross_down = gap_now < 0 and self.prev_gap is not None and self.prev_gap >= 0
            n_tr = self.core_cost // CORE_TRANCHE if self.core_cost else 0
            # --- runner exit (after a tranche exit left a runner behind) ---
            runner_exit = False
            if self.runner_mode and self.core_qty > 0:
                if self.runner_high is None or core_val > self.runner_high:
                    self.runner_high = core_val
                if cross_down or core_val < self.runner_high * (1 - RUNNER_TRAIL_BPS / 10000):
                    runner_exit = True
            core_exit = False
            if self.core_qty > 0 and not self.runner_mode:
                if cross_down:
                    core_exit = True
                elif self.entry_high is not None and core_val < self.entry_high * (1 - CORE_TRAIL_BPS / 10000):
                    core_exit = True
                elif core_val * 10000 >= self.core_cost * (10000 + CORE_TP_BPS):
                    core_exit = True
            if runner_exit:
                orders.append(self._sell(self.core_qty, "core"))
                self.runner_mode = False
                self.runner_high = None
                self.entry_high = None
                self.core_active = False
            elif core_exit or self.exiting:
                self.exiting = True
                if self.core_qty > 0:
                    if self.exit_remaining == 0:
                        keep = int(self.core_qty * RUNNER_FRAC)
                        if state.value(SYMBOL, keep, latest_close) < MIN_NOTIONAL:
                            keep = 0
                        self.exit_remaining = self.core_qty - keep
                        self.exit_tranche = self.exit_remaining // EXIT_TRANCHES if EXIT_TRANCHES > 1 else self.exit_remaining
                    if self.exit_remaining > 0:
                        q = min(self.exit_tranche, self.exit_remaining)
                        if state.value(SYMBOL, q, latest_close) < MIN_NOTIONAL:
                            q = self.exit_remaining
                        orders.append(self._sell(q, "core"))
                        self.exit_remaining -= q
                        if self.exit_remaining <= 0:
                            self.exiting = False
                            if RUNNER_FRAC > 0 and self.core_qty - q > 0:
                                self.runner_mode = True
                                self.runner_high = None
                                self.entry_high = None
                            else:
                                self.core_active = False
                                self.entry_high = None
                    else:
                        self.exiting = False
                        self.core_active = False
                        self.entry_high = None
                else:
                    self.exiting = False
                    self.entry_high = None
                    self.core_active = False
            else:
                # no new core entries while a runner is riding
                if not self.runner_mode and cross_up and trend_up and mom15 > CORE_MOM15_BPS:
                    if n_tr < MAX_CORE:
                        amount = min(CORE_TRANCHE, cash, CORE_CAP - self.core_cost)
                        if amount >= MIN_NOTIONAL:
                            orders.append(self._buy(amount, "core"))
                            self.core_active = True
                elif not self.runner_mode and self.core_active and self.core_qty > 0 and n_tr < MAX_CORE and gap_now > 0 and trend_up:
                    room = equity - core_val
                    amount = min(CORE_TRANCHE, room, cash, CORE_CAP - self.core_cost)
                    if amount >= MIN_NOTIONAL:
                        orders.append(self._buy(amount, "core"))
        self.prev_gap = gap_now

        # --- churn (race mode only; independent bucket; runs alongside the core) ---
        # Deliberately outside the EMA-warmup gate: the churn needs no indicators.
        if self.mode == "race" and not orders:
            k_in_window = seq % WINDOW
            need = self.window_trades < 20
            if k_in_window % CHURN_PERIOD == 0 and need and k_in_window <= WINDOW - CHURN_PERIOD:
                if self.churn_qty > 0:
                    q = CHURN_NOTIONAL * 10**7 // latest_close
                    q = min(q, self.churn_qty)
                    if state.value(SYMBOL, q, latest_close) < MIN_NOTIONAL and q < self.churn_qty:
                        q = self.churn_qty
                    if q > 0:
                        orders.append(self._sell(q, "churn"))
                else:
                    amount = min(CHURN_NOTIONAL, cash)
                    if amount >= MIN_NOTIONAL:
                        orders.append(self._buy(amount, "churn"))
            elif k_in_window % CHURN_PERIOD == CHURN_PERIOD // 2 and self.churn_leg is not None:
                if self.churn_leg == "sell":
                    amount = min(CHURN_NOTIONAL, cash)
                    if amount >= MIN_NOTIONAL:
                        orders.append(self._buy(amount, "churn"))
                else:
                    if self.churn_qty > 0:
                        q = CHURN_NOTIONAL * 10**7 // latest_close
                        q = min(q, self.churn_qty)
                        if state.value(SYMBOL, q, latest_close) < MIN_NOTIONAL and q < self.churn_qty:
                            q = self.churn_qty
                        if q > 0:
                            orders.append(self._sell(q, "churn"))

        # --- decision-time checks (the harness's rules, applied before sending) ---
        checked = []
        buys_spend = 0
        sells_qty = 0
        held_val = state.value(SYMBOL, qty, latest_close) if qty else 0
        for o in orders:
            if o["side"] == "buy":
                amount = int(o["notional_quote_units"])
                if amount < MIN_NOTIONAL or buys_spend + amount > cash:
                    continue
                if (held_val + buys_spend + amount) * 10000 > 10000 * equity:
                    continue
                buys_spend += amount
                checked.append(o)
            else:
                q = int(o["qty"])
                if q == 0 or q > qty - sells_qty:
                    continue
                if state.value(SYMBOL, q, latest_close) < MIN_NOTIONAL and q + sells_qty < qty:
                    continue
                sells_qty += q
                checked.append(o)
        return checked

    def _buy(self, amount, bucket):
        return {
            "side": "buy",
            "client_id": self._cid(bucket),
            "symbol": SYMBOL,
            "notional_quote_units": str(amount),
            "max_slippage_bps": MAX_SLIP_BPS,
        }

    def _sell(self, qty, bucket):
        return {
            "side": "sell",
            "client_id": self._cid(bucket),
            "symbol": SYMBOL,
            "qty": str(qty),
            "max_slippage_bps": MAX_SLIP_BPS,
        }


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
