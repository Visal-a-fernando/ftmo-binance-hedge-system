"""
dashboard.py — FTMO $10,000 Swing System Dashboard
====================================================
Reads from: logs/trading_system.log  state/daily_state.json  db/trades.sqlite

Run with:
    streamlit run dashboard.py

Auto-refreshes every 30 seconds.
pip install streamlit pandas plotly
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Optional

import pandas as pd
import streamlit as st

# ─────────────────────────────────────────────────────────────────────────────
# PAGE CONFIG
# ─────────────────────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="FTMO $10K Swing",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# ─────────────────────────────────────────────────────────────────────────────
# CONSTANTS  (mirrors config.py — self-contained, no import)
# ─────────────────────────────────────────────────────────────────────────────
PRAGUE_TZ             = ZoneInfo("Europe/Prague")
ACCOUNT_BALANCE       = 10_000.00
PHASE1_PROFIT_TARGET  = 1_000.00
CIRCUIT_BREAKER       = 400.00     # our internal stop
DAILY_LOSS_LIMIT      = 500.00     # FTMO hard limit
TOTAL_LOSS_LIMIT      = 1_000.00
MIN_TRADING_DAYS      = 4
ACTIVE_INSTRUMENTS    = ["BTCUSD", "ETHUSD", "XRPUSD", "LNKUSD", "ADAUSD"]
SYMBOL_MAP            = {
    "BTCUSD":  "BTCUSDT",
    "ETHUSD":  "ETHUSDT",
    "XRPUSD":  "XRPUSDT",
    "LNKUSD":  "LINKUSDT",
    "ADAUSD":  "ADAUSDT",
}
PATHS = {
    "log":   Path("logs/trading_system.log"),
    "state": Path("state/daily_state.json"),
    "db":    Path("db/trades.sqlite"),
}
REFRESH_SECONDS = 30

# ─────────────────────────────────────────────────────────────────────────────
# DARK MODE CSS — Terminal green / amber on near-black
# Fonts: Share Tech Mono (data) + Barlow (labels)
# ─────────────────────────────────────────────────────────────────────────────
DARK_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Share+Tech+Mono&family=Barlow:wght@300;400;600;700&display=swap');

:root {
  --bg:         #0b0e12;
  --surface:    #111520;
  --surface2:   #171d2b;
  --border:     #1e2740;
  --green:      #00e5a0;
  --green-dim:  #00a06e;
  --amber:      #ffb340;
  --amber-dim:  #c47a00;
  --red:        #ff4d6a;
  --red-dim:    #8c1a2b;
  --blue:       #4d9fff;
  --text:       #c8d4e8;
  --muted:      #4a5a78;
  --mono:       'Share Tech Mono', monospace;
  --sans:       'Barlow', sans-serif;
}

html, body, [class*="css"], .stApp {
  background-color: var(--bg) !important;
  color: var(--text) !important;
  font-family: var(--sans) !important;
}
.block-container { padding: 1.2rem 2rem 2rem !important; max-width: 100% !important; }
#MainMenu, footer, header, .stDeployButton { visibility: hidden !important; }

/* scanline texture */
.stApp::before {
  content:''; position:fixed; inset:0; z-index:0; pointer-events:none;
  background: repeating-linear-gradient(0deg,transparent,transparent 2px,
    rgba(0,0,0,0.04) 2px,rgba(0,0,0,0.04) 4px);
}

/* ── Header ──────────────────────────────────────────────────────────── */
.dash-header {
  display:flex; align-items:center; justify-content:space-between;
  border-bottom:1px solid var(--border); padding-bottom:.8rem; margin-bottom:1.6rem;
}
.dash-title  { font-family:var(--mono); font-size:1.05rem; letter-spacing:.12em;
               color:var(--green); text-transform:uppercase; }
.dash-ts     { font-family:var(--mono); font-size:.72rem; color:var(--muted);
               letter-spacing:.08em; }
.phase-badge { font-family:var(--mono); font-size:.7rem; letter-spacing:.14em;
               padding:3px 10px; border:1px solid var(--amber);
               color:var(--amber); background:rgba(255,179,64,.06);
               text-transform:uppercase; }

/* ── KPI cards ───────────────────────────────────────────────────────── */
.kpi-card {
  background:var(--surface); border:1px solid var(--border);
  border-top:2px solid var(--green); padding:1rem 1.2rem .9rem; overflow:hidden;
}
.kpi-card.amber{ border-top-color:var(--amber); }
.kpi-card.red  { border-top-color:var(--red);   }
.kpi-card.blue { border-top-color:var(--blue);  }
.kpi-label { font-size:.65rem; letter-spacing:.14em; text-transform:uppercase;
             color:var(--muted); font-weight:600; margin-bottom:.4rem; }
.kpi-value { font-family:var(--mono); font-size:1.85rem; line-height:1;
             color:var(--green); }
.kpi-card.amber .kpi-value { color:var(--amber); }
.kpi-card.red   .kpi-value { color:var(--red);   }
.kpi-card.blue  .kpi-value { color:var(--blue);  }
.kpi-sub   { font-size:.68rem; color:var(--muted); margin-top:.35rem;
             font-family:var(--mono); }

/* ── Progress bars ───────────────────────────────────────────────────── */
.prog-wrap { margin-top:.55rem; }
.prog-lbl  { display:flex; justify-content:space-between;
             font-size:.65rem; color:var(--muted);
             font-family:var(--mono); margin-bottom:4px; }
.prog-track{ height:5px; background:var(--border); overflow:hidden; }
.prog-fill { height:100%; background:var(--green); transition:width .6s ease; }
.prog-fill.amber { background:var(--amber); }
.prog-fill.red   { background:var(--red); }

/* ── Day-count pip strip ─────────────────────────────────────────────── */
.day-pips { display:flex; gap:6px; margin-top:.6rem; }
.pip { width:18px; height:18px; border-radius:2px;
       border:1px solid var(--border); background:var(--surface2); }
.pip.done  { background:var(--green); border-color:var(--green-dim); }
.pip.today { background:var(--amber); border-color:var(--amber-dim); }

/* ── Section headers ─────────────────────────────────────────────────── */
.sec-head { font-size:.62rem; letter-spacing:.18em; text-transform:uppercase;
            color:var(--muted); font-weight:700;
            border-bottom:1px solid var(--border);
            padding-bottom:.4rem; margin:1.6rem 0 .8rem; }

/* ── Tables ──────────────────────────────────────────────────────────── */
.styled-table { width:100%; border-collapse:collapse;
                font-family:var(--mono); font-size:.78rem; }
.styled-table th { text-align:left; color:var(--muted); font-size:.6rem;
                   letter-spacing:.14em; text-transform:uppercase;
                   padding:.4rem .8rem; border-bottom:1px solid var(--border);
                   background:var(--surface); font-weight:600; }
.styled-table td { padding:.55rem .8rem;
                   border-bottom:1px solid rgba(30,39,64,.5);
                   color:var(--text); vertical-align:middle; }
.styled-table tr:hover td { background:var(--surface2); }
.styled-table tr:last-child td { border-bottom:none; }

/* ── Badges ──────────────────────────────────────────────────────────── */
.badge { display:inline-block; font-size:.62rem; letter-spacing:.1em;
         padding:2px 8px; text-transform:uppercase; font-weight:700;
         border-radius:1px; }
.bg { background:rgba(0,229,160,.12); color:var(--green);
      border:1px solid var(--green-dim); }
.br { background:rgba(255,77,106,.12); color:var(--red);
      border:1px solid var(--red-dim); }
.ba { background:rgba(255,179,64,.12); color:var(--amber);
      border:1px solid var(--amber-dim); }
.bm { background:rgba(74,90,120,.15); color:var(--muted);
      border:1px solid var(--border); }

/* ── Log window ──────────────────────────────────────────────────────── */
.log-win { background:#070a0f; border:1px solid var(--border);
           border-left:3px solid var(--green-dim);
           padding:.9rem 1rem; font-family:var(--mono);
           font-size:.7rem; line-height:1.7;
           max-height:380px; overflow-y:auto; color:#6a8a6a; }
.log-win .l-ts  { color:var(--muted); }
.log-win .l-info{ color:#4a8a6a; }
.log-win .l-warn{ color:var(--amber); }
.log-win .l-crit,.log-win .l-err{ color:var(--red); }
.log-win .l-trd { color:var(--green); }
.log-win .l-hb  { color:#3a5a80; }
.log-win .l-fill{ color:var(--amber); font-style:italic; }

/* ── Gauge ───────────────────────────────────────────────────────────── */
.gauge-wrap { text-align:center; }

/* ── Misc ────────────────────────────────────────────────────────────── */
hr.dash-div { border:none; border-top:1px solid var(--border); margin:1.4rem 0; }
div[data-testid="stMetric"]     { display:none; }
div[data-testid="column"] > div { gap:0 !important; }
.stAlert                        { display:none; }
</style>
"""

