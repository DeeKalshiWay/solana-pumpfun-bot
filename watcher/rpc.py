"""Rate-limited JSON-RPC client with a daily request cap, so the free tier holds."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import date
from pathlib import Path
from typing import Any


class BudgetExceeded(RuntimeError):
    """Raised when today's request cap is used up. Work resumes tomorrow."""


class Budget:
    """Counts requests per UTC day and persists the count across restarts."""

    def __init__(self, cap: int, path: Path | None = None) -> None:
        self.cap = cap
        self.path = path
        self.day = date.today().isoformat()
        self.used = 0
        if path and path.exists():
            try:
                saved = json.loads(path.read_text())
                if saved.get("day") == self.day:
                    self.used = int(saved.get("used", 0))
            except (ValueError, OSError):
                pass

    def take(self, n: int = 1) -> None:
        today = date.today().isoformat()
        if today != self.day:
            self.day, self.used = today, 0
        if self.used + n > self.cap:
            raise BudgetExceeded(f"daily RPC cap {self.cap} reached")
        self.used += n
        if self.path and self.used % 50 == 0:
            self.save()

    def remaining(self) -> int:
        return max(0, self.cap - self.used)

    def save(self) -> None:
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"day": self.day, "used": self.used}))
        except OSError:
            pass


class RateLimiter:
    """Simple spacing limiter: at most `rps` calls per second."""

    def __init__(self, rps: float) -> None:
        self.interval = 1.0 / rps if rps > 0 else 0.0
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                await asyncio.sleep(self._next - now)
                now = self._next
            self._next = now + self.interval


class Rpc:
    """Thin async JSON-RPC client. aiohttp is imported lazily so tests can fake it."""

    def __init__(self, url: str, rps: float, budget: Budget) -> None:
        self.url = url
        self.limiter = RateLimiter(rps)
        self.budget = budget
        self._session: Any = None

    async def _sess(self) -> Any:
        if self._session is None:
            import aiohttp

            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        return self._session

    async def call(self, method: str, params: list[Any]) -> Any:
        self.budget.take()
        for attempt in range(3):
            await self.limiter.wait()
            try:
                sess = await self._sess()
                body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
                async with sess.post(self.url, json=body) as resp:
                    if resp.status == 429:
                        await asyncio.sleep(2 * (attempt + 1))
                        continue
                    data = await resp.json(content_type=None)
                if "error" in data:
                    return None
                return data.get("result")
            except (TimeoutError, OSError, ValueError):
                await asyncio.sleep(1 + attempt)
        return None

    async def close(self) -> None:
        self.budget.save()
        if self._session is not None:
            await self._session.close()
            self._session = None

    # ── Helpers ───────────────────────────────────────────────────────────
    async def signatures(
        self, address: str, limit: int = 1000, before: str | None = None, until: str | None = None
    ) -> list[dict[str, Any]]:
        opts: dict[str, Any] = {"limit": limit, "commitment": "confirmed"}
        if before:
            opts["before"] = before
        if until:
            opts["until"] = until
        return await self.call("getSignaturesForAddress", [address, opts]) or []

    async def transaction(self, sig: str) -> dict[str, Any] | None:
        return await self.call(
            "getTransaction",
            [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0,
                   "commitment": "confirmed"}],
        )
