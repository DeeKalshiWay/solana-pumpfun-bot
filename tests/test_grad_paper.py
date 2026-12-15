"""Paper-mode friction, the $500 book, the rug gate and the dashboard numbers."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from tools import copy_dashboard as dash
from tools import grad_rug
from tools import graduation_sniper as gs
from tools.grad_friction import FrictionModel
from watcher.settings import Settings


class _Tracker:
    def __init__(self, real_sol: float = 0.0, mint: str = "Mint111") -> None:
        if not real_sol:
            real_sol = gs.ENTRY_REAL_SOL + 0.2
        self.mint = mint
        self.symbol = "TEST"
        self.creator = "creator1"
        self.real_sol = real_sol
        self.v_sol = gs.VIRTUAL_SOL_INIT + real_sol
        self.v_tok = (30.0 * (1073000000 / 1e6)) / self.v_sol
        self.max_dump_sol = 0.0
        self.dump_recovered = False
        self.first_seen = time.time() - 3600
        self.created_ts = time.time() - 600
        self.rejected_reason: str | None = None
        self.creator_coins = 1
        self.creator_grads = 1
        self.reply_count = 5

    def velocity(self, _w: float) -> float:
        return 10.0

    def climb_quality(self) -> tuple[int, float]:
        return 6, 0.3


class _Allow:
    def allows(self, **_kw: Any) -> tuple[bool, str]:
        return True, ""


class _Scripted(FrictionModel):
    """Friction with outcomes and sandwiches chosen by the test."""

    def __init__(self, outcomes: list[str], sandwich: float = 0.0, fee: float = 0.001):
        super().__init__(enabled=True, seed=1)
        self.outcomes = list(outcomes)
        self.sw = sandwich
        self.fixed_fee = fee

    def fee(self) -> float:
        return self.fixed_fee

    def outcome(self) -> str:
        return self.outcomes.pop(0) if self.outcomes else "landed"

    def sandwich_pct(self, bound_pct: float) -> float:
        return min(self.sw, bound_pct)


def _sniper(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, friction: FrictionModel,
            gate: Any = None) -> Any:
    monkeypatch.setattr(gs, "TRADES_LOG", str(tmp_path / "trades.jsonl"))
    monkeypatch.setattr(gs, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(gs, "KILL_FILE", str(tmp_path / "KILL"))
    s = gs.GraduationSniper.__new__(gs.GraduationSniper)
    s.trackers, s.pending = {}, {}
    s.state = {"positions": {}, "recent_stops": {},
               "account": {"seed_sol": 4.0, "seed_usd": 500.0, "realized_sol": 0.0}}
    s.entry_real_sol = gs.ENTRY_REAL_SOL
    s.velocity_floor = gs.VELOCITY_FLOOR_SOL
    s._hour_stats, s._hour_stats_ts = {}, time.time() + 1e6
    s.alerts = gs.GradAlerts(enabled=False)
    s.brain = _Allow()
    s.autotune = False
    s.friction = friction
    s.rug_gate = gate
    return s


def _events(tmp_path: Any) -> list[dict[str, Any]]:
    p = tmp_path / "trades.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def _submit(s: Any, t: _Tracker) -> None:
    s.trackers[t.mint] = t
    s._maybe_enter(t)
    assert t.mint in s.pending, t.rejected_reason


# ── friction model ──────────────────────────────────────────────────────────
def test_friction_off_is_the_old_model() -> None:
    f = FrictionModel(enabled=False, base_fee_sol=0.0007)
    assert {f.fee() for _ in range(50)} == {0.0007}
    assert {f.outcome() for _ in range(50)} == {"landed"}
    assert f.sandwich_pct(2.0) == 0.0


def test_friction_rates_and_bounds() -> None:
    f = FrictionModel(enabled=True, base_fee_sol=0.001, spike_prob=0.2, spike_mult_max=8,
                      drop_prob=0.05, fail_prob=0.03, sandwich_prob=0.25, seed=7)
    n = 20000
    fees = [f.fee() for _ in range(n)]
    assert min(fees) == 0.001 and max(fees) <= 0.008 + 1e-12
    assert 0.17 < sum(x > 0.001 for x in fees) / n < 0.23
    outs = [f.outcome() for _ in range(n)]
    assert 0.04 < outs.count("dropped") / n < 0.06
    assert 0.02 < outs.count("failed") / n < 0.04
    sws = [f.sandwich_pct(2.0) for _ in range(n)]
    assert max(sws) <= 2.0
    assert 0.22 < sum(x > 0 for x in sws) / n < 0.28


# ── $500 book ───────────────────────────────────────────────────────────────
def test_new_book_is_500_dollars_in_sol(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOL_USD", "125")
    book = gs._new_book(now=1000.0)
    assert book["seed_usd"] == gs.SEED_USD == 500.0
    assert book["seed_sol"] == 4.0
    assert book["sol_usd_at_start"] == 125.0 and book["book_start"] == 1000.0


def test_old_5_sol_book_is_set_aside(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("SOL_USD", "100")
    state = tmp_path / "graduation_state.json"
    state.write_text(json.dumps({"positions": {}, "recent_stops": {},
                                 "account": {"seed_sol": 5.0, "realized_sol": -1.2}}))
    monkeypatch.setattr(gs, "STATE_FILE", str(state))
    s = gs._load_state()
    assert s["account"]["seed_sol"] == 5.0 and s["account"]["seed_usd"] == 500.0
    assert s["account"]["realized_sol"] == 0.0
    kept = [p for p in tmp_path.iterdir() if "before" in p.name]
    assert len(kept) == 1 and json.loads(kept[0].read_text())["account"]["realized_sol"] == -1.2


def test_existing_500_book_is_kept(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    state = tmp_path / "graduation_state.json"
    state.write_text(json.dumps({"positions": {}, "recent_stops": {},
                                 "account": {"seed_sol": 4.0, "seed_usd": 500.0,
                                             "realized_sol": 0.3}}))
    monkeypatch.setattr(gs, "STATE_FILE", str(state))
    assert gs._load_state()["account"]["realized_sol"] == 0.3


def test_no_price_refuses_to_guess(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gs, "sol_usd_price", lambda: None)
    with pytest.raises(SystemExit):
        gs._new_book()


# ── execution friction ──────────────────────────────────────────────────────
def test_failed_buy_pays_the_fee_and_never_fills(monkeypatch, tmp_path) -> None:
    s = _sniper(monkeypatch, tmp_path, _Scripted(["failed"], fee=0.002))
    t = _Tracker()
    _submit(s, t)
    s._execute_pending(t)
    assert not s.state["positions"]
    assert s.state["account"]["realized_sol"] == pytest.approx(-0.002)
    assert _events(tmp_path)[-1]["reason"] == "tx_failed"


def test_dropped_buy_retries_without_a_fee_then_gives_up(monkeypatch, tmp_path) -> None:
    s = _sniper(monkeypatch, tmp_path, _Scripted(["dropped"] * 10))
    t = _Tracker()
    _submit(s, t)
    for _ in range(gs.MAX_DROP_RETRIES):
        s._execute_pending(t)
        assert t.mint in s.pending
    s._execute_pending(t)
    assert t.mint not in s.pending and not s.state["positions"]
    assert s.state["account"]["realized_sol"] == 0.0
    assert _events(tmp_path)[-1]["reason"] == "tx_dropped"


def test_drop_then_land_opens_with_the_drop_recorded(monkeypatch, tmp_path) -> None:
    s = _sniper(monkeypatch, tmp_path, _Scripted(["dropped", "landed"]))
    t = _Tracker()
    _submit(s, t)
    s._execute_pending(t)
    s._execute_pending(t)
    pos = s.state["positions"][t.mint]
    assert pos["drops"] == 1 and pos["fees_sol"] == 0.001


def test_sandwich_costs_tokens_up_to_the_slippage_bound(monkeypatch, tmp_path) -> None:
    clean = _sniper(monkeypatch, tmp_path, _Scripted([], sandwich=0.0))
    t = _Tracker()
    _submit(clean, t)
    clean._execute_pending(t)
    base = clean.state["positions"][t.mint]["tokens"]

    hit = _sniper(monkeypatch, tmp_path, _Scripted([], sandwich=1.5))
    t2 = _Tracker()
    _submit(hit, t2)
    t2.v_sol += 0.0  # price unchanged in flight
    hit._execute_pending(t2)
    pos = hit.state["positions"][t2.mint]
    assert pos["tokens"] == pytest.approx(base / 1.015)
    assert pos["mev_sol"] > 0


def test_sandwich_never_pushes_past_the_bound(monkeypatch, tmp_path) -> None:
    s = _sniper(monkeypatch, tmp_path, _Scripted([], sandwich=2.0))
    t = _Tracker()
    _submit(s, t)
    # price already moved 1.5% against us in flight: the bot only gets the last 0.5%
    t.v_sol *= 1.0075
    t.v_tok /= 1.0075
    s._execute_pending(t)
    ev = [e for e in _events(tmp_path) if e["event"] == "open"][-1]
    assert ev["mev_pct"] == pytest.approx(2.0 - ev["moved_in_flight_pct"], abs=0.02)


def test_failed_sell_keeps_the_position_and_adds_the_fee(monkeypatch, tmp_path) -> None:
    s = _sniper(monkeypatch, tmp_path, _Scripted(["landed", "failed", "landed"]))
    t = _Tracker()
    _submit(s, t)
    s._execute_pending(t)
    s._place_sell(t.mint, "timeout", 0.0)
    s._execute_pending(t)
    pos = s.state["positions"][t.mint]
    assert pos["sell_fails"] == 1 and pos["fees_sol"] == pytest.approx(0.002)
    s._execute_pending(t)
    assert t.mint not in s.state["positions"]
    close = [e for e in _events(tmp_path) if e["event"] == "close"][-1]
    assert close["fees_sol"] == pytest.approx(0.003)  # buy + failed sell + sell
    assert close["sell_fails"] == 1
    assert close["friction_sol"] >= close["fees_sol"]


def test_close_books_the_whole_friction(monkeypatch, tmp_path) -> None:
    s = _sniper(monkeypatch, tmp_path, _Scripted([], sandwich=1.0, fee=0.001))
    t = _Tracker()
    _submit(s, t)
    s._execute_pending(t)
    s._close(t.mint, "migration", gs.MIGRATION_HAIRCUT_PCT)
    close = [e for e in _events(tmp_path) if e["event"] == "close"][-1]
    assert close["haircut_sol"] > 0 and close["mev_sol"] > 0
    assert close["friction_sol"] == pytest.approx(
        close["fees_sol"] + close["mev_sol"] + close["haircut_sol"], abs=1e-5)
    assert s.state["account"]["realized_sol"] == pytest.approx(close["pnl_sol"], abs=1e-5)


# ── rug gate ────────────────────────────────────────────────────────────────
def _gate(**kw: Any) -> grad_rug.RugGate:
    return grad_rug.RugGate(settings=Settings(), enabled=True, **kw)


def test_known_rugger_is_blocked_without_rpc(monkeypatch, tmp_path) -> None:
    gate = _gate(rpc=None, ruggers={"creator1"})
    gate.rpc = None
    s = _sniper(monkeypatch, tmp_path, _Scripted([]), gate=gate)
    t = _Tracker()
    s._maybe_enter(t)
    assert not s.pending and t.rejected_reason == "rug"
    skip = _events(tmp_path)[-1]
    assert skip["reason"].startswith("rug ") and skip["rug_score"] >= 60


def test_no_rpc_key_lets_unknown_creators_through(monkeypatch, tmp_path) -> None:
    gate = _gate(ruggers=set())
    gate.rpc = None
    s = _sniper(monkeypatch, tmp_path, _Scripted([]), gate=gate)
    t = _Tracker()
    s._maybe_enter(t)
    assert t.mint in s.pending


def test_full_score_runs_in_the_background_and_blocks_high(monkeypatch, tmp_path) -> None:
    calls: list[str] = []

    async def fake_full(_rpc, mint, _creator, _ib, settings, _ruggers):
        calls.append(mint)
        from watcher.rugscore import score_signals
        return score_signals({"top10_pct": 70, "fresh_count": 6, "fresh_checked": 8,
                              "dev_sold_frac": 0.9}, settings), {}

    monkeypatch.setattr(grad_rug, "full_score", fake_full)
    gate = _gate(rpc=object(), ruggers=set())
    s = _sniper(monkeypatch, tmp_path, _Scripted([]), gate=gate)
    t = _Tracker()

    async def run() -> None:
        s._maybe_enter(t)          # starts the check, doesn't buy yet
        assert not s.pending and t.rejected_reason is None
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        s._maybe_enter(t)          # score is in: HIGH, blocked
        s._maybe_enter(t)          # cached, no second check

    asyncio.run(run())
    assert calls == [t.mint]
    assert not s.pending and t.rejected_reason == "rug"


def test_rug_check_errors_dont_stop_trading(monkeypatch, tmp_path) -> None:
    async def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("rpc down")

    monkeypatch.setattr(grad_rug, "full_score", boom)
    gate = _gate(rpc=object(), ruggers=set())
    s = _sniper(monkeypatch, tmp_path, _Scripted([]), gate=gate)
    t = _Tracker()

    async def run() -> None:
        s._maybe_enter(t)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        s._maybe_enter(t)

    asyncio.run(run())
    assert t.mint in s.pending
    assert gate.cache[t.mint]["band"] == "unchecked"


# ── dashboard ───────────────────────────────────────────────────────────────
def test_dashboard_shows_this_book_with_friction(monkeypatch, tmp_path) -> None:
    log = tmp_path / "trades.jsonl"
    state = tmp_path / "state.json"
    rows = [
        {"event": "close", "ts": 50, "symbol": "OLD", "pnl_sol": 9.0},  # older book
        {"event": "open", "ts": 110, "symbol": "A", "size_sol": 0.25, "mev_pct": 1.0,
         "drops": 1},
        {"event": "close", "ts": 120, "symbol": "A", "pnl_sol": 0.01, "fees_sol": 0.002,
         "mev_sol": 0.003, "haircut_sol": 0.0, "drops": 0, "sell_fails": 1},
        {"event": "entry_fail", "ts": 130, "reason": "tx_failed", "fee_sol": 0.001},
        {"event": "entry_fail", "ts": 131, "reason": "tx_revert_slippage", "fee_sol": 0.001},
        {"event": "skip", "ts": 140, "symbol": "<b>RUG</b>", "reason": "rug 80/100: x",
         "rug_score": 80, "rug_reasons": ["x"]},
        {"event": "skip", "ts": 141, "symbol": "Z", "reason": "velocity 1 < 2"},
    ]
    log.write_text("\n".join(json.dumps(r) for r in rows))
    state.write_text(json.dumps({"positions": {}, "account": {
        "seed_sol": 4.0, "seed_usd": 500.0, "sol_usd_at_start": 125.0,
        "book_start": 100, "realized_sol": 0.008}}))
    monkeypatch.setattr(dash, "GRAD_LOG", str(log))
    monkeypatch.setattr(dash, "GRAD_STATE", str(state))
    monkeypatch.setattr(dash, "GRAD_LIVE", str(tmp_path / "none.json"))
    monkeypatch.setattr(dash, "sol_usd_price", lambda timeout=4: 130.0)
    dash._PX.update(ts=0.0, px=None)
    d = dash._data()
    st = d["stats"]
    assert st["closed"] == 1 and st["seed_usd"] == 500.0
    assert st["balance_sol"] == pytest.approx(4.01)
    assert st["balance_usd"] == pytest.approx(4.01 * 130.0)
    f = d["friction"]
    assert f["tx_fees_sol"] == pytest.approx(0.004)
    assert f["sandwich_sol"] == pytest.approx(0.003)
    assert f["failed"] == 1 + 0 and f["reverted"] == 1 and f["sell_fails"] == 1
    assert f["drops_retried"] == 1 and f["sandwiched"] == 1
    assert d["blocked_count"] == 1 and d["blocked"][0]["rug_score"] == 80
    assert "function esc" in dash.HTML


def test_env_example_placeholders_mean_no_rpc(monkeypatch) -> None:
    from watcher import settings as ws
    monkeypatch.setenv("RPC_URL", "https://mainnet.helius-rpc.com/?api-key=YOUR_HELIUS_KEY_HERE")
    monkeypatch.setenv("HELIUS_API_KEY", "YOUR_HELIUS_KEY_HERE")
    monkeypatch.delenv("WATCHER_RPC_URL", raising=False)
    assert ws._rpc_url() == grad_rug.PUBLIC_RPC
    monkeypatch.setenv("HELIUS_API_KEY", "abc123")
    assert ws._rpc_url().endswith("api-key=abc123")