# ─────────────────────────────────────────────────────────────────────────────
# DATA READERS
# ─────────────────────────────────────────────────────────────────────────────

@st.cache_data(ttl=REFRESH_SECONDS)
def read_state() -> dict:
    p = PATHS["state"]
    if not p.exists():
        return {
            "date_cet": "—", "session_open_equity": ACCOUNT_BALANCE,
            "daily_trade_count": 0, "traded_today": False,
            "trading_days_with_activity": [], "cumulative_pnl": 0.0,
            "last_bar_time": "—",
        }
    try:
        return json.loads(p.read_text())
    except Exception:
        return {"date_cet": "error", "session_open_equity": ACCOUNT_BALANCE,
                "daily_trade_count": 0, "traded_today": False,
                "trading_days_with_activity": [], "cumulative_pnl": 0.0,
                "last_bar_time": "—"}


@st.cache_data(ttl=REFRESH_SECONDS)
def read_log_tail(n: int = 20) -> list[str]:
    p = PATHS["log"]
    if not p.exists():
        return ["[dashboard] Waiting for logs/trading_system.log …"]
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-n:] if len(lines) >= n else lines
    except OSError:
        return ["[dashboard] Cannot read log file"]


@st.cache_data(ttl=REFRESH_SECONDS)
def read_trades_db() -> pd.DataFrame:
    p = PATHS["db"]
    if p.exists():
        try:
            conn = sqlite3.connect(str(p))
            df   = pd.read_sql("SELECT * FROM trades ORDER BY ts DESC LIMIT 200", conn)
            conn.close()
            return df
        except Exception:
            pass
    # Fallback: parse TRADE_AUDIT lines from log
    records = []
    for line in read_log_tail(n=500):
        if "TRADE_AUDIT" not in line:
            continue
        rec: dict = {}
        for token in line.split(" | "):
            if "=" in token:
                k, _, v = token.partition("=")
                rec[k.strip()] = v.strip()
        if rec:
            records.append(rec)
    return pd.DataFrame(records) if records else pd.DataFrame()


