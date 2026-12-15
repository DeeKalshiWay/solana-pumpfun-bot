"""Rug gate for the paper graduation sniper. Detection only: it never trades or signs.

Before the sniper buys a coin it asks the rug catcher (watcher/rugscore.py) for a
0-100 risk score and skips coins in the HIGH band.

- With a free Helius key (HELIUS_API_KEY) or RPC_URL in .env, it runs the full score:
  top-10 concentration, fresh-wallet buyers, bundled launch buyers, dev selling, known
  rugger. About 15-40 RPC calls per coin that reaches the buy zone, capped per day.
- Without one, it only blocks creators on the known-rugger list (logs/rugger_creators.json).

GRAD_RUG_GATE=0 turns the gate off.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import OrderedDict
from typing import Any

from watcher.rpc import Budget, BudgetExceeded, Rpc
from watcher.rugscore import full_score, score_signals
from watcher.settings import Settings
from watcher.store import load_ruggers

PUBLIC_RPC = "https://api.mainnet-beta.solana.com"


def _i(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


class RugGate:
    def __init__(self, settings: Any = None, rpc: Any = None,
                 ruggers: set[str] | None = None, enabled: bool | None = None) -> None:
        self.s = settings or Settings()
        if enabled is None:
            enabled = os.getenv("GRAD_RUG_GATE", "1").lower() not in ("0", "false", "no")
        self.enabled = enabled
        self.timeout_s = float(_i("GRAD_RUG_TIMEOUT_S", 25))
        if rpc is None and self.s.rpc_url != PUBLIC_RPC:
            budget = Budget(_i("GRAD_RUG_RPC_CAP", 4000),
                            self.s.data_dir / "grad_rug_budget.json")
            rpc = Rpc(self.s.rpc_url, min(self.s.rps, 3.0), budget)
        self.rpc = rpc
        self.ruggers = ruggers if ruggers is not None else load_ruggers(self.s.rugger_file)
        self.cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.inflight: set[str] = set()
        self._ruggers_ts = time.time()

    @property
    def mode(self) -> str:
        if not self.enabled:
            return "off"
        return "full score" if self.rpc is not None else "known ruggers only (no RPC key)"

    def _remember(self, mint: str, v: dict[str, Any]) -> dict[str, Any]:
        self.cache[mint] = v
        while len(self.cache) > 3000:
            self.cache.popitem(last=False)
        return v

    def _refresh_ruggers(self) -> None:
        if time.time() - self._ruggers_ts > 600:  # the watcher adds to this file
            self.ruggers |= load_ruggers(self.s.rugger_file)
            self._ruggers_ts = time.time()

    def verdict(self, mint: str, creator: str) -> dict[str, Any] | None:
        """The score for this coin, or None while the check is still running."""
        if not self.enabled:
            return {"band": "off", "score": None, "reasons": []}
        if mint in self.cache:
            return self.cache[mint]
        self._refresh_ruggers()
        if creator and creator in self.ruggers:
            sc = score_signals({"known_rugger": True}, self.s)
            return self._remember(mint, {"band": sc.band, "score": sc.score,
                                         "reasons": sc.reasons})
        if self.rpc is None:
            return self._remember(mint, {"band": "unchecked", "score": None,
                                         "reasons": ["no RPC key, known ruggers only"]})
        if mint not in self.inflight:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return {"band": "unchecked", "score": None, "reasons": ["no event loop"]}
            self.inflight.add(mint)
            loop.create_task(self._check(mint, creator))
        return None

    async def _check(self, mint: str, creator: str) -> None:
        try:
            sc, _rug = await asyncio.wait_for(
                full_score(self.rpc, mint, creator, 0.0, self.s, self.ruggers),
                timeout=self.timeout_s)
            v = {"band": sc.band, "score": sc.score, "reasons": sc.reasons}
        except BudgetExceeded:
            v = {"band": "unchecked", "score": None, "reasons": ["daily RPC cap used up"]}
        except TimeoutError:
            v = {"band": "unchecked", "score": None, "reasons": ["rug check timed out"]}
        except Exception as e:  # never let the gate take the sniper down
            v = {"band": "unchecked", "score": None,
                 "reasons": [f"rug check error: {type(e).__name__}"]}
        finally:
            self.inflight.discard(mint)
        self._remember(mint, v)
