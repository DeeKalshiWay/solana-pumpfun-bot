"""
analytics/go_live_gate.py

Reads a strategy's local paper book (logs/) and emits a pass/fail verdict
on the criteria you need to hit before risking real money.

Default: the graduation sniper
------------------------------
Reads logs/graduation_trades.jsonl, written by tools/graduation_sniper.py.
Only closes tagged era "scalp_v4" are judged: the scalp-only exits under the
2026-12-15 cost model. scalp_v3 closes mix in fills from before those costs,
and the 54 oldest trades had a different exit structure, so neither is ever
pooled in. Every check must pass:

1. The log exists and every line in it is readable.
2. ≥ 30 closed trades AND a win rate strictly above 60%. This rule was
   written before the data came in (Trigger 6), so there is no flag or env
   var to loosen it.
3. EV per trade > 0.
4. PnL-weighted WR breakeven: avg_win × WR > |avg_loss| × (1-WR).
5. No single ticker contributes > MAX_SYMBOL_PCT (default 25%) of total PnL.

rug_memory and auto_tuner belong to the main bot, so they are not checked.
Anything that can't be evaluated is a fail, never a pass.

--strategy main: the original bot
---------------------------------
1. EV per trade > 0 after ≥ MIN_TRADES (default 200).
2. PnL-weighted WR breakeven, as above.
3. Symbol concentration, as above.
4. rug_memory has accumulated ≥ MIN_RUG_RECORDS (default 5) patterns
   — proves the learn-from-losers loop has data to act on.
5. auto_tuner.adjustment_count ≥ MIN_AUTO_TUNES (default 5) AND
   |offset| ≤ MAX_OFFSET (default 10) — proves the WR signal moved the
   threshold AND didn't oscillate wildly.

Usage
-----
    python -m analytics.go_live_gate              # graduation sniper
    python -m analytics.go_live_gate --json
    python -m analytics.go_live_gate --logs-dir /path/to/other/logs
    python -m analytics.go_live_gate --strategy main --min-trades 100

Exit codes
----------
    0 = GO (every criterion passes)
    1 = NO-GO (any fail; for the sniper, missing or bad data too)
    2 = INSUFFICIENT DATA (--strategy main only)

Notes
-----
- A GO covers only the strategy named in the output. This tool reports; it
  does not switch live trading on.
- Reads directly from logs/ files + the bot's modules. Does NOT poll the
  HTTP dashboard, so it works whether the bot is running or not.
- Designed to be checked into git so the gate is the same artifact the
  operator and reviewer both see.
"""

from __future__ import annotations

import argparse
import json as _json
import math
import os
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from analyzer.auto_tuner import auto_tuner  # noqa: E402
from analyzer.rug_memory import rug_memory  # noqa: E402
from logger.trade_db import get_trade_db  # noqa: E402

# ── Defaults (env-overridable so a forgiving "warm-up" pass is one
#    env var away) ────────────────────────────────────────────────────────────
DEFAULT_MIN_TRADES     = int(os.environ.get("GATE_MIN_TRADES",     200))
DEFAULT_MAX_SYMBOL_PCT = float(os.environ.get("GATE_MAX_SYMBOL_PCT", 0.25))
DEFAULT_MIN_RUG_RECORDS = int(os.environ.get("GATE_MIN_RUG_RECORDS", 5))
DEFAULT_MIN_AUTO_TUNES = int(os.environ.get("GATE_MIN_AUTO_TUNES",  5))
DEFAULT_MAX_OFFSET     = int(os.environ.get("GATE_MAX_OFFSET",      10))

# ── Graduation sniper ────────────────────────────────────────────────────────
# Pinned here rather than imported: if the sniper bumps its era, the rule has
# to be re-decided for the new structure, not silently carried over. A test
# checks that these still match tools/graduation_sniper.py.
SNIPER_LOG_NAME     = "graduation_trades.jsonl"
SNIPER_ERA          = "scalp_v4"
SNIPER_MIN_CLOSES   = 30
SNIPER_MIN_WIN_RATE = 0.60      # must be strictly above