@st.cache_data(ttl=REFRESH_SECONDS)
def parse_equity_from_log() -> tuple[float, float]:
    """Returns (equity, daily_loss) from the most recent heartbeat line."""
    pattern = re.compile(
        r"♥ Heartbeat.*?equity=([\d.]+).*?daily_loss=([\d.]+)", re.IGNORECASE
    )
    equity, daily_loss = ACCOUNT_BALANCE, 0.0
    for line in reversed(read_log_tail(n=120)):
        m = pattern.search(line)
        if m:
            equity     = float(m.group(1))
            daily_loss = float(m.group(2))
            break
    return equity, daily_loss


@st.cache_data(ttl=REFRESH_SECONDS)
def parse_signals() -> dict[str, dict]:
    """Extract most-recent indicator values per symbol from the log."""
    signals: dict[str, dict] = {s: {} for s in ACTIVE_INSTRUMENTS}
    pattern = re.compile(
        r"Signal\s*\|\s*(?P<symbol>\w+)\s*\|"
        r".*?EMA20=(?P<ema20>[\d.]+).*?EMA50=(?P<ema50>[\d.]+)"
        r".*?ADX=(?P<adx>[\d.]+).*?RSI=(?P<rsi>[\d.]+)"
        r".*?ATR=(?P<atr>[\d.]+)"
        r".*?→\s*(?P<signal>\w+)",
        re.IGNORECASE,
    )
    for line in read_log_tail(n=400):
        m = pattern.search(line)
        if m:
            sym = m.group("symbol").upper()
            if sym in signals:
                signals[sym] = {
                    "ema20":  float(m.group("ema20")),
                    "ema50":  float(m.group("ema50")),
                    "adx":    float(m.group("adx")),
                    "rsi":    float(m.group("rsi")),
                    "atr":    float(m.group("atr")),
                    "signal": m.group("signal").lower(),
                }
    return signals


