"""
tools/copy_dashboard.py

Local dashboard for the live PAPER graduation sniper. Serves a single
auto-refreshing page at http://localhost:8770 with:

  - live GRADUATION RADAR — the bonding-curve race to 85 SOL, fed by the
    sniper's ~5s snapshot (logs/graduation_live.json)
  - realized paper equity curve (balance trajectory, custom SVG)
  - headline stats: balance, return, win rate, drawdown
  - per-token attribution + recent closes
  - every simulated trade with what friction cost it (fees, sandwich bots,
    migration haircut, dropped and failed txs), friction totals, and the
    coins the rug gate blocked

Reads logs/graduation_trades.jsonl only. (The module keeps the legacy name
`copy_dashboard` / port 8770 because run_dashboard_forever.ps1 and the
GradDashboard24x7 scheduled task invoke `python -m tools.copy_dashboard` —
the copy-follower book it used to also show was retired 2026-07-24.)

Run: python -m tools.copy_dashboard        # then open http://localhost:8770
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics as st
import time as _t

from aiohttp import web

from tools.grad_friction import sol_usd_price

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GRAD_LOG = os.path.join(ROOT, "logs", "graduation_trades.jsonl")
GRAD_LIVE = os.path.join(ROOT, "logs", "graduation_live.json")
GRAD_STATE = os.path.join(ROOT, "logs", "graduation_state.json")
PORT = 8770
SEED_SOL_DEFAULT = 5.0
SOL_PRICE_USD = 85.0        # fallback when the live price can't be fetched
_PX: dict = {"ts": 0.0, "px": None}


def _sol_price() -> float:
    """Live SOL/USD, refreshed every 2 minutes; falls back to the book's start price."""
    if _t.time() - _PX["ts"] > 120:
        _PX["ts"] = _t.time()
        px = sol_usd_price(timeout=4)
        if px:
            _PX["px"] = px
    return _PX["px"] or 0.0


