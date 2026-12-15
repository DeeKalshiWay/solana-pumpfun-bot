"""Free-data filters for coins about to migrate. Paper research only: reads, never trades.

Three signals, all from free sources:

- fees paid: total trading fees traders paid on the coin, estimated as the coin's
  traded volume (Dexscreener, free, no key) x the pump.fun fee rate. Bundled or
  thinly traded coins reach migration on little volume, so they show low fees.
- holder count: wallets holding the token, from Helius DAS getTokenAccounts
  (free Helius key, HELIUS_API_KEY in .env, about 10 credits per page of 1000).
- top-holder share: biggest single holder and top-10 holders as % of supply, from
  getTokenLargestAccounts on any RPC. The bonding curve and the PumpSwap pool are
  left out because they are not traders.

Every threshold reads from .env (MIGR_*), so the dashboard and the logs show the
exact values each trade was filtered with.

Where the defaults come from (Nansen sample, Dec 15 2026, SOL at $55):
- MIGR_MIN_FEES_SOL=8: coins that migrated had about $45k-$90k traded on the curve
  before migrating (PUNCH, ROBLOXPAD, RUNE), which at 1.25% is about 10-20 SOL of
  fees. 8 SOL sits just under the lowest of those, so it only drops coins thinner
  than any migrated coin in the sample. The old 2 SOL let everything through.
- MIGR_MIN_HOLDERS=100, MIGR_MAX_TOP1_PCT=10, MIGR_MAX_TOP10_PCT=35: loose guards
  only. Nansen gives today's holders, not the count at migration, so it can't say
  where winners were at decision time. These drop only the extreme cases; replace
  them with `python -m tools.migration_compare calibrate` once the paper test has
  watched enough coins (tools/migr_calibrate.py).
"""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any

SUPPLY = 1_000_000_000.0  # every pump.fun coin mints exactly 1B tokens
DEX_URL = "https://api.dexscreener.com/latest/dex/tokens/{mint}"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
      "Accept": "application/json"}


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


@dataclass
class Filters:
    """Starting thresholds. Change any of them in .env; the run logs what it used."""

    min_fees_sol: float = field(default_factory=lambda: _f("MIGR_MIN_FEES_SOL", 8.0))
    fee_rate_pct: float = field(default_factory=lambda: _f("MIGR_FEE_RATE_PCT", 1.25))
    min_holders: float = field(default_factory=lambda: _f("MIGR_MIN_HOLDERS", 100))
    max_top1_pct: float = field(default_factory=lambda: _f("MIGR_MAX_TOP1_PCT", 10.0))
    max_top10_pct: float = field(default_factory=lambda: _f("MIGR_MAX_TOP10_PCT", 35.0))
    # what to do when a signal can't be read (no Helius key, API down): skip or allow
    unknown: str = field(default_factory=lambda: os.getenv("MIGR_UNKNOWN", "skip").lower())

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def check(m: dict[str, Any], flt: Filters) -> tuple[bool, list[str]]:
    """(passes, reasons it failed). m holds fees_sol, holders, top1_pct, top10_pct."""
    reasons: list[str] = []
    rules = [
        ("fees_sol", lambda v: v >= flt.min_fees_sol,
         lambda v: f"fees {v:.2f} SOL < {flt.min_fees_sol:g}"),
        ("holders", lambda v: v >= flt.min_holders,
         lambda v: f"{int(v)} holders < {flt.min_holders:g}"),
        ("top1_pct", lambda v: v <= flt.max_top1_pct,
         lambda v: f"top holder {v:.1f}% > {flt.max_top1_pct:g}%"),
        ("top10_pct", lambda v: v <= flt.max_top10_pct,
         lambda v: f"top 10 hold {v:.1f}% > {flt.max_top10_pct:g}%"),
    ]
    for key, ok, why in rules:
        v = m.get(key)
        if v is None:
            if flt.unknown != "allow":
                reasons.append(f"{key} unknown")
            continue
        if not ok(float(v)):
            reasons.append(why(float(v)))
    return not reasons, reasons


