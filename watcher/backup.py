"""Nightly zip of logs/ to a folder you pick. Never includes .env or keys."""

from __future__ import annotations

import time
import zipfile
from pathlib import Path

SKIP_NAMES = {".env"}
SKIP_SUFFIXES = (".tmp", ".key", ".pem")


def make_backup(logs_dir: Path, dest_dir: Path, keep: int = 14) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / f"bot-logs-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(logs_dir.rglob("*")):
            if not p.is_file() or p.name in SKIP_NAMES or p.name.endswith(SKIP_SUFFIXES):
                continue
            if "keypair" in p.name.lower() or "private" in p.name.lower():
                continue
            z.write(p, p.relative_to(logs_dir.parent))
    old = sorted(dest_dir.glob("bot-logs-*.zip"))
    for p in old[:-keep] if keep > 0 else []:
        p.unlink(missing_ok=True)
    return out
