"""Wallet watcher: parsing, scoring, clusters, rug flags, outcomes, backup. No network."""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import zipfile
from pathlib import Path
from typing import Any

import pytest

from watcher.backup import make_backup
from watcher.cluster import ClusterDetector
from watcher.outcomes import outcome_pct, summarize
from watcher.parse import PUMP_PROGRAM, Trade, parse_trade
from watcher.rpc import Budget, BudgetExceeded
from watcher.rugs import decode_curve, dev_dump_fraction, rug_check, top10_pct
from watcher.scoring import rounds, score_wallet
from watcher.settings import Settings
from watcher.store import Store, add_ruggers, load_ruggers

W = "Wa11et1111111111111111111111111111111111111"
MINT = "Mint1111111111111111111111111111111111111pump"


def _tx(wallet: str, sol_delta: float, tok_before: float, tok_after: float,
        mint: str = MINT, fee: int = 5000, err: Any = None, pump: bool = True) -> dict[str, Any]:
    keys = [{"pubkey": wallet}, {"pubkey": PUMP_PROGRAM if pump else "Other111"}]
    pre = 10_000_000_000
    post = pre + int(sol_delta * 1e9) - fee
    bal = lambda amt: [{"owner": wallet, "mint": mint,  # noqa: E731
                        "uiTokenAmount": {"uiAmount": amt}}]
    return {
        "slot": 100, "blockTime": 1_700_000_000,
        "transaction": {"signatures": ["sig1"], "message": {"accountKeys": keys}},
        "meta": {"err": err, "fee": fee, "preBalances": [pre, 1], "postBalances": [post, 1],
                 "preTokenBalances": bal(tok_before), "postTokenBalances": bal(tok_after)},
    }


def _trade(side: str, sol: float, tokens: float, ts: int, mint: str = MINT) -> Trade:
    return Trade(W, mint, side, sol, tokens, ts, ts, f"{mint}{side}{ts}")


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    s = Settings(data_dir=tmp_path / "logs" / "watcher",
                 rugger_file=tmp_path / "logs" / "rugger_creators.json")
    s.min_closed, s.min_span_days, s.min_median_hold_s, s.min_pnl_sol = 4, 1, 30, 0.1
    s.recent_n = 4
    for k, v in kw.items():
        setattr(s, k, v)
    return s


# ── parse ────────────────────────────────────────────────────────────────────
def test_parse_buy_excludes_fee() -> None:
    t = parse_trade(_tx(W, -0.5, 0, 1_000_000), W)
    assert t is not None and t.side == "buy" and t.mint == MINT
    assert t.sol == pytest.approx(0.5)
    assert t.tokens == 1_000_000
    assert t.mcap_sol == pytest.approx(500.0)


def test_parse_sell() -> None:
    t = parse_trade(_tx(W, 0.8, 1_000_000, 0), W)
    assert t is not None and t.side == "sell" and t.sol == pytest.approx(0.8)


def test_parse_ignores_non_pump_failed_and_other_wallets() -> None:
    assert parse_trade(_tx(W, -0.5, 0, 10, pump=False), W) is None
    assert parse_trade(_tx(W, -0.5, 0, 10, err={"x": 1}), W) is None
    assert parse_trade(_tx(W, -0.5, 0, 10), "SomeoneElse") is None
    assert parse_trade(None, W) is None


# ── scoring ──────────────────────────────────────────────────────────────────
def _history(wins: int, losses: int, start: int = 0, gap: int = 86400) -> list[Trade]:
    out, ts = [], start
    for i in range(wins + losses):
        mint = f"M{start}_{i}"
        out.append(_trade("buy", 1.0, 1000, ts, mint))
        win = i >= losses  # losses first, so recent trades are the wins
        out.append(_trade("sell", 2.0 if win else 0.5, 1000, ts + 600, mint))
        ts += gap
    return out


