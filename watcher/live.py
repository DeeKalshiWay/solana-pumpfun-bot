"""The live watcher. Paper only: it reads and alerts, it never trades.

Free data only:
- PumpPortal's free feed for new launches and graduations (no API key)
- your RPC's websocket (logsSubscribe) for each proven wallet's activity
- your RPC's HTTP endpoint for the transaction details, rate limited and capped daily
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any

from watcher import alerts
from watcher.backup import make_backup
from watcher.cluster import ClusterDetector
from watcher.history import discover_from_mint, rescore
from watcher.log import logger
from watcher.outcomes import outcome_pct
from watcher.parse import PUMP_AMM, PUMP_PROGRAM, Trade, parse_trade
from watcher.rpc import Budget, BudgetExceeded, Rpc
from watcher.rugs import curve_price
from watcher.rugscore import LaunchHistory, full_score, quick_score
from watcher.settings import Settings
from watcher.store import Store, add_ruggers, load_ruggers


class Watcher:
    def __init__(self, settings: Settings | None = None, rpc: Any = None) -> None:
        self.s = settings or Settings()
        self.store = Store(self.s.data_dir)
        self.rpc = rpc or Rpc(self.s.rpc_url, self.s.rps,
                              Budget(self.s.daily_rpc_cap, self.s.data_dir / "budget.json"))
        self.cluster = ClusterDetector(self.s.cluster_min_wallets, self.s.cluster_window_s)
        self.ruggers = load_ruggers(self.s.rugger_file)
        self.launches: OrderedDict[str, dict[str, Any]] = OrderedDict()  # mint -> create event
        self.history = LaunchHistory()
        self.risk_counts = {"low": 0, "caution": 0, "high": 0}
        self.discover_q: asyncio.Queue[str] = asyncio.Queue(maxsize=500)
        self.seen_sigs: OrderedDict[str, None] = OrderedDict()
        self._roster_changed = asyncio.Event()
        self._tasks: set[asyncio.Task[Any]] = set()

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(self._safe(coro))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ── Roster ────────────────────────────────────────────────────────────
    def roster(self) -> list[str]:
        # "mine" wallets are watched so their trades are logged, but proven() is False
        # for them, so they never send a buy alert or count toward a cluster.
        return sorted(self.store.by_status("qualified", "probation", "mine"))

    def proven(self, wallet: str) -> bool:
        return self.store.wallets.get(wallet, {}).get("status") == "qualified"

    # ── Wallet activity ───────────────────────────────────────────────────
    async def handle_signature(self, wallet: str, sig: str) -> Trade | None:
        if sig in self.seen_sigs:
            return None
        self.seen_sigs[sig] = None
        while len(self.seen_sigs) > 5000:
            self.seen_sigs.popitem(last=False)
        t = parse_trade(await self.rpc.transaction(sig), wallet, sig)
        if not t:
            return None
        self.store.add_trades(wallet, [t])
        if t.side == "buy" and self.proven(wallet):
            if self.s.alert_single_buys:
                s = self.store.wallets[wallet]
                alerts.send(f"🟢 {alerts.short(wallet)} ({s.get('win_rate', 0):.0%} wins) "
                            f"bought {alerts.short(t.mint)} (PAPER)")
            group = self.cluster.on_buy(wallet, t.mint, t.ts or int(time.time()))
            if group:
                self._spawn(self.on_cluster(t.mint, group, t))
        return t

    async def on_cluster(self, mint: str, wallets: list[str], trigger: Trade) -> None:
        launch = self.launches.get(mint, {})
        creator = launch.get("traderPublicKey", "")
        initial = float(launch.get("initialBuy") or 0)
        risk = None
        try:
            score, rug = await full_score(self.rpc, mint, creator, initial, self.s,
                                          self.ruggers, create=launch.get("create"),
                                          history=self.history,
                                          base=(launch.get("quick_risk") or {}).get("checks"))
            risk = score.to_dict()
            entry, _ = await curve_price(self.rpc, mint)
        except BudgetExceeded:
            rug, entry = {"flags": ["rug check skipped: daily RPC cap reached"]}, 0.0
        entry = entry or trigger.price
        scores = {w: self.store.wallets.get(w, {}) for w in wallets}
        alerts.send(alerts.cluster_text(mint, wallets, scores, rug, risk))
        record: dict[str, Any] = {
            "kind": "cluster", "ts": int(time.time()), "mint": mint, "creator": creator,
            "wallets": wallets, "entry_price": entry, "rug": rug, "risk": risk, "outcomes": {},
        }
        start = time.monotonic()
        for minutes in self.s.outcome_checks_min:
            await asyncio.sleep(max(0.0, start + minutes * 60 - time.monotonic()))
            try:
                price, migrated = await curve_price(self.rpc, mint)
            except BudgetExceeded:
                break
            record["outcomes"][f"{minutes}m"] = outcome_pct(entry, price, migrated)
            if migrated:
                record["migrated"] = True
                break
        self.learn_rugger(record, initial)
        self.store.log_alert(record)

    def learn_rugger(self, record: dict[str, Any], initial_buy: float) -> None:
        """A creator who dumped and left the token near zero goes on the blacklist."""
        creator = record.get("creator")
        rug = record.get("rug") or {}
        last = [v for v in (record.get("outcomes") or {}).values() if v is not None]
        crashed = bool(last) and last[-1] <= -0.8
        dumped = (rug.get("dev_sold_pct") or 0) >= 100 * self.s.dev_dump_pct
        if creator and initial_buy > 0 and dumped and crashed:
            if add_ruggers(self.s.rugger_file, {creator}):
                self.ruggers.add(creator)
                logger.info(f"[watcher] added rugger {creator[:8]} to the blacklist")

    # ── Websocket: wallet logs ────────────────────────────────────────────
    async def wallet_ws_loop(self) -> None:
        import aiohttp

        while True:
            roster = self.roster()
            if not roster:
                await asyncio.sleep(60)
                continue
            self._roster_changed.clear()
            try:
                async with aiohttp.ClientSession() as sess, sess.ws_connect(
                    self.s.ws_url, heartbeat=30
                ) as ws:
                    ids = {}
                    for i, w in enumerate(roster, start=1):
                        await ws.send_json({"jsonrpc": "2.0", "id": i, "method": "logsSubscribe",
                                            "params": [{"mentions": [w]},
                                                       {"commitment": "confirmed"}]})
                        ids[i] = w
                    subs: dict[int, str] = {}
                    logger.info(f"[watcher] watching {len(roster)} wallets over websocket")
                    while not self._roster_changed.is_set():
                        try:
                            msg = await ws.receive(timeout=60)
                        except TimeoutError:
                            continue
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        data = json.loads(msg.data)
                        if "id" in data and "result" in data:
                            subs[data["result"]] = ids.get(data["id"], "")
                            continue
                        params = data.get("params") or {}
                        value = (params.get("result") or {}).get("value") or {}
                        wallet = subs.get(int(params.get("subscription") or -1), "")
                        logs = " ".join(value.get("logs") or [])
                        if wallet and not value.get("err") and (
                            PUMP_PROGRAM in logs or PUMP_AMM in logs
                        ):
                            self._spawn(self.handle_signature(wallet, value["signature"]))
            except (aiohttp.ClientError, OSError) as e:
                logger.warning(f"[watcher] wallet websocket dropped ({e}); reconnecting")
                await asyncio.sleep(5)

    async def wallet_poll_loop(self) -> None:
        """Fallback when your RPC has no websocket: spreads polls to fit the daily cap."""
        while True:
            roster = self.roster()
            if not roster:
                await asyncio.sleep(60)
                continue
            budget_share = max(1, self.s.daily_rpc_cap // 2)
            gap = max(self.s.poll_s, len(roster) * 86400 / budget_share)
            for w in roster:
                rec = self.store.wallet(w)
                try:
                    sigs = await self.rpc.signatures(w, limit=10, until=rec.get("live_sig"))
                except BudgetExceeded:
                    await asyncio.sleep(3600)
                    break
                if sigs:
                    rec["live_sig"] = sigs[0]["signature"]
                    for s in reversed(sigs):
                        if not s.get("err"):
                            await self._safe(self.handle_signature(w, s["signature"]))
                await asyncio.sleep(gap / max(1, len(roster)))

    # ── PumpPortal: launches and graduations (free) ───────────────────────
    async def pumpportal_loop(self) -> None:
        import aiohttp

        while True:
            try:
                async with aiohttp.ClientSession() as sess, sess.ws_connect(
                    self.s.pumpportal_ws, heartbeat=30
                ) as ws:
                    await ws.send_json({"method": "subscribeNewToken"})
                    await ws.send_json({"method": "subscribeMigration"})
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        self.on_pumpportal(json.loads(msg.data))
            except (aiohttp.ClientError, OSError, ValueError) as e:
                logger.warning(f"[watcher] pumpportal feed dropped ({e}); reconnecting")
            await asyncio.sleep(5)

    def on_pumpportal(self, data: dict[str, Any]) -> None:
        mint = data.get("mint")
        if not mint:
            return
        if data.get("txType") == "create":
            create = {k: data.get(k) for k in ("mint", "traderPublicKey", "initialBuy",
                                               "name", "symbol")}
            # Score before recording, so this launch doesn't count as its own copycat.
            quick = quick_score(create, self.history, self.ruggers, self.s)
            self.history.record(create)
            self.risk_counts[quick.band] += 1
            self.launches[mint] = {**create, "create": create, "quick_risk": quick.to_dict()}
            while len(self.launches) > 20000:
                self.launches.popitem(last=False)
            creator = data.get("traderPublicKey", "")
            if creator in self.ruggers:
                alerts.send(alerts.rugger_launch_text(mint, creator, data.get("name", "")))
            elif quick.band == "high" and self.s.alert_high_risk_launches:
                alerts.send(f"{quick.line()}\nNew launch {data.get('name') or alerts.short(mint)}"
                            f" (PAPER)\nhttps://pump.fun/coin/{mint}")
        elif data.get("txType") not in ("buy", "sell"):
            # Anything else on this socket with a mint is a graduation: the
            # token's early buyers are candidates for the roster.
            if mint not in self.store.seen_mints and not self.discover_q.full():
                self.discover_q.put_nowait(mint)

    async def discovery_loop(self) -> None:
        while True:
            mint = await self.discover_q.get()
            promoted = await self._safe(discover_from_mint(self.rpc, self.store, mint, self.s))
            if promoted:
                self._roster_changed.set()

    # ── Housekeeping ──────────────────────────────────────────────────────
    async def hourly_loop(self) -> None:
        while True:
            await asyncio.sleep(3600)
            before = set(self.roster())
            for w in list(self.store.wallets):
                rescore(self.store, w, self.s)
            self.store.save()
            self.cluster.prune(int(time.time()))
            if set(self.roster()) != before:
                self._roster_changed.set()
            used = getattr(getattr(self.rpc, "budget", None), "used", "?")
            logger.info(f"[watcher] roster {len(self.roster())}, RPC calls today {used}, "
                        f"launch risk last hour {self.risk_counts}")
            self.risk_counts = {"low": 0, "caution": 0, "high": 0}

    async def backup_loop(self) -> None:
        if not self.s.backup_dir:
            return
        last_day = ""
        while True:
            now = datetime.now()
            day = now.strftime("%Y-%m-%d")
            if now.hour == self.s.backup_hour and day != last_day:
                self.store.save()
                path = make_backup(self.s.data_dir.parent, Path(self.s.backup_dir),
                                   self.s.backup_keep)
                logger.info(f"[watcher] backup written: {path}")
                last_day = day
            await asyncio.sleep(300)

    @staticmethod
    async def _safe(coro: Any) -> Any:
        try:
            return await coro
        except BudgetExceeded:
            logger.warning("[watcher] daily RPC cap reached; waiting for tomorrow")
        except Exception as e:  # keep the watcher alive no matter what
            logger.exception(f"[watcher] error: {e}")
        return None

    async def run(self) -> None:
        logger.info(f"[watcher] PAPER ONLY. {len(self.roster())} wallets on the roster, "
                    f"{len(self.ruggers)} known ruggers. RPC cap {self.s.daily_rpc_cap}/day.")
        watch = self.wallet_ws_loop() if self.s.use_ws else self.wallet_poll_loop()
        try:
            await asyncio.gather(watch, self.pumpportal_loop(), self.discovery_loop(),
                                 self.hourly_loop(), self.backup_loop())
        finally:
            self.store.save()
            await self.rpc.close()
