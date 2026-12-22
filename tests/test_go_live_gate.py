"""Tests for analytics.go_live_gate.

Each criterion is a pure function over (trades, thresholds) — no I/O.
These pin the pass/fail/insufficient verdicts so a future refactor
doesn't quietly turn a NO-GO into a GO.
"""
import json
import re
from pathlib import Path

import pytest

from analytics import go_live_gate
from analytics.go_live_gate import (
    _check_ev_per_trade,
    _check_payoff_breakeven,
    _check_symbol_concentration,
    main,
    run_sniper_gate,
)


def _t(pnl_sol: float, symbol: str = "X") -> dict:
    return {"pnl_sol": pnl_sol, "symbol": symbol}


class TestEVPerTrade:
    def test_insufficient_data_below_min(self):
        v = _check_ev_per_trade([_t(1)] * 5, min_trades=200)
        assert v.passed is None     # not False — we want fail-OPEN here
        assert "5 trades" in v.detail

    def test_fails_when_ev_negative(self):
        trades = [_t(-0.01)] * 200
        v = _check_ev_per_trade(trades, min_trades=200)
        assert v.passed is False
        assert "EV -0" in v.detail

    def test_passes_when_ev_positive_above_min(self):
        trades = [_t(0.01)] * 200
        v = _check_ev_per_trade(trades, min_trades=200)
        assert v.passed is True

    def test_empty_is_insufficient_not_fail(self):
        v = _check_ev_per_trade([], min_trades=200)
        assert v.passed is None


class TestPayoffBreakeven:
    def test_insufficient_when_no_losses(self):
        v = _check_payoff_breakeven([_t(0.01), _t(0.02), _t(0.05)])
        assert v.passed is None

    def test_fails_on_asymmetric_loss_dominance(self):
        # 66% WR but losses are 4× the wins → EV negative
        trades = [_t(0.01)] * 4 + [_t(-0.04)] * 2
        v = _check_payoff_breakeven(trades)
        assert v.passed is False

    def test_passes_when_payoff_clears_breakeven(self):
        # 60% WR, +0.02 win vs −0.01 loss → EV positive
        trades = [_t(0.02)] * 6 + [_t(-0.01)] * 4
        v = _check_payoff_breakeven(trades)
        assert v.passed is True


class TestSymbolConcentration:
    def test_fails_when_one_symbol_dominates(self):
        trades = [_t(0.10, "BIG"), _t(0.01, "A"), _t(0.01, "B"), _t(-0.01, "C")]
        v = _check_symbol_concentration(trades, max_pct=0.25)
        assert v.passed is False
        assert "BIG" in v.detail

    def test_passes_when_diversified(self):
        trades = [_t(0.02, c) for c in "ABCDEFGHIJ"]
        v = _check_symbol_concentration(trades, max_pct=0.25)
        assert v.passed is True

    def test_negative_concentration_counts_against_cap(self):
        """A symbol that LOST a lot also counts as concentration — we
        don't want one ticker to be most of the variance either direction."""
        trades = [_t(-0.10, "RUG"), _t(0.01, "A"), _t(0.01, "B")]
        v = _check_symbol_concentration(trades, max_pct=0.25)
        assert v.passed is False

    def test_zero_pnl_is_insufficient(self):
        v = _check_symbol_concentration([_t(0, "A"), _t(0, "B")], max_pct=0.25)
        assert v.passed is None


# ── Graduation sniper ────────────────────────────────────────────────────────

def _close(pnl_sol, i: int = 0, era: str | None = "scalp_v4") -> dict:
    rec = {"event": "close", "mint": f"mint{i}", "symbol": f"SYM{i}",
           "pnl_sol": pnl_sol, "strategy": "graduation_sniper"}
    if era is not None:         # the 54 pre-rewire closes carry no era at all
        rec["era"] = era
    return rec


def _book(wins: int, losses: int, era: str | None = "scalp_v4",
          win: float = 0.01, loss: float = -0.01) -> list[dict]:
    pnls = [win] * wins + [loss] * losses
    return [_close(p, i, era) for i, p in enumerate(pnls)]


@pytest.fixture
def gate(tmp_path, capsys):
    """Write records to a sniper log, run the CLI, return (exit code, checks)."""
    def run(records: list[dict] | None, raw_tail: str = ""):
        if records is not None:
            body = "".join(json.dumps(r) + "\n" for r in records)
            (tmp_path / "graduation_trades.jsonl").write_text(
                body + raw_tail, encoding="utf-8")
        code = main(["--logs-dir", str(tmp_path), "--json"])
        checks = json.loads(capsys.readouterr().out)
        return code, {c["name"][0]: c for c in checks}
    return run


