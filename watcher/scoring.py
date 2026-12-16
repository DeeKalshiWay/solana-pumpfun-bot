"""Score a wallet from its pump.fun trades and decide if it's worth watching.

Copied wallets lose their edge, so a wallet is judged on its recent trades too:
a proven wallet whose last trades slip below the bar goes on probation, and is
dropped if it keeps slipping.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import Any

from watcher.parse import Trade


@dataclass
class Round:
    """One closed position: the buys and sells of a single token."""

    mint: str
    cost: float
    proceeds: float
    entry_mcap: float
    open_ts: int
    close_ts: int

    @property
    def pnl(self) -> float:
        return self.proceeds - self.cost

    @property
    def pct(self) -> float:
        return self.pnl / self.cost if self.cost else 0.0

    @property
    def hold_s(self) -> int:
        return max(0, self.close_ts - self.open_ts)


def rounds(trades: list[Trade]) -> list[Round]:
    """Group trades by token and close a round once 95% of the bag is sold."""
    by_mint: dict[str, list[Trade]] = defaultdict(list)
    for t in sorted(trades, key=lambda t: (t.ts, t.slot)):
        by_mint[t.mint].append(t)
    out: list[Round] = []
    for mint, ts in by_mint.items():
        cost = proceeds = held = peak = 0.0
        first_ts = 0
        entry_mcap = 0.0
        for t in ts:
            if t.side == "buy":
                if held <= 0:
                    first_ts, cost, proceeds, peak = t.ts, 0.0, 0.0, 0.0
                    entry_mcap = t.mcap_sol
                cost += t.sol
                held += t.tokens
                peak = max(peak, held)
            elif held > 0:
                proceeds += t.sol
                held -= min(t.tokens, held)
                if held <= peak * 0.05:
                    out.append(Round(mint, cost, proceeds, entry_mcap, first_ts, t.ts))
                    held = 0.0
    return sorted(out, key=lambda r: r.close_ts)


@dataclass
class WalletScore:
    wallet: str
    closed: int = 0
    win_rate: float = 0.0
    pnl_sol: float = 0.0
    mean_pct: float = 0.0
    median_entry_mcap: float = 0.0
    median_hold_s: float = 0.0
    span_days: float = 0.0
    recent_win_rate: float = 0.0
    recent_pnl_sol: float = 0.0
    status: str = "unproven"      # unproven | qualified | probation | dropped | rugger | mine
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def score_wallet(wallet: str, trades: list[Trade], s: Any, prior_status: str = "") -> WalletScore:
    """Score trades against the bar in settings `s` (see watcher.settings.Settings)."""
    rs = rounds(trades)
    sc = WalletScore(wallet)
    if not rs:
        sc.reasons.append("no closed pump.fun trades")
        return sc
    sc.closed = len(rs)
    sc.win_rate = sum(r.pnl > 0 for r in rs) / len(rs)
    sc.pnl_sol = sum(r.pnl for r in rs)
    sc.mean_pct = statistics.fmean(r.pct for r in rs)
    sc.median_entry_mcap = statistics.median(r.entry_mcap for r in rs)
    sc.median_hold_s = statistics.median(r.hold_s for r in rs)
    sc.span_days = (rs[-1].close_ts - rs[0].open_ts) / 86400
    recent = rs[-s.recent_n:]
    sc.recent_win_rate = sum(r.pnl > 0 for r in recent) / len(recent)
    sc.recent_pnl_sol = sum(r.pnl for r in recent)

    checks = [
        (sc.closed >= s.min_closed, f"only {sc.closed} closed trades"),
        (sc.win_rate >= s.min_win_rate, f"win rate {sc.win_rate:.0%}"),
        (sc.pnl_sol >= s.min_pnl_sol, f"PnL {sc.pnl_sol:+.2f} SOL"),
        (sc.median_hold_s >= s.min_median_hold_s, "holds too short (bot or sniper)"),
        (sc.span_days >= s.min_span_days, f"history spans {sc.span_days:.1f} days"),
    ]
    sc.reasons = [why for ok, why in checks if not ok]
    long_run_ok = not sc.reasons
    recent_ok = sc.recent_win_rate >= s.min_win_rate and sc.recent_pnl_sol > 0

    if long_run_ok and recent_ok:
        sc.status = "qualified"
    elif long_run_ok or prior_status in ("qualified", "probation"):
        # Edge fading: was good, recent trades slipping.
        sc.status = "probation" if prior_status != "probation" or recent_ok else "dropped"
        if not recent_ok:
            sc.reasons.append(
                f"recent {len(recent)} trades: {sc.recent_win_rate:.0%} wins, "
                f"{sc.recent_pnl_sol:+.2f} SOL"
            )
    return sc