# ---------------------------------------------------------------------------
# Dexscreener: volume -> fees, and PumpSwap pool reserves for fills
# ---------------------------------------------------------------------------
def dex_pairs(mint: str, timeout: float = 10.0) -> list[dict[str, Any]]:
    req = urllib.request.Request(DEX_URL.format(mint=mint), headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return (json.load(r) or {}).get("pairs") or []


def fees_from_pairs(pairs: list[dict[str, Any]], sol_usd: float,
                    fee_rate_pct: float) -> tuple[float | None, int | None]:
    """(estimated fees paid in SOL, txn count) over the coin's life (<24h old coins)."""
    vol_usd, txns, seen = 0.0, 0, False
    for p in pairs:
        if p.get("dexId") not in ("pumpfun", "pumpswap"):
            continue
        seen = True
        vol_usd += float((p.get("volume") or {}).get("h24") or 0)
        t = (p.get("txns") or {}).get("h24") or {}
        txns += int(t.get("buys") or 0) + int(t.get("sells") or 0)
    if not seen or sol_usd <= 0:
        return None, None
    return vol_usd / sol_usd * fee_rate_pct / 100.0, txns


def pool_from_pairs(pairs: list[dict[str, Any]]) -> dict[str, float] | None:
    """PumpSwap pool: mid price (SOL/token) and reserves when Dexscreener has them."""
    for p in pairs:
        if p.get("dexId") != "pumpswap":
            continue
        try:
            px = float(p.get("priceNative") or 0)
        except (TypeError, ValueError):
            px = 0.0
        if px <= 0:
            return None
        liq = p.get("liquidity") or {}
        base, quote = float(liq.get("base") or 0), float(liq.get("quote") or 0)
        return {"px": px, "tok": base, "sol": quote} if base > 0 and quote > 0 \
            else {"px": px, "tok": 0.0, "sol": 0.0}
    return None


# ---------------------------------------------------------------------------
# RPC: holder count and top-holder share
# ---------------------------------------------------------------------------
async def holder_count(rpc: Any, mint: str, max_pages: int = 4) -> int | None:
    """Wallets with a non-zero balance, via Helius DAS. None without a Helius RPC."""
    if "helius" not in str(getattr(rpc, "url", "")):
        return None
    owners: set[str] = set()
    for page in range(1, max_pages + 1):
        res = await rpc.call("getTokenAccounts",
                             {"mint": mint, "limit": 1000, "page": page,
                              "options": {"showZeroBalance": False}})
        if res is None:
            return len(owners) or None
        accts = res.get("token_accounts") or []
        owners.update(a.get("owner", "") for a in accts
                      if float(a.get("amount") or 0) > 0)
        if len(accts) < 1000:
            break
    owners.discard("")
    return len(owners)


async def top_holder_pcts(rpc: Any, mint: str,
                          exclude: set[str]) -> tuple[float | None, float | None]:
    """(top holder %, top 10 %) of supply, not counting the curve or the pool."""
    res = await rpc.call("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
    accts = (res or {}).get("value") or []
    if not accts:
        return None, None
    infos = await rpc.call("getMultipleAccounts",
                           [[a["address"] for a in accts[:20]], {"encoding": "jsonParsed"}])
    vals = (infos or {}).get("value") or []
    by_owner: dict[str, float] = {}
    for a, info in zip(accts[:20], vals, strict=False):
        parsed = (((info or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
        owner = parsed.get("owner") or a["address"]
        if owner in exclude or a["address"] in exclude:
            continue
        by_owner[owner] = by_owner.get(owner, 0.0) + float(a.get("uiAmount") or 0)
    amounts = sorted(by_owner.values(), reverse=True)
    if not amounts:
        return 0.0, 0.0
    return 100 * amounts[0] / SUPPLY, 100 * sum(amounts[:10]) / SUPPLY


# ---------------------------------------------------------------------------
# PumpSwap fills (constant product, our own impact, pool fee)
# ---------------------------------------------------------------------------
def pool_buy(pool: dict[str, float], spend_sol: float, fee_pct: float) -> float:
    """Tokens out for spend_sol. Falls back to mid price when reserves are unknown."""
    x = spend_sol * (1 - fee_pct / 100)
    if pool.get("sol", 0) > 0 and pool.get("tok", 0) > 0:
        k = pool["sol"] * pool["tok"]
        return pool["tok"] - k / (pool["sol"] + x)
    return x / pool["px"]


def pool_sell(pool: dict[str, float], tokens: float, fee_pct: float) -> float:
    """SOL out for tokens."""
    if pool.get("sol", 0) > 0 and pool.get("tok", 0) > 0:
        k = pool["sol"] * pool["tok"]
        out = pool["sol"] - k / (pool["tok"] + tokens)
    else:
        out = tokens * pool["px"]
    return out * (1 - fee_pct / 100)
