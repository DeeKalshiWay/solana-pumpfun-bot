"""
tools/migration_compare.py

PAPER test: buy migrating coins just BEFORE migration vs just AFTER. No real money,
no wallet, no keys that can sign anything.

The idea (Dec 2026): don't race the snipers on speed. Instead pick coins that are
about to migrate and look healthy on three free signals (see tools/migr_metrics.py):
fees paid, holder count, top-holder share. Then test two entry points on the same
coins, with the same filters, the same $500 paper book each and the same friction:

  pre   buy on the bonding curve once the coin passes the filters, while it still
        has room before migration (real SOL < MIGR_PRE_MAX_SOL), and hold through
        migration onto PumpSwap.
  post  wait for the coin to land on PumpSwap, let the first MIGR_POST_WAIT_S seconds
        of sniper selling pass, then buy on PumpSwap.

Both use the same exits: take profit, stop loss, max hold time.

Friction on every fill (same model as the graduation sniper, tools/grad_friction.py):
fill at the NEXT poll (send-to-land delay), real constant-product math with our own
price impact, pump.fun 1% / PumpSwap pool fee, a tx fee on every submitted tx (spikes
included), dropped txs (retry), failed txs (fee paid, no fill), slippage-bound reverts,
sandwich bots. Take-profit fills are capped at the trigger price; stop-loss fills keep
the gap.

Run:     python -m tools.migration_compare
Report:  python -m tools.migration_compare report
Calibrate the filters from coins it watched:  python -m tools.migration_compare calibrate
Kill:    create logs/KILL_MIGRATION
Dashboard: python -m tools.copy_dashboard  ->  http://localhost:8770 (section
"Before vs after migration").
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from tools.grad_friction import FrictionModel, sol_usd_price
from tools.migr_metrics import (
    Filters,
    check,
    dex_pairs,
    fees_from_pairs,
    holder_count,
    pool_buy,
    pool_from_pairs,
    pool_sell,
    top_holder_pcts,
)


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_FILE = os.path.join(ROOT, "logs", "migration_compare.jsonl")
STATE_FILE = os.path.join(ROOT, "logs", "migration_compare_state.json")
KILL_FILE = os.path.join(ROOT, "logs", "KILL_MIGRATION")

STRATS = ("pre", "post")
VIRTUAL_SOL_INIT = 30.0
CURVE_FEE_PCT = 1.0
GRADUATION_REAL_SOL = 85.0


class Cfg:
    """Every knob, read from .env (MIGR_*). Shown on the dashboard."""

    def __init__(self) -> None:
        self.seed_usd = _f("MIGR_SEED_USD", 500)
        self.watch_min_sol = _f("MIGR_WATCH_MIN_SOL", 70)      # start tracking a coin
        self.decision_sol = _f("MIGR_DECISION_SOL", 76)        # read filters here
        self.pre_max_sol = _f("MIGR_PRE_MAX_SOL", 84)          # pre buys only below this
        self.post_wait_s = _f("MIGR_POST_WAIT_S", 90)          # post waits out the snipers
        self.post_window_s = _f("MIGR_POST_WINDOW_S", 900)     # ...and gives up after this
        self.tp_pct = _f("MIGR_TP_PCT", 40)
        self.sl_pct = _f("MIGR_SL_PCT", 25)
        self.max_hold_min = _f("MIGR_MAX_HOLD_MIN", 30)
        self.size_pct = _f("MIGR_SIZE_PCT", 10)                # of each book per trade
        self.max_open = int(_f("MIGR_MAX_OPEN", 3))            # per strategy
        self.slippage_pct = _f("MIGR_SLIPPAGE_PCT", 5)         # buy reverts past this
        self.pool_fee_pct = _f("MIGR_POOL_FEE_PCT", 0.30)      # PumpSwap lp+protocol+creator
        self.max_drop_retries = int(_f("MIGR_MAX_DROP_RETRIES", 3))
        self.feed_lost_s = _f("MIGR_FEED_LOST_S", 600)
        self.min_trades = int(_f("MIGR_MIN_TRADES", 20))       # per side before a verdict
        # every checked coin: watch PumpSwap this long after migration (calibration)
        self.outcome_min = _f("MIGR_OUTCOME_MIN", 30)

    def as_dict(self) -> dict[str, Any]:
        return dict(vars(self))


# =============================================================================
# Markets: the bonding curve and the PumpSwap pool, priced the same way
# =============================================================================
def curve_market(v_sol: float, v_tok: float) -> dict[str, Any]:
    return {"venue": "curve", "v_sol": v_sol, "v_tok": v_tok, "px": v_sol / v_tok}


def pool_market(pool: dict[str, float]) -> dict[str, Any]:
    return {"venue": "pool", **pool}


def m_buy(m: dict[str, Any], spend: float, pool_fee: float) -> float:
    if m["venue"] == "curve":
        x = spend * (1 - CURVE_FEE_PCT / 100)
        k = m["v_sol"] * m["v_tok"]
        return m["v_tok"] - k / (m["v_sol"] + x)
    return pool_buy(m, spend, pool_fee)


def m_sell(m: dict[str, Any], tokens: float, pool_fee: float) -> float:
    if m["venue"] == "curve":
        k = m["v_sol"] * m["v_tok"]
        return (m["v_sol"] - k / (m["v_tok"] + tokens)) * (1 - CURVE_FEE_PCT / 100)
    return pool_sell(m, tokens, pool_fee)


# =============================================================================
# The two paper books
# =============================================================================
def new_book(seed_usd: float, sol_usd: float, now: float) -> dict[str, Any]:
    return {"seed_sol": round(seed_usd / sol_usd, 4), "seed_usd": seed_usd,
            "sol_usd_at_start": sol_usd, "book_start": now, "realized_sol": 0.0,
            "fees_sol": 0.0, "mev_sol": 0.0, "positions": {}, "pending": {},
            "traded": []}


class Compare:
    """The decision and fill logic for both strategies. No network inside, so tests
    drive it directly; the Runner below feeds it live data."""

    def __init__(self, state: dict[str, Any], cfg: Cfg, filters: Filters,
                 friction: dict[str, FrictionModel], log_fn: Any) -> None:
        self.s = state
        self.cfg = cfg
        self.flt = filters
        self.fr = friction
        self._log = log_fn
        self.s.setdefault("candidates", {})
        self.s.setdefault("migrated", {})
        self.s.setdefault("outcomes", {})

    # ---------------- helpers ----------------
    def book(self, strat: str) -> dict[str, Any]:
        return self.s["books"][strat]

    def cash(self, strat: str) -> float:
        b = self.book(strat)
        tied = sum(p["cost_sol"] for p in b["positions"].values())
        tied += sum(o.get("size_sol", 0.0) for o in b["pending"].values()
                    if o["side"] == "buy")
        return b["seed_sol"] + b["realized_sol"] - tied

    def _ev(self, rec: dict[str, Any], now: float) -> None:
        rec.setdefault("ts", now)
        self._log(rec)

    def _charge(self, strat: str, fee: float) -> None:
        b = self.book(strat)
        b["fees_sol"] = round(b["fees_sol"] + fee, 6)

    # ---------------- intake ----------------
    def on_candidate(self, mint: str, symbol: str, metrics: dict[str, Any],
                     real_sol: float, now: float) -> bool:
        ok, reasons = check(metrics, self.flt)
        self.s["candidates"][mint] = {"symbol": symbol, "passed": ok, "ts": now,
                                      "metrics": metrics, "reasons": reasons}
        # keep the file small
        if len(self.s["candidates"]) > 600:
            for k in sorted(self.s["candidates"],
                            key=lambda k: self.s["candidates"][k]["ts"])[:100]:
                del self.s["candidates"][k]
        self._ev({"event": "filter", "mint": mint, "symbol": symbol, "passed": ok,
                  "reasons": reasons, "real_sol": round(real_sol, 2),
                  "filters": self.flt.as_dict(), **metrics}, now)
        return ok

    def on_migrated(self, mint: str, now: float) -> None:
        if mint in self.s["migrated"]:
            return
        self.s["migrated"][mint] = now
        for strat in STRATS:
            b = self.book(strat)
            o = b["pending"].get(mint)
            if o and o["venue"] == "curve":
                if o["side"] == "buy":
                    # the buy was in flight when the curve closed: it reverts, fee paid
                    fee = self.fr[strat].fee()
                    self._charge(strat, fee)
                    b["realized_sol"] = round(b["realized_sol"] - fee, 6)
                    del b["pending"][mint]
                    self._ev({"event": "fail", "strategy": strat, "mint": mint,
                              "symbol": o["symbol"], "reason": "migrated_before_fill",
                              "fee_sol": round(fee, 6)}, now)
                else:
                    o["venue"] = "pool"  # the sell goes to PumpSwap instead

    # ---------------- every price update ----------------
    def _track_outcome(self, mint: str, symbol: str, m: dict[str, Any], now: float) -> None:
        """What every checked coin did after migration, passed or not (for calibrate)."""
        cand = self.s["candidates"].get(mint)
        if m["venue"] != "pool" or not cand or mint not in self.s["migrated"]:
            return
        outs = self.s["outcomes"]
        o = outs.get(mint)
        px = m["px"]
        if o is None:
            outs[mint] = {"symbol": symbol, "px0": px, "t0": now, "hi": px, "lo": px,
                          "first": None, "done": False}
            if len(outs) > 600:
                for k in sorted(outs, key=lambda k: outs[k]["t0"])[:100]:
                    del outs[k]
            return
        if o["done"] or o["px0"] <= 0:
            return
        o["hi"], o["lo"] = max(o["hi"], px), min(o["lo"], px)
        gain = (px / o["px0"] - 1) * 100
        if o["first"] is None:
            if gain >= self.cfg.tp_pct:
                o["first"] = "tp"
            elif gain <= -self.cfg.sl_pct:
                o["first"] = "sl"
        if now - o["t0"] >= self.cfg.outcome_min * 60:
            o["done"] = True
            result = {"tp": "win", "sl": "loss"}.get(o["first"] or "", "flat")
            self._ev({"event": "outcome", "mint": mint, "symbol": symbol,
                      "passed": cand["passed"], "result": result,
                      "max_gain_pct": round((o["hi"] / o["px0"] - 1) * 100, 1),
                      "max_drop_pct": round((o["lo"] / o["px0"] - 1) * 100, 1),
                      "end_pct": round(gain, 1),
                      "minutes": round((now - o["t0"]) / 60, 1)}, now)

    def on_market(self, mint: str, symbol: str, m: dict[str, Any], now: float) -> None:
        self._track_outcome(mint, symbol, m, now)
        for strat in STRATS:
            b = self.book(strat)
            if mint in b["pending"] and b["pending"][mint]["venue"] == m["venue"]:
                self._execute(strat, mint, m, now)
            pos = b["positions"].get(mint)
            if pos:
                pos["last_px"], pos["last_ts"], pos["venue"] = m["px"], now, m["venue"]
                if mint not in b["pending"]:
                    self._manage(strat, mint, pos, m, now)
            elif mint not in b["pending"]:
                self._maybe_enter(strat, mint, symbol, m, now)

    def _maybe_enter(self, strat: str, mint: str, symbol: str, m: dict[str, Any],
                     now: float) -> None:
        cand = self.s["candidates"].get(mint)
        b = self.book(strat)
        if not cand or not cand["passed"] or mint in b["traded"]:
            return
        if strat == "pre":
            if m["venue"] != "curve":
                return
            real_sol = m["v_sol"] - VIRTUAL_SOL_INIT
            if real_sol >= self.cfg.pre_max_sol:
                b["traded"].append(mint)  # one look per coin
                self._ev({"event": "miss", "strategy": strat, "mint": mint,
                          "symbol": symbol, "reason": "too_close_to_migration",
                          "real_sol": round(real_sol, 2)}, now)
                return
        else:
            if m["venue"] != "pool":
                return
            t_mig = self.s["migrated"].get(mint)
            if t_mig is None or now - t_mig < self.cfg.post_wait_s:
                return
            if now - t_mig > self.cfg.post_window_s:
                b["traded"].append(mint)
                self._ev({"event": "miss", "strategy": strat, "mint": mint,
                          "symbol": symbol, "reason": "no_pool_price_in_window"}, now)
                return
        if len(b["positions"]) >= self.cfg.max_open:
            return
        size = min(self.cash(strat),
                   (b["seed_sol"] + b["realized_sol"]) * self.cfg.size_pct / 100)
        if size < 0.01:
            return
        b["traded"].append(mint)
        if len(b["traded"]) > 2000:
            del b["traded"][:500]
        b["pending"][mint] = {"side": "buy", "venue": m["venue"], "symbol": symbol,
                              "signal_px": m["px"], "size_sol": round(size, 6),
                              "drops": 0, "signal_ts": now}

    def _manage(self, strat: str, mint: str, pos: dict[str, Any], m: dict[str, Any],
                now: float) -> None:
        chg = 100 * (m["px"] / pos["entry_px"] - 1)
        reason = None
        if chg >= self.cfg.tp_pct:
            reason = "take_profit"
        elif chg <= -self.cfg.sl_pct:
            reason = "stop_loss"
        elif now - pos["entry_ts"] > self.cfg.max_hold_min * 60:
            reason = "max_hold"
        if reason:
            self.book(strat)["pending"][mint] = {
                "side": "sell", "venue": m["venue"], "symbol": pos["symbol"],
                "reason": reason, "signal_px": m["px"], "drops": 0,
                "trigger_px": pos["entry_px"] * (1 + self.cfg.tp_pct / 100)}

    # ---------------- fills ----------------
    def _execute(self, strat: str, mint: str, m: dict[str, Any], now: float) -> None:
        b = self.book(strat)
        o = b["pending"][mint]
        fr = self.fr[strat]
        outcome = fr.outcome()
        if outcome == "dropped":
            o["drops"] += 1
            if o["side"] == "buy" and o["drops"] > self.cfg.max_drop_retries:
                del b["pending"][mint]
                self._ev({"event": "fail", "strategy": strat, "mint": mint,
                          "symbol": o["symbol"], "reason": "tx_dropped",
                          "fee_sol": 0.0}, now)
            return
        fee = fr.fee()
        self._charge(strat, fee)
        if o["side"] == "sell":
            pos = b["positions"][mint]
            pos["fees_sol"] += fee
            if outcome == "failed":
                pos["sell_fails"] = pos.get("sell_fails", 0) + 1
                return  # retry at the next poll
            self._close(strat, mint, pos, o, m, now)
            return
        if outcome == "failed":
            b["realized_sol"] = round(b["realized_sol"] - fee, 6)
            del b["pending"][mint]
            self._ev({"event": "fail", "strategy": strat, "mint": mint,
                      "symbol": o["symbol"], "reason": "tx_failed",
                      "fee_sol": round(fee, 6)}, now)
            return
        moved = 100 * (m["px"] / o["signal_px"] - 1)
        if moved > self.cfg.slippage_pct:
            b["realized_sol"] = round(b["realized_sol"] - fee, 6)
            del b["pending"][mint]
            self._ev({"event": "fail", "strategy": strat, "mint": mint,
                      "symbol": o["symbol"], "reason": "tx_revert_slippage",
                      "moved_pct": round(moved, 2), "fee_sol": round(fee, 6)}, now)
            return
        mev = fr.sandwich_pct(max(0.0, self.cfg.slippage_pct - max(moved, 0.0)))
        tokens = m_buy(m, o["size_sol"], self.cfg.pool_fee_pct) * (1 - mev / 100)
        mev_sol = o["size_sol"] * mev / 100
        b["mev_sol"] = round(b["mev_sol"] + mev_sol, 6)
        del b["pending"][mint]
        cand = self.s["candidates"].get(mint, {})
        b["positions"][mint] = {
            "symbol": o["symbol"], "venue": m["venue"], "tokens": tokens,
            "cost_sol": o["size_sol"], "entry_px": o["size_sol"] / tokens,
            "entry_ts": now, "fees_sol": fee, "mev_sol": mev_sol,
            "drops": o["drops"], "last_px": m["px"], "last_ts": now,
            "metrics": cand.get("metrics", {})}
        mig = self.s["migrated"].get(mint)
        self._ev({"event": "open", "strategy": strat, "mint": mint,
                  "symbol": o["symbol"], "venue": m["venue"],
                  "size_sol": o["size_sol"], "chase_pct": round(moved, 2),
                  "mev_pct": round(mev, 2), "fee_sol": round(fee, 6),
                  "secs_after_migration": round(now - mig) if mig else None,
                  "real_sol": round(m["v_sol"] - VIRTUAL_SOL_INIT, 2)
                  if m["venue"] == "curve" else None}, now)

    def _close(self, strat: str, mint: str, pos: dict[str, Any], o: dict[str, Any],
               m: dict[str, Any], now: float) -> None:
        b = self.book(strat)
        proceeds = m_sell(m, pos["tokens"], self.cfg.pool_fee_pct)
        if o["reason"] == "take_profit" and m["px"] > o["trigger_px"]:
            proceeds *= o["trigger_px"] / m["px"]  # no credit for a gap past the trigger
        pnl = proceeds - pos["cost_sol"] - pos["fees_sol"]
        b["realized_sol"] = round(b["realized_sol"] + pnl, 6)
        del b["pending"][mint]
        del b["positions"][mint]
        self._ev({"event": "close", "strategy": strat, "mint": mint,
                  "symbol": pos["symbol"], "exit_reason": o["reason"],
                  "entry_venue": "curve" if strat == "pre" else "pool",
                  "exit_venue": m["venue"], "size_sol": pos["cost_sol"],
                  "pnl_sol": round(pnl, 6),
                  "net_pct": round(100 * pnl / pos["cost_sol"], 2),
                  "fees_sol": round(pos["fees_sol"], 6),
                  "mev_sol": round(pos["mev_sol"], 6), "drops": pos["drops"],
                  "sell_fails": pos.get("sell_fails", 0),
                  "hold_s": round(now - pos["entry_ts"]),
                  **{k: pos["metrics"].get(k) for k in
                     ("fees_sol_paid", "holders", "top1_pct", "top10_pct")}}, now)

    def close_unpriced(self, strat: str, mint: str, now: float) -> None:
        """No price for MIGR_FEED_LOST_S: write the position off at its last price
        less 25% (we could not have sold it cleanly either)."""
        b = self.book(strat)
        pos = b["positions"].pop(mint)
        b["pending"].pop(mint, None)
        proceeds = pos["tokens"] * pos["last_px"] * 0.75
        pnl = proceeds - pos["cost_sol"] - pos["fees_sol"]
        b["realized_sol"] = round(b["realized_sol"] + pnl, 6)
        self._ev({"event": "close", "strategy": strat, "mint": mint,
                  "symbol": pos["symbol"], "exit_reason": "feed_lost",
                  "size_sol": pos["cost_sol"], "pnl_sol": round(pnl, 6),
                  "net_pct": round(100 * pnl / pos["cost_sol"], 2),
                  "fees_sol": round(pos["fees_sol"], 6),
                  "mev_sol": round(pos["mev_sol"], 6), "drops": pos["drops"],
                  "sell_fails": pos.get("sell_fails", 0),
                  "hold_s": round(now - pos["entry_ts"])}, now)

    def on_tick(self, now: float) -> None:
        for strat in STRATS:
            for mint, pos in list(self.book(strat)["positions"].items()):
                if now - pos["last_ts"] > self.cfg.feed_lost_s:
                    self.close_unpriced(strat, mint, now)

    def wants_pool_price(self, mint: str, now: float) -> bool:
        if any(mint in self.book(s)["positions"] or mint in self.book(s)["pending"]
               for s in STRATS):
            return True
        cand = self.s["candidates"].get(mint)
        t_mig = self.s["migrated"].get(mint)
        o = self.s["outcomes"].get(mint)
        if (cand and t_mig is not None and not (o and o["done"])
                and now - t_mig <= self.cfg.outcome_min * 60 + 300):
            return True
        return bool(cand and cand["passed"] and t_mig is not None
                    and mint not in self.book("post")["traded"]
                    and now - t_mig <= self.cfg.post_window_s + 60)


# =============================================================================
# Comparison
# =============================================================================
def read_log(path: str | None = None, since: float = 0.0) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        with open(path or LOG_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("ts", 0) >= since:
                    out.append(r)
    except OSError:
        pass
    return out


def summarize(events: list[dict[str, Any]], book: dict[str, Any], strat: str,
              sol_usd: float) -> dict[str, Any]:
    closes = [e for e in events if e.get("event") == "close" and e.get("strategy") == strat]
    fails = [e for e in events if e.get("event") == "fail" and e.get("strategy") == strat]
    misses = [e for e in events if e.get("event") == "miss" and e.get("strategy") == strat]
    wins = [c for c in closes if c["pnl_sol"] > 0]
    losses = [c for c in closes if c["pnl_sol"] <= 0]
    net = sum(c["pnl_sol"] for c in closes) - sum(f.get("fee_sol", 0) for f in fails)
    gross_win = sum(c["pnl_sol"] for c in wins)
    gross_loss = -sum(c["pnl_sol"] for c in losses)
    n = len(closes)
    seed = book.get("seed_sol") or 0.0
    return {
        "strategy": strat, "trades": n, "wins": len(wins), "losses": len(losses),
        "loss_rate": round(100 * len(losses) / n, 1) if n else None,
        "net_sol": round(net, 4), "net_usd": round(net * sol_usd, 2),
        "return_pct": round(100 * net / seed, 1) if seed else None,
        "avg_win_pct": round(sum(c["net_pct"] for c in wins) / len(wins), 1) if wins else None,
        "avg_loss_pct": round(sum(c["net_pct"] for c in losses) / len(losses), 1)
        if losses else None,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "friction_sol": round(book.get("fees_sol", 0.0) + book.get("mev_sol", 0.0), 4),
        "failed_buys": len(fails), "missed": len(misses),
        "open_now": len(book.get("positions", {})),
        "balance_sol": round(seed + book.get("realized_sol", 0.0), 4),
        "balance_usd": round((seed + book.get("realized_sol", 0.0)) * sol_usd, 2),
    }


def verdict(pre: dict[str, Any], post: dict[str, Any], min_trades: int) -> str:
    if pre["trades"] < min_trades or post["trades"] < min_trades:
        return (f"Not enough trades yet to call it: before {pre['trades']}, after "
                f"{post['trades']} (need {min_trades} each).")
    if pre["net_sol"] <= 0 and post["net_sol"] <= 0:
        return ("Neither has an edge yet: both lose money after costs "
                f"(before {pre['net_sol']:+.3f} SOL, after {post['net_sol']:+.3f} SOL).")
    win, lose = (pre, post) if pre["net_sol"] >= post["net_sol"] else (post, pre)
    name = {"pre": "Buying before migration", "post": "Buying after migration"}
    return (f"{name[win['strategy']]} has the edge: {win['net_sol']:+.3f} SOL "
            f"(${win['net_usd']:+.2f}) after costs, losing {win['loss_rate']}% of trades, "
            f"vs {lose['net_sol']:+.3f} SOL losing {lose['loss_rate']}%.")


def head_to_head(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Coins both strategies traded: which entry did better on the same coin."""
    by: dict[str, dict[str, float]] = {}
    for e in events:
        if e.get("event") == "close":
            by.setdefault(e["mint"], {})[e["strategy"]] = e["pnl_sol"]
    both = {m: v for m, v in by.items() if "pre" in v and "post" in v}
    pre_better = sum(1 for v in both.values() if v["pre"] > v["post"])
    return {"coins": len(both), "pre_better": pre_better,
            "post_better": len(both) - pre_better}


