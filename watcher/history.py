"""Backfill wallet histories and discover new wallets worth scoring, all on free RPC."""

from __future__ import annotations

import time
from typing import Any

from watcher.log import logger
from watcher.parse import parse_trade, signer
from watcher.rpc import BudgetExceeded
from watcher.scoring import WalletScore, score_wallet
from watcher.store import Store


async def backfill(rpc: Any, store: Store, wallet: str, limit: int) -> int:
    """Fetch the wallet's newest `limit` transactions we haven't seen and keep its trades."""
    w = store.wallet(wallet)
    newest = w.get("last_sig")
    sigs = await rpc.signatures(wallet, limit=min(limit, 1000), until=newest)
    if not sigs:
        return 0
    trades = []
    for s in sigs[:limit]:
        if s.get("err"):
            continue
        t = parse_trade(await rpc.transaction(s["signature"]), wallet, s["signature"])
        if t:
            trades.append(t)
    w["last_sig"] = sigs[0]["signature"]
    return store.add_trades(wallet, trades)


def rescore(store: Store, wallet: str, settings: Any) -> WalletScore:
    w = store.wallet(wallet)
    if w.get("status") == "rugger":
        return WalletScore(wallet, status="rugger")
    sc = score_wallet(wallet, store.trades(wallet), settings, w.get("status", ""))
    if w.get("status") == "mine":
        # Your own wallet: its stats are kept, but it never becomes a smart-money signal.
        sc.status, sc.reasons = "mine", ["your own wallet: tracked, never a signal"]
    w.update(sc.to_dict())
    w["scored_at"] = int(time.time())
    return sc


async def early_buyers(rpc: Any, mint: str, pages: int, want: int) -> list[str]:
    """Signers of the oldest buys of `mint` we can reach within `pages` pages."""
    before = None
    oldest: list[dict[str, Any]] = []
    for _ in range(pages):
        batch = await rpc.signatures(mint, limit=1000, before=before)
        if not batch:
            break
        oldest = batch
        before = batch[-1]["signature"]
        if len(batch) < 1000:
            break
    found: list[str] = []
    for s in reversed(oldest):
        if len(found) >= want:
            break
        if s.get("err"):
            continue
        tx = await rpc.transaction(s["signature"])
        who = signer(tx)
        t = parse_trade(tx, who, s["signature"]) if who else None
        if t and t.side == "buy" and t.mint == mint and who not in found:
            found.append(who)
    return found


async def discover_from_mint(rpc: Any, store: Store, mint: str, settings: Any) -> list[str]:
    """A token that graduated is a win for its early buyers: score them."""
    if mint in store.seen_mints:
        return []
    store.seen_mints.add(mint)
    watched = len(store.by_status("qualified", "probation"))
    if watched >= settings.max_roster:
        return []
    promoted = []
    try:
        for wallet in await early_buyers(rpc, mint, settings.discovery_pages,
                                         settings.early_buyers_per_token):
            if wallet in store.wallets:
                continue
            await backfill(rpc, store, wallet, settings.backfill_tx)
            sc = rescore(store, wallet, settings)
            if sc.status == "qualified":
                promoted.append(wallet)
                logger.info(f"[watcher] new proven wallet {wallet[:8]} "
                            f"{sc.win_rate:.0%} wins over {sc.closed}, {sc.pnl_sol:+.1f} SOL")
    except BudgetExceeded:
        logger.warning("[watcher] daily RPC cap reached, discovery paused until tomorrow")
    store.save()
    return promoted
