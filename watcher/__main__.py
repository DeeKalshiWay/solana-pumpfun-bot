"""Command line for the wallet watcher. Paper only.

    python -m watcher run                 start the live watcher
    python -m watcher add WALLET [...]    backfill and score wallets you already know
    python -m watcher mine WALLET [...]   watch your own wallet (never used as a signal)
    python -m watcher discover MINT [...] score the early buyers of tokens that ran
    python -m watcher report              roster, scores and paper results
    python -m watcher ruggers             rebuild the rugger blacklist from past alerts
    python -m watcher rugcheck MINT [...] rug pull risk score (0-100) for any coin
    python -m watcher rugtest             forward-test the rug catcher on live launches
    python -m watcher backup [DIR]        zip logs/ now
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from watcher.backup import make_backup
from watcher.history import backfill, discover_from_mint, rescore
from watcher.outcomes import summarize
from watcher.rpc import Budget, Rpc
from watcher.settings import Settings
from watcher.store import Store, add_ruggers, load_ruggers


def _rpc(s: Settings) -> Rpc:
    return Rpc(s.rpc_url, s.rps, Budget(s.daily_rpc_cap, s.data_dir / "budget.json"))


async def _add(s: Settings, wallets: list[str]) -> None:
    store, rpc = Store(s.data_dir), _rpc(s)
    try:
        for w in wallets:
            n = await backfill(rpc, store, w, s.backfill_tx)
            sc = rescore(store, w, s)
            why = f" ({'; '.join(sc.reasons)})" if sc.reasons else ""
            print(f"{w}: {n} new trades, {sc.status}{why}")
    finally:
        store.save()
        await rpc.close()


async def _mine(s: Settings, wallets: list[str]) -> None:
    store, rpc = Store(s.data_dir), _rpc(s)
    try:
        for w in wallets:
            store.mark_mine(w)
            n = await backfill(rpc, store, w, s.backfill_tx)
            sc = rescore(store, w, s)
            print(f"{w}: marked as yours, {n} new trades, {sc.closed} closed, "
                  f"{sc.pnl_sol:+.2f} SOL (paper stats only, never a signal)")
    finally:
        store.save()
        await rpc.close()


async def _discover(s: Settings, mints: list[str]) -> None:
    store, rpc = Store(s.data_dir), _rpc(s)
    try:
        for m in mints:
            found = await discover_from_mint(rpc, store, m, s)
            print(f"{m}: {len(found)} new proven wallets")
    finally:
        store.save()
        await rpc.close()


def _report(s: Settings) -> None:
    store = Store(s.data_dir)
    rows = sorted(store.wallets.items(), key=lambda kv: -float(kv[1].get("pnl_sol") or 0))
    print(f"Wallets tracked: {len(rows)}  "
          f"qualified: {len(store.by_status('qualified'))}  "
          f"probation: {len(store.by_status('probation'))}  "
          f"yours: {len(store.by_status('mine'))}  "
          f"known ruggers: {len(load_ruggers(s.rugger_file))}")
    print(f"{'wallet':44} {'status':10} {'trades':>6} {'win':>5} {'pnl SOL':>8} "
          f"{'recent':>6} {'hold':>6}")
    for w, d in rows[:40]:
        print(f"{w:44} {d.get('status', ''):10} {d.get('closed', 0):>6} "
              f"{float(d.get('win_rate') or 0):>5.0%} {float(d.get('pnl_sol') or 0):>+8.2f} "
              f"{float(d.get('recent_win_rate') or 0):>6.0%} "
              f"{float(d.get('median_hold_s') or 0) / 60:>5.0f}m")
    res = summarize(store.alerts())
    print(f"\nCluster alerts: {res['alerts']} ({res['with_rug_flags']} had rug flags)")
    for k, v in res["by_check"].items():
        print(f"  after {k}: {v['n']} checked, {v['hit_rate']:.0%} up, "
              f"mean {v['mean_pct']:+.0f}% (paper)")
    _risk_report(store.alerts())


def _ruggers(s: Settings) -> None:
    store = Store(s.data_dir)
    found = set()
    for a in store.alerts():
        rug = a.get("rug") or {}
        outs = [v for v in (a.get("outcomes") or {}).values() if v is not None]
        if a.get("creator") and (rug.get("dev_sold_pct") or 0) >= 100 * s.dev_dump_pct \
                and outs and outs[-1] <= -0.8:
            found.add(a["creator"])
    added = add_ruggers(s.rugger_file, found)
    print(f"{added} new ruggers added; {len(load_ruggers(s.rugger_file))} on the blacklist")


async def _rugcheck(s: Settings, mints: list[str]) -> None:
    from watcher.rugscore import find_launch, full_score

    rpc, ruggers = _rpc(s), load_ruggers(s.rugger_file)
    try:
        for m in mints:
            creator, initial = await find_launch(rpc, m)
            score, _ = await full_score(rpc, m, creator, initial, s, ruggers)
            print(f"{m}\n  {score.line()}")
    finally:
        await rpc.close()


async def _rugtest(s: Settings, a: argparse.Namespace) -> None:
    from watcher.live import Watcher
    from watcher.rugtest import format_report, run_test

    w = Watcher(s)
    try:
        res = await run_test(w, a.listen, a.sample, a.check_after, a.hold, a.crash)
    finally:
        await w.rpc.close()
    print(format_report(res["full"], res["quick"], res["base_rate"]))
    print(f"Saved: {res['file']}")


def _risk_report(alerts: list[dict]) -> None:
    rows = [a for a in alerts if a.get("risk")]
    if not rows:
        return
    print("\nRug risk at alert time vs paper result after the last check:")
    for b in ("low", "caution", "high"):
        outs = []
        for a in rows:
            if (a["risk"] or {}).get("band") != b:
                continue
            vals = [v for v in (a.get("outcomes") or {}).values() if v is not None]
            if vals:
                outs.append(vals[-1])
        if outs:
            crashed = sum(1 for v in outs if v <= -0.7) / len(outs)
            print(f"  {b:8} {len(outs):>4} alerts, {crashed:.0%} crashed 70%+, "
                  f"mean {100 * sum(outs) / len(outs):+.0f}%")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m watcher", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("add").add_argument("wallets", nargs="+")
    sub.add_parser("mine").add_argument("wallets", nargs="+")
    sub.add_parser("discover").add_argument("mints", nargs="+")
    sub.add_parser("report")
    sub.add_parser("ruggers")
    sub.add_parser("backup").add_argument("dir", nargs="?")
    sub.add_parser("rugcheck").add_argument("mints", nargs="+")
    rt = sub.add_parser("rugtest")
    rt.add_argument("--listen", type=float, default=20, help="minutes to collect launches")
    rt.add_argument("--sample", type=int, default=40, help="coins to follow")
    rt.add_argument("--check-after", type=float, default=3, help="minutes after launch to score")
    rt.add_argument("--hold", type=float, default=30, help="minutes after scoring to judge")
    rt.add_argument("--crash", type=float, default=0.7, help="price drop that counts as a rug")
    args = p.parse_args(argv)
    s = Settings()

    if args.cmd == "run":
        from watcher.live import Watcher

        try:
            asyncio.run(Watcher(s).run())
        except KeyboardInterrupt:
            pass
    elif args.cmd == "add":
        asyncio.run(_add(s, args.wallets))
    elif args.cmd == "mine":
        asyncio.run(_mine(s, args.wallets))
    elif args.cmd == "discover":
        asyncio.run(_discover(s, args.mints))
    elif args.cmd == "report":
        _report(s)
    elif args.cmd == "ruggers":
        _ruggers(s)
    elif args.cmd == "rugcheck":
        asyncio.run(_rugcheck(s, args.mints))
    elif args.cmd == "rugtest":
        asyncio.run(_rugtest(s, args))
    elif args.cmd == "backup":
        dest = args.dir or s.backup_dir
        if not dest:
            print("Set WATCHER_BACKUP_DIR in .env or pass a folder.")
            return 1
        print(make_backup(s.data_dir.parent, Path(dest), s.backup_keep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
