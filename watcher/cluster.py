"""Cluster alert: several proven wallets buy the same token close together."""

from __future__ import annotations

from collections import defaultdict


class ClusterDetector:
    def __init__(self, min_wallets: int, window_s: float) -> None:
        self.min_wallets = min_wallets
        self.window_s = window_s
        self._buys: dict[str, dict[str, int]] = defaultdict(dict)   # mint -> wallet -> ts
        self._fired: set[str] = set()

    def on_buy(self, wallet: str, mint: str, ts: int) -> list[str] | None:
        """Record a buy. Returns the wallets in the cluster the first time it forms."""
        if mint in self._fired:
            return None
        buys = self._buys[mint]
        buys.setdefault(wallet, ts)
        recent = {w: t for w, t in buys.items() if ts - t <= self.window_s}
        self._buys[mint] = recent
        if len(recent) >= self.min_wallets:
            self._fired.add(mint)
            return sorted(recent, key=recent.__getitem__)
        return None

    def prune(self, now: int) -> None:
        for mint in list(self._buys):
            kept = {w: t for w, t in self._buys[mint].items() if now - t <= self.window_s}
            if kept:
                self._buys[mint] = kept
            else:
                del self._buys[mint]
