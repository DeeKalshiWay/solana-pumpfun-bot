"""Rug pull catcher: a 0-100 risk score for new pump.fun coins. Detection only.

It never trades, signs or sends anything. It reads the free PumpPortal launch feed
and public chain data, and tells you which coins look set up to rug so you can stay out.

Two levels, both free:

- quick score (0 RPC calls) on every launch, from the create event alone:
  known rugger, a big dev bag, a creator launching coin after coin, a copycat name.
- full score (about 15-30 RPC calls) on coins you are about to act on, like cluster
  alerts or `python -m watcher rugcheck MINT`: adds dev selling, bundled launch-slot
  buyers, fresh-wallet buyers and top-10 concentration.

Bands: under 30 low, 30-59 caution, 60 and up high risk (stay out).
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

from watcher.parse import PUMP_SUPPLY, parse_trade, signer
from watcher.rugs import mint_history, rug_check

# Points per signal. The total is capped at 100.
WEIGHTS: dict[str, int] = {
    "known_rugger": 60,     # alone is enough for HIGH
    "dev_dumped": 30,       # dev sold most of the bag
    "dev_selling": 15,      # dev sold a good part of it
    "bundle": 20,           # several wallets bought in the launch slot
    "bundle_in_top10": 10,  # and they still hold big bags
    "fresh_wallets": 20,    # most early buyers are brand new wallets
    "some_fresh": 10,
    "concentrated": 15,     # top 10 holders own too much
    "dev_bag_big": 15,      # dev bought a big slice at launch
    "dev_bag_mid": 8,
    "serial_launcher": 15,  # creator launched several coins today
    "copycat": 5,           # same name or ticker as a coin from the last hour
}


@dataclass
class RugScore:
    score: int
    band: str
    reasons: list[str] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"score": self.score, "band": self.band, "reasons": self.reasons,
                "checks": self.checks}

    def line(self) -> str:
        icon = {"high": "🚨", "caution": "⚠️"}.get(self.band, "✅")
        why = ": " + "; ".join(self.reasons) if self.reasons else ""
        return f"{icon} Rug risk {self.score}/100 {self.band.upper()}{why}"


def band(score: int, settings: Any) -> str:
    if score >= settings.rug_high:
        return "high"
    if score >= settings.rug_caution:
        return "caution"
    return "low"


class LaunchHistory:
    """What the free launch feed has shown lately: who launched what, and names used."""

    def __init__(self, max_creators: int = 50_000, max_names: int = 20_000) -> None:
        self.by_creator: OrderedDict[str, deque[float]] = OrderedDict()
        self.names: OrderedDict[str, tuple[str, float]] = OrderedDict()  # name -> (mint, ts)
        self.max_creators = max_creators
        self.max_names = max_names

    def record(self, create: dict[str, Any], now: float | None = None) -> None:
        now = now if now is not None else time.time()
        creator = create.get("traderPublicKey") or ""
        if creator:
            q = self.by_creator.pop(creator, deque(maxlen=50))
            q.append(now)
            self.by_creator[creator] = q
            while len(self.by_creator) > self.max_creators:
                self.by_creator.popitem(last=False)
        for key in _name_keys(create):
            self.names.pop(key, None)
            self.names[key] = (create.get("mint") or "", now)
            while len(self.names) > self.max_names:
                self.names.popitem(last=False)

    def launches_24h(self, creator: str, now: float | None = None) -> int:
        """Launches by this creator in the last 24h that the feed has shown so far."""
        now = now if now is not None else time.time()
        return sum(1 for t in self.by_creator.get(creator, ()) if now - t <= 86_400)

    def copycat_of(self, create: dict[str, Any], now: float | None = None) -> str:
        """Mint of another coin with the same name or ticker in the last hour, or ''."""
        now = now if now is not None else time.time()
        mint = create.get("mint") or ""
        for key in _name_keys(create):
            seen = self.names.get(key)
            if seen and seen[0] != mint and now - seen[1] <= 3600:
                return seen[0]
        return ""


def _name_keys(create: dict[str, Any]) -> list[str]:
    keys = []
    for k in ("name", "symbol"):
        v = "".join(ch for ch in str(create.get(k) or "").lower() if ch.isalnum())
        if len(v) >= 3:
            keys.append(f"{k}:{v}")
    return keys


def score_signals(sig: dict[str, Any], settings: Any) -> RugScore:
    """Turn measured signals into a score. Pure, so it is easy to test and tune."""
    pts = 0
    reasons: list[str] = []

    def hit(key: str, why: str) -> None:
        nonlocal pts
        pts += WEIGHTS[key]
        reasons.append(why)

    if sig.get("known_rugger"):
        hit("known_rugger", "creator is a known rugger")
    sold = sig.get("dev_sold_frac")
    if sold is not None:
        if sold >= settings.dev_dump_pct:
            hit("dev_dumped", f"dev sold {sold:.0%} of their bag")
        elif sold >= settings.dev_selling_pct:
            hit("dev_selling", f"dev already sold {sold:.0%}")
    bundle = int(sig.get("launch_slot_buyers") or 0)
    if bundle >= settings.linked_min_wallets:
        hit("bundle", f"{bundle} wallets bought in the launch slot (bundle)")
        if int(sig.get("bundle_in_top10") or 0) >= 2:
            hit("bundle_in_top10", f"{sig['bundle_in_top10']} bundle wallets are top-10 holders")
    checked = int(sig.get("fresh_checked") or 0)
    if checked >= 3:
        share = int(sig.get("fresh_count") or 0) / checked
        if share >= settings.fresh_share:
            hit("fresh_wallets", f"{share:.0%} of early buyers are brand-new wallets")
        elif share >= settings.fresh_share / 2:
            hit("some_fresh", f"{share:.0%} of early buyers are brand-new wallets")
    top10 = sig.get("top10_pct")
    if top10 is not None and top10 >= settings.top10_max_pct:
        hit("concentrated", f"top 10 holders own {top10:.0f}%")
    bag = sig.get("dev_bag_pct")
    if bag is not None:
        if bag >= settings.dev_bag_pct:
            hit("dev_bag_big", f"dev bought {bag:.0f}% of supply at launch")
        elif bag >= settings.dev_bag_pct / 2:
            hit("dev_bag_mid", f"dev bought {bag:.0f}% of supply at launch")
    launches = int(sig.get("creator_launches_24h") or 0)
    if launches >= settings.serial_launches:
        hit("serial_launcher", f"creator launched {launches} other coins in 24h")
    if sig.get("copycat_of"):
        hit("copycat", "copies the name of a coin from the last hour")
    score = min(100, pts)
    return RugScore(score, band(score, settings), reasons, dict(sig))


def quick_signals(create: dict[str, Any], history: LaunchHistory | None,
                  ruggers: set[str], now: float | None = None) -> dict[str, Any]:
    creator = create.get("traderPublicKey") or ""
    sig: dict[str, Any] = {"known_rugger": bool(creator and creator in ruggers)}
    try:
        sig["dev_bag_pct"] = round(100 * float(create.get("initialBuy") or 0) / PUMP_SUPPLY, 2)
    except (TypeError, ValueError):
        pass
    if history is not None and creator:
        sig["creator_launches_24h"] = history.launches_24h(creator, now)
        copy = history.copycat_of(create, now)
        if copy:
            sig["copycat_of"] = copy
    return sig


def quick_score(create: dict[str, Any], history: LaunchHistory | None, ruggers: set[str],
                settings: Any, now: float | None = None) -> RugScore:
    """$0 score from the launch event. Call before history.record(create)."""
    return score_signals(quick_signals(create, history, ruggers, now), settings)


async def fresh_wallets(rpc: Any, wallets: list[str], max_tx: int,
                        limit: int) -> tuple[int, int]:
    """(fresh, checked): a wallet is fresh if it has at most max_tx transactions ever.

    One cheap call per wallet (getSignaturesForAddress with a tiny limit).
    """
    fresh = checked = 0
    for w in wallets[:limit]:
        sigs = await rpc.signatures(w, limit=max_tx + 1)
        checked += 1
        if len(sigs) <= max_tx:
            fresh += 1
    return fresh, checked


async def full_score(rpc: Any, mint: str, creator: str, initial_buy: float, settings: Any,
                     ruggers: set[str], create: dict[str, Any] | None = None,
                     history: LaunchHistory | None = None,
                     base: dict[str, Any] | None = None) -> tuple[RugScore, dict[str, Any]]:
    """Every signal. Returns (score, the raw rug_check output).

    base: the quick-score signals saved at launch, so feed-based signals stay as they
    were when the coin launched.
    """
    create = create or {"mint": mint, "traderPublicKey": creator, "initialBuy": initial_buy}
    sig = dict(base) if base else quick_signals(create, history, ruggers)
    sig["known_rugger"] = bool(creator and creator in ruggers)
    hist = await mint_history(rpc, mint)
    if (initial_buy <= 0 or not creator) and hist[1]:
        # Coins found mid-curve: read the creator and dev buy from the first transaction.
        found_creator, found_buy = await find_launch(rpc, mint, hist[0])
        creator = creator or found_creator
        if found_creator == creator and found_buy > 0:
            initial_buy = found_buy
            sig["dev_bag_pct"] = round(100 * initial_buy / PUMP_SUPPLY, 2)
    rug = await rug_check(rpc, mint, creator, initial_buy, settings, ruggers, history=hist)
    if "dev_sold_pct" in rug:
        sig["dev_sold_frac"] = rug["dev_sold_pct"] / 100
    for k in ("top10_pct", "launch_slot_buyers", "linked_in_top10"):
        if k in rug:
            sig["bundle_in_top10" if k == "linked_in_top10" else k] = rug[k]
    early = [w for w in list(rug.get("linked_wallets") or []) + list(rug.get("top_owners") or [])
             if w and w != creator]
    early = list(dict.fromkeys(early))
    if early:
        sig["fresh_count"], sig["fresh_checked"] = await fresh_wallets(
            rpc, early, settings.fresh_max_tx, settings.fresh_check_wallets)
    return score_signals(sig, settings), rug


async def find_launch(rpc: Any, mint: str,
                      sigs: list[dict[str, Any]] | None = None) -> tuple[str, float]:
    """(creator, dev's launch buy in tokens) from the mint's first transaction."""
    if sigs is None:
        sigs, complete = await mint_history(rpc, mint)
        if not complete:
            return "", 0.0
    sigs = [s for s in sigs if not s.get("err")]
    if not sigs:
        return "", 0.0
    # Newest first from the RPC, also inside a slot, so scan oldest first.
    first = min(reversed(sigs), key=lambda s: s.get("slot", 0))
    tx = await rpc.transaction(first["signature"])
    creator = signer(tx)
    t = parse_trade(tx, creator, first["signature"]) if creator else None
    initial = t.tokens if t and t.side == "buy" and t.mint == mint else 0.0
    return creator, initial
