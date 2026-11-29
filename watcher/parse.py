"""Turn a jsonParsed Solana transaction into a pump.fun trade for one wallet.

Works from balance changes, so it does not depend on the pump.fun instruction
layout and keeps working after small program upgrades.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
WSOL = "So11111111111111111111111111111111111111112"
LAMPORTS = 1_000_000_000
PUMP_SUPPLY = 1_000_000_000  # pump.fun tokens launch with 1B supply


@dataclass
class Trade:
    wallet: str
    mint: str
    side: str          # "buy" or "sell"
    sol: float         # SOL spent (buy) or received (sell), fees excluded
    tokens: float      # UI token amount
    ts: int            # unix seconds
    slot: int
    sig: str

    @property
    def price(self) -> float:
        return self.sol / self.tokens if self.tokens else 0.0

    @property
    def mcap_sol(self) -> float:
        """Market cap implied by this fill. Lower at entry means earlier."""
        return self.price * PUMP_SUPPLY

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Trade:
        return cls(**{k: d[k] for k in cls.__dataclass_fields__})


def _keys(tx: dict[str, Any]) -> list[str]:
    raw = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    out = []
    for k in raw:
        out.append(k.get("pubkey", "") if isinstance(k, dict) else str(k))
    return out


def touches_pump(tx: dict[str, Any]) -> bool:
    keys = _keys(tx)
    if PUMP_PROGRAM in keys or PUMP_AMM in keys:
        return True
    logs = (tx.get("meta") or {}).get("logMessages") or []
    return any(PUMP_PROGRAM in m or PUMP_AMM in m for m in logs)


def _token_amounts(balances: list[dict[str, Any]], wallet: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for b in balances or []:
        if b.get("owner") != wallet:
            continue
        mint = b.get("mint", "")
        amt = (b.get("uiTokenAmount") or {}).get("uiAmount") or 0.0
        out[mint] = out.get(mint, 0.0) + float(amt)
    return out


def parse_trade(tx: dict[str, Any] | None, wallet: str, sig: str = "") -> Trade | None:
    """Return the wallet's pump.fun buy or sell in this tx, or None."""
    if not tx or not touches_pump(tx):
        return None
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return None
    keys = _keys(tx)
    if wallet not in keys:
        return None
    idx = keys.index(wallet)
    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    if idx >= len(pre) or idx >= len(post):
        return None
    lamports = post[idx] - pre[idx]
    if idx == 0:
        lamports += int(meta.get("fee") or 0)  # fees aren't part of the trade

    before = _token_amounts(meta.get("preTokenBalances") or [], wallet)
    after = _token_amounts(meta.get("postTokenBalances") or [], wallet)
    deltas = {m: after.get(m, 0.0) - before.get(m, 0.0) for m in set(before) | set(after)}
    deltas.pop(WSOL, None)
    deltas = {m: d for m, d in deltas.items() if abs(d) > 1e-9}
    if len(deltas) != 1:
        return None
    mint, tok = next(iter(deltas.items()))
    sol = lamports / LAMPORTS
    if tok > 0 and sol < 0:
        side = "buy"
    elif tok < 0 and sol > 0:
        side = "sell"
    else:
        return None
    sig = sig or ((tx.get("transaction") or {}).get("signatures") or [""])[0]
    return Trade(wallet, mint, side, abs(sol), abs(tok), int(tx.get("blockTime") or 0),
                 int(tx.get("slot") or 0), sig)


def signer(tx: dict[str, Any] | None) -> str:
    keys = _keys(tx or {})
    return keys[0] if keys else ""