@dataclass
class Verdict:
    name:    str
    passed:  bool | None        # None = insufficient data
    detail:  str

    @property
    def symbol(self) -> str:
        return {True: "✓", False: "✗", None: "·"}[self.passed]


# ── Individual checks ────────────────────────────────────────────────────────

def _check_ev_per_trade(trades: list[dict], min_trades: int) -> Verdict:
    n = len(trades)
    if n == 0:
        return Verdict("1. EV per trade > 0", None,
                       f"no trades on disk yet — need ≥ {min_trades}")
    if n < min_trades:
        return Verdict("1. EV per trade > 0", None,
                       f"only {n} trades — need ≥ {min_trades} for a real read")
    total = sum(float(t.get("pnl_sol", 0) or 0) for t in trades)
    ev = total / n
    passed = ev > 0
    return Verdict("1. EV per trade > 0", passed,
                   f"{n} trades · total {total:+.4f} SOL · EV {ev:+.5f} SOL/trade")


def _check_payoff_breakeven(trades: list[dict]) -> Verdict:
    """avg_win × WR > |avg_loss| × (1-WR). Treats pnl_sol == 0 as a tie
    (excluded from both sides)."""
    if not trades:
        return Verdict("2. Payoff > breakeven", None, "no trades on disk yet")
    wins   = [float(t["pnl_sol"]) for t in trades if float(t.get("pnl_sol", 0) or 0) >  0]
    losses = [float(t["pnl_sol"]) for t in trades if float(t.get("pnl_sol", 0) or 0) <  0]
    if not wins or not losses:
        return Verdict("2. Payoff > breakeven", None,
                       f"need both wins ({len(wins)}) and losses ({len(losses)}) > 0")
    avg_win   = sum(wins)   / len(wins)
    avg_loss  = sum(losses) / len(losses)    # negative
    n         = len(wins) + len(losses)
    wr        = len(wins) / n
    expected  = avg_win * wr + avg_loss * (1 - wr)   # ev per trade with non-tie pop
    passed    = expected > 0
    return Verdict("2. Payoff > breakeven", passed,
                   f"WR {wr:.1%} · avg_win {avg_win:+.4f} · avg_loss {avg_loss:+.4f} "
                   f"→ EV {expected:+.5f} SOL/trade")


def _check_symbol_concentration(trades: list[dict], max_pct: float) -> Verdict:
    """No single symbol contributes > max_pct of total POSITIVE PnL (or of
    the absolute total). Reported against absolute total so a small
    positive sum with one big winner doesn't game the ratio."""
    if not trades:
        return Verdict("3. No symbol > 25% of PnL", None, "no trades on disk yet")
    per_sym: dict[str, float] = defaultdict(float)
    for t in trades:
        per_sym[t.get("symbol", "???")] += float(t.get("pnl_sol", 0) or 0)
    total_abs = sum(abs(v) for v in per_sym.values())
    if total_abs == 0:
        return Verdict("3. No symbol > 25% of PnL", None,
                       "no PnL movement on either side yet")
    top_sym, top_pnl = max(per_sym.items(), key=lambda kv: abs(kv[1]))
    share = abs(top_pnl) / total_abs
    passed = share <= max_pct
    return Verdict("3. No symbol > 25% of PnL", passed,
                   f"top sym {top_sym} = {share:.1%} of |total| "
                   f"({top_pnl:+.4f} of {total_abs:.4f} SOL) · cap {max_pct:.0%}")


def _check_rug_memory(min_records: int) -> Verdict:
    s = rug_memory.stats()
    total = int(s.get("total_rugs", 0))
    if total == 0:
        return Verdict("4. rug_memory accumulating", None,
                       f"0 patterns recorded — need ≥ {min_records}")
    passed = total >= min_records
    return Verdict("4. rug_memory accumulating", passed,
                   f"{total} rug patterns across {s.get('unique_sigs', 0)} signature buckets "
                   f"· need ≥ {min_records}")


