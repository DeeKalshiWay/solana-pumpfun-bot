"""Forward test for the rug pull catcher. Paper only, free data only.

    python -m watcher rugtest [--listen 20] [--sample 40] [--check-after 3] [--hold 30]

It listens to new launches on the free PumpPortal feed, scores a sample of them a few
minutes after launch (the moment you would decide to get in), then looks again later.
A coin counts as rugged if its price fell by --crash (default 70%) or more from the
moment it was scored, without graduating. It then prints how many rugs the score caught
and how many good coins it wrongly flagged.

Cost: about 15-40 RPC calls per sampled coin, so the default run uses at most ~1,600 of
your free daily RPC cap. It runs for listen + check-after + hold minutes (~55 by default).
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from typing import Any

from watcher.log import logger
from watcher.rpc import BudgetExceeded
from watcher.rugs import curve_price
from watcher.rugscore import LaunchHistory, full_score, quick_score


def label(price_at_check: float, price_later: float, migrated: bool, crash: float) -> bool | None:
    """True if rugged, False if not, None if it can't be judged."""
    if migrated:
        return False
    if price_at_check <= 0:
        return None
    return price_later <= (1 - crash) * price_at_check


def evaluate(rows: list[dict[str, Any]], key: str = "band") -> dict[str, Any]:
    """How well a band predicted the label. rows need 'rugged' and the band under key."""
    judged = [r for r in rows if r.get("rugged") is not None and r.get(key)]
    rugs = [r for r in judged if r["rugged"]]
    clean = [r for r in judged if not r["rugged"]]

    def share(xs: list[dict[str, Any]], bands: tuple[str, ...]) -> float:
        return sum(1 for r in xs if r[key] in bands) / len(xs) if xs else 0.0

    flagged = [r for r in judged if r[key] in ("high", "caution")]
    high = [r for r in judged if r[key] == "high"]
    return {
        "coins": len(judged),
        "rugs": len(rugs),
        "caught_high": share(rugs, ("high",)),             # rugs scored high risk
        "caught_flagged": share(rugs, ("high", "caution")),  # rugs scored caution or high
        "false_high": share(clean, ("high",)),             # good coins wrongly scored high
        "precision_high": (sum(1 for r in high if r["rugged"]) / len(high)) if high else 0.0,
        "precision_flagged": (sum(1 for r in flagged if r["rugged"]) / len(flagged))
        if flagged else 0.0,
        "missed": [r["mint"] for r in rugs if r[key] == "low"],
    }


def format_report(res: dict[str, Any], quick: dict[str, Any], base_rate: float) -> str:
    lines = [
        f"Coins judged: {res['coins']}, rugged: {res['rugs']} "
        f"({base_rate:.0%} of the sample)",
        "Full score (scored at decision time):",
        f"  rugs scored HIGH:              {res['caught_high']:.0%}",
        f"  rugs scored CAUTION or HIGH:   {res['caught_flagged']:.0%}",
        f"  good coins wrongly scored HIGH: {res['false_high']:.0%}",
        f"  when it says HIGH, it rugged:  {res['precision_high']:.0%}",
        "Quick score only ($0, at launch):",
        f"  rugs scored CAUTION or HIGH:   {quick['caught_flagged']:.0%}",
        f"  good coins wrongly scored HIGH: {quick['false_high']:.0%}",
    ]
    if res["missed"]:
        lines.append(f"Missed rugs ({len(res['missed'])}): " + ", ".join(res["missed"][:10]))
    return "\n".join(lines)


async def run_test(watcher: Any, listen_min: float, sample: int, check_after_min: float,
                   hold_min: float, crash: float) -> dict[str, Any]:
    """watcher: a watcher.live.Watcher (for its settings, rpc and ruggers)."""
    import aiohttp

    s, rpc = watcher.s, watcher.rpc
    history = LaunchHistory()
    rows: list[dict[str, Any]] = []
    tasks: list[asyncio.Task[Any]] = []
    seen = 0
    # Spread the sample over the listening window: score roughly every Nth launch.
    every = max(1, int(listen_min * 60 * 0.4 / max(1, sample)))  # ~0.4 launches/sec typical

    async def follow(create: dict[str, Any], quick: dict[str, Any]) -> None:
        row: dict[str, Any] = {"mint": create["mint"], "quick_band": quick["band"],
                               "quick_score": quick["score"]}
        rows.append(row)
        try:
            await asyncio.sleep(check_after_min * 60)
            score, _ = await full_score(rpc, create["mint"], create.get("traderPublicKey") or "",
                                        float(create.get("initialBuy") or 0), s,
                                        watcher.ruggers, create=create, base=quick["checks"])
            row.update(score=score.score, band=score.band, reasons=score.reasons)
            row["price_at_check"], _ = await curve_price(rpc, create["mint"])
            await asyncio.sleep(hold_min * 60)
            later, migrated = await curve_price(rpc, create["mint"])
            row.update(price_later=later, migrated=migrated,
                       rugged=label(row["price_at_check"], later, migrated, crash))
        except BudgetExceeded:
            row["rugged"] = None

    deadline = time.monotonic() + listen_min * 60
    async with aiohttp.ClientSession() as sess, sess.ws_connect(s.pumpportal_ws,
                                                                heartbeat=30) as ws:
        await ws.send_json({"method": "subscribeNewToken"})
        while time.monotonic() < deadline and len(tasks) < sample:
            try:
                msg = await ws.receive(timeout=max(1.0, deadline - time.monotonic()))
            except TimeoutError:
                break
            if msg.type != aiohttp.WSMsgType.TEXT:
                break
            data = json.loads(msg.data)
            if data.get("txType") != "create" or not data.get("mint"):
                continue
            create = {k: data.get(k) for k in ("mint", "traderPublicKey", "initialBuy",
                                               "name", "symbol")}
            quick = quick_score(create, history, watcher.ruggers, s).to_dict()
            history.record(create)
            seen += 1
            if seen % every == 0:
                tasks.append(asyncio.create_task(follow(create, quick)))
    logger.info(f"[rugtest] saw {seen} launches, following {len(tasks)}; "
                f"results in about {check_after_min + hold_min:.0f} minutes")
    await asyncio.gather(*tasks)

    judged = [r for r in rows if r.get("rugged") is not None]
    base_rate = sum(1 for r in judged if r["rugged"]) / len(judged) if judged else 0.0
    result = {"ts": int(time.time()), "launches_seen": seen, "rows": rows,
              "full": evaluate(rows, "band"), "quick": evaluate(rows, "quick_band"),
              "base_rate": base_rate,
              "params": {"listen_min": listen_min, "sample": sample, "crash": crash,
                         "check_after_min": check_after_min, "hold_min": hold_min}}
    out = s.data_dir / f"rugtest-{datetime.now():%Y%m%d-%H%M}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1))
    result["file"] = str(out)
    return result
