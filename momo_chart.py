#!/usr/bin/env python3
"""
momo_chart.py — One-page HTML chart of the momo bot's paper trades.

Reads momo_signals.csv (+ settlement cache momo_results.json, refreshed from
Kalshi's public API like momo_score.py) and writes momo_chart.html: summary
tiles, running P&L, per-trade P&L bars and a trade table. No extra packages.

  python3 momo_chart.py                 # today's trades -> momo_chart.html
  python3 momo_chart.py --all           # every trade in the log
  python3 momo_chart.py --day 2026-11-08

On the VM: run it, then use the SSH window's "Download file" button with
/opt/kalbot/momo_chart.html and open it in your browser.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import math
import sys
from datetime import datetime
from pathlib import Path

from kalshi_trade import Kalshi, fnum

HERE = Path(__file__).resolve().parent
SIGNALS = HERE / "momo_signals.csv"
CACHE = HERE / "momo_results.json"
OUT = HERE / "momo_chart.html"
PROD_HOST = "https://api.elections.kalshi.com"
SLIP = 0.01  # paper entry = ask + 1c, same as momo_score.py


def fee_pc(p: float, size: int = 100) -> float:
    return math.ceil(round(0.07 * size * p * (1 - p) * 100, 9)) / 100 / size


def load(day: str | None) -> tuple[list[dict], int]:
    if not SIGNALS.exists():
        sys.exit("No momo_signals.csv yet.")
    rows = [r for r in csv.DictReader(SIGNALS.open(newline=""))
            if r["action"].startswith(("dry-run: would buy", "ordered"))
            and (day is None or r["time_local"].startswith(day))]
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    api = Kalshi(None, None, PROD_HOST)
    for r in rows:
        if cache.get(r["ticker"]) in ("yes", "no"):
            continue
        try:
            res = api.get(f"/markets/{r['ticker']}")["market"].get("result")
        except SystemExit:
            continue
        if res in ("yes", "no"):
            cache[r["ticker"]] = res
    CACHE.write_text(json.dumps(cache))

    trades, pending = [], 0
    for r in rows:
        res = cache.get(r["ticker"])
        if res not in ("yes", "no"):
            pending += 1
            continue
        entry = min(fnum(r["ask"]) + SLIP, 0.99)
        won = res == r["side"]
        trades.append(dict(time=r["time_local"], ticker=r["ticker"], side=r["side"].upper(), entry=entry,
                           mom=r["mom_cents"], left=r["seconds_left"], won=won,
                           pnl=(1.0 if won else 0.0) - entry - fee_pc(entry)))
    return trades, pending


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Momo Paper Trades</title>
<style>
:root{--page:#f9f9f7;--surface:#fcfcfb;--ink:#0b0b0b;--ink2:#52514e;--muted:#898781;--grid:#e1e0d9;
--axis:#c3c2b7;--border:rgba(11,11,11,.10);--line:#2a78d6;--win:#2a78d6;--loss:#e34948;--up:#006300;--down:#d03b3b}
@media (prefers-color-scheme:dark){:root{--page:#0d0d0d;--surface:#1a1a19;--ink:#f0efec;--ink2:#c3c2b7;
--muted:#898781;--grid:#2c2c2a;--axis:#383835;--border:rgba(255,255,255,.10);--line:#3987e5;--win:#3987e5;
--loss:#e66767;--up:#0ca30c;--down:#e66767}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:960px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:20px;margin:0 0 2px}.sub{color:var(--ink2);margin:0 0 20px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin-bottom:20px}
.tile,.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:14px 16px}
.tile .k{color:var(--ink2);font-size:12px}.tile .v{font-size:22px;font-weight:600;font-variant-numeric:tabular-nums}
.pos{color:var(--up)}.neg{color:var(--down)}
.card{margin-bottom:16px}.card h2{font-size:14px;margin:0 0 2px}.card p{color:var(--ink2);margin:0 0 10px;font-size:12px}
.chart{position:relative}svg{display:block;width:100%;height:auto;overflow:visible}
svg text{fill:var(--muted);font-size:11px;font-variant-numeric:tabular-nums}
.tip{position:absolute;pointer-events:none;background:var(--surface);border:1px solid var(--border);border-radius:8px;
padding:8px 10px;font-size:12px;box-shadow:0 4px 14px rgba(0,0,0,.12);display:none;white-space:nowrap;z-index:2}
.tip b{font-weight:600}.tip .m{color:var(--ink2)}
.legend{display:flex;gap:16px;font-size:12px;color:var(--ink2);margin-bottom:6px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px;vertical-align:-1px}
.tablewrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px;font-variant-numeric:tabular-nums}
th,td{padding:6px 8px;text-align:right;border-bottom:1px solid var(--grid);white-space:nowrap}
th{color:var(--ink2);font-weight:500}th:nth-child(-n+3),td:nth-child(-n+3){text-align:left}
.empty{color:var(--ink2);padding:24px 0}
</style></head><body><main>
<h1>Momo bot: paper trades</h1>
<p class="sub">__SUB__</p>
<div class="tiles">__TILES__</div>
<div class="card"><h2>Running P&amp;L</h2><p>Cumulative profit per contract after fees, entry at ask + 1¢. Hover for each trade.</p>
<div class="chart" id="c1"></div></div>
<div class="card"><h2>Each trade</h2><p>Profit or loss per contract, in time order.</p>
<div class="legend"><span><i style="background:var(--win)"></i>Win</span><span><i style="background:var(--loss)"></i>Loss</span></div>
<div class="chart" id="c2"></div></div>
<div class="card"><h2>Trades</h2><div class="tablewrap"><table><thead><tr><th>Time</th><th>Side</th><th>Result</th>
<th>Entry</th><th>Momentum</th><th>Sec left</th><th>P&amp;L / contract</th><th>@10</th><th>@60</th></tr></thead>
<tbody>__ROWS__</tbody></table></div></div>
</main>
<script>
const T=__DATA__;
const W=900,H=260,L=48,R=12,TP=12,B=28,NS="http://www.w3.org/2000/svg";
const c=(v)=>(v>=0?"+":"\\u2212")+Math.abs(v*100).toFixed(1)+"\\u00a2";
const d=(v)=>(v>=0?"+$":"\\u2212$")+Math.abs(v).toFixed(2);
function el(t,a,p){const e=document.createElementNS(NS,t);for(const k in a)e.setAttribute(k,a[k]);p&&p.appendChild(e);return e}
function tipHtml(t,i,cum){return `<b>#${i+1} ${t.side} \\u00b7 ${t.won?"WIN":"loss"}</b><br><span class="m">${t.time}</span><br>`+
 `entry ${(t.entry*100).toFixed(0)}\\u00a2 \\u00b7 trade ${c(t.pnl)} (${d(t.pnl*10)} @10)`+(cum!==undefined?`<br>running ${c(cum)} (${d(cum*10)} @10, ${d(cum*60)} @60)`:"")}
function frame(host,vals){
 const svg=el("svg",{viewBox:`0 0 ${W} ${H}`,role:"img"});host.appendChild(svg);
 let lo=Math.min(0,...vals),hi=Math.max(0,...vals);const pad=(hi-lo)*.08||.1;lo-=pad;hi+=pad;
 const y=v=>TP+(hi-v)/(hi-lo)*(H-TP-B);
 const step=[.05,.1,.2,.25,.5,1,2,5].find(s=>(hi-lo)/s<=6)||10;
 for(let v=Math.ceil(lo/step)*step;v<=hi;v+=step){const yy=y(v);
  el("line",{x1:L,x2:W-R,y1:yy,y2:yy,stroke:Math.abs(v)<1e-9?"var(--axis)":"var(--grid)","stroke-width":1},svg);
  el("text",{x:L-6,y:yy+4,"text-anchor":"end"},svg).textContent=(v>=0?"":"\\u2212")+Math.abs(Math.round(v*100))+"\\u00a2"}
 return {svg,y};
}
function tip(host){const t=document.createElement("div");t.className="tip";host.appendChild(t);return t}
function place(host,t,px,py){const r=host.getBoundingClientRect(),w=t.offsetWidth;
 t.style.left=Math.min(Math.max(px+12,0),r.width-w)+"px";t.style.top=Math.max(py-60,0)+"px"}
if(!T.length){for(const id of["c1","c2"])document.getElementById(id).innerHTML='<div class="empty">No settled trades yet.</div>'}
else{
 const n=T.length,x=i=>L+(n===1?(W-L-R)/2:i*(W-L-R)/(n-1));let s=0;const cum=T.map(t=>s+=t.pnl);
 // running P&L line
 const h1=document.getElementById("c1"),f1=frame(h1,[0,...cum]);
 el("path",{d:cum.map((v,i)=>(i?"L":"M")+x(i)+" "+f1.y(v)).join(""),fill:"none",stroke:"var(--line)","stroke-width":2,"stroke-linejoin":"round"},f1.svg);
 const last=el("circle",{cx:x(n-1),cy:f1.y(cum[n-1]),r:4,fill:"var(--line)",stroke:"var(--surface)","stroke-width":2},f1.svg);
 el("text",{x:Math.min(x(n-1),W-R),y:f1.y(cum[n-1])-10,"text-anchor":"end",style:"fill:var(--ink)"},f1.svg).textContent=c(cum[n-1]);
 const hair=el("line",{y1:TP,y2:H-B,stroke:"var(--axis)","stroke-width":1,visibility:"hidden"},f1.svg);
 const dot=el("circle",{r:5,fill:"var(--line)",stroke:"var(--surface)","stroke-width":2,visibility:"hidden"},f1.svg);
 const t1=tip(h1);
 f1.svg.addEventListener("pointermove",e=>{const r=f1.svg.getBoundingClientRect(),sx=(e.clientX-r.left)*W/r.width;
  let i=n===1?0:Math.round((sx-L)/((W-L-R)/(n-1)));i=Math.max(0,Math.min(n-1,i));
  hair.setAttribute("x1",x(i));hair.setAttribute("x2",x(i));hair.setAttribute("visibility","visible");
  dot.setAttribute("cx",x(i));dot.setAttribute("cy",f1.y(cum[i]));dot.setAttribute("visibility","visible");
  t1.innerHTML=tipHtml(T[i],i,cum[i]);t1.style.display="block";place(h1,t1,x(i)*r.width/W,f1.y(cum[i])*r.height/H)});
 f1.svg.addEventListener("pointerleave",()=>{t1.style.display="none";hair.setAttribute("visibility","hidden");dot.setAttribute("visibility","hidden")});
 // per-trade bars
 const h2=document.getElementById("c2"),f2=frame(h2,T.map(t=>t.pnl)),slot=(W-L-R)/n,bw=Math.max(2,Math.min(28,slot-2)),t2=tip(h2);
 T.forEach((t,i)=>{const cx=L+slot*(i+.5),y0=f2.y(0),y1=f2.y(t.pnl),top=Math.min(y0,y1),h=Math.max(1,Math.abs(y1-y0));
  const rr=Math.min(4,bw/2,h);const xL=cx-bw/2,xR=cx+bw/2;
  const p=t.pnl>=0?`M${xL} ${y0}V${top+rr}Q${xL} ${top} ${xL+rr} ${top}H${xR-rr}Q${xR} ${top} ${xR} ${top+rr}V${y0}Z`
   :`M${xL} ${y0}V${top+h-rr}Q${xL} ${top+h} ${xL+rr} ${top+h}H${xR-rr}Q${xR} ${top+h} ${xR} ${top+h-rr}V${y0}Z`;
  el("path",{d:p,fill:t.won?"var(--win)":"var(--loss)"},f2.svg);
  const hit=el("rect",{x:cx-slot/2,y:TP,width:slot,height:H-TP-B,fill:"transparent"},f2.svg);
  hit.addEventListener("pointermove",e=>{const r=h2.getBoundingClientRect();t2.innerHTML=tipHtml(t,i);t2.style.display="block";
   place(h2,t2,e.clientX-r.left,e.clientY-r.top)});
  hit.addEventListener("pointerleave",()=>t2.style.display="none")});
}
</script></body></html>"""


