"""Before vs after migration paper test: filters, fills, friction and the verdict."""

from __future__ import annotations

import asyncio
from typing import Any

from tools import migration_compare as mc
from tools.grad_friction import FrictionModel
from tools.migr_metrics import (
    Filters,
    check,
    fees_from_pairs,
    holder_count,
    pool_buy,
    pool_from_pairs,
    pool_sell,
    top_holder_pcts,
)

MINT = "Mint1111"


class _Fr(FrictionModel):
    """Scripted friction: chosen outcomes, fixed fee, chosen sandwich."""

    def __init__(self, outcomes: list[str] | None = None, sw: float = 0.0,
                 fee: float = 0.001) -> None:
        super().__init__(enabled=True, seed=1)
        self.outs = list(outcomes or [])
        self.sw, self.f = sw, fee

    def fee(self) -> float:
        return self.f

    def outcome(self) -> str:
        return self.outs.pop(0) if self.outs else "landed"

    def sandwich_pct(self, bound_pct: float) -> float:
        return min(self.sw, bound_pct)


def _flt(**kw: Any) -> Filters:
    f = Filters()
    f.min_fees_sol, f.min_holders, f.max_top1_pct, f.max_top10_pct = 2.0, 250, 5.0, 25.0
    f.unknown = "skip"
    for k, v in kw.items():
        setattr(f, k, v)
    return f


GOOD = {"fees_sol": 3.0, "holders": 400, "top1_pct": 3.0, "top10_pct": 18.0}


def _core(pre: _Fr | None = None, post: _Fr | None = None, **cfg: Any):
    c = mc.Cfg()
    c.seed_usd, c.size_pct, c.max_open, c.slippage_pct = 500, 10, 3, 5
    c.tp_pct, c.sl_pct, c.max_hold_min, c.post_wait_s = 40, 25, 30, 90
    c.pre_max_sol, c.pool_fee_pct, c.post_window_s = 84, 0.30, 900
    for k, v in cfg.items():
        setattr(c, k, v)
    state = {"books": {k: mc.new_book(500, 100.0, 0.0) for k in mc.STRATS}}
    log: list[dict[str, Any]] = []
    core = mc.Compare(state, c, _flt(), {"pre": pre or _Fr(), "post": post or _Fr()},
                      log.append)
    return core, state, log


def _curve(real_sol: float) -> dict[str, Any]:
    v_sol = 30.0 + real_sol
    return mc.curve_market(v_sol, 30.0 * 1073.0 / v_sol * 1e3)


def _pool(px: float) -> dict[str, Any]:
    return mc.pool_market({"px": px, "tok": 200e6, "sol": 200e6 * px})


# ---------------- filters ----------------
def test_filters_pass_and_fail_with_reasons() -> None:
    assert check(GOOD, _flt()) == (True, [])
    ok, why = check({**GOOD, "holders": 90, "top1_pct": 9.0}, _flt())
    assert not ok and any("holders" in w for w in why) and any("top holder" in w for w in why)


def test_unknown_signal_skips_unless_allowed() -> None:
    m = {**GOOD, "holders": None}
    assert check(m, _flt())[0] is False
    assert check(m, _flt(unknown="allow"))[0] is True


def test_fees_from_dexscreener_volume() -> None:
    pairs = [{"dexId": "pumpfun", "volume": {"h24": 40000},
              "txns": {"h24": {"buys": 900, "sells": 600}}},
             {"dexId": "raydium", "volume": {"h24": 99999}}]
    fees, txns = fees_from_pairs(pairs, sol_usd=200.0, fee_rate_pct=1.25)
    assert fees is not None and round(fees, 3) == 2.5 and txns == 1500
    assert fees_from_pairs([], 200.0, 1.25) == (None, None)


def test_pool_from_pairs_and_constant_product() -> None:
    p = pool_from_pairs([{"dexId": "pumpswap", "priceNative": "0.0000004",
                          "liquidity": {"base": 2e8, "quote": 80}}])
    assert p == {"px": 4e-7, "tok": 2e8, "sol": 80.0}
    tok = pool_buy(p, 1.0, 0.3)
    assert tok < 1.0 / 4e-7                       # our own impact costs us
    assert pool_sell(p, tok, 0.3) < 1.0           # round trip loses fees + impact


class _Rpc:
    url = "https://mainnet.helius-rpc.com/?api-key=x"

    def __init__(self, replies: dict[str, Any]) -> None:
        self.replies = replies

    async def call(self, method: str, params: Any) -> Any:
        r = self.replies[method]
        return r.pop(0) if isinstance(r, list) else r


