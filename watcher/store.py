"""On-disk state under logs/watcher/. All of it is git-ignored and backed up nightly.

- wallets.json        roster: each wallet's score, status and last seen signature
- trades/<wallet>.jsonl  every parsed pump.fun trade, the data the scores come from
- alerts.jsonl        every alert and its paper outcome
- seen_mints.json     tokens already mined for early buyers
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from watcher.parse import Trade


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.trades_dir = root / "trades"
        self.trades_dir.mkdir(parents=True, exist_ok=True)
        self.wallets_path = root / "wallets.json"
        self.alerts_path = root / "alerts.jsonl"
        self.seen_path = root / "seen_mints.json"
        self.wallets: dict[str, dict[str, Any]] = self._load(self.wallets_path, {})
        self.seen_mints: set[str] = set(self._load(self.seen_path, []))

    @staticmethod
    def _load(path: Path, default: Any) -> Any:
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return default

    def save(self) -> None:
        _atomic_write(self.wallets_path, json.dumps(self.wallets, indent=1, sort_keys=True))
        _atomic_write(self.seen_path, json.dumps(sorted(self.seen_mints)[-20000:]))

    # ── Wallets ───────────────────────────────────────────────────────────
    def wallet(self, addr: str) -> dict[str, Any]:
        return self.wallets.setdefault(addr, {"added": int(time.time()), "status": "unproven"})

    def mark_mine(self, addr: str) -> None:
        """Your own wallet: watched and scored, never counted as smart money."""
        self.wallet(addr)["status"] = "mine"

    def by_status(self, *statuses: str) -> list[str]:
        return [w for w, d in self.wallets.items() if d.get("status") in statuses]

    # ── Trades ────────────────────────────────────────────────────────────
    def _trades_file(self, wallet: str) -> Path:
        return self.trades_dir / f"{wallet}.jsonl"

    def trades(self, wallet: str) -> list[Trade]:
        path = self._trades_file(wallet)
        out: list[Trade] = []
        if not path.exists():
            return out
        for line in path.read_text().splitlines():
            try:
                out.append(Trade.from_dict(json.loads(line)))
            except (ValueError, KeyError, TypeError):
                continue
        return out

    def add_trades(self, wallet: str, new: list[Trade]) -> int:
        known = {t.sig for t in self.trades(wallet)}
        fresh = []
        for t in new:
            if t.sig not in known:
                known.add(t.sig)
                fresh.append(t)
        if fresh:
            with self._trades_file(wallet).open("a") as f:
                for t in fresh:
                    f.write(json.dumps(t.to_dict()) + "\n")
        return len(fresh)

    # ── Alerts ────────────────────────────────────────────────────────────
    def log_alert(self, record: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        with self.alerts_path.open("a") as f:
            f.write(json.dumps(record) + "\n")

    def alerts(self) -> list[dict[str, Any]]:
        if not self.alerts_path.exists():
            return []
        out = []
        for line in self.alerts_path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out


def load_ruggers(path: Path) -> set[str]:
    try:
        return set(json.loads(path.read_text()).get("creators", []))
    except (OSError, ValueError, AttributeError):
        return set()


def add_ruggers(path: Path, creators: set[str]) -> int:
    """Merge into logs/rugger_creators.json, the file the trading bot already reads."""
    have = load_ruggers(path)
    new = creators - have
    if new:
        try:
            doc = json.loads(path.read_text())
            if not isinstance(doc, dict):
                doc = {}
        except (OSError, ValueError):
            doc = {}
        doc["creators"] = sorted(have | creators)
        doc["updated_by"] = "watcher"
        doc["updated_at"] = int(time.time())
        _atomic_write(path, json.dumps(doc, indent=1))
    return len(new)