class TestSniperGate:
    def test_passes_on_a_good_book(self, gate):
        noise = [{"event": "open", "era": "scalp_v4"}, {"event": "skip"},
                 {"event": "tail_close", "pnl_sol": -9.0}]
        code, checks = gate(noise + _book(21, 9))
        assert code == 0
        assert len(checks) == 5
        assert all(c["passed"] is True for c in checks.values())

    def test_fails_one_close_short_of_thirty(self, gate):
        code, checks = gate(_book(25, 4))
        assert code == 1
        assert checks["2"]["passed"] is False
        assert "only 29" in checks["2"]["detail"]

    def test_fails_at_exactly_sixty_percent(self, gate):
        # Profitable overall, so only the win-rate rule can stop it.
        code, checks = gate(_book(18, 12, win=0.05))
        assert code == 1
        assert [k for k, c in checks.items() if not c["passed"]] == ["2"]

    def test_fails_when_high_win_rate_still_loses_money(self, gate):
        code, checks = gate(_book(24, 6, loss=-0.05))
        assert code == 1
        assert checks["2"]["passed"] is True
        assert checks["3"]["passed"] is False
        assert checks["4"]["passed"] is False

    def test_fails_when_one_symbol_dominates(self, gate):
        code, checks = gate(_book(21, 9) + [_close(0.5, 99)])
        assert code == 1
        assert [k for k, c in checks.items() if not c["passed"]] == ["5"]

    def test_all_wins_is_not_a_pass(self, gate):
        """No losses means the loss size is unmeasured, not that it is zero."""
        code, checks = gate(_book(30, 0))
        assert code == 1
        assert checks["4"]["passed"] is False


class TestSniperMixedEras:
    @pytest.mark.parametrize("old_era", [None, "scalp_v3"])
    def test_old_wins_cannot_top_up_the_count(self, gate, old_era):
        code, checks = gate(_book(54, 0, era=old_era) + _book(15, 5))
        assert code == 1
        assert "only 20" in checks["2"]["detail"]
        assert "54 from other eras" in checks["1"]["detail"]

    def test_old_losses_do_not_sink_a_good_book(self, gate):
        code, checks = gate(_book(18, 36, era=None) + _book(21, 9))
        assert code == 0
        assert "21/30" in checks["2"]["detail"]


class TestSniperBadDataFailsClosed:
    """Each of these books would pass if the bad part were skipped."""

    def test_missing_file(self, gate):
        code, checks = gate(None)
        assert code == 1
        assert "no paper book" in checks["1"]["detail"]

    def test_empty_file(self, gate):
        code, checks = gate([])
        assert code == 1
        assert "empty" in checks["1"]["detail"]

    @pytest.mark.parametrize("tail, reason", [
        ('{"event": "close", "pnl_', "line 31 .* not valid JSON"),
        ("[]\n", "line 31 .* not an event record"),
        ('{"pnl_sol": -1}\n', "line 31 .* not an event record"),
    ])
    def test_unreadable_line(self, gate, tail, reason):
        code, checks = gate(_book(21, 9), raw_tail=tail)
        assert code == 1
        assert list(checks) == ["1"]
        assert re.search(reason, checks["1"]["detail"])

    @pytest.mark.parametrize("pnl", [None, "0.01", True, float("nan"), float("inf")])
    def test_unusable_pnl(self, gate, pnl):
        code, checks = gate(_book(21, 9) + [_close(pnl, 99)])
        assert code == 1
        assert "no usable pnl_sol" in checks["1"]["detail"]

    def test_not_utf8(self, tmp_path):
        log = tmp_path / "graduation_trades.jsonl"
        log.write_bytes(b"\xff\xfe")
        [check] = run_sniper_gate(log)
        assert check.passed is False
        assert "can't read" in check.detail


class TestSniperWiring:
    def test_matches_what_the_sniper_writes(self):
        """If this fails, the sniper changed structure: decide the go-live
        rule for the new era before updating the gate's constants."""
        from tools import graduation_sniper as gs
        assert go_live_gate.SNIPER_ERA == gs.STRATEGY_ERA
        assert (go_live_gate.ROOT / "logs" / go_live_gate.SNIPER_LOG_NAME
                == Path(gs.TRADES_LOG))

    def test_reads_a_close_logged_by_the_sniper(self, tmp_path, monkeypatch):
        from tools import graduation_sniper as gs
        log = tmp_path / "graduation_trades.jsonl"
        monkeypatch.setattr(gs, "TRADES_LOG", str(log))
        gs._log({"event": "close", "mint": "m", "symbol": "S", "pnl_sol": 0.01})
        closes, other = go_live_gate.load_sniper_closes(log)
        assert len(closes) == 1
        assert other == 0

    def test_the_sniper_rule_cannot_be_loosened_by_flag(self, tmp_path):
        with pytest.raises(SystemExit) as e:
            main(["--logs-dir", str(tmp_path), "--min-trades", "5"])
        assert e.value.code == 2

    def test_main_bot_gate_still_runs(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(go_live_gate, "run_gate",
                            lambda **kw: seen.update(kw) or [])
        main(["--strategy", "main", "--min-trades", "100", "--json"])
        assert seen["min_trades"] == 100