def test_holder_count_pages_and_ignores_empty() -> None:
    page1 = {"token_accounts": [{"owner": f"w{i}", "amount": 5} for i in range(1000)]}
    page2 = {"token_accounts": [{"owner": "w1", "amount": 1}, {"owner": "z", "amount": 0},
                                {"owner": "y", "amount": 2}]}
    rpc = _Rpc({"getTokenAccounts": [page1, page2]})
    assert asyncio.run(holder_count(rpc, MINT)) == 1001
    rpc.url = "https://api.mainnet-beta.solana.com"
    assert asyncio.run(holder_count(rpc, MINT)) is None


def test_top_holders_leave_out_curve_and_pool() -> None:
    accts = [{"address": "a0", "uiAmount": 600e6}, {"address": "a1", "uiAmount": 40e6},
             {"address": "a2", "uiAmount": 10e6}]
    infos = [{"data": {"parsed": {"info": {"owner": "CURVE"}}}},
             {"data": {"parsed": {"info": {"owner": "whale"}}}},
             {"data": {"parsed": {"info": {"owner": "fish"}}}}]
    rpc = _Rpc({"getTokenLargestAccounts": {"value": accts},
                "getMultipleAccounts": {"value": infos}})
    top1, top10 = asyncio.run(top_holder_pcts(rpc, MINT, {"CURVE"}))
    assert top1 is not None and top10 is not None
    assert round(top1, 2) == 4.0 and round(top10, 2) == 5.0


# ---------------- strategies ----------------
def test_failed_filter_means_no_trade_either_way() -> None:
    core, state, _ = _core()
    core.on_candidate(MINT, "BAD", {**GOOD, "holders": 10}, 77, 0)
    core.on_market(MINT, "BAD", _curve(78), 1)
    core.on_migrated(MINT, 10)
    core.on_market(MINT, "BAD", _pool(4e-7), 200)
    assert all(not state["books"][s]["pending"] for s in mc.STRATS)


def test_pre_buys_on_curve_next_poll_and_holds_through_migration() -> None:
    core, state, log = _core()
    core.on_candidate(MINT, "OK", GOOD, 77, 0)
    core.on_market(MINT, "OK", _curve(78), 1)           # signal
    pre = state["books"]["pre"]
    assert MINT in pre["pending"] and not state["books"]["post"]["pending"]
    core.on_market(MINT, "OK", _curve(79), 4)           # fills at the moved price
    pos = pre["positions"][MINT]
    assert pos["venue"] == "curve" and pos["cost_sol"] == round(0.5, 6)
    assert pos["entry_px"] > _curve(79)["px"]          # fee + impact in the entry
    opened = [e for e in log if e["event"] == "open"][0]
    assert opened["strategy"] == "pre" and opened["chase_pct"] > 0
    core.on_migrated(MINT, 10)                          # still held
    assert MINT in pre["positions"]


def test_pre_misses_when_too_close_to_migration() -> None:
    core, state, log = _core()
    core.on_candidate(MINT, "LATE", GOOD, 84.5, 0)
    core.on_market(MINT, "LATE", _curve(84.5), 1)
    assert not state["books"]["pre"]["pending"]
    assert log[-1]["event"] == "miss" and log[-1]["reason"] == "too_close_to_migration"


def test_curve_buy_in_flight_at_migration_reverts_with_fee() -> None:
    core, state, log = _core()
    core.on_candidate(MINT, "OK", GOOD, 83, 0)
    core.on_market(MINT, "OK", _curve(83.5), 1)
    core.on_migrated(MINT, 2)
    pre = state["books"]["pre"]
    assert not pre["pending"] and pre["realized_sol"] == -0.001
    assert log[-1]["reason"] == "migrated_before_fill"


def test_post_waits_out_the_snipers_then_buys_on_pool() -> None:
    core, state, log = _core()
    core.on_candidate(MINT, "OK", GOOD, 77, 0)
    core.on_migrated(MINT, 100)
    core.on_market(MINT, "OK", _pool(4e-7), 150)        # inside the wait
    post = state["books"]["post"]
    assert not post["pending"]
    core.on_market(MINT, "OK", _pool(4e-7), 200)        # signal after 90s
    core.on_market(MINT, "OK", _pool(4.1e-7), 205)      # fill
    assert post["positions"][MINT]["venue"] == "pool"
    assert [e for e in log if e["event"] == "open"][0]["secs_after_migration"] == 105


