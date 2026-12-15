"""Rug pull catcher: scoring, launch history, fresh wallets, full score, forward test. No network."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from watcher.parse import PUMP_PROGRAM
from watcher.rugscore import (
    LaunchHistory,
    find_launch,
    fresh_wallets,
    full_score,
    quick_score,
    score_signals,
)
from watcher.rugtest import evaluate, label
from watcher.settings import Settings

MINT = "Mint1111111111111111111111111111111111111pump"


def _s(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "logs" / "watcher",
                    rugger_file=tmp_path / "logs" / "rugger_creators.json")


def _create(mint: str = MINT, dev: str = "Dev", bag: float = 20_000_000,
            name: str = "Moon Cat", symbol: str = "MCAT") -> dict[str, Any]:
    return {"mint": mint, "traderPublicKey": dev, "initialBuy": bag, "name": name,
            "symbol": symbol}


# ── score_signals ────────────────────────────────────────────────────────────
def test_classic_bundle_rug_scores_high(tmp_path: Path) -> None:
    sc = score_signals({"dev_sold_frac": 0.9, "launch_slot_buyers": 6, "bundle_in_top10": 4,
                        "fresh_count": 5, "fresh_checked": 6, "top10_pct": 55,
                        "dev_bag_pct": 12}, _s(tmp_path))
    assert sc.band == "high" and sc.score == 100
    text = " ".join(sc.reasons)
    assert "dev sold 90%" in text and "bundle" in text and "brand-new wallets" in text


def test_organic_coin_scores_low(tmp_path: Path) -> None:
    sc = score_signals({"dev_sold_frac": 0.0, "launch_slot_buyers": 0, "fresh_count": 1,
                        "fresh_checked": 8, "top10_pct": 22, "dev_bag_pct": 1.5,
                        "creator_launches_24h": 0}, _s(tmp_path))
    assert sc.band == "low" and sc.score == 0 and sc.reasons == []


def test_known_rugger_alone_is_high(tmp_path: Path) -> None:
    assert score_signals({"known_rugger": True}, _s(tmp_path)).band == "high"


def test_partial_dev_selling_and_some_fresh_is_caution(tmp_path: Path) -> None:
    sc = score_signals({"dev_sold_frac": 0.4, "fresh_count": 3, "fresh_checked": 6},
                       _s(tmp_path))
    assert sc.band == "caution" and sc.score == 15 + 20
    assert "dev already sold 40%" in sc.reasons[0]


def test_too_few_wallets_checked_is_not_judged(tmp_path: Path) -> None:
    sc = score_signals({"fresh_count": 2, "fresh_checked": 2}, _s(tmp_path))
    assert sc.score == 0


# ── quick score and launch history ───────────────────────────────────────────
def test_quick_score_serial_launcher_and_copycat(tmp_path: Path) -> None:
    s, h = _s(tmp_path), LaunchHistory()
    h.record(_create("A1", dev="Serial", name="Moon Cat"), now=1000)
    h.record(_create("A2", dev="Serial", name="Other"), now=2000)
    c = _create("A3", dev="Serial", name="moon cat!", bag=110_000_000)
    sc = quick_score(c, h, set(), s, now=3000)
    assert sc.checks["creator_launches_24h"] == 2
    assert sc.checks["copycat_of"] == "A1"
    assert sc.checks["dev_bag_pct"] == 11.0
    assert sc.score == 15 + 5 + 15 and sc.band == "caution"


def test_history_forgets_after_a_day_and_an_hour(tmp_path: Path) -> None:
    h = LaunchHistory()
    h.record(_create("A1", dev="D", name="Cat Coin"), now=0)
    assert h.launches_24h("D", now=90_000) == 0
    assert h.copycat_of(_create("A2", name="Cat Coin"), now=4000) == ""
    assert h.copycat_of(_create("A1", name="Cat Coin"), now=10) == ""  # itself


def test_history_is_bounded() -> None:
    h = LaunchHistory(max_creators=3, max_names=4)
    for i in range(10):
        h.record(_create(f"M{i}", dev=f"D{i}", name=f"name{i}", symbol=f"sym{i}"), now=i)
    assert len(h.by_creator) == 3 and len(h.names) == 4


# ── RPC-backed checks with a fake RPC ────────────────────────────────────────
def _buy_tx(wallet: str, tokens: float, slot: int = 100) -> dict[str, Any]:
    keys = [{"pubkey": wallet}, {"pubkey": PUMP_PROGRAM}]
    bal = lambda amt: [{"owner": wallet, "mint": MINT,  # noqa: E731
                        "uiTokenAmount": {"uiAmount": amt}}]
    return {"slot": slot, "blockTime": 1_700_000_000,
            "transaction": {"signatures": ["x"], "message": {"accountKeys": keys}},
            "meta": {"err": None, "fee": 5000, "preBalances": [10**10, 1],
                     "postBalances": [10**10 - 500_000_000 - 5000, 1],
                     "preTokenBalances": bal(0), "postTokenBalances": bal(tokens)}}


class BundleRpc:
    """A coin where the dev and 5 brand-new wallets all bought in the launch slot."""

    def __init__(self, dev_left: float = 2_000_000) -> None:
        self.bundle = [f"Fresh{i}" for i in range(5)]
        self.txs = {"s_dev": _buy_tx("Dev", 50_000_000)}
        self.txs.update({f"s_{w}": _buy_tx(w, 40_000_000) for w in self.bundle})
        self.dev_left = dev_left
        self.calls = 0

    async def call(self, method: str, params: list[Any]) -> Any:
        self.calls += 1
        if method == "getTokenAccountsByOwner":
            return {"value": [{"account": {"data": {"parsed": {"info": {
                "tokenAmount": {"uiAmount": self.dev_left}}}}}}]}
        if method == "getTokenLargestAccounts":
            return {"value": [{"address": "curve_ata", "uiAmount": 700_000_000}] +
                    [{"address": f"ata_{w}", "uiAmount": 40_000_000} for w in self.bundle]}
        if method == "getMultipleAccounts":
            return {"value": [{"data": {"parsed": {"info": {"owner": "curve"}}}}] +
                    [{"data": {"parsed": {"info": {"owner": w}}}} for w in self.bundle]}
        return None

    async def signatures(self, address: str, limit: int = 1000, **kw: Any) -> list[dict]:
        self.calls += 1
        if address == MINT:
            sigs = [{"signature": "s_dev", "slot": 100}]
            sigs += [{"signature": f"s_{w}", "slot": 100} for w in self.bundle]
            return list(reversed(sigs))  # newest first, like the real RPC
        if address.startswith("Fresh"):
            return [{"signature": "a"}, {"signature": "b"}]  # 2 txs ever
        return [{"signature": str(i)} for i in range(limit)]  # old wallet

    async def transaction(self, sig: str) -> dict[str, Any] | None:
        self.calls += 1
        return self.txs.get(sig)


def test_fresh_wallets_counts_and_caps() -> None:
    rpc = BundleRpc()
    fresh, checked = asyncio.run(fresh_wallets(rpc, ["Fresh0", "Old1", "Fresh1", "Old2"],
                                               max_tx=5, limit=3))
    assert (fresh, checked) == (2, 3)


def test_full_score_catches_a_bundled_dev_dump(tmp_path: Path) -> None:
    s, rpc = _s(tmp_path), BundleRpc(dev_left=2_000_000)
    sc, rug = asyncio.run(full_score(rpc, MINT, "Dev", 50_000_000, s, set()))
    assert sc.band == "high"
    assert sc.checks["dev_sold_frac"] == 0.96
    assert sc.checks["launch_slot_buyers"] == 5
    assert sc.checks["fresh_count"] == 5 and sc.checks["fresh_checked"] == 5
    assert rug["linked_wallets"] == rpc.bundle
    assert rpc.calls < 40  # stays cheap on the free tier


def test_full_score_keeps_launch_signals_from_base(tmp_path: Path) -> None:
    s, rpc = _s(tmp_path), BundleRpc(dev_left=50_000_000)
    base = {"creator_launches_24h": 4, "dev_bag_pct": 5.0}
    sc, _ = asyncio.run(full_score(rpc, MINT, "Dev", 50_000_000, s, {"Dev"}, base=base))
    assert sc.checks["creator_launches_24h"] == 4
    assert "creator is a known rugger" in sc.reasons


def test_find_launch_reads_creator_and_dev_buy() -> None:
    creator, initial = asyncio.run(find_launch(BundleRpc(), MINT))
    assert creator == "Dev" and initial == 50_000_000


# ── forward test helpers ─────────────────────────────────────────────────────
def test_label() -> None:
    assert label(1e-7, 2e-8, False, 0.7) is True
    assert label(1e-7, 9e-8, False, 0.7) is False
    assert label(1e-7, 0, True, 0.7) is False  # graduated, not a rug
    assert label(0, 0, False, 0.7) is None


def test_evaluate_hit_rate() -> None:
    rows: list[dict[str, Any]] = [
        {"mint": "r1", "rugged": True, "band": "high"},
        {"mint": "r2", "rugged": True, "band": "caution"},
        {"mint": "r3", "rugged": True, "band": "low"},
        {"mint": "c1", "rugged": False, "band": "low"},
        {"mint": "c2", "rugged": False, "band": "high"},
        {"mint": "u", "rugged": None, "band": "high"},
    ]
    res = evaluate(rows)
    assert res["coins"] == 5 and res["rugs"] == 3
    assert round(res["caught_high"], 2) == 0.33
    assert round(res["caught_flagged"], 2) == 0.67
    assert res["false_high"] == 0.5
    assert res["precision_high"] == 0.5
    assert res["missed"] == ["r3"]


# ── live watcher integration ─────────────────────────────────────────────────
def test_live_watcher_scores_every_launch(tmp_path: Path) -> None:
    from watcher.live import Watcher

    s = _s(tmp_path)
    w = Watcher(s, rpc=BundleRpc())
    w.on_pumpportal({"txType": "create", **_create("M1", dev="D", bag=1_000_000)})
    w.on_pumpportal({"txType": "create", **_create("M2", dev="D", name="Moon Cat")})
    w.on_pumpportal({"txType": "create", **_create("M3", dev="D", name="Moon Cat",
                                                   bag=150_000_000)})
    assert w.launches["M1"]["quick_risk"]["band"] == "low"
    q3 = w.launches["M3"]["quick_risk"]
    assert q3["checks"]["creator_launches_24h"] == 2
    assert q3["checks"]["copycat_of"] == "M2"
    assert q3["band"] == "caution"
    assert sum(w.risk_counts.values()) == 3