@st.cache_data(ttl=REFRESH_SECONDS)
def parse_open_positions() -> tuple[list[dict], list[dict]]:
    mt5_pat = re.compile(
        r"MT5 order FILLED\s*\|\s*(?P<symbol>\w+)\s*\|"
        r"\s*dir=(?P<dir>\w+)\s*\|\s*ticket=(?P<ticket>\d+)"
        r"\s*\|\s*lots=(?P<lots>[\d.]+)"
        r"\s*\|\s*price=(?P<price>[\d.]+)"
        r"\s*\|\s*SL=(?P<sl>[\d.]+)"
        r"\s*\|\s*TP=(?P<tp>[\d.]+)"
    )
    bn_pat = re.compile(
        r"Binance order FILLED\s*\|\s*(?P<symbol>\w+)\s*\|"
        r"\s*side=(?P<side>\w+)\s*\|\s*qty=(?P<qty>[\d.]+)"
        r"\s*\|\s*avgPrice=(?P<price>[\d.]+)"
        r"\s*\|\s*notional=(?P<notional>[\d.]+)"
        r".*?orderId=(?P<order_id>\S+)"
    )
    mt5_pos: dict[str, dict] = {}
    bn_pos:  dict[str, dict] = {}
    for line in read_log_tail(n=600):
        m = mt5_pat.search(line)
        if m:
            mt5_pos[m.group("symbol")] = {
                "symbol": m.group("symbol"), "dir": m.group("dir"),
                "ticket": m.group("ticket"),
                "lots":   float(m.group("lots")),
                "price":  float(m.group("price")),
                "sl":     float(m.group("sl")),
                "tp":     float(m.group("tp")),
            }
        b = bn_pat.search(line)
        if b:
            bn_pos[b.group("symbol")] = {
                "symbol":   b.group("symbol"), "side": b.group("side"),
                "qty":      float(b.group("qty")),
                "price":    float(b.group("price")),
                "notional": float(b.group("notional")),
                "order_id": b.group("order_id"),
            }
    return list(mt5_pos.values()), list(bn_pos.values())


# ─────────────────────────────────────────────────────────────────────────────
# HTML COMPONENT BUILDERS
# ─────────────────────────────────────────────────────────────────────────────

def kpi(label: str, value: str, sub: str = "", colour: str = "green",
        progress: Optional[float] = None,
        pl_left: str = "", pl_right: str = "") -> str:
    prog = ""
    if progress is not None:
        pct  = min(max(progress * 100, 0), 100)
        prog = f"""
        <div class="prog-wrap">
          <div class="prog-lbl"><span>{pl_left}</span><span>{pl_right}</span></div>
          <div class="prog-track">
            <div class="prog-fill {colour}" style="width:{pct:.1f}%"></div>
          </div>
        </div>"""
    return f"""
    <div class="kpi-card {colour}">
      <div class="kpi-label">{label}</div>
      <div class="kpi-value">{value}</div>
      {"<div class='kpi-sub'>" + sub + "</div>" if sub else ""}
      {prog}
    </div>"""


def badge(text: str, cls: str = "bg") -> str:
    return f'<span class="badge {cls}">{text}</span>'


def day_pip_strip(days_done: int, total: int = MIN_TRADING_DAYS,
                  traded_today: bool = False) -> str:
    pips = ""
    for i in range(total):
        if i < days_done:
            pips += '<div class="pip done"></div>'
        elif i == days_done and traded_today:
            pips += '<div class="pip today"></div>'
        else:
            pips += '<div class="pip"></div>'
    label = (f"{days_done}/{total} days  ·  "
             + ("✓ traded today" if traded_today else "no trade yet today"))
    return f"""
    <div style="font-size:.62rem;letter-spacing:.1em;text-transform:uppercase;
                color:var(--muted);margin-bottom:4px">{label}</div>
    <div class="day-pips">{pips}</div>"""