def _read(since: float = 0.0):
    """Every open/close (plus entry failures and rug blocks) in the current book."""
    opens, closes = [], []
    fails, blocked = [], []
    if not os.path.exists(GRAD_LOG):
        return opens, closes, fails, blocked
    for line in open(GRAD_LOG, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if r.get("ts", 0) < since:
            continue  # an older book
        e = r.get("event")
        if e == "open":
            opens.append(r)
        elif e == "close":
            closes.append(r)
        elif e == "entry_fail":
            fails.append(r)
        elif e == "skip" and str(r.get("reason", "")).startswith("rug "):
            blocked.append(r)
        # other skips / shadow_outcome / tail_* events are ignored for equity math
    return opens, closes, fails, blocked


def _grad_state() -> dict:
    """Seed + open-position count from the sniper's state file."""
    seed_sol, open_count, acct = SEED_SOL_DEFAULT, 0, {}
    if os.path.exists(GRAD_STATE):
        try:
            s = json.load(open(GRAD_STATE))
            acct = s.get("account") or {}
            seed_sol = acct.get("seed_sol", SEED_SOL_DEFAULT)
            open_count = len(s.get("positions") or {})
        except Exception:
            pass
    return {"seed_sol": seed_sol, "open_count": open_count,
            "seed_usd": acct.get("seed_usd"),
            "sol_usd_at_start": acct.get("sol_usd_at_start"),
            "book_start": acct.get("book_start", 0.0),
            "fees_sol": acct.get("fees_sol", 0.0)}


def _data():
    gs = _grad_state()
    opens, closes, fails, blocked = _read(gs["book_start"] or 0.0)
    closes.sort(key=lambda c: c.get("ts", 0))
    seed_sol = gs["seed_sol"] or SEED_SOL_DEFAULT
    px = _sol_price() or gs["sol_usd_at_start"] or SOL_PRICE_USD

    # equity = balance trajectory (seed + cumulative realized PnL)
    bal, equity, peak, max_dd = seed_sol, [], seed_sol, 0.0
    for c in closes:
        bal += c.get("pnl_sol", 0.0)
        peak = max(peak, bal)
        if peak > 0:
            max_dd = max(max_dd, (peak - bal) / peak * 100)
        equity.append({"t": c.get("ts", 0), "cum": round(bal, 5)})
    cum_pnl = sum(c.get("pnl_sol", 0.0) for c in closes)
    cur_bal_sol = seed_sol + cum_pnl
    wins = sum(1 for c in closes if c.get("pnl_sol", 0) > 0)

    open_sizes = [o.get("size_sol", 0) for o in opens if "size_sol" in o]
    avg_size = round(st.mean(open_sizes), 4) if open_sizes else None

    # per-token attribution (graduation records carry `symbol`)
    by_token: dict = {}
    for c in closes:
        sym = c.get("symbol", "?")
        by_token.setdefault(sym, {"trades": 0, "net": 0.0})
        by_token[sym]["trades"] += 1
        by_token[sym]["net"] = round(by_token[sym]["net"]
                                     + c.get("pnl_sol", 0.0), 4)
    # heaviest movers first (largest absolute net)
    by_token = dict(sorted(by_token.items(),
                           key=lambda kv: -abs(kv[1]["net"])))

    # friction: what the market took on top of the curve math
    def tot(rows, k):
        return sum(float(r.get(k) or 0.0) for r in rows)
    fail_fees = tot(fails, "fee_sol")
    friction = {
        "tx_fees_sol": round(tot(closes, "fees_sol") + fail_fees, 5),
        "sandwich_sol": round(tot(closes, "mev_sol"), 5),
        "haircut_sol": round(tot(closes, "haircut_sol"), 5),
        "failed_buy_fees_sol": round(fail_fees, 5),
        "reverted": sum(1 for f in fails if "revert" in str(f.get("reason"))),
        "failed": sum(1 for f in fails if f.get("reason") == "tx_failed"),
        "dropped_given_up": sum(1 for f in fails if f.get("reason") == "tx_dropped"),
        "drops_retried": int(tot(opens, "drops") + tot(closes, "drops")),
        "sell_fails": int(tot(closes, "sell_fails")),
        "sandwiched": sum(1 for o in opens if (o.get("mev_pct") or 0) > 0),
    }
    friction["total_sol"] = round(friction["tx_fees_sol"] + friction["sandwich_sol"]
                                  + friction["haircut_sol"], 5)
    friction["total_usd"] = round(friction["total_sol"] * px, 2)

    return {
        "stats": {
            "seed_sol": round(seed_sol, 4),
            "seed_usd": gs["seed_usd"],
            "sol_usd_at_start": gs["sol_usd_at_start"],
            "sol_price_usd": round(px, 2),
            "balance_sol": round(cur_bal_sol, 4),
            "balance_usd": round(cur_bal_sol * px, 2),
            "net_sol": round(cum_pnl, 4),
            "net_usd": round(cum_pnl * px, 2),
            "return_pct": round((cur_bal_sol / seed_sol - 1) * 100, 1)
                          if seed_sol > 0 else None,
            "max_dd_pct": round(max_dd, 1),
            "closed": len(closes), "open_now": gs["open_count"],
            "win_rate": round(wins / len(closes) * 100, 1) if closes else None,
            "avg_size_sol": avg_size,
        },
        "equity": equity,
        "by_token": by_token,
        "recent": list(reversed(closes[-50:])),
        "friction": friction,
        "fails": list(reversed(fails[-20:])),
        "blocked": list(reversed(blocked[-30:])),
        "blocked_count": len(blocked),
        "grad_live": _grad_live(),
        "migration": _migration(px),
    }


def _migration(px: float):
    """Before vs after migration paper test (tools/migration_compare.py)."""
    from tools import migration_compare as mc
    if not os.path.exists(mc.STATE_FILE):
        return None
    try:
        state = json.load(open(mc.STATE_FILE))
        cfg = state.get("cfg") or {}
        out = mc.comparison(state, px, int(cfg.get("min_trades", 20)))
    except Exception:
        return None
    since = min((b.get("book_start", 0) for b in state["books"].values()), default=0)
    ev = mc.read_log(since=since)
    out["recent"] = [e for e in reversed(ev) if e.get("event") == "close"][:30]
    out["filters"] = state.get("filters") or {}
    out["cfg"] = cfg
    cands = list((state.get("candidates") or {}).values())
    out["checked"] = len(cands)
    out["passed"] = sum(1 for c in cands if c.get("passed"))
    out["age_s"] = round(_t.time() - os.path.getmtime(mc.STATE_FILE), 1)
    try:
        from tools.migr_calibrate import calibrate
        out["calibration"] = calibrate(mc.read_log())
    except Exception:
        out["calibration"] = None
    return out


def _grad_live():
    """Live graduation-radar snapshot written by the sniper every ~5s."""
    if not os.path.exists(GRAD_LIVE):
        return None
    try:
        snap = json.load(open(GRAD_LIVE))
    except Exception:
        return None
    snap["age_s"] = round(_t.time() - (snap.get("ts") or 0), 1)
    return snap


async def data_handler(_req):
    # _data may fetch the SOL price over the network: keep it off the event loop
    loop = asyncio.get_running_loop()
    return web.json_response(await loop.run_in_executor(None, _data))


HTML = """<!doctype html><html><head><meta charset=utf-8>
<title>Graduation Sniper (paper)</title>
<style>
 body{background:#0b0e14;color:#cdd6f4;font:13px/1.5 ui-monospace,Menlo,Consolas,monospace;margin:0;padding:18px}
 h1{font-size:15px;margin:0 0 4px;color:#89b4fa} .sub{color:#6c7086;margin-bottom:14px}
 .cards{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:16px}
 .card{background:#11151c;border:1px solid #1e2430;border-radius:8px;padding:10px 14px;min-width:120px}
 .card .v{font-size:20px;font-weight:600} .card .k{color:#6c7086;font-size:11px;text-transform:uppercase}
 .pos{color:#a6e3a1}.neg{color:#f38ba8}
 svg{background:#11151c;border:1px solid #1e2430;border-radius:8px}
 table{border-collapse:collapse;width:100%;margin-top:14px}
 th,td{text-align:right;padding:4px 8px;border-bottom:1px solid #1e2430} th{color:#6c7086;font-weight:500}
 td:first-child,th:first-child{text-align:left}
 .grid{display:flex;gap:18px;flex-wrap:wrap}
</style></head><body>
<h1>pump.bot 2.0 — graduation sniper (PAPER)</h1>
<div class=sub id=sub>loading…</div>
<div style="margin-bottom:18px">
 <div class=k style="color:#f9e2af;font-size:12px;margin-bottom:6px;font-weight:600">🎓 GRADUATION RADAR — live bonding-curve race to 85 SOL</div>
 <div id=radar style="background:#11151c;border:1px solid #1e2430;border-radius:8px;padding:14px"></div>
 <div id=radar-sub style="color:#6c7086;font-size:11px;margin-top:6px"></div>
</div>
<div style="margin-bottom:18px">
 <div class=k style="color:#89dceb;font-size:12px;margin-bottom:6px;font-weight:600">BEFORE vs AFTER MIGRATION &mdash; same filters, $500 paper each, same friction</div>
 <div id=migr style="background:#11151c;border:1px solid #1e2430;border-radius:8px;padding:14px"></div>
</div>
<div class=cards id=cards></div>
<div class=grid>
 <div><div class=k style="color:#6c7086;font-size:11px;margin-bottom:4px">REALIZED PAPER EQUITY (SOL)</div>
   <svg id=chart width=720 height=240></svg></div>
 <div><div class=k style="color:#6c7086;font-size:11px;margin-bottom:4px">BY TOKEN</div>
   <table id=bt><tr><th>token</th><th>trades</th><th>net SOL</th></tr></table></div>
</div>
<div style="margin-top:18px">
 <div class=k style="color:#6c7086;font-size:11px;margin-bottom:4px">FRICTION (what fees, sandwich bots and failed txs cost the book)</div>
 <div class=cards id=fric></div>
</div>
<div style="margin-top:6px">
 <div class=k style="color:#6c7086;font-size:11px;margin-bottom:4px">EVERY TRADE (newest first, last 50)</div>
 <table id=recent></table>
</div>
<div style="margin-top:18px">
 <div class=k style="color:#6c7086;font-size:11px;margin-bottom:4px">BUYS THAT NEVER FILLED</div>
 <table id=fails></table>
</div>
<div style="margin-top:18px">
 <div class=k style="color:#f38ba8;font-size:11px;margin-bottom:4px">COINS THE RUG CATCHER BLOCKED</div>
 <table id=blocked></table>
</div>
<script>
function esc(v){return String(v==null?'':v).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function n(v,d){v=+v||0;return v.toFixed(d==null?4:d)}
function fmtTime(ts){return ts?new Date(ts*1000).toLocaleString():''}
function fmtHold(s){s=+s||0;return s<90?s+'s':s<5400?Math.round(s/60)+'m':Math.round(s/3600)+'h'}
const SVG_NS='http://www.w3.org/2000/svg';
function svgEl(tag,attrs,text){
 const e=document.createElementNS(SVG_NS,tag);
 for(const k in attrs) e.setAttribute(k, attrs[k]);
 if(text!=null) e.textContent=text;
 return e;
}
function draw(eq, seed){
 const W=720,H=240,P=42,svg=document.getElementById('chart');
 while(svg.firstChild) svg.removeChild(svg.firstChild);
 if(!eq.length){
   svg.appendChild(svgEl('text',{x:W/2,y:H/2,fill:'#6c7086','text-anchor':'middle'},'no closed trades yet'));
   return;
 }
 const xs=eq.map(p=>p.t),ys=eq.map(p=>p.cum);
 const ref=Number(seed)||ys[0];
 let y0=Math.min(ref,...ys), y1=Math.max(ref,...ys);
 if(y0===y1){y0-=0.1;y1+=0.1;}
 const x0=Math.min(...xs), x1=Math.max(...xs)||x0+1;
 const sx=t=>P+(t-x0)/((x1-x0)||1)*(W-P-10);
 const sy=v=>H-30-(v-y0)/((y1-y0)||1)*(H-50);
 // seed reference line
 svg.appendChild(svgEl('line',{x1:P,y1:sy(ref),x2:W-10,y2:sy(ref),stroke:'#313244','stroke-dasharray':'4 4'}));
 svg.appendChild(svgEl('text',{x:P+2,y:sy(ref)-4,fill:'#6c7086','font-size':10},'seed '+ref.toFixed(3)));
 // path
 let dpath='';
 eq.forEach((p,i)=>{dpath+=(i?'L':'M')+sx(p.t)+' '+sy(p.cum);});
 const last=ys[ys.length-1];
 const col=last>=ref?'#a6e3a1':'#f38ba8';
 svg.appendChild(svgEl('path',{d:dpath,fill:'none',stroke:col,'stroke-width':1.5}));
 const lp=eq[eq.length-1];
 svg.appendChild(svgEl('circle',{cx:sx(lp.t),cy:sy(lp.cum),r:3,fill:col}));
 svg.appendChild(svgEl('text',{x:sx(lp.t)-6,y:sy(lp.cum)-8,fill:col,'font-size':11,'text-anchor':'end'},last.toFixed(3)+' SOL'));
}
function card(k,v,cls){return `<div class=card><div class=v ${cls?'class='+cls:''}>${v}</div><div class=k>${k}</div></div>`}
function drawRadar(g){
 const el=document.getElementById('radar'), sub=document.getElementById('radar-sub');
 if(!g){el.innerHTML='<div style="color:#6c7086">sniper not running or no snapshot yet</div>';sub.textContent='';return;}
 const LO=60, HI=86;                      // radar x-axis range in real SOL
 const pct=v=>Math.max(0,Math.min(100,(v-LO)/(HI-LO)*100));
 const entry=pct(g.entry_real_sol), exit=pct(g.exit_real_sol), grad=pct(85);
 let h='';
 if(!g.tokens || !g.tokens.length){
   h='<div style="color:#6c7086;padding:8px 0">scanning for tokens in the hot zone (65+ SOL)…</div>';
 }
 for(const t of (g.tokens||[])){
   const p=pct(t.real_sol);
   let barCol='#45475a';                                 // gray: below entry
   if(t.in_position) barCol='#a6e3a1';                   // green: WE ARE IN
   else if(t.flagged && t.flagged!=='velocity') barCol='#f38ba8';  // red: rejected
   else if(t.real_sol>=g.entry_real_sol) barCol='#f9e2af';         // yellow: in zone
   const vel=t.velocity_5m>0?`+${t.velocity_5m}`:`${t.velocity_5m}`;
   const velCol=t.velocity_5m>=1.5?'#a6e3a1':(t.velocity_5m>0?'#f9e2af':'#f38ba8');
   const tag=t.in_position?' 🟢 IN POSITION':(t.flagged?` ⛔ ${t.flagged}`:'');
   h+=`<div style="margin:7px 0">
     <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:2px">
       <span><b>${esc(t.symbol)}</b>${esc(tag)}</span>
       <span><span style="color:${velCol}">${vel} SOL/5m</span> · steps ${t.steps} · <b>${t.real_sol}</b>/85 SOL</span>
     </div>
     <div style="position:relative;height:16px;background:#181c26;border-radius:4px;overflow:hidden">
       <div style="position:absolute;left:${entry}%;width:${exit-entry}%;height:100%;background:rgba(249,226,175,0.12)"></div>
       <div style="position:absolute;left:0;width:${p}%;height:100%;background:${barCol};border-radius:4px;transition:width .8s"></div>
       <div style="position:absolute;left:${entry}%;width:1px;height:100%;background:#f9e2af"></div>
       <div style="position:absolute;left:${exit}%;width:1px;height:100%;background:#a6e3a1"></div>
       <div style="position:absolute;left:${grad}%;width:2px;height:100%;background:#cba6f7"></div>
     </div>
   </div>`;
 }
 el.innerHTML=h;
 const stale=g.age_s>30?` ⚠️ SNAPSHOT ${Math.round(g.age_s)}s OLD — sniper may be down`:'';
 sub.innerHTML=`grad book: <b>${g.balance_sol} SOL</b> · open ${g.open_positions} · tracking ${(g.tokens||[]).length} · `+
   `<span style="color:#f9e2af">│ entry ${g.entry_real_sol}</span> <span style="color:#a6e3a1">│ exit ${g.exit_real_sol}</span> <span style="color:#cba6f7">│ graduation 85</span>${stale}`;
}
function drawMigr(m){
 const el=document.getElementById('migr');
 if(!m){el.innerHTML='<div style="color:#6c7086">not running yet: python -m tools.migration_compare</div>';return;}
 const sc=v=>v>0?'pos':v<0?'neg':'';
 const col=(t,s)=>`<div style="min-width:260px"><div style="font-weight:600;margin-bottom:6px">${t}</div><div class=cards>`+
   `<div class=card><div class="v ${sc(s.net_sol)}">${s.net_sol>0?'+':''}${s.net_sol} SOL</div><div class=k>net after costs ($${s.net_usd})</div></div>`+
   card('trades',s.trades)+card('loss rate',s.loss_rate==null?'&mdash;':s.loss_rate+'%')+
   card('avg win / loss',(s.avg_win_pct==null?'&mdash;':s.avg_win_pct+'%')+' / '+(s.avg_loss_pct==null?'&mdash;':s.avg_loss_pct+'%'))+
   card('friction',s.friction_sol+' SOL')+card('failed / missed',s.failed_buys+' / '+s.missed)+
   card('open',s.open_now)+card('balance','$'+s.balance_usd)+'</div></div>';
 const f=m.filters||{},c=m.cfg||{},h=m.head_to_head||{};
 const stale=m.age_s>60?` <span class=neg>state ${Math.round(m.age_s)}s old, the test may be stopped</span>`:'';
 let html=`<div style="margin-bottom:10px"><b>${esc(m.verdict)}</b>${stale}</div>`+
  `<div class=grid>${col('Buy BEFORE migration (bonding curve)',m.pre)}${col('Buy AFTER migration (PumpSwap)',m.post)}</div>`+
  `<div style="color:#6c7086;margin-top:6px">Filters: fees paid &ge; ${esc(f.min_fees_sol)} SOL &middot; holders &ge; ${esc(f.min_holders)} &middot; top holder &le; ${esc(f.max_top1_pct)}% &middot; top 10 &le; ${esc(f.max_top10_pct)}% &middot; unknown signal: ${esc(f.unknown)}`+
  ` &middot; read at ${esc(c.decision_sol)} SOL &middot; before buys below ${esc(c.pre_max_sol)} SOL &middot; after waits ${esc(c.post_wait_s)}s`+
  ` &middot; exits TP ${esc(c.tp_pct)}% / SL ${esc(c.sl_pct)}% / ${esc(c.max_hold_min)}m &middot; size ${esc(c.size_pct)}%</div>`+
  `<div style="color:#6c7086">Coins checked ${+m.checked||0}, passed ${+m.passed||0} &middot; same coin traded both ways: ${+h.coins||0} (before better ${+h.pre_better||0}, after better ${+h.post_better||0})</div>`;
 const cb=m.calibration;
 if(cb){
  let cl=`<div style="color:#6c7086">Calibration: ${+cb.coins||0} coins watched through migration (winners ${+cb.wins||0}, losers ${+cb.losses||0}, flat ${+cb.flat||0})`;
  const ready=(cb.signals||[]).filter(s=>s.ready);
  if(!ready.length)cl+=` &middot; suggested filters appear at ${+cb.min_each||0} winners and ${+cb.min_each||0} losers`;
  for(const s of ready)cl+=` &middot; ${esc(s.label)} ${s.kind==='min'?'&ge;':'&le;'} ${esc(s.threshold)} (keeps ${esc(s.keeps_win_pct)}% of winners, cuts ${esc(s.cuts_loss_pct)}% of losers)`;
  html+=cl+'</div>';
 }
 let rc='<table><tr><th>token</th><th>side</th><th>closed</th><th>exit</th><th>net %</th><th>pnl SOL</th><th>fees paid</th><th>holders</th><th>top1 %</th><th>top10 %</th><th>hold</th></tr>';
 for(const r of (m.recent||[]))rc+=`<tr><td>${esc(r.symbol)}</td><td>${r.strategy==='pre'?'before':'after'}</td><td>${fmtTime(r.ts)}</td><td>${esc(r.exit_reason)}</td><td class=${sc(r.net_pct)}>${esc(r.net_pct)}</td><td class=${sc(r.pnl_sol)}>${esc(r.pnl_sol)}</td><td>${esc(r.fees_sol_paid??'')}</td><td>${esc(r.holders??'')}</td><td>${esc(r.top1_pct??'')}</td><td>${esc(r.top10_pct??'')}</td><td>${fmtHold(r.hold_s)}</td></tr>`;
 el.innerHTML=html+rc+'</table>';
}
async function tick(){
 const d=await (await fetch('/data')).json(),s=d.stats;
 drawRadar(d.grad_live);
 drawMigr(d.migration);
 const sc=v=>v>0?'pos':v<0?'neg':'';
 const seed=s.seed_usd?`$${s.seed_usd} (${s.seed_sol} SOL @ $${s.sol_usd_at_start})`:`${s.seed_sol} SOL`;
 document.getElementById('sub').textContent='pump.fun bonding-curve scalp (paper, no real money)'+(d.grad_live?'':' · sniper offline')+' · seed '+seed+' · SOL now $'+s.sol_price_usd+' · updated '+new Date().toLocaleTimeString();
 const ret = s.return_pct;
 document.getElementById('cards').innerHTML=
   `<div class=card style="border-color:#89b4fa"><div class="v ${sc(ret)}">${ret==null?'—':(ret>0?'+':'')+ret+'%'}</div><div class=k>return</div></div>`+
   `<div class=card style="border-color:#89b4fa"><div class="v ${sc(s.net_sol)}">${s.balance_sol} SOL</div><div class=k>balance ${s.balance_usd!=null?'($'+s.balance_usd+')':''}</div></div>`+
   `<div class=card><div class="v ${sc(s.net_sol)}">${s.net_sol>0?'+':''}${s.net_sol}</div><div class=k>trading P&amp;L SOL ($${s.net_usd})</div></div>`+
   card('win rate',s.win_rate==null?'—':s.win_rate+'%')+
   card('closed',s.closed)+card('open now',s.open_now)+
   `<div class=card><div class="v neg">${s.max_dd_pct}%</div><div class=k>max drawdown</div></div>`+
   card('avg size',s.avg_size_sol==null?'—':s.avg_size_sol+' SOL')+
   card('rug blocked',d.blocked_count);
 draw(d.equity, s.seed_sol);
 let bt='<tr><th>token</th><th>trades</th><th>net SOL</th></tr>';
 for(const[sym,o]of Object.entries(d.by_token))bt+=`<tr><td>${esc(sym)}</td><td>${o.trades}</td><td class=${sc(o.net)}>${o.net>0?'+':''}${o.net}</td></tr>`;
 document.getElementById('bt').innerHTML=bt;
 const f=d.friction;
 document.getElementById('fric').innerHTML=
   `<div class=card style="border-color:#f38ba8"><div class="v neg">${n(f.total_sol)} SOL</div><div class=k>total friction ($${f.total_usd})</div></div>`+
   card('tx fees',n(f.tx_fees_sol)+' SOL')+card('sandwich bots',n(f.sandwich_sol)+' SOL')+
   card('migration haircut',n(f.haircut_sol)+' SOL')+card('fees on buys that never filled',n(f.failed_buy_fees_sol)+' SOL')+
   card('reverted buys',f.reverted)+card('failed txs',f.failed+f.sell_fails)+
   card('dropped txs',f.drops_retried+f.dropped_given_up)+card('sandwiched buys',f.sandwiched);
 let rc='<tr><th>token</th><th>closed</th><th>exit</th><th>net %</th><th>pnl SOL</th><th>tx fees</th><th>sandwich</th><th>haircut</th><th>drops/fails</th><th>rug score</th><th>hold</th></tr>';
 for(const c of d.recent)rc+=`<tr><td>${esc(c.symbol||'?')}</td><td>${fmtTime(c.ts)}</td><td>${esc(c.exit_reason||'?')}</td><td class=${sc(c.net_pct)}>${esc(c.net_pct)}</td><td class=${sc(c.pnl_sol)}>${esc(c.pnl_sol)}</td><td>${n(c.fees_sol,5)}</td><td>${n(c.mev_sol,5)}</td><td>${n(c.haircut_sol,5)}</td><td>${(+c.drops||0)}/${(+c.sell_fails||0)}</td><td>${c.rug_score==null?'—':esc(c.rug_score)}</td><td>${fmtHold(c.hold_s)}</td></tr>`;
 document.getElementById('recent').innerHTML=rc;
 let fl='<tr><th>token</th><th>when</th><th>why</th><th>fee lost SOL</th></tr>';
 for(const x of d.fails)fl+=`<tr><td>${esc(x.symbol||(x.mint||'').slice(0,8))}</td><td>${fmtTime(x.ts)}</td><td>${esc(x.reason)}</td><td>${n(x.fee_sol,5)}</td></tr>`;
 document.getElementById('fails').innerHTML=fl;
 let bl='<tr><th>token</th><th>when</th><th>score</th><th>why</th></tr>';
 for(const b of d.blocked)bl+=`<tr><td>${esc(b.symbol||'?')}</td><td>${fmtTime(b.ts)}</td><td class=neg>${esc(b.rug_score)}/100</td><td style="text-align:left">${esc((b.rug_reasons||[]).join('; '))}</td></tr>`;
 document.getElementById('blocked').innerHTML=bl;
}
tick();setInterval(tick,5000);
</script></body></html>"""


async def index(_req):
    return web.Response(text=HTML, content_type="text/html")


def main():
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/data", data_handler)
    print(f"Graduation dashboard -> http://localhost:{PORT}")
    web.run_app(app, host="127.0.0.1", port=PORT, print=None)


if __name__ == "__main__":
    main()