def test_same_exits_tp_capped_sl_gaps() -> None:
    core, state, log = _core()
    core.on_candidate(MINT, "OK", GOOD, 77, 0)
    core.on_migrated(MINT, 0)
    core.on_market(MINT, "OK", _pool(1e-6), 100)
    core.on_market(MINT, "OK", _pool(1e-6), 105)
    entry = state["books"]["post"]["positions"][MINT]["entry_px"]
    core.on_market(MINT, "OK", _pool(entry * 1.45), 110)   # TP signal
    core.on_market(MINT, "OK", _pool(entry * 3.0), 115)    # gap way up: capped
    close = [e for e in log if e["event"] == "close"][0]
    assert close["exit_reason"] == "take_profit"
    assert 30 < close["net_pct"] < 41                      # not +200%


def test_stop_loss_keeps_the_gap() -> None:
    core, state, log = _core()
    core.on_candidate(MINT, "OK", GOOD, 77, 0)
    core.on_migrated(MINT, 0)
    core.on_market(MINT, "OK", _pool(1e-6), 100)
    core.on_market(MINT, "OK", _pool(1e-6), 105)
    entry = state["books"]["post"]["positions"][MINT]["entry_px"]
    core.on_market(MINT, "OK", _pool(entry * 0.7), 110)
    core.on_market(MINT, "OK", _pool(entry * 0.4), 115)
    close = [e for e in log if e["event"] == "close"][0]
    assert close["exit_reason"] == "stop_loss" and close["net_pct"] < -55


def test_friction_drop_retry_fail_revert_and_sandwich() -> None:
    # dropped twice then landed with a 2% sandwich
    core, state, log = _core(pre=_Fr(["dropped", "dropped"], sw=2.0))
    core.on_candidate(MINT, "OK", GOOD, 77, 0)
    for t in (1, 4, 7, 10):
        core.on_market(MINT, "OK", _curve(78), t)
    pos = state["books"]["pre"]["positions"][MINT]
    assert pos["drops"] == 2 and round(pos["mev_sol"], 4) == 0.01
    # a failed buy costs the fee and no position
    core2, st2, log2 = _core(pre=_Fr(["failed"]))
    core2.on_candidate(MINT, "OK", GOOD, 77, 0)
    core2.on_market(MINT, "OK", _curve(78), 1)
    core2.on_market(MINT, "OK", _curve(78), 4)
    assert not st2["books"]["pre"]["positions"] and log2[-1]["reason"] == "tx_failed"
    # price ran past the slippage bound: revert
    core3, st3, log3 = _core()
    core3.on_candidate(MINT, "OK", GOOD, 77, 0)
    core3.on_market(MINT, "OK", _curve(78), 1)
    core3.on_market(MINT, "OK", _curve(83.9), 4)
    assert log3[-1]["reason"] == "tx_revert_slippage"


def test_feed_lost_writes_position_down() -> None:
    core, state, log = _core(feed_lost_s=600)
    core.on_candidate(MINT, "OK", GOOD, 77, 0)
    core.on_market(MINT, "OK", _curve(78), 1)
    core.on_market(MINT, "OK", _curve(78), 4)
    core.on_migrated(MINT, 5)
    core.on_tick(700)
    close = log[-1]
    assert close["exit_reason"] == "feed_lost" and close["pnl_sol"] < 0


# ---------------- verdict ----------------
def _closes(strat: str, pnls: list[float]) -> list[dict[str, Any]]:
    return [{"event": "close", "strategy": strat, "mint": f"m{i}", "pnl_sol": p,
             "net_pct": p / 0.5 * 100} for i, p in enumerate(pnls)]


def test_verdict_needs_enough_trades_then_picks_net_after_costs() -> None:
    book = mc.new_book(500, 100.0, 0.0)
    few = mc.summarize(_closes("pre", [0.1]), book, "pre", 100)
    many = mc.summarize(_closes("post", [0.1] * 25), book, "post", 100)
    assert "Not enough trades" in mc.verdict(few, many, 20)
    pre = mc.summarize(_closes("pre", [0.2] * 12 + [-0.1] * 13), book, "pre", 100)
    post = mc.summarize(_closes("post", [0.1] * 15 + [-0.15] * 10), book, "post", 100)
    v = mc.verdict(pre, post, 20)
    assert v.startswith("Buying before migration has the edge") and pre["loss_rate"] == 52.0
    bad = mc.summarize(_closes("post", [-0.1] * 25), book, "post", 100)
    worse = mc.summarize(_closes("pre", [-0.2] * 25), book, "pre", 100)
    assert mc.verdict(worse, bad, 20).startswith("Neither has an edge")