def hedge_table(mt5_pos: list[dict], bn_pos: list[dict]) -> str:
    bn_map = {p["symbol"]: p for p in bn_pos}
    if not mt5_pos:
        return """
        <div style="text-align:center;padding:2rem;color:var(--muted);
                    font-family:var(--mono);font-size:.75rem;letter-spacing:.1em">
          NO OPEN POSITIONS — SYSTEM IDLE
        </div>"""
    rows = ""
    for pos in mt5_pos:
        sym    = pos["symbol"]
        bn_sym = SYMBOL_MAP.get(sym, "—")
        bn     = bn_map.get(bn_sym, {})
        is_filler = pos.get("comment", "").startswith("FILLER")

        d_badge = badge("LONG",  "bg") if pos["dir"] == "long" else badge("SHORT", "br")
        inv_b   = badge("SHORT", "br") if pos["dir"] == "long" else badge("LONG",  "bg")
        h_badge = badge("ACTIVE", "bg") if bn else badge("PENDING", "ba")
        f_badge = badge("FILLER", "ba") if is_filler else ""

        rows += f"""
        <tr>
          <td style="color:var(--amber);font-weight:600">{sym} {f_badge}</td>
          <td>{d_badge}</td>
          <td>{pos['lots']:.2f}</td>
          <td>${pos['price']:,.2f}</td>
          <td style="color:var(--muted)">${pos['sl']:,.2f}</td>
          <td style="color:var(--muted)">${pos['tp']:,.2f}</td>
          <td style="color:var(--muted)">{bn_sym}</td>
          <td>{inv_b if not is_filler else badge('N/A','bm')}</td>
          <td>{"%.5f" % bn['qty'] if bn else "—"}</td>
          <td>{"$%.2f" % bn['notional'] if bn else "—"}</td>
          <td>{h_badge if not is_filler else badge('NO MIRROR','bm')}</td>
        </tr>"""
    return f"""
    <table class="styled-table">
      <thead><tr>
        <th>Symbol</th><th>MT5 Dir</th><th>Lots</th>
        <th>Entry</th><th>SL</th><th>TP</th>
        <th>Binance</th><th>Mirror Dir</th>
        <th>Qty</th><th>Notional</th><th>Hedge</th>
      </tr></thead>
      <tbody>{rows}</tbody>
    </table>"""


def signal_table(signals: dict[str, dict]) -> str:
    rows = ""
    for sym in ACTIVE_INSTRUMENTS:
        s      = signals.get(sym, {})
        adx    = s.get("adx", 0.0)
        rsi    = s.get("rsi", 50.0)
        ema20  = s.get("ema20", 0.0)
        ema50  = s.get("ema50", 0.0)
        atr    = s.get("atr", 0.0)
        sig    = s.get("signal", "none")

        sb = badge("LONG","bg") if sig=="long" else (badge("SHORT","br") if sig=="short" else badge("NONE","bm"))

        adx_c = "color:var(--green)" if adx > 25 else "color:var(--muted)"
        rsi_c = ("color:var(--red)" if rsi > 65
                 else "color:var(--amber)" if rsi < 35 else "color:var(--text)")
        ema_c = "color:var(--green)" if ema20 > ema50 else "color:var(--red)"
        cross = "↑" if ema20 > ema50 else "↓"

        rows += f"""
        <tr>
          <td style="color:var(--amber);font-weight:600">{sym.replace('USD','')}</td>
          <td style="{ema_c}">{cross} {f'{ema20:,.2f}' if ema20 else '—'}</td>
          <td>
            <span style="{adx_c}">{adx:.1f}</span>
            <div style="height:3px;background:var(--border);margin-top:3px">
              <div style="height:100%;width:{min(adx/50*100,100):.0f}%;background:{'#00e5a0' if adx>25 else '#1e2740'}"></div>
            </div>
          </td>
          <td>
            <span style="{rsi_c}">{rsi:.1f}</span>
            <div style="height:3px;background:var(--border);margin-top:3px">
              <div style="height:100%;width:{min(rsi,100):.0f}%;background:{'#ff4d6a' if rsi>65 else '#ffb340' if rsi<35 else '#4d9fff'}"></div>
            </div>
          </td>
          <td style="color:var(--muted)">{atr:.4f}</td>
          <td>{sb}</td>
        </tr>"""
    return f"""
    <table class="styled-table">
      <thead><tr>
        <th>Pair</th><th>EMA 20/50</th>
        <th>ADX (14)</th><th>RSI (14)</th>
        <th>ATR (14)</th><th>Signal</th>
      </tr></thead>
      <tbody>{rows}</tbody>
    </table>"""