def money(v: float) -> str:
    return ("+$" if v >= 0 else "−$") + f"{abs(v):,.2f}"


def cents(v: float) -> str:
    return ("+" if v >= 0 else "−") + f"{abs(v) * 100:.1f}¢"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--day", help="YYYY-MM-DD (default: today)")
    ap.add_argument("--all", action="store_true", help="every trade in momo_signals.csv")
    a = ap.parse_args()
    day = None if a.all else (a.day or datetime.now().strftime("%Y-%m-%d"))
    trades, pending = load(day)

    n = len(trades)
    tot = sum(t["pnl"] for t in trades)
    wins = sum(t["won"] for t in trades)
    ev = tot / n if n else 0.0
    sd = (sum((t["pnl"] - ev) ** 2 for t in trades) / n) ** 0.5 if n else 0.0
    ci = 1.96 * sd / math.sqrt(n) if n else 0.0
    cls = lambda v: "pos" if v > 0 else "neg" if v < 0 else ""
    tiles = [("Trades", f"{n}"), ("Win rate", f"{wins / n:.0%}" if n else "–"),
             ("EV / contract", f'<span class="{cls(ev)}">{cents(ev)}</span>'),
             ("P&amp;L @ 10 contracts", f'<span class="{cls(tot)}">{money(tot * 10)}</span>'),
             ("P&amp;L @ 60 contracts", f'<span class="{cls(tot)}">{money(tot * 60)}</span>')]
    tiles_html = "".join(f'<div class="tile"><div class="k">{k}</div><div class="v">{v}</div></div>' for k, v in tiles)
    scope = "All trades in log" if day is None else f"Trades on {day}"
    sub = (f"{scope} · {pending} awaiting settlement · noise range ±{ci * 100:.0f}¢/contract "
           f"(need ~300 trades to judge) · generated {datetime.now():%Y-%m-%d %H:%M}")
    rows = "".join(
        f"<tr><td>{html.escape(t['time'])}</td><td>{t['side']}</td><td>{'Win' if t['won'] else 'Loss'}</td>"
        f"<td>{t['entry'] * 100:.0f}¢</td><td>+{html.escape(str(t['mom']))}¢</td><td>{html.escape(str(t['left']))}</td>"
        f"<td class=\"{cls(t['pnl'])}\">{cents(t['pnl'])}</td><td>{money(t['pnl'] * 10)}</td><td>{money(t['pnl'] * 60)}</td></tr>"
        for t in trades) or '<tr><td colspan="9" class="empty">No settled trades yet.</td></tr>'
    data = json.dumps([{k: t[k] for k in ("time", "side", "entry", "won", "pnl")} for t in trades])
    page = (PAGE.replace("__SUB__", html.escape(sub)).replace("__TILES__", tiles_html)
            .replace("__ROWS__", rows).replace("__DATA__", data))
    OUT.write_text(page, encoding="utf-8")
    print(f"{n} settled trades ({pending} pending): EV {ev * 100:+.1f}c/contract, ${tot * 10:+.2f} @10, "
          f"${tot * 60:+.2f} @60\nWrote {OUT}")


if __name__ == "__main__":
    main()
