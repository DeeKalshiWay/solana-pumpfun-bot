"""Paper outcomes: what each alert would have made if you had bought at alert time."""

from __future__ import annotations

from collections import defaultdict
from typing import Any


def outcome_pct(entry: float, later: float, migrated: bool) -> float | None:
    if entry <= 0:
        return None
    if later <= 0:
        return None if migrated else -1.0  # curve gone without migrating: count as total loss
    return later / entry - 1


def summarize(alerts: list[dict[str, Any]]) -> dict[str, Any]:
    """Hit rates per check time and per wallet, from logs/watcher/alerts.jsonl."""
    clusters = [a for a in alerts if a.get("kind") == "cluster"]
    by_check: dict[str, list[float]] = defaultdict(list)
    by_wallet: dict[str, list[float]] = defaultdict(list)
    for a in clusters:
        for k, v in (a.get("outcomes") or {}).items():
            if v is None:
                continue
            by_check[k].append(v)
            if k == "60m":
                for w in a.get("wallets", []):
                    by_wallet[w].append(v)

    def stats(xs: list[float]) -> dict[str, float]:
        return {"n": len(xs), "hit_rate": sum(x > 0 for x in xs) / len(xs),
                "mean_pct": 100 * sum(xs) / len(xs)}

    flagged = [a for a in clusters if (a.get("rug") or {}).get("flags")]
    return {
        "alerts": len(clusters),
        "with_rug_flags": len(flagged),
        "by_check": {k: stats(v) for k, v in sorted(by_check.items()) if v},
        "by_wallet": {w: stats(v) for w, v in by_wallet.items() if v},
    }