def _check_auto_tuner(min_adjustments: int, max_offset: int) -> Verdict:
    s = auto_tuner.stats()
    n      = int(s.get("adjustment_count", 0))
    offset = int(s.get("offset", 0))
    if n == 0:
        return Verdict("5. auto_tuner exercised", None,
                       "0 adjustments — auto-tune hasn't fired yet")
    if n < min_adjustments:
        return Verdict("5. auto_tuner exercised", None,
                       f"only {n} adjustments — need ≥ {min_adjustments}")
    passed = abs(offset) <= max_offset
    return Verdict("5. auto_tuner exercised", passed,
                   f"{n} adjustments · offset {offset:+d} "
                   f"(cap |{max_offset}|) · effective {s.get('effective')}/100")


# ── Graduation sniper checks ─────────────────────────────────────────────────

class SniperDataError(Exception):
    """The sniper's paper book can't be trusted as a basis for a verdict."""


def load_sniper_closes(path: Path) -> tuple[list[dict], int]:
    """Return (scalp_v4 closes, number of closes from other eras).

    Raises SniperDataError on anything unreadable. A line we can't parse
    might be a loss, so skipping it could turn a NO-GO into a GO.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise SniperDataError(f"no paper book at {path}") from None
    except (OSError, UnicodeDecodeError) as e:
        raise SniperDataError(f"can't read {path}: {e}") from e
    if not text.strip():
        raise SniperDataError(f"{path} is empty")

    closes: list[dict] = []
    other_eras = 0
    for lineno, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            rec = _json.loads(line)
        except ValueError:
            raise SniperDataError(f"line {lineno} of {path} is not valid JSON") from None
        if not isinstance(rec, dict) or not isinstance(rec.get("event"), str):
            raise SniperDataError(f"line {lineno} of {path} is not an event record")
        if rec["event"] != "close":
            continue
        if rec.get("era") != SNIPER_ERA:
            other_eras += 1
            continue
        pnl = rec.get("pnl_sol")
        if isinstance(pnl, bool) or not isinstance(pnl, (int, float)) or not math.isfinite(pnl):
            raise SniperDataError(f"line {lineno} of {path}: close has no usable pnl_sol ({pnl!r})")
        if not isinstance(rec.get("symbol"), str):
            raise SniperDataError(f"line {lineno} of {path}: close has no symbol")
        closes.append(rec)
    return closes, other_eras


def _check_sniper_win_rate(closes: list[dict]) -> Verdict:
    name = "2. Win rate > 60% on ≥ 30"
    n = len(closes)
    if n < SNIPER_MIN_CLOSES:
        return Verdict(name, False,
                       f"only {n} {SNIPER_ERA} closes — need ≥ {SNIPER_MIN_CLOSES}")
    wins = sum(1 for t in closes if t["pnl_sol"] > 0)
    wr = wins / n
    return Verdict(name, wr > SNIPER_MIN_WIN_RATE,
                   f"{wins}/{n} wins = {wr:.1%} · need > {SNIPER_MIN_WIN_RATE:.0%}")


def run_sniper_gate(log_path: Path, *,
                    max_symbol_pct: float = DEFAULT_MAX_SYMBOL_PCT) -> list[Verdict]:
    data_check = "1. Paper book readable"
    try:
        closes, other_eras = load_sniper_closes(log_path)
    except SniperDataError as e:
        return [Verdict(data_check, False, str(e))]

    shared = [
        ("3. EV per trade > 0", _check_ev_per_trade(closes, SNIPER_MIN_CLOSES)),
        ("4. Payoff > breakeven", _check_payoff_breakeven(closes)),
        (f"5. No symbol > {max_symbol_pct:.0%} of PnL",
         _check_symbol_concentration(closes, max_symbol_pct)),
    ]
    return [
        Verdict(data_check, True,
                f"{len(closes)} {SNIPER_ERA} closes · "
                f"{other_eras} from other eras ignored"),
        _check_sniper_win_rate(closes),
        # `is True`: "can't evaluate" (None) counts as a fail here.
        *(Verdict(name, v.passed is True, v.detail) for name, v in shared),
    ]


# ── Driver ──────────────────────────────────────────────────────────────────

def run_gate(*,
             min_trades: int     = DEFAULT_MIN_TRADES,
             max_symbol_pct: float = DEFAULT_MAX_SYMBOL_PCT,
             min_rug_records: int  = DEFAULT_MIN_RUG_RECORDS,
             min_auto_tunes: int   = DEFAULT_MIN_AUTO_TUNES,
             max_offset: int       = DEFAULT_MAX_OFFSET) -> list[Verdict]:
    trades = get_trade_db().load_all()
    return [
        _check_ev_per_trade(trades, min_trades),
        _check_payoff_breakeven(trades),
        _check_symbol_concentration(trades, max_symbol_pct),
        _check_rug_memory(min_rug_records),
        _check_auto_tuner(min_auto_tunes, max_offset),
    ]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[1] if __doc__ else "")
    p.add_argument("--strategy", choices=("sniper", "main"), default="sniper",
                   help="which paper book to judge (default: graduation sniper)")
    p.add_argument("--logs-dir", type=Path, default=None,
                   help="sniper only: directory holding " + SNIPER_LOG_NAME)
    p.add_argument("--max-symbol-pct",  type=float, default=DEFAULT_MAX_SYMBOL_PCT)
    main_only = p.add_argument_group("--strategy main only")
    main_only.add_argument("--min-trades",      type=int)
    main_only.add_argument("--min-rug-records", type=int)
    main_only.add_argument("--min-auto-tunes",  type=int)
    main_only.add_argument("--max-offset",      type=int)
    p.add_argument("--json", action="store_true", help="machine-readable output")
    args = p.parse_args(argv)

    main_overrides = {k: v for k in ("min_trades", "min_rug_records",
                                     "min_auto_tunes", "max_offset")
                      if (v := getattr(args, k)) is not None}
    if args.strategy == "sniper":
        if main_overrides:
            flags = ", ".join("--" + k.replace("_", "-") for k in main_overrides)
            p.error(f"{flags} only applies to --strategy main; the sniper rule is fixed")
        logs_dir = args.logs_dir or ROOT / "logs"
        label = f"graduation sniper ({SNIPER_ERA})"
        verdicts = run_sniper_gate(logs_dir / SNIPER_LOG_NAME,
                                   max_symbol_pct=args.max_symbol_pct)
    else:
        if args.logs_dir is not None:
            p.error("--logs-dir only applies to --strategy sniper")
        label = "main bot"
        verdicts = run_gate(max_symbol_pct=args.max_symbol_pct, **main_overrides)

    if args.json:
        print(_json.dumps([{"name": v.name, "passed": v.passed, "detail": v.detail}
                           for v in verdicts], indent=2))
    else:
        bar = "─" * 76
        print(bar)
        print(f"  GO-LIVE GATE  ·  {label}  ·  fail-shut by default")
        print(bar)
        for v in verdicts:
            print(f"  {v.symbol}  {v.name:<32} {v.detail}")
        print(bar)

    fails = sum(1 for v in verdicts if v.passed is False)
    nones = sum(1 for v in verdicts if v.passed is None)
    if fails > 0:
        if not args.json:
            print(f"  VERDICT: ✗  NO-GO ({fails} hard fail{'s' if fails != 1 else ''})")
        return 1
    if nones > 0:
        if not args.json:
            print(f"  VERDICT: ·  INSUFFICIENT DATA ({nones} criterion not yet evaluable)")
        return 2
    if not args.json:
        print(f"  VERDICT: ✓  GO — all {len(verdicts)} criteria pass for the {label}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