def comparison(state: dict[str, Any], sol_usd: float, min_trades: int,
               events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    books = state.get("books") or {}
    since = min((b.get("book_start", 0) for b in books.values()), default=0)
    events = read_log(since=since) if events is None else events
    s = {k: summarize(events, books.get(k, {}), k, sol_usd) for k in STRATS}
    return {"pre": s["pre"], "post": s["post"],
            "verdict": verdict(s["pre"], s["post"], min_trades),
            "head_to_head": head_to_head(events)}


# =============================================================================
# Live runner (free data: pump.fun API, Dexscreener, your RPC)
# =============================================================================
COINS_URL = ("https://frontend-api-v3.pump.fun/coins?offset={offset}&limit=50"
             "&sort=last_trade_timestamp&order=DESC&includeNsfw=true")
COIN_URL = "https://frontend-api-v3.pump.fun/coins/{mint}"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
      "Accept": "application/json"}


def _get_json(url: str) -> Any:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def _log(rec: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def load_state(cfg: Cfg, filters: Filters, sol_usd: float) -> dict[str, Any]:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as fh:
                s: dict[str, Any] = json.load(fh)
            if s.get("books", {}).get("pre", {}).get("seed_usd") == cfg.seed_usd:
                s["cfg"], s["filters"] = cfg.as_dict(), filters.as_dict()
                return s
        except (OSError, ValueError):
            pass
    now = time.time()
    return {"books": {k: new_book(cfg.seed_usd, sol_usd, now) for k in STRATS},
            "candidates": {}, "migrated": {}, "cfg": cfg.as_dict(),
            "filters": filters.as_dict()}


def save_state(s: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(s, fh, indent=1)
    os.replace(tmp, STATE_FILE)


class Runner:
    def __init__(self) -> None:
        self.cfg = Cfg()
        self.flt = Filters()
        px = sol_usd_price()
        if not px:
            raise SystemExit("Couldn't get the SOL price. Add SOL_USD=<price> to .env.")
        self.sol_usd = px
        self.state = load_state(self.cfg, self.flt, px)
        fr = {k: FrictionModel() for k in STRATS}
        self.core = Compare(self.state, self.cfg, self.flt, fr, _log)
        self.pool = ThreadPoolExecutor(max_workers=8)
        self.tracked: dict[str, dict[str, Any]] = {}
        self.rpc = self._make_rpc()

    def _make_rpc(self) -> Any:
        from watcher.rpc import Budget, Rpc
        from watcher.settings import Settings

        st = Settings()
        budget = Budget(int(_f("MIGR_RPC_CAP", 3000)), st.data_dir / "migr_rpc_budget.json")
        return Rpc(st.rpc_url, min(st.rps, 3.0), budget)

    async def _j(self, url: str) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self.pool, _get_json, url)

    async def discovery_loop(self) -> None:
        while True:
            for page in range(3):
                try:
                    coins = await self._j(COINS_URL.format(offset=page * 50))
                except Exception:
                    continue
                for c in coins or []:
                    mint = c.get("mint")
                    rs = (c.get("real_sol_reserves") or 0) / 1e9
                    if (not mint or mint in self.tracked or c.get("complete")
                            or c.get("pump_swap_pool") or c.get("is_banned")
                            or not (self.cfg.watch_min_sol <= rs < GRADUATION_REAL_SOL)
                            or len(self.tracked) >= 20):
                        continue
                    self.tracked[mint] = {"symbol": c.get("symbol", "?"), "coin": c,
                                          "seen": time.time(), "migrated": False,
                                          "checking": False}
                    print(f"[MIGR] tracking {c.get('symbol', '?')} ({mint[:8]}) "
                          f"{rs:.1f} SOL", flush=True)
            await asyncio.sleep(20)

    async def _check_filters(self, mint: str, t: dict[str, Any], real_sol: float) -> None:
        c = t["coin"]
        m: dict[str, Any] = {"fees_sol_paid": None, "txns": None, "holders": None,
                             "top1_pct": None, "top10_pct": None}
        try:
            pairs = await asyncio.get_running_loop().run_in_executor(
                self.pool, dex_pairs, mint)
            fees, txns = fees_from_pairs(pairs, self.sol_usd, self.flt.fee_rate_pct)
            m["fees_sol_paid"] = round(fees, 3) if fees is not None else None
            m["txns"] = txns
        except Exception:
            pass
        exclude = {x for x in (c.get("bonding_curve"), c.get("associated_bonding_curve"),
                               c.get("pump_swap_pool")) if x}
        try:
            m["holders"] = await asyncio.wait_for(holder_count(self.rpc, mint), 30)
            top1, top10 = await asyncio.wait_for(top_holder_pcts(self.rpc, mint, exclude), 30)
            m["top1_pct"] = round(top1, 2) if top1 is not None else None
            m["top10_pct"] = round(top10, 2) if top10 is not None else None
        except Exception as e:
            print(f"[MIGR] rpc check failed {t['symbol']}: {type(e).__name__}", flush=True)
        # the filter reads 'fees_sol'; the log keeps the clearer name too
        ok = self.core.on_candidate(mint, t["symbol"], {**m, "fees_sol": m["fees_sol_paid"]},
                                    real_sol, time.time())
        print(f"[MIGR] {t['symbol']} {'PASS' if ok else 'skip'} "
              f"fees={m['fees_sol_paid']} holders={m['holders']} "
              f"top1={m['top1_pct']} top10={m['top10_pct']}", flush=True)

    async def curve_loop(self) -> None:
        while True:
            async def one(mint: str) -> None:
                t = self.tracked.get(mint)
                if not t or t["migrated"]:
                    return
                try:
                    c = await self._j(COIN_URL.format(mint=mint))
                except Exception:
                    return
                if not isinstance(c, dict):
                    return
                t["coin"] = {**t["coin"], **c}
                if c.get("complete") or c.get("pump_swap_pool"):
                    t["migrated"] = True
                    self.core.on_migrated(mint, time.time())
                    print(f"[MIGR] {t['symbol']} migrated", flush=True)
                    return
                v_sol = (c.get("virtual_sol_reserves") or 0) / 1e9
                v_tok = (c.get("virtual_token_reserves") or 0) / 1e6
                if v_sol <= 0 or v_tok <= 0:
                    return
                real_sol = v_sol - VIRTUAL_SOL_INIT
                if (real_sol >= self.cfg.decision_sol and not t["checking"]
                        and mint not in self.state["candidates"]):
                    t["checking"] = True
                    asyncio.get_running_loop().create_task(
                        self._check_filters(mint, t, real_sol))
                self.core.on_market(mint, t["symbol"], curve_market(v_sol, v_tok),
                                    time.time())

            await asyncio.gather(*(one(m) for m in list(self.tracked)))
            await asyncio.sleep(3)

    async def pool_loop(self) -> None:
        while True:
            now = time.time()
            for mint, t in list(self.tracked.items()):
                if not t["migrated"]:
                    continue
                if not self.core.wants_pool_price(mint, now):
                    if now - t["seen"] > 3600:
                        del self.tracked[mint]
                    continue
                try:
                    pairs = await asyncio.get_running_loop().run_in_executor(
                        self.pool, dex_pairs, mint)
                except Exception:
                    continue
                p = pool_from_pairs(pairs)
                if p:
                    self.core.on_market(mint, t["symbol"], pool_market(p), time.time())
            await asyncio.sleep(5)

    async def housekeeping_loop(self) -> None:
        last_px = time.time()
        while True:
            if os.path.exists(KILL_FILE):
                print("[MIGR] kill file found, stopping", flush=True)
                save_state(self.state)
                os._exit(0)
            now = time.time()
            self.core.on_tick(now)
            # drop curve coins that went cold and hold nothing
            for mint, t in list(self.tracked.items()):
                busy = any(mint in self.state["books"][s]["positions"]
                           or mint in self.state["books"][s]["pending"] for s in STRATS)
                if not t["migrated"] and not busy and now - t["seen"] > 3 * 3600:
                    del self.tracked[mint]
            if now - last_px > 600:
                self.sol_usd = sol_usd_price() or self.sol_usd
                last_px = now
            save_state(self.state)
            await asyncio.sleep(5)

    async def run(self) -> None:
        print(f"[MIGR] paper test: before vs after migration, ${self.cfg.seed_usd:.0f} each",
              flush=True)
        print(f"[MIGR] filters: {self.flt.as_dict()}", flush=True)
        print(f"[MIGR] friction: {FrictionModel().describe()}", flush=True)
        if "helius" not in self.rpc.url:
            print("[MIGR] WARNING: no Helius key, so holder count can't be read. Add a free "
                  "HELIUS_API_KEY to .env, or set MIGR_UNKNOWN=allow to skip that filter.",
                  flush=True)
        await asyncio.gather(self.discovery_loop(), self.curve_loop(), self.pool_loop(),
                             self.housekeeping_loop())


def print_report() -> None:
    cfg = Cfg()
    try:
        with open(STATE_FILE) as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        print("No paper run yet. Start it with: python -m tools.migration_compare")
        return
    px = sol_usd_price() or state["books"]["pre"]["sol_usd_at_start"]
    c = comparison(state, px, cfg.min_trades)
    rows = [("trades", "trades"), ("loss rate %", "loss_rate"), ("net SOL", "net_sol"),
            ("net $", "net_usd"), ("return %", "return_pct"), ("avg win %", "avg_win_pct"),
            ("avg loss %", "avg_loss_pct"), ("profit factor", "profit_factor"),
            ("friction SOL", "friction_sol"), ("failed buys", "failed_buys"),
            ("missed", "missed"), ("open now", "open_now"), ("balance $", "balance_usd")]
    print(f"{'':16}{'BEFORE migration':>18}{'AFTER migration':>18}")
    for label, k in rows:
        print(f"{label:16}{c['pre'][k]!s:>18}{c['post'][k]!s:>18}")
    h = c["head_to_head"]
    print(f"\nSame coin, both traded: {h['coins']} (before better {h['pre_better']}, "
          f"after better {h['post_better']})")
    print(f"\n{c['verdict']}")


def print_calibration() -> None:
    from tools.migr_calibrate import calibrate, format_report
    print(format_report(calibrate(read_log())))


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "report":
        print_report()
        return
    if len(sys.argv) > 1 and sys.argv[1] == "calibrate":
        print_calibration()
        return
    asyncio.run(Runner().run())


if __name__ == "__main__":
    main()