def test_head_to_head_on_same_coins() -> None:
    ev = _closes("pre", [0.2, -0.1]) + _closes("post", [0.1, 0.05])
    assert mc.head_to_head(ev) == {"coins": 2, "pre_better": 1, "post_better": 1}


def test_dashboard_section_reads_state_and_log(tmp_path: Any, monkeypatch: Any) -> None:
    import json

    from tools import copy_dashboard as dash

    state_f, log_f = tmp_path / "s.json", tmp_path / "l.jsonl"
    monkeypatch.setattr(mc, "STATE_FILE", str(state_f))
    monkeypatch.setattr(mc, "LOG_FILE", str(log_f))
    assert dash._migration(100.0) is None
    core, state, log = _core()
    core.on_candidate(MINT, "OK", GOOD, 77, 1)
    state["filters"], state["cfg"] = _flt().as_dict(), core.cfg.as_dict()
    state_f.write_text(json.dumps(state))
    rows = log + _closes("post", [0.05, -0.02])
    for r in rows:
        r.setdefault("ts", 5)
    log_f.write_text("\n".join(json.dumps(r) for r in rows))
    m = dash._migration(100.0)
    assert m["post"]["trades"] == 2 and m["checked"] == 1 and m["passed"] == 1
    assert "Not enough trades" in m["verdict"] and len(m["recent"]) == 2


# ---------------- calibration ----------------
def test_outcome_logged_for_coin_that_failed_the_filter() -> None:
    core, state, log = _core(outcome_min=30)
    core.on_candidate(MINT, "BAD", {**GOOD, "holders": 10}, 77, 0)
    core.on_migrated(MINT, 10)
    assert core.wants_pool_price(MINT, 20)
    core.on_market(MINT, "BAD", _pool(4e-7), 20)          # first PumpSwap price
    core.on_market(MINT, "BAD", _pool(2.9e-7), 100)       # -27.5%: stop level first
    core.on_market(MINT, "BAD", _pool(6e-7), 300)         # later +50% doesn't change it
    core.on_market(MINT, "BAD", _pool(5e-7), 20 + 1800)   # window over
    out = [e for e in log if e["event"] == "outcome"]
    assert len(out) == 1
    assert out[0]["result"] == "loss" and out[0]["passed"] is False
    assert out[0]["max_gain_pct"] == 50.0 and out[0]["max_drop_pct"] == -27.5
    assert not core.wants_pool_price(MINT, 1900)


def test_calibrate_suggests_thresholds_from_winners() -> None:
    from tools.migr_calibrate import calibrate, format_report
    ev: list[dict[str, Any]] = []
    for i in range(12):   # winners: more fees, more holders, less concentrated
        ev.append({"event": "filter", "mint": f"w{i}", "fees_sol_paid": 10 + i,
                   "holders": 200 + 10 * i, "top1_pct": 3 + 0.1 * i, "top10_pct": 20 + i})
        ev.append({"event": "outcome", "mint": f"w{i}", "result": "win"})
    for i in range(12):   # losers
        ev.append({"event": "filter", "mint": f"l{i}", "fees_sol_paid": 2 + i * 0.5,
                   "holders": 60 + 10 * i, "top1_pct": 9 + i, "top10_pct": 40 + i})
        ev.append({"event": "outcome", "mint": f"l{i}", "result": "loss"})
    ev.append({"event": "outcome", "mint": "nofilter", "result": "win"})  # ignored
    c = calibrate(ev)
    assert (c["coins"], c["wins"], c["losses"]) == (24, 12, 12)
    fees = next(s for s in c["signals"] if s["env"] == "MIGR_MIN_FEES_SOL")
    assert fees["ready"] and fees["threshold"] == 12.0
    assert fees["keeps_win_pct"] >= 80 and fees["cuts_loss_pct"] == 100
    top10 = next(s for s in c["signals"] if s["env"] == "MIGR_MAX_TOP10_PCT")
    assert top10["threshold"] == 29.0 and top10["cuts_loss_pct"] == 100
    assert "MIGR_MIN_HOLDERS=" in format_report(c)


def test_calibrate_waits_for_enough_coins() -> None:
    from tools.migr_calibrate import calibrate, format_report
    ev: list[dict[str, Any]] = [
        {"event": "filter", "mint": "a", "fees_sol_paid": 9, "holders": 150,
         "top1_pct": 4, "top10_pct": 22},
        {"event": "outcome", "mint": "a", "result": "win"},
    ]
    c = calibrate(ev)
    assert not any(s["ready"] for s in c["signals"])
    assert "Need at least 10 winners" in format_report(c)
