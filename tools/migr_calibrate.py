"""Set the migration filters from coins you actually watched, not from guesses.

Every coin the paper test checks gets its fees paid, holder count and top-holder
share logged at decision time, whether it passed the filters or not (event
"filter"). After it migrates, the test keeps reading its PumpSwap price for
MIGR_OUTCOME_MIN minutes and logs what happened (event "outcome"):

  win   price rose MIGR_TP_PCT% above its first PumpSwap price before it fell
        MIGR_SL_PCT% below it
  loss  it fell MIGR_SL_PCT% first
  flat  neither within the window

This module joins the two and, for each signal, reports where winners and losers
sat and the threshold that keeps about 80% of winners. Thresholds only print once
there are at least MIN_EACH winners and MIN_EACH losers.

Run:  python -m tools.migration_compare calibrate
"""

from __future__ import annotations

from typing import Any

MIN_EACH = 10
KEEP_WINNERS = 0.80

# (log key, "min" or "max", .env name, label)
SIGNALS = (
    ("fees_sol_paid", "min", "MIGR_MIN_FEES_SOL", "fees paid (SOL)"),
    ("holders", "min", "MIGR_MIN_HOLDERS", "holders"),
    ("top1_pct", "max", "MIGR_MAX_TOP1_PCT", "top holder %"),
    ("top10_pct", "max", "MIGR_MAX_TOP10_PCT", "top 10 holders %"),
)


def _pct(vals: list[float], q: float) -> float:
    s = sorted(vals)
    return s[round(q * (len(s) - 1))]


def _median(vals: list[float]) -> float | None:
    return _pct(vals, 0.5) if vals else None


def labelled(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per coin with both a filter reading and an outcome."""
    metrics: dict[str, dict[str, Any]] = {}
    outcomes: dict[str, dict[str, Any]] = {}
    for e in events:
        if e.get("event") == "filter":
            metrics[e["mint"]] = e
        elif e.get("event") == "outcome":
            outcomes[e["mint"]] = e
    return [{**metrics[m], "result": o["result"], "max_gain_pct": o.get("max_gain_pct"),
             "max_drop_pct": o.get("max_drop_pct")}
            for m, o in outcomes.items() if m in metrics]


def calibrate(events: list[dict[str, Any]], min_each: int = MIN_EACH) -> dict[str, Any]:
    rows = labelled(events)
    wins = [r for r in rows if r["result"] == "win"]
    losses = [r for r in rows if r["result"] == "loss"]
    out: dict[str, Any] = {"coins": len(rows), "wins": len(wins), "losses": len(losses),
                           "flat": len(rows) - len(wins) - len(losses),
                           "min_each": min_each, "signals": []}
    for key, kind, env, label in SIGNALS:
        wv = [float(r[key]) for r in wins if r.get(key) is not None]
        lv = [float(r[key]) for r in losses if r.get(key) is not None]
        sig: dict[str, Any] = {"key": key, "env": env, "label": label, "kind": kind,
                               "n_win": len(wv), "n_loss": len(lv),
                               "win_median": _median(wv), "loss_median": _median(lv),
                               "ready": len(wv) >= min_each and len(lv) >= min_each}
        if sig["ready"]:
            if kind == "min":
                thr = _pct(wv, 1 - KEEP_WINNERS)
                kept = sum(1 for v in wv if v >= thr)
                cut = sum(1 for v in lv if v < thr)
            else:
                thr = _pct(wv, KEEP_WINNERS)
                kept = sum(1 for v in wv if v <= thr)
                cut = sum(1 for v in lv if v > thr)
            sig.update({"threshold": round(thr, 2),
                        "keeps_win_pct": round(100 * kept / len(wv)),
                        "cuts_loss_pct": round(100 * cut / len(lv))})
            sig["separates"] = sig["cuts_loss_pct"] >= 25
        out["signals"].append(sig)
    return out


def format_report(c: dict[str, Any]) -> str:
    lines = [f"Coins watched through migration: {c['coins']} "
             f"(winners {c['wins']}, losers {c['losses']}, flat {c['flat']})"]
    if c["wins"] < c["min_each"] or c["losses"] < c["min_each"]:
        lines.append(f"Need at least {c['min_each']} winners and {c['min_each']} losers "
                     "before suggesting thresholds. Leave the test running.")
    for s in c["signals"]:
        wm = "-" if s["win_median"] is None else round(s["win_median"], 2)
        lm = "-" if s["loss_median"] is None else round(s["loss_median"], 2)
        line = f"  {s['label']:18} winners median {wm!s:>8}  losers median {lm!s:>8}"
        if s["ready"]:
            sign = ">=" if s["kind"] == "min" else "<="
            line += (f"  -> {s['env']}={s['threshold']}  ({sign}; keeps {s['keeps_win_pct']}% "
                     f"of winners, cuts {s['cuts_loss_pct']}% of losers)")
            if not s["separates"]:
                line += "  barely separates them"
        lines.append(line)
    return "\n".join(lines)
