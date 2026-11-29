"""Command line for the wallet watcher. Paper only.

    python -m watcher run                 start the live watcher
    python -m watcher add WALLET [...]    backfill and score wallets you already know
    python -m watcher discover MINT [...] score the early buyers of tokens that ran
    python -m watcher report              roster, scores and paper results
    python -m watcher ruggers             rebuild the rugger blacklist from past alerts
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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m watcher", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("add").add_argument("wallets", nargs="+")
    sub.add_parser("discover").add_argument("mints", nargs="+")
    sub.add_parser("report")
    sub.add_parser("ruggers")
    sub.add_parser("backup").add_argument("dir", nargs="?")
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
    elif args.cmd == "discover":
        asyncio.run(_discover(s, args.mints))
    elif args.cmd == "report":
        _report(s)
    elif args.cmd == "ruggers":
        _ruggers(s)
    elif args.cmd == "backup":
        dest = args.dir or s.backup_dir
        if not dest:
            print("Set WATCHER_BACKUP_DIR in .env or pass a folder.")
            return 1
        print(make_backup(s.data_dir.parent, Path(dest), s.backup_keep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