def test_rounds_close_on_full_sell_and_track_partial_exits() -> None:
    trades = [_trade("buy", 1, 1000, 0), _trade("sell", 0.6, 500, 100),
              _trade("sell", 0.9, 480, 200)]
    rs = rounds(trades)
    assert len(rs) == 1
    assert rs[0].pnl == pytest.approx(0.5)
    assert rs[0].hold_s == 200
    assert rounds([_trade("buy", 1, 1000, 0)]) == []  # still open


def test_winner_qualifies(tmp_path: Path) -> None:
    sc = score_wallet(W, _history(6, 2), _settings(tmp_path))
    assert sc.status == "qualified", sc.reasons
    assert sc.closed == 8 and sc.win_rate == pytest.approx(0.75)


def test_loser_and_sniper_do_not_qualify(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    assert score_wallet(W, _history(1, 7), s).status == "unproven"
    fast = [t for t in _history(8, 0)]
    for t in fast:
        if t.side == "sell":
            t.ts = t.ts - 590  # 10 second holds: a sniper bot
    assert score_wallet(W, fast, s).status == "unproven"


def test_edge_decay_goes_probation_then_dropped(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    good = _history(10, 0)
    fading = good + _history(0, 4, start=20 * 86400)
    sc = score_wallet(W, fading, s, prior_status="qualified")
    assert sc.status == "probation"
    worse = fading + _history(0, 4, start=40 * 86400)
    assert score_wallet(W, worse, s, prior_status="probation").status == "dropped"


# ── cluster ──────────────────────────────────────────────────────────────────
def test_cluster_fires_once_inside_window() -> None:
    c = ClusterDetector(min_wallets=3, window_s=600)
    assert c.on_buy("a", MINT, 0) is None
    assert c.on_buy("b", MINT, 100) is None
    assert c.on_buy("b", MINT, 150) is None  # same wallet twice doesn't count
    assert c.on_buy("c", MINT, 200) == ["a", "b", "c"]
    assert c.on_buy("d", MINT, 250) is None  # already alerted


def test_cluster_ignores_buys_outside_window() -> None:
    c = ClusterDetector(min_wallets=2, window_s=60)
    c.on_buy("a", MINT, 0)
    assert c.on_buy("b", MINT, 500) is None
    c.prune(10_000)
    assert c.on_buy("c", MINT, 10_000) is None


# ── rug flags ────────────────────────────────────────────────────────────────
def test_curve_decode_and_dev_dump_math() -> None:
    raw = b"\x00" * 8 + struct.pack("<QQQQQ", 1_000_000_000_000, 30_000_000_000, 0, 0, 0) + b"\x01"
    price, complete = decode_curve(base64.b64encode(raw).decode())
    assert price == pytest.approx(30 / 1_000_000)
    assert complete is True
    assert dev_dump_fraction(1000, 100) == pytest.approx(0.9)
    assert dev_dump_fraction(0, 100) == 0
    assert top10_pct([("x", 300_000_000.0), ("y", 200_000_000.0)]) == pytest.approx(50)


class FakeRpc:
    """Answers the calls rug_check makes with canned data."""

    def __init__(self, creator_left: float, holders: list[tuple[str, float]]) -> None:
        self.creator_left = creator_left
        self.holders = holders

    async def call(self, method: str, params: list[Any]) -> Any:
        if method == "getTokenAccountsByOwner":
            return {"value": [{"account": {"data": {"parsed": {"info": {
                "tokenAmount": {"uiAmount": self.creator_left}}}}}}]}
        if method == "getTokenLargestAccounts":
            # first account is the bonding curve's
            return {"value": [{"address": "curve_ata", "uiAmount": 700_000_000}] +
                    [{"address": f"ata{i}", "uiAmount": a} for i, (_, a) in
                     enumerate(self.holders)]}
        if method == "getMultipleAccounts":
            return {"value": [{"data": {"parsed": {"info": {"owner": "curve"}}}}] +
                    [{"data": {"parsed": {"info": {"owner": o}}}} for o, _ in self.holders]}
        return None

    async def signatures(self, address: str, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def transaction(self, sig: str) -> dict[str, Any] | None:
        return None


def test_rug_check_flags_dump_concentration_and_known_rugger(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    rpc = FakeRpc(creator_left=50, holders=[("whale", 300_000_000), ("dev", 200_000_000)])
    out = asyncio.run(rug_check(rpc, MINT, "dev", 1000, s, ruggers={"dev"}))
    text = " ".join(out["flags"])
    assert "known rugger" in text
    assert "dev sold 95%" in text
    assert "top 10 holders own 50%" in text
    assert "creator is still a top-10 holder" in text


def test_rug_check_clean_token(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    rpc = FakeRpc(creator_left=1000, holders=[(f"h{i}", 10_000_000) for i in range(10)])
    out = asyncio.run(rug_check(rpc, MINT, "dev", 1000, s, ruggers=set()))
    assert out["flags"] == []


# ── store, ruggers, budget ───────────────────────────────────────────────────
def test_store_dedupes_trades_and_persists(tmp_path: Path) -> None:
    st = Store(tmp_path / "w")
    t = _trade("buy", 1, 10, 0)
    assert st.add_trades(W, [t, t]) == 1
    assert st.add_trades(W, [t]) == 0
    st.wallet(W)["status"] = "qualified"
    st.save()
    again = Store(tmp_path / "w")
    assert again.by_status("qualified") == [W]
    assert len(again.trades(W)) == 1


def test_rugger_file_keeps_bot_format(tmp_path: Path) -> None:
    p = tmp_path / "rugger_creators.json"
    p.write_text(json.dumps({"creators": ["old"]}))
    assert add_ruggers(p, {"old", "new"}) == 1
    assert load_ruggers(p) == {"old", "new"}
    assert json.loads(p.read_text())["creators"] == ["new", "old"]


def test_budget_caps_daily_calls(tmp_path: Path) -> None:
    b = Budget(2, tmp_path / "b.json")
    b.take()
    b.take()
    with pytest.raises(BudgetExceeded):
        b.take()


# ── outcomes and backup ──────────────────────────────────────────────────────
def test_outcomes_and_summary() -> None:
    assert outcome_pct(1.0, 1.5, False) == pytest.approx(0.5)
    assert outcome_pct(1.0, 0.0, False) == -1.0
    assert outcome_pct(1.0, 0.0, True) is None
    res = summarize([
        {"kind": "cluster", "wallets": ["a"], "outcomes": {"10m": 0.2, "60m": 0.5}},
        {"kind": "cluster", "wallets": ["a"], "outcomes": {"10m": -0.1, "60m": -0.5},
         "rug": {"flags": ["x"]}},
    ])
    assert res["alerts"] == 2 and res["with_rug_flags"] == 1
    assert res["by_check"]["60m"]["hit_rate"] == pytest.approx(0.5)
    assert res["by_wallet"]["a"]["n"] == 2


def test_backup_zips_logs_and_skips_secrets(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    (logs / "watcher").mkdir(parents=True)
    (logs / "watcher" / "wallets.json").write_text("{}")
    (logs / ".env").write_text("SECRET=1")
    (logs / "my_keypair.json").write_text("[1,2]")
    out = make_backup(logs, tmp_path / "bk", keep=1)
    names = zipfile.ZipFile(out).namelist()
    assert "logs/watcher/wallets.json" in names
    assert not any(".env" in n or "keypair" in n for n in names)


# ── live watcher, end to end with a fake RPC ─────────────────────────────────
class LiveRpc(FakeRpc):
    def __init__(self) -> None:
        super().__init__(creator_left=1000, holders=[])
        self.txs: dict[str, dict[str, Any]] = {}

    async def transaction(self, sig: str) -> dict[str, Any] | None:
        return self.txs.get(sig)

    async def close(self) -> None:
        return None


def test_three_proven_wallets_buying_logs_a_paper_alert(tmp_path: Path) -> None:
    from watcher.live import Watcher

    s = _settings(tmp_path, cluster_min_wallets=3, outcome_checks_min=(0,))
    rpc = LiveRpc()
    w = Watcher(s, rpc=rpc)
    wallets = [f"Wallet{i}" for i in range(3)]
    for i, wal in enumerate(wallets):
        w.store.wallet(wal)["status"] = "qualified"
        rpc.txs[f"s{i}"] = _tx(wal, -0.5, 0, 1_000_000)
    w.store.wallet("Nobody")["status"] = "unproven"
    rpc.txs["sx"] = _tx("Nobody", -0.5, 0, 1_000_000)

    async def go() -> None:
        assert await w.handle_signature("Nobody", "sx") is not None
        for i, wal in enumerate(wallets):
            await w.handle_signature(wal, f"s{i}")
        await w.handle_signature(wallets[0], "s0")  # duplicate notification ignored
        for _ in range(20):
            await asyncio.sleep(0)
            if w.store.alerts():
                break

    asyncio.run(go())
    logged = w.store.alerts()
    assert len(logged) == 1
    assert logged[0]["wallets"] == wallets
    assert logged[0]["kind"] == "cluster"
    assert len(w.store.trades(wallets[0])) == 1


def test_known_rugger_launch_and_graduation_feed(tmp_path: Path) -> None:
    from watcher.live import Watcher

    s = _settings(tmp_path)
    s.rugger_file.parent.mkdir(parents=True, exist_ok=True)
    s.rugger_file.write_text(json.dumps({"creators": ["BadDev"]}))
    w = Watcher(s, rpc=LiveRpc())
    assert "BadDev" in w.ruggers
    w.on_pumpportal({"txType": "create", "mint": MINT, "traderPublicKey": "BadDev",
                     "initialBuy": 1000, "name": "x"})
    assert w.launches[MINT]["traderPublicKey"] == "BadDev"
    w.on_pumpportal({"mint": "Grad111", "pool": "pump-amm"})
    assert w.discover_q.get_nowait() == "Grad111"
    w.on_pumpportal({"message": "Successfully subscribed"})
    assert w.discover_q.empty()


# ── your own wallet ──────────────────────────────────────────────────────────
def test_own_wallet_keeps_mine_status_after_rescore(tmp_path: Path) -> None:
    from watcher.history import rescore

    s = _settings(tmp_path)
    st = Store(s.data_dir)
    st.mark_mine(W)
    st.add_trades(W, _history(6, 2))  # a record that would otherwise qualify
    sc = rescore(st, W, s)
    assert sc.status == "mine" and st.wallets[W]["status"] == "mine"
    assert sc.closed == 8  # stats are still kept for the report
    assert st.by_status("qualified") == []


def test_own_wallet_is_watched_but_never_counts_toward_a_cluster(tmp_path: Path) -> None:
    from watcher.live import Watcher

    s = _settings(tmp_path, cluster_min_wallets=3, outcome_checks_min=(0,))
    rpc = LiveRpc()
    w = Watcher(s, rpc=rpc)
    proven = ["Wallet0", "Wallet1"]
    for i, wal in enumerate(proven):
        w.store.wallet(wal)["status"] = "qualified"
        rpc.txs[f"s{i}"] = _tx(wal, -0.5, 0, 1_000_000)
    w.store.mark_mine("Mine")
    rpc.txs["sm"] = _tx("Mine", -0.5, 0, 1_000_000)
    assert "Mine" in w.roster() and not w.proven("Mine")

    async def go() -> None:
        for i, wal in enumerate(proven):
            await w.handle_signature(wal, f"s{i}")
        assert await w.handle_signature("Mine", "sm") is not None
        for _ in range(20):
            await asyncio.sleep(0)

    asyncio.run(go())
    assert w.store.alerts() == []
    assert len(w.store.trades("Mine")) == 1