def colorize_log(line: str) -> str:
    ts_m = re.match(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})', line)
    if not ts_m:
        return f'<span class="l-info">{line}</span>'
    ts   = ts_m.group(1)
    rest = line[len(ts):]
    if "CIRCUIT BREAKER" in rest or "CRITICAL" in rest:
        cls = "l-crit"
    elif "ERROR" in rest:
        cls = "l-err"
    elif "WARNING" in rest:
        cls = "l-warn"
    elif "TRADE_AUDIT" in rest:
        cls = "l-trd"
    elif "FILLER TRADE" in rest:
        cls = "l-fill"
    elif "♥ Heartbeat" in rest:
        cls = "l-hb"
    else:
        cls = "l-info"
    return f'<span class="l-ts">{ts}</span><span class="{cls}">{rest}</span>'


def log_window(lines: list[str]) -> str:
    inner = "<br>".join(colorize_log(l) for l in lines)
    return f'<div class="log-win">{inner}</div>'


def gauge_svg(daily_loss: float) -> str:
    import math
    pct    = min(daily_loss / CIRCUIT_BREAKER, 1.0)
    angle  = -135 + pct * 270
    cx, cy = 80, 72
    r      = 50
    nx     = cx + r * 0.72 * math.cos(math.radians(angle))
    ny     = cy + r * 0.72 * math.sin(math.radians(angle))
    fill   = "#00e5a0" if pct < 0.5 else ("#ffb340" if pct < 0.80 else "#ff4d6a")
    remain = max(CIRCUIT_BREAKER - daily_loss, 0)

    def arc(s, e, rad):
        sx = cx + rad * math.cos(math.radians(s))
        sy = cy + rad * math.sin(math.radians(s))
        ex = cx + rad * math.cos(math.radians(e))
        ey = cy + rad * math.sin(math.radians(e))
        lg = 1 if (e - s) > 180 else 0
        return f"M {sx:.2f} {sy:.2f} A {rad} {rad} 0 {lg} 1 {ex:.2f} {ey:.2f}"

    track = arc(-135, 135, r)
    fe    = -135 + pct * 270
    fill_path = arc(-135, fe, r) if pct > 0.005 else ""

    return f"""
    <div class="gauge-wrap">
      <svg viewBox="0 0 160 100" width="160" height="100" xmlns="http://www.w3.org/2000/svg">
        <path d="{track}" fill="none" stroke="#1e2740" stroke-width="7" stroke-linecap="round"/>
        {"<path d='" + fill_path + "' fill='none' stroke='" + fill + "' stroke-width='7' stroke-linecap='round'/>" if fill_path else ""}
        <line x1="{cx}" y1="{cy}" x2="{nx:.2f}" y2="{ny:.2f}"
              stroke="{fill}" stroke-width="1.5" stroke-linecap="round"/>
        <circle cx="{cx}" cy="{cy}" r="3" fill="{fill}"/>
        <text x="{cx}" y="{cy+22}" text-anchor="middle"
              font-family="Share Tech Mono,monospace" font-size="13" fill="{fill}">${remain:.0f}</text>
        <text x="{cx}" y="{cy+33}" text-anchor="middle"
              font-family="Share Tech Mono,monospace" font-size="7" fill="#4a5a78">REMAINING</text>
        <text x="14"  y="88" font-family="Share Tech Mono,monospace" font-size="7" fill="#4a5a78">$0</text>
        <text x="117" y="88" font-family="Share Tech Mono,monospace" font-size="7" fill="#4a5a78">$400</text>
      </svg>
    </div>"""


