"""Watcher settings, read from .env. Every value has a free-tier-safe default."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # python-dotenv is in requirements.txt; tests run without a .env
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

ROOT = Path(__file__).resolve().parent.parent


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _i(name: str, default: int) -> int:
    try:
        return int(float(os.getenv(name, default)))
    except ValueError:
        return default


def _b(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _real(value: str) -> str:
    """'' for unset values and .env.example placeholders like YOUR_HELIUS_KEY_HERE."""
    return "" if not value or "YOUR_" in value else value


def _rpc_url() -> str:
    url = _real(os.getenv("WATCHER_RPC_URL", "")) or _real(os.getenv("RPC_URL", ""))
    key = _real(os.getenv("HELIUS_API_KEY", ""))
    if not url and key:
        url = f"https://mainnet.helius-rpc.com/?api-key={key}"
    return url or "https://api.mainnet-beta.solana.com"


def _ws_url(http_url: str) -> str:
    explicit = os.getenv("WATCHER_WS_URL", "")
    if explicit:
        return explicit
    return http_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)


@dataclass
class Settings:
    rpc_url: str = field(default_factory=_rpc_url)
    ws_url: str = ""
    pumpportal_ws: str = "wss://pumpportal.fun/api/data"

    # Free-tier guard rails. Helius Free is 10 requests/second and 1M credits a month.
    rps: float = field(default_factory=lambda: _f("WATCHER_RPS", 5.0))
    daily_rpc_cap: int = field(default_factory=lambda: _i("WATCHER_DAILY_RPC_CAP", 25000))

    # How a wallet qualifies as a "proven winner".
    min_closed: int = field(default_factory=lambda: _i("WATCHER_MIN_CLOSED", 10))
    min_win_rate: float = field(default_factory=lambda: _f("WATCHER_MIN_WIN_RATE", 0.55))
    min_pnl_sol: float = field(default_factory=lambda: _f("WATCHER_MIN_PNL_SOL", 1.0))
    min_median_hold_s: float = field(default_factory=lambda: _f("WATCHER_MIN_HOLD_S", 60))
    min_span_days: float = field(default_factory=lambda: _f("WATCHER_MIN_SPAN_DAYS", 5))
    recent_n: int = field(default_factory=lambda: _i("WATCHER_RECENT_N", 15))

    # Cluster alert: N proven wallets buy the same token within W seconds.
    cluster_min_wallets: int = field(default_factory=lambda: _i("WATCHER_CLUSTER_WALLETS", 3))
    cluster_window_s: float = field(default_factory=lambda: _f("WATCHER_CLUSTER_WINDOW_S", 900))
    alert_single_buys: bool = field(default_factory=lambda: _b("WATCHER_ALERT_SINGLE", False))

    # Rug flags.
    dev_dump_pct: float = field(default_factory=lambda: _f("WATCHER_DEV_DUMP_PCT", 0.8))
    top10_max_pct: float = field(default_factory=lambda: _f("WATCHER_TOP10_MAX_PCT", 45))
    linked_min_wallets: int = field(default_factory=lambda: _i("WATCHER_LINKED_WALLETS", 3))

    # Rug pull catcher (risk score 0-100). See watcher/rugscore.py.
    rug_high: int = field(default_factory=lambda: _i("WATCHER_RUG_HIGH", 60))
    rug_caution: int = field(default_factory=lambda: _i("WATCHER_RUG_CAUTION", 30))
    dev_selling_pct: float = field(default_factory=lambda: _f("WATCHER_DEV_SELLING_PCT", 0.3))
    dev_bag_pct: float = field(default_factory=lambda: _f("WATCHER_DEV_BAG_PCT", 10))
    serial_launches: int = field(default_factory=lambda: _i("WATCHER_SERIAL_LAUNCHES", 2))
    fresh_max_tx: int = field(default_factory=lambda: _i("WATCHER_FRESH_MAX_TX", 5))
    fresh_check_wallets: int = field(default_factory=lambda: _i("WATCHER_FRESH_CHECK", 8))
    fresh_share: float = field(default_factory=lambda: _f("WATCHER_FRESH_SHARE", 0.5))
    alert_high_risk_launches: bool = field(
        default_factory=lambda: _b("WATCHER_ALERT_HIGH_RISK_LAUNCHES", False))

    # Discovery and backfill budgets.
    backfill_tx: int = field(default_factory=lambda: _i("WATCHER_BACKFILL_TX", 150))
    discovery_pages: int = field(default_factory=lambda: _i("WATCHER_DISCOVERY_PAGES", 3))
    early_buyers_per_token: int = field(default_factory=lambda: _i("WATCHER_EARLY_BUYERS", 8))
    max_roster: int = field(default_factory=lambda: _i("WATCHER_MAX_ROSTER", 60))
    poll_s: float = field(default_factory=lambda: _f("WATCHER_POLL_S", 20))
    use_ws: bool = field(default_factory=lambda: _b("WATCHER_USE_WS", True))

    # Paper outcome checks, minutes after an alert.
    outcome_checks_min: tuple[int, ...] = (10, 60)

    # Nightly backup of logs/ to a folder you choose (a synced Drive folder works).
    backup_dir: str = field(default_factory=lambda: os.getenv("WATCHER_BACKUP_DIR", ""))
    backup_hour: int = field(default_factory=lambda: _i("WATCHER_BACKUP_HOUR", 3))
    backup_keep: int = field(default_factory=lambda: _i("WATCHER_BACKUP_KEEP", 14))

    data_dir: Path = field(default_factory=lambda: ROOT / "logs" / "watcher")
    rugger_file: Path = field(default_factory=lambda: ROOT / "logs" / "rugger_creators.json")

    def __post_init__(self) -> None:
        if not self.ws_url:
            self.ws_url = _ws_url(self.rpc_url)
