"""Rug flags, read straight from the chain with a handful of free RPC calls.

- dev dump: the creator sold most of their launch bag
- concentration: the top 10 holders (bonding curve excluded) own too much
- linked wallets: several wallets bought in the launch slot (a bundle)
- known rugger: the creator is on logs/rugger_creators.json
"""

from __future__ import annotations

import base64
import struct
from typing import Any

from watcher.parse import PUMP_PROGRAM, parse_trade, signer


def bonding_curve_pda(mint: str) -> str | None:
    try:
        from solders.pubkey import Pubkey
    except ImportError:
        return None
    try:
        mint_key = Pubkey.from_string(mint)
    except ValueError:
        return None  # not a valid address
    prog = Pubkey.from_string(PUMP_PROGRAM)
    pda, _ = Pubkey.find_program_address([b"bonding-curve", bytes(mint_key)], prog)
    return str(pda)


def decode_curve(b64: str) -> tuple[float, bool]:
    """Return (SOL per UI token, complete) from bonding-curve account data."""
    raw = base64.b64decode(b64)
    v_tok, v_sol = struct.unpack_from("<QQ", raw, 8)
    complete = bool(raw[48]) if len(raw) > 48 else False
    if v_tok == 0:
        return 0.0, complete
    return (v_sol / 1e9) / (v_tok / 1e6), complete


async def curve_price(rpc: Any, mint: str) -> tuple[float, bool]:
    """Price from the bonding curve. (0, True) once the token has migrated."""
    pda = bonding_curve_pda(mint)
    if not pda:
        return 0.0, False
    res = await rpc.call("getAccountInfo", [pda, {"encoding": "base64"}])
    val = (res or {}).get("value")
    if not val:
        return 0.0, True
    return decode_curve(val["data"][0])


async def creator_balance(rpc: Any, creator: str, mint: str) -> float:
    res = await rpc.call(
        "getTokenAccountsByOwner", [creator, {"mint": mint}, {"encoding": "jsonParsed"}]
    )
    total = 0.0
    for acc in (res or {}).get("value") or []:
        info = (((acc.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
        total += float((info.get("tokenAmount") or {}).get("uiAmount") or 0)
    return total


def dev_dump_fraction(initial_buy: float, balance_now: float) -> float:
    if initial_buy <= 0:
        return 0.0
    return max(0.0, min(1.0, 1 - balance_now / initial_buy))


async def top_holders(rpc: Any, mint: str) -> list[tuple[str, float]]:
    """[(owner, ui_amount)] for the largest accounts, bonding curve removed."""
    res = await rpc.call("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
    accts = (res or {}).get("value") or []
    if not accts:
        return []
    infos = await rpc.call(
        "getMultipleAccounts", [[a["address"] for a in accts[:20]], {"encoding": "jsonParsed"}]
    )
    curve = bonding_curve_pda(mint)
    out: list[tuple[str, float]] = []
    for a, info in zip(accts[:20], (infos or {}).get("value") or [], strict=False):
        parsed = (((info or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
        owner = parsed.get("owner", "")
        if owner and owner == curve:
            continue
        out.append((owner, float(a.get("uiAmount") or 0)))
    if curve is None and out:
        out = out[1:]  # without solders, assume the biggest account is the curve
    return out


def top10_pct(holders: list[tuple[str, float]], supply: float = 1_000_000_000) -> float:
    return 100 * sum(a for _, a in holders[:10]) / supply if supply else 0.0


async def mint_history(rpc: Any, mint: str, pages: int = 3) -> tuple[list[dict[str, Any]], bool]:
    """The mint's signatures, newest first, and whether we reached its first one.

    Busy coins have thousands of transactions; we page back at most `pages` x 1000.
    """
    sigs: list[dict[str, Any]] = []
    before = None
    for _ in range(pages):
        page = await rpc.signatures(mint, limit=1000, before=before)
        sigs += page
        if len(page) < 1000:
            return sigs, True
        before = page[-1].get("signature")
    return sigs, False


async def launch_slot_buyers(rpc: Any, mint: str, creator: str, max_tx: int = 25,
                             sigs: list[dict[str, Any]] | None = None) -> list[str]:
    """Wallets other than the creator that bought in the token's first slot."""
    if sigs is None:
        sigs, _ = await mint_history(rpc, mint, pages=1)
    if not sigs:
        return []
    # The RPC lists newest first, also inside a slot: flip it so the creator's
    # create transaction comes first among same-slot transactions.
    sigs = sorted(reversed(sigs), key=lambda s: s.get("slot", 0))
    first = sigs[0].get("slot", 0)
    buyers: list[str] = []
    for s in sigs[:max_tx]:
        if s.get("slot") != first or s.get("err"):
            break
        tx = await rpc.transaction(s["signature"])
        who = signer(tx)
        if not who or who == creator:
            continue
        t = parse_trade(tx, who, s["signature"])
        if t and t.side == "buy" and t.mint == mint and who not in buyers:
            buyers.append(who)
    return buyers


async def rug_check(
    rpc: Any, mint: str, creator: str, initial_buy: float, settings: Any, ruggers: set[str],
    history: tuple[list[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Run every flag. Returns {"flags": [...], plus the numbers behind them}."""
    flags: list[str] = []
    out: dict[str, Any] = {"mint": mint, "creator": creator}
    if creator and creator in ruggers:
        flags.append("known rugger created this token")
    if creator and initial_buy > 0:
        frac = dev_dump_fraction(initial_buy, await creator_balance(rpc, creator, mint))
        out["dev_sold_pct"] = round(100 * frac, 1)
        if frac >= settings.dev_dump_pct:
            flags.append(f"dev sold {frac:.0%} of their bag")
    holders = await top_holders(rpc, mint)
    if holders:
        pct = top10_pct(holders)
        out["top10_pct"] = round(pct, 1)
        out["top_owners"] = [o for o, _ in holders[:10]]
        if pct >= settings.top10_max_pct:
            flags.append(f"top 10 holders own {pct:.0f}%")
        if creator and creator in {o for o, _ in holders[:10]}:
            flags.append("creator is still a top-10 holder")
    sigs, complete = history if history is not None else await mint_history(rpc, mint)
    out["history_complete"] = complete
    if complete:  # without the first transaction we can't tell who bought in the launch slot
        linked = await launch_slot_buyers(rpc, mint, creator, sigs=sigs)
        out["launch_slot_buyers"] = len(linked)
        out["linked_wallets"] = linked
        if len(linked) >= settings.linked_min_wallets:
            flags.append(f"{len(linked)} wallets bought in the launch slot (bundle)")
            top = {o for o, _ in holders[:10]}
            out["linked_in_top10"] = len(top & set(linked))
    out["flags"] = flags
    return out