# ─────────────────────────────────────────────────────────────────────────────
# MAIN RENDER
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    st.html(DARK_CSS)

    # ── Load data ─────────────────────────────────────────────────────────────
    state                = read_state()
    equity, daily_loss   = parse_equity_from_log()
    signals              = parse_signals()
    mt5_pos, bn_pos      = parse_open_positions()
    log_lines            = read_log_tail(n=20)

    now_utc    = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    now_prague = datetime.now(PRAGUE_TZ).strftime("%H:%M CET")

    # ── Derived values ────────────────────────────────────────────────────────
    dist_to_stop     = max(CIRCUIT_BREAKER - daily_loss, 0.0)
    cumulative_pnl   = state.get("cumulative_pnl", 0.0)
    phase_progress   = max(cumulative_pnl, 0.0) / PHASE1_PROFIT_TARGET
    total_loss       = max(ACCOUNT_BALANCE - equity, 0.0)
    drawdown_pct     = total_loss / ACCOUNT_BALANCE * 100
    phase_days       = len(state.get("trading_days_with_activity", []))
    traded_today     = state.get("traded_today", False)
    target_hit       = cumulative_pnl >= PHASE1_PROFIT_TARGET
    days_ok          = phase_days >= MIN_TRADING_DAYS

    stop_col  = "green" if dist_to_stop > 200 else "amber" if dist_to_stop > 75 else "red"
    p1_col    = "green" if phase_progress < 0.6 else "amber" if phase_progress < 0.9 else "blue"
    dd_col    = "green" if total_loss < 500 else "amber" if total_loss < 800 else "red"
    eq_col    = "green" if equity >= ACCOUNT_BALANCE else "red"

    phase_num = state.get("phase", 1)

    # ── HEADER ────────────────────────────────────────────────────────────────
    st.html(f"""
    <div class="dash-header">
      <div>
        <div class="dash-title">&#9889; FTMO $10,000 SWING — LIVE DASHBOARD</div>
        <div class="dash-ts" style="margin-top:4px">{now_utc} &nbsp;·&nbsp; {now_prague}</div>
      </div>
      <div style="display:flex;align-items:center;gap:12px">
        <div class="phase-badge">Phase {phase_num} &nbsp; Active</div>
        <div class="dash-ts">REFRESH · {REFRESH_SECONDS}s</div>
      </div>
    </div>""")

    # ── ROW 1 — KPI CARDS ────────────────────────────────────────────────────
    c1, c2, c3, c4, c5 = st.columns([2, 2, 2, 2, 1.4])

    with c1:
        st.html(kpi("MT5 Equity", f"${equity:,.2f}",
                    sub=f"Start: ${ACCOUNT_BALANCE:,.2f}",
                    colour=eq_col))
    with c2:
        st.html(kpi("Distance to Daily Stop", f"${dist_to_stop:,.2f}",
                    sub=f"Loss: ${daily_loss:.2f} / ${CIRCUIT_BREAKER:.0f} breaker  ·  ${DAILY_LOSS_LIMIT:.0f} FTMO limit",
                    colour=stop_col,
                    progress=daily_loss / CIRCUIT_BREAKER,
                    pl_left=f"${daily_loss:.0f}", pl_right=f"${CIRCUIT_BREAKER:.0f}"))
    with c3:
        st.html(kpi("Phase 1 Progress", f"${max(cumulative_pnl,0):,.2f}",
                    sub=f"Target: ${PHASE1_PROFIT_TARGET:,.0f} · {phase_progress*100:.1f}% complete",
                    colour=p1_col,
                    progress=phase_progress,
                    pl_left=f"+${max(cumulative_pnl,0):.0f}",
                    pl_right=f"${PHASE1_PROFIT_TARGET:.0f}"))
    with c4:
        st.html(kpi("Total Drawdown", f"${total_loss:,.2f}",
                    sub=f"{drawdown_pct:.2f}% of account  ·  limit ${TOTAL_LOSS_LIMIT:,.0f}",
                    colour=dd_col,
                    progress=total_loss / TOTAL_LOSS_LIMIT,
                    pl_left=f"${total_loss:.0f}", pl_right=f"${TOTAL_LOSS_LIMIT:.0f}"))
    with c5:
        st.html(f"""
        <div class="kpi-card amber" style="text-align:center;padding-top:.5rem">
          <div class="kpi-label" style="text-align:center">Daily Stop Gauge</div>
          {gauge_svg(daily_loss)}
        </div>""")

    # ── ROW 2 — METRICS STRIP ────────────────────────────────────────────────
    st.html('<hr class="dash-div">')
    m1, m2, m3, m4 = st.columns(4)

    def pill(label: str, value: str, col: str = "green") -> str:
        return f"""
        <div style="background:var(--surface);border:1px solid var(--border);padding:.6rem 1rem">
          <div style="font-size:.6rem;letter-spacing:.14em;text-transform:uppercase;
                      color:var(--muted);font-weight:700;margin-bottom:.3rem">{label}</div>
          <div style="font-family:var(--mono);font-size:1.2rem;color:var(--{col})">{value}</div>
        </div>"""

    with m1:
        day_status = "&#10003; COMPLETE" if days_ok else f"{phase_days}/{MIN_TRADING_DAYS} days"
        st.html(pill("Trading Days", day_status, "green" if days_ok else "amber"))
    with m2:
        st.html(pill("Today's Trades", str(state.get("daily_trade_count", 0)), "blue"))
    with m3:
        oc = len(mt5_pos)
        st.html(pill("Open Positions", f"{oc} / 3", "green" if oc < 3 else "amber"))
    with m4:
        tgt_col = "blue" if target_hit else "amber"
        tgt_str = "HIT &#10003;" if target_hit else f"${max(cumulative_pnl,0):.0f} / $1,000"
        st.html(pill("Profit Target", tgt_str, tgt_col))

    # ── Filler-trade day-count pips ───────────────────────────────────────────
    filler_warning = (
        "<div style='margin-top:.5rem;font-size:.68rem;color:var(--amber);"
        "font-family:var(--mono)'>&#9888; Profit target hit — filler trades active "
        "until 4-day minimum met</div>"
        if (target_hit and not days_ok) else ""
    )
    st.html(
        f'<div style="background:var(--surface);border:1px solid var(--border);'
        f'padding:.7rem 1rem;margin-bottom:0">'
        f'<div class="kpi-label">4-Day Requirement (FTMO Min Trading Days)</div>'
        f'{day_pip_strip(phase_days, MIN_TRADING_DAYS, traded_today)}'
        f'{filler_warning}'
        f'</div>'
    )

    # ── ROW 3 — HEDGE SYNC + SIGNALS ─────────────────────────────────────────
    left, right = st.columns([3, 2])

    with left:
        st.html('<div class="sec-head">Hedge Sync — Master vs Mirror Positions</div>')
        st.html(
            f'<div style="background:var(--surface);border:1px solid var(--border);padding:.2rem 0">'
            f'{hedge_table(mt5_pos, bn_pos)}</div>'
        )

    with right:
        st.html('<div class="sec-head">Signal Indicators — All Pairs</div>')
        st.html(
            f'<div style="background:var(--surface);border:1px solid var(--border);padding:.2rem 0">'
            f'{signal_table(signals)}</div>'
        )

    # ── ROW 4 — LOG ───────────────────────────────────────────────────────────
    st.html('<div class="sec-head">System Log — Last 20 Lines</div>')
    st.html(log_window(log_lines))

    # ── FOOTER ────────────────────────────────────────────────────────────────
    st.html(f"""
    <div style="margin-top:2rem;padding-top:.8rem;border-top:1px solid var(--border);
                display:flex;justify-content:space-between">
      <span style="font-family:var(--mono);font-size:.62rem;color:var(--muted);letter-spacing:.1em">
        FTMO $10,000 · 2-STEP SWING · EMA20/50 + ADX(14) + RSI(14) · 1:1 LEVERAGE · 1H
      </span>
      <span style="font-family:var(--mono);font-size:.62rem;color:var(--muted)">
        logs/ · state/ · db/ &nbsp;·&nbsp; auto-refresh {REFRESH_SECONDS}s
      </span>
    </div>""")


if __name__ == "__main__":
    import time
    main()
    time.sleep(REFRESH_SECONDS)
    st.rerun()
