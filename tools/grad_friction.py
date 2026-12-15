"""Extra live-trading friction for the paper graduation sniper. Paper only.

The sniper already models: fill at the next poll (send-to-land delay), pump.fun's 1%
fee each way, our own price impact on the curve, a tx fee charged on every submitted tx
(reverts too), slippage-bound reverts, and the migration haircut. This module adds the
rest of what hits a real fill:

- priority-fee spikes: most txs pay the base fee, some pay several times more
- dropped txs: never land (no fee), the order retries at the next poll at a new price
- failed txs: land but error out (fee paid, no fill)
- sandwich (MEV) bots: on hot mints a bot front-runs us up to our slippage bound

All rates are env-tunable. Set GRAD_FRICTION=0 to turn these extras off.
"""

from __future__ import annotations

import math
import os
import random
from dataclasses import dataclass


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


@dataclass
class FrictionModel:
    enabled: bool = os.getenv("GRAD_FRICTION", "1") not in ("0", "false", "no")
    base_fee_sol: float = _f("GRAD_TX_FEE_SOL", 0.0007)
    spike_prob: float = _f("GRAD_FEE_SPIKE_PROB", 0.15)     # share of txs in a fee spike
    spike_mult_max: float = _f("GRAD_FEE_SPIKE_MAX", 8.0)   # worst spike multiple
    drop_prob: float = _f("GRAD_DROP_PROB", 0.05)           # tx never lands
    fail_prob: float = _f("GRAD_FAIL_PROB", 0.03)           # tx lands and errors
    sandwich_prob: float = _f("GRAD_SANDWICH_PROB", 0.25)   # hot mint gets sandwiched
    seed: int | None = None

    def __post_init__(self) -> None:
        self.rng = random.Random(self.seed)

    def fee(self) -> float:
        """Priority + base fee for one submitted tx."""
        if not self.enabled or self.rng.random() >= self.spike_prob:
            return self.base_fee_sol
        # log-uniform between 1.5x and spike_mult_max
        lo, hi = math.log(1.5), math.log(max(1.5, self.spike_mult_max))
        return self.base_fee_sol * math.exp(self.rng.uniform(lo, hi))

    def outcome(self) -> str:
        """'landed', 'dropped' (no fee, retry) or 'failed' (fee paid, no fill)."""
        if not self.enabled:
            return "landed"
        r = self.rng.random()
        if r < self.drop_prob:
            return "dropped"
        if r < self.drop_prob + self.fail_prob:
            return "failed"
        return "landed"

    def sandwich_pct(self, bound_pct: float) -> float:
        """Extra price loss from a sandwich bot, at most our slippage bound."""
        if not self.enabled or self.rng.random() >= self.sandwich_prob:
            return 0.0
        return self.rng.uniform(0.3, max(0.3, bound_pct))

    def describe(self) -> str:
        if not self.enabled:
            return "extra friction OFF"
        return (f"fee {self.base_fee_sol} SOL (spikes {self.spike_prob:.0%} up to "
                f"{self.spike_mult_max:.0f}x), drop {self.drop_prob:.0%}, "
                f"fail {self.fail_prob:.0%}, sandwich {self.sandwich_prob:.0%}")


def sol_usd_price(timeout: float = 8.0) -> float | None:
    """SOL spot price in USD from Coinbase's free public endpoint, or None."""
    import json
    import urllib.request

    override = os.getenv("SOL_USD")
    if override:
        try:
            return float(override)
        except ValueError:
            pass
    try:
        req = urllib.request.Request("https://api.coinbase.com/v2/prices/SOL-USD/spot",
                                     headers={"User-Agent": "pump-bot-paper"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return float(json.load(r)["data"]["amount"])
    except Exception:
        return None
