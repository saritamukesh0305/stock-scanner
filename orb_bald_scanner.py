from __future__ import annotations

import csv
import html
import io
import json
import os
import smtplib
import time
from datetime import datetime, time as dtime
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

# ── Strategy & Runtime Config (override via env vars / GitHub Workflow) ───────
IST = ZoneInfo("Asia/Kolkata")

BALD_TOL = float(os.getenv("BALD_TOL", "2.0"))            # Points tolerance (1-2 pts)
SL_BUFFER = float(os.getenv("SL_BUFFER", "2.0"))          # Points buffer beyond entry candle
T1_RR = float(os.getenv("T1_RR", "1.0"))
T2_RR = float(os.getenv("T2_RR", "2.0"))
T3_RR = float(os.getenv("T3_RR", "3.0"))
ALLOW_BOTH_DIRS = os.getenv("ALLOW_BOTH_DIRS", "false").lower() == "true"
ONE_TRADE_PER_DAY = os.getenv("ONE_TRADE_PER_DAY", "true").lower() == "true"
USE_EOD_EXIT = os.getenv("USE_EOD_EXIT", "true").lower() == "true"

# "on_change" = alerts jab nayi Bald Watchlist, Entry, T1, T2, T3, SL ya EOD aaye
# "always"    = har scheduled run me email bheje
SEND_MODE = os.getenv("SEND_MODE", "on_change").lower()
FORCE_RUN = os.getenv("FORCE_RUN", "false").lower() == "true"
DRY_RUN = os.getenv("DRY_RUN", "false").lower() == "true"  # true = save HTML+CSV locally, no email

BATCH_SIZE = int(os.getenv("BATCH_SIZE", "50"))
BATCH_SLEEP_SEC = float(os.getenv("BATCH_SLEEP_SEC", "1.5"))

SYMBOLS_FILE = Path("fno_symbols.txt")
STATE_FILE = Path("state.json")

ORB_START = dtime(9, 15)
ORB_END = dtime(9, 30)
ENTRY_START = dtime(9, 30)
ENTRY_END = dtime(15, 0)
EOD_EXIT_TIME = dtime(15, 15)
MARKET_CLOSE = dtime(15, 30)

# Fallback liquid starter list (used only if fno_symbols.txt has no active symbols AND NSE blocks cloud IP)
FALLBACK_FNO_SYMBOLS = [
    "RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS", "SBIN", "AXISBANK",
    "KOTAKBANK", "LT", "BHARTIARTL", "ITC", "HINDUNILVR", "BAJFINANCE",
    "MARUTI", "M&M", "SUNPHARMA", "TITAN", "ASIANPAINT", "NTPC", "POWERGRID",
    "HCLTECH", "WIPRO", "TECHM", "ULTRACEMCO", "BAJAJFINSV", "ADANIENT",
    "ADANIPORTS", "TATASTEEL", "HINDALCO", "COALINDIA", "ONGC", "DRREDDY",
    "CIPLA", "EICHERMOT", "HEROMOTOCO", "INDUSINDBK", "JSWSTEEL", "BPCL",
    "GRASIM", "NESTLEIND",
]


def fmt_rr(rr: float) -> str:
    return f"1:{int(rr)}" if rr == int(rr) else f"1:{rr:.1f}"


def clean_symbol(raw: str) -> str:
    sym = raw.strip().upper()
    if sym.endswith(".NS"):
        sym = sym[:-3]
    if sym.endswith("-EQ"):
        sym = sym[:-3]
    return sym


def write_github_output(key: str, value: str) -> None:
    gh_out = os.getenv("GITHUB_OUTPUT", "").strip()
    if gh_out:
        try:
            with open(gh_out, "a", encoding="utf-8") as f:
                f.write(f"{key}={value}\n")
        except Exception as exc:
            print(f"[WARN] Could not write GITHUB_OUTPUT: {exc}")


def fetch_fno_from_nse() -> list[str]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json,text/plain,*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.nseindia.com/",
    }
    session = requests.Session()
    session.headers.update(headers)

    # Try NSE JSON index endpoint first
    try:
        session.get("https://www.nseindia.com", timeout=10)
        resp = session.get(
            "https://www.nseindia.com/api/equity-stockIndices?index=SECURITIES%20IN%20F%26O",
            timeout=12,
        )
        if resp.status_code == 200:
            data = resp.json().get("data", [])
            syms = sorted({
                clean_symbol(item["symbol"])
                for item in data
                if item.get("symbol") and "NIFTY" not in item["symbol"].upper()
            })
            if len(syms) >= 50:
                print(f"[INFO] Loaded {len(syms)} F&O symbols from NSE API.")
                return syms
    except Exception as exc:
        print(f"[WARN] NSE API fetch failed: {exc}")

    # Secondary try: NSE FO mktlots CSV
    try:
        resp = session.get(
            "https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv",
            timeout=12,
        )
        if resp.status_code == 200:
            skip_words = {"SYMBOL", "NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"}
            syms = set()
            for line in resp.text.splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 2:
                    continue
                sym = clean_symbol(parts[1])
                if sym and sym not in skip_words and not sym.startswith("DERIVATIVES"):
                    syms.add(sym)
            if len(syms) >= 50:
                sorted_syms = sorted(syms)
                print(f"[INFO] Loaded {len(sorted_syms)} F&O symbols from NSE CSV.")
                return sorted_syms
    except Exception as exc:
        print(f"[WARN] NSE CSV fetch failed: {exc}")

    return []


def load_fno_symbols() -> tuple[list[str], str]:
    if SYMBOLS_FILE.exists():
        syms = sorted({
            clean_symbol(line.split("#")[0])
            for line in SYMBOLS_FILE.read_text(encoding="utf-8").splitlines()
            if line.split("#")[0].strip()
        })
        if syms:
            print(f"[INFO] Loaded {len(syms)} symbols from {SYMBOLS_FILE}.")
            return syms, "fno_symbols.txt"

    nse_syms = fetch_fno_from_nse()
    if nse_syms:
        return nse_syms, "NSE live list"

    print(f"[WARN] Using fallback starter list ({len(FALLBACK_FNO_SYMBOLS)} symbols).")
    return FALLBACK_FNO_SYMBOLS, "Fallback starter list (uncomment/add symbols in fno_symbols.txt)"


def extract_ticker_df(raw_df: pd.DataFrame, yf_symbol: str) -> pd.DataFrame | None:
    if raw_df is None or raw_df.empty:
        return None

    if isinstance(raw_df.columns, pd.MultiIndex):
        lvl0 = set(raw_df.columns.get_level_values(0))
        lvl1 = set(raw_df.columns.get_level_values(1))
        if yf_symbol in lvl0:
            sub = raw_df[yf_symbol].copy()
        elif yf_symbol in lvl1:
            sub = raw_df.xs(yf_symbol, level=1, axis=1).copy()
        else:
            return None
    else:
        sub = raw_df.copy()

    sub = sub.loc[:, ~sub.columns.duplicated()]
    req_cols = ["Open", "High", "Low", "Close"]
    if not all(c in sub.columns for c in req_cols):
        return None

    sub = sub[req_cols].dropna()
    if sub.empty:
        return None

    if sub.index.tz is None:
        sub.index = sub.index.tz_localize("UTC").tz_convert(IST)
    else:
        sub.index = sub.index.tz_convert(IST)

    sub = sub[~sub.index.duplicated(keep="last")].sort_index()
    return sub


def download_all_5m(symbols: list[str]) -> dict[str, pd.DataFrame]:
    result: dict[str, pd.DataFrame] = {}
    yf_symbols = [f"{s}.NS" for s in symbols]
    sym_map = {f"{s}.NS": s for s in symbols}

    for i in range(0, len(yf_symbols), BATCH_SIZE):
        chunk = yf_symbols[i : i + BATCH_SIZE]
        try:
            raw = yf.download(
                tickers=chunk,
                period="5d",
                interval="5m",
                group_by="ticker",
                auto_adjust=False,
                prepost=False,
                threads=True,
                progress=False,
                timeout=30,
            )
            for yf_sym in chunk:
                df = extract_ticker_df(raw, yf_sym)
                if df is not None:
                    result[sym_map[yf_sym]] = df
        except Exception as exc:
            print(f"[WARN] Batch {i // BATCH_SIZE + 1} download error: {exc}")

        if i + BATCH_SIZE < len(yf_symbols):
            time.sleep(BATCH_SLEEP_SEC)

    print(f"[INFO] Downloaded 5m data for {len(result)}/{len(symbols)} symbols.")
    return result


def evaluate_symbol(
    sym: str, df: pd.DataFrame, target_date: Any, now_ist: datetime
) -> dict[str, Any] | None:
    day_df = df[df.index.date == target_date]
    if day_df.empty:
        return None

    # Strictly keep ONLY closed 5-min candles (bar_start + 5m <= now_ist)
    closed_df = day_df[(day_df.index + pd.Timedelta(minutes=5)) <= now_ist]
    if closed_df.empty:
        return None

    # First 15-min candle = 09:15, 09:20, 09:25 bars (all 3 must be closed)
    orb_df = closed_df[(closed_df.index.time >= ORB_START) & (closed_df.index.time < ORB_END)]
    if len(orb_df) < 3:
        return None

    orb_open = round(float(orb_df["Open"].iloc[0]), 2)
    orb_high = round(float(orb_df["High"].max()), 2)
    orb_low = round(float(orb_df["Low"].min()), 2)
    orb_close = round(float(orb_df["Close"].iloc[-1]), 2)

    top_wick = round(orb_high - orb_close, 2)
    bot_wick = round(orb_close - orb_low, 2)
    is_bull_bald = (orb_close > orb_open) and (top_wick <= BALD_TOL)
    is_bear_bald = (orb_close < orb_open) and (bot_wick <= BALD_TOL)

    if not is_bull_bald and not is_bear_bald:
        return None

    bald_type = "BALD BULL" if is_bull_bald else "BALD BEAR"
    allow_long = is_bull_bald or (ALLOW_BOTH_DIRS and is_bear_bald)
    allow_short = is_bear_bald or (ALLOW_BOTH_DIRS and is_bull_bald)

    post_df = closed_df[(closed_df.index.time >= ENTRY_START) & (closed_df.index.time < MARKET_CLOSE)]
    ltp = round(float(closed_df["Close"].iloc[-1]), 2)
    last_bar_time = closed_df.index[-1].strftime("%H:%M")

    pos_dir = 0          # 0=flat, 1=long, -1=short
    trade_dir = ""
    trade_taken = False
    entry_price = sl = t1 = t2 = t3 = exit_price = None
    entry_time = t1_time = t2_time = t3_time = exit_time = ""
    t1_hit = t2_hit = t3_hit = False
    exit_reason = ""
    pnl_pts = 0.0

    for ts, row in post_df.iterrows():
        b_time = ts.time()
        b_high = round(float(row["High"]), 2)
        b_low = round(float(row["Low"]), 2)
        b_close = round(float(row["Close"]), 2)
        ts_str = ts.strftime("%H:%M")

        if pos_dir != 0:
            if pos_dir == 1:
                if not t1_hit and b_high >= t1:
                    t1_hit, t1_time = True, ts_str
                if not t2_hit and b_high >= t2:
                    t2_hit, t2_time = True, ts_str

                if b_high >= t3:
                    t3_hit, t3_time = True, ts_str
                    exit_reason, exit_price, exit_time = "T3 HIT", t3, ts_str
                    pnl_pts = round(t3 - entry_price, 2)
                    pos_dir = 0
                elif b_close < sl:
                    exit_reason, exit_price, exit_time = "SL HIT", b_close, ts_str
                    pnl_pts = round(b_close - entry_price, 2)
                    pos_dir = 0
                elif USE_EOD_EXIT and b_time >= EOD_EXIT_TIME:
                    exit_reason, exit_price, exit_time = "EOD EXIT", b_close, ts_str
                    pnl_pts = round(b_close - entry_price, 2)
                    pos_dir = 0
            else:
                if not t1_hit and b_low <= t1:
                    t1_hit, t1_time = True, ts_str
                if not t2_hit and b_low <= t2:
                    t2_hit, t2_time = True, ts_str

                if b_low <= t3:
                    t3_hit, t3_time = True, ts_str
                    exit_reason, exit_price, exit_time = "T3 HIT", t3, ts_str
                    pnl_pts = round(entry_price - t3, 2)
                    pos_dir = 0
                elif b_close > sl:
                    exit_reason, exit_price, exit_time = "SL HIT", b_close, ts_str
                    pnl_pts = round(entry_price - b_close, 2)
                    pos_dir = 0
                elif USE_EOD_EXIT and b_time >= EOD_EXIT_TIME:
                    exit_reason, exit_price, exit_time = "EOD EXIT", b_close, ts_str
                    pnl_pts = round(entry_price - b_close, 2)
                    pos_dir = 0
            continue

        # Entry strictly on confirmed 5m close beyond zone
        in_entry_win = ENTRY_START <= b_time < ENTRY_END and not (USE_EOD_EXIT and b_time >= EOD_EXIT_TIME)
        if in_entry_win and (not ONE_TRADE_PER_DAY or not trade_taken):
            if allow_long and b_close > orb_high:
                sl_cand = round(b_low - SL_BUFFER, 2)
                risk = b_close - sl_cand
                if risk > 0:
                    pos_dir = 1
                    trade_dir = "LONG"
                    trade_taken = True
                    entry_price = b_close
                    entry_time = ts_str
                    sl = sl_cand
                    t1 = round(b_close + risk * T1_RR, 2)
                    t2 = round(b_close + risk * T2_RR, 2)
                    t3 = round(b_close + risk * T3_RR, 2)
            elif allow_short and b_close < orb_low:
                sl_cand = round(b_high + SL_BUFFER, 2)
                risk = sl_cand - b_close
                if risk > 0:
                    pos_dir = -1
                    trade_dir = "SHORT"
                    trade_taken = True
                    entry_price = b_close
                    entry_time = ts_str
                    sl = sl_cand
                    t1 = round(b_close - risk * T1_RR, 2)
                    t2 = round(b_close - risk * T2_RR, 2)
                    t3 = round(b_close - risk * T3_RR, 2)

    if not trade_taken:
        stage = "WATCHING"
        if ALLOW_BOTH_DIRS:
            direction = "BOTH"
            status_label = f"Waiting close > {orb_high} or < {orb_low}"
        else:
            direction = "LONG" if is_bull_bald else "SHORT"
            status_label = f"Waiting close {'> ' + str(orb_high) if is_bull_bald else '< ' + str(orb_low)}"
    elif pos_dir != 0:
        stage = "ACTIVE"
        direction = trade_dir
        pnl_pts = round((ltp - entry_price) if pos_dir == 1 else (entry_price - ltp), 2)
        if t2_hit:
            status_label = f"T2 HIT ({t2_time})"
        elif t1_hit:
            status_label = f"T1 HIT ({t1_time})"
        else:
            status_label = "OPEN"
    else:
        stage = "CLOSED"
        direction = trade_dir
        status_label = f"{exit_reason} ({exit_time})"

    return {
        "symbol": sym,
        "stage": stage,
        "bald_type": bald_type,
        "direction": direction,
        "orb_high": orb_high,
        "orb_low": orb_low,
        "top_wick": top_wick,
        "bot_wick": bot_wick,
        "ltp": ltp,
        "last_bar": last_bar_time,
        "entry": entry_price,
        "entry_time": entry_time,
        "sl": sl,
        "t1": t1,
        "t1_hit": t1_hit,
        "t1_time": t1_time,
        "t2": t2,
        "t2_hit": t2_hit,
        "t2_time": t2_time,
        "t3": t3,
        "t3_hit": t3_hit,
        "t3_time": t3_time,
        "exit_reason": exit_reason,
        "exit_price": exit_price,
        "exit_time": exit_time,
        "pnl_pts": pnl_pts,
        "status": status_label,
    }


def load_state(target_date_str: str) -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if data.get("date") == target_date_str:
                data.setdefault("seen_events", [])
                return data
        except Exception:
            pass
    return {"date": target_date_str, "seen_events": []}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def detect_new_events(results: list[dict[str, Any]], seen: set[str]) -> list[tuple[str, str]]:
    """Returns list of (event_key, readable_text) for watchlist, entry, T1/T2/T3, SL & EOD."""
    events: list[tuple[str, str]] = []
    for r in results:
        sym = r["symbol"]
        if r["stage"] == "WATCHING":
            ek = f"{sym}:WATCH:{r['bald_type']}"
            if ek not in seen:
                events.append((
                    ek,
                    f"WATCHLIST ({r['bald_type']}): {sym} | OR {r['orb_low']} - {r['orb_high']} | {r['status']}",
                ))
        if r["stage"] in ("ACTIVE", "CLOSED"):
            ek = f"{sym}:ENTRY:{r['direction']}:{r['entry_time']}"
            if ek not in seen:
                events.append((
                    ek,
                    f"NEW {r['direction']} ENTRY: {sym} @ {r['entry']} ({r['entry_time']}) | "
                    f"SL: {r['sl']} | T1: {r['t1']} | T2: {r['t2']} | T3: {r['t3']}",
                ))
        if r["t1_hit"]:
            ek = f"{sym}:T1:{r['t1_time']}"
            if ek not in seen:
                events.append((ek, f"T1 HIT: {sym} ({r['direction']}) @ {r['t1']} ({r['t1_time']})"))
        if r["t2_hit"]:
            ek = f"{sym}:T2:{r['t2_time']}"
            if ek not in seen:
                events.append((ek, f"T2 HIT: {sym} ({r['direction']}) @ {r['t2']} ({r['t2_time']})"))
        if r["stage"] == "CLOSED":
            ek = f"{sym}:EXIT:{r['exit_reason']}:{r['exit_time']}"
            if ek not in seen:
                events.append((
                    ek,
                    f"{r['exit_reason']}: {sym} ({r['direction']}) @ {r['exit_price']} ({r['exit_time']}) | "
                    f"PnL: {r['pnl_pts']:+.2f} pts",
                ))
    return events


def compute_stats(closed: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(closed)
    wins = sum(1 for r in closed if r["pnl_pts"] > 0)
    losses = sum(1 for r in closed if r["pnl_pts"] < 0)
    bes = total - wins - losses
    t3_exits = sum(1 for r in closed if r["exit_reason"] == "T3 HIT")
    eod_exits = sum(1 for r in closed if r["exit_reason"] == "EOD EXIT")
    sl_direct = sum(1 for r in closed if r["exit_reason"] == "SL HIT" and not r["t1_hit"] and not r["t2_hit"])
    sl_after_t = sum(1 for r in closed if r["exit_reason"] == "SL HIT" and (r["t1_hit"] or r["t2_hit"]))
    t1_reached = sum(1 for r in closed if r["t1_hit"])
    t2_reached = sum(1 for r in closed if r["t2_hit"])
    net_pts = round(sum(r["pnl_pts"] for r in closed), 2)
    win_rate = round((wins * 100.0 / total), 1) if total > 0 else 0.0
    return {
        "total": total,
        "wins": wins,
        "losses": losses,
        "bes": bes,
        "t3_exits": t3_exits,
        "sl_total": sl_direct + sl_after_t,
        "sl_direct": sl_direct,
        "sl_after_t": sl_after_t,
        "eod_exits": eod_exits,
        "t1_reached": t1_reached,
        "t2_reached": t2_reached,
        "net_pts": net_pts,
        "win_rate": win_rate,
    }


def build_csv(results: list[dict[str, Any]]) -> bytes:
    fieldnames = [
        "symbol", "stage", "bald_type", "direction", "status",
        "orb_high", "orb_low", "top_wick", "bot_wick",
        "entry", "entry_time", "sl", "t1", "t1_hit", "t2", "t2_hit",
        "t3", "t3_hit", "exit_reason", "exit_price", "exit_time", "ltp", "pnl_pts",
    ]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for r in results:
        writer.writerow({k: r.get(k, "") for k in fieldnames})
    return buf.getvalue().encode("utf-8-sig")


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val))


def build_email_content(
    target_date: Any,
    now_ist: datetime,
    source_label: str,
    scanned_count: int,
    results: list[dict[str, Any]],
    new_event_msgs: list[str],
) -> tuple[str, str, str]:
    active = [r for r in results if r["stage"] == "ACTIVE"]
    watching = [r for r in results if r["stage"] == "WATCHING"]
    closed = [r for r in results if r["stage"] == "CLOSED"]
    stats = compute_stats(closed)

    subject = (
        f"ORB Bald F&O [{target_date.strftime('%d %b')}] "
        f"{now_ist.strftime('%H:%M')} IST | "
        f"Active: {len(active)} | Watch: {len(watching)} | Closed: {len(closed)}"
    )
    if new_event_msgs:
        subject = f"Alert ({len(new_event_msgs)} New) | " + subject

    be_part_txt = f" | {stats['bes']}BE" if stats["bes"] else ""

    # Plain-text fallback
    lines = [
        f"ORB Bald Candle F&O Scanner - {target_date} ({now_ist.strftime('%H:%M')} IST)",
        f"Source: {source_label} | Scanned: {scanned_count} | Bald Setups: {len(results)}",
        f"Rules: Bald Tol={BALD_TOL} pts | SL Buffer={SL_BUFFER} pts | {fmt_rr(T1_RR)} / {fmt_rr(T2_RR)} / {fmt_rr(T3_RR)}",
        "",
    ]
    if new_event_msgs:
        lines.append("=== NEW ALERTS ===")
        lines.extend(f"- {m}" for m in new_event_msgs)
        lines.append("")
    if active:
        lines.append("=== ACTIVE TRADES ===")
        for r in active:
            lines.append(
                f"{r['symbol']} ({r['direction']}) | Entry {r['entry']} ({r['entry_time']}) | "
                f"SL {r['sl']} | T1 {r['t1']} | T2 {r['t2']} | T3 {r['t3']} | "
                f"Status: {r['status']} | Live PnL: {r['pnl_pts']:+.2f}"
            )
        lines.append("")
    if watching:
        lines.append("=== BALD CANDLE WATCHLIST (Waiting Close Beyond Zone) ===")
        for r in watching:
            lines.append(
                f"{r['symbol']} ({r['bald_type']}) | OR {r['orb_low']} - {r['orb_high']} | "
                f"Wicks H-C:{r['top_wick']} C-L:{r['bot_wick']} | LTP: {r['ltp']} | {r['status']}"
            )
        lines.append("")
    if closed:
        lines.append("=== CLOSED TRADES STATS ===")
        lines.append(
            f"Closed: {stats['total']} ({stats['wins']}W | {stats['losses']}L{be_part_txt}) | "
            f"Exits (T3|SL|EOD): {stats['t3_exits']} | {stats['sl_total']} | {stats['eod_exits']} | "
            f"SL (No T1 | After T1+): {stats['sl_direct']} | {stats['sl_after_t']} | "
            f"Win Rate: {stats['win_rate']}% | Net: {stats['net_pts']:+.2f} pts"
        )
        for r in closed:
            lines.append(
                f"{r['symbol']} ({r['direction']}) | Entry {r['entry']} -> {r['exit_price']} ({r['status']}) | PnL: {r['pnl_pts']:+.2f}"
            )
    plain_body = "\n".join(lines)

    # HTML styling (bold black text on soft pastel badges)
    th_style = (
        "padding:6px 8px;border:1px solid #cbd5e1;background:#e2e8f0;"
        "color:#000000;font-weight:bold;text-align:left;font-size:12px;"
    )
    td_style = "padding:6px 8px;border:1px solid #cbd5e1;color:#111827;font-size:12px;"

    html_parts = [
        "<div style='font-family:Arial,sans-serif;color:#111827;max-width:920px;'>",
        f"<h2 style='margin:0 0 6px;'>ORB Bald Candle F&amp;O Scanner — {_esc(target_date.strftime('%d %b %Y'))} ({_esc(now_ist.strftime('%H:%M'))} IST)</h2>",
        f"<p style='margin:0 0 12px;font-size:12px;color:#374151;'>Source: <b>{_esc(source_label)}</b> | Scanned: <b>{scanned_count}</b> | Bald Tol: <b>{BALD_TOL} pts</b> | SL Buffer: <b>{SL_BUFFER} pts</b> | Targets: <b>{fmt_rr(T1_RR)} / {fmt_rr(T2_RR)} / {fmt_rr(T3_RR)}</b></p>",
    ]

    if new_event_msgs:
        html_parts.append("<div style='background:#fef9c3;border:1px solid #eab308;padding:10px;border-radius:6px;margin-bottom:14px;'>")
        html_parts.append("<b style='color:#000000;'>New Alerts (Is Run Me):</b><ul style='margin:6px 0 0;padding-left:18px;font-size:12px;'>")
        for m in new_event_msgs:
            html_parts.append(f"<li><b>{_esc(m)}</b></li>")
        html_parts.append("</ul></div>")

    # Closed Trades Summary Box
    if stats["total"] > 0:
        pnl_bg = "#bbf7d0" if stats["net_pts"] >= 0 else "#fecaca"
        t1_pct = round(stats["t1_reached"] * 100 / stats["total"])
        t2_pct = round(stats["t2_reached"] * 100 / stats["total"])
        t3_pct = round(stats["t3_exits"] * 100 / stats["total"])
        closed_summary = f"{stats['total']} ({stats['wins']}W | {stats['losses']}L{be_part_txt})"
        html_parts.append(
            f"<table style='border-collapse:collapse;margin-bottom:14px;width:100%;'>"
            f"<tr>"
            f"<th style='{th_style}'>Closed Trades</th>"
            f"<th style='{th_style}'>Exits (T3 | SL | EOD)</th>"
            f"<th style='{th_style}'>SL (No T1 | After T1+)</th>"
            f"<th style='{th_style}'>Reached T1 / T2 / T3</th>"
            f"<th style='{th_style}'>Win Rate</th>"
            f"<th style='{th_style}'>Net Points</th>"
            f"</tr><tr>"
            f"<td style='{td_style}'><b>{closed_summary}</b></td>"
            f"<td style='{td_style}'>{stats['t3_exits']} | {stats['sl_total']} | {stats['eod_exits']}</td>"
            f"<td style='{td_style}'>{stats['sl_direct']} | {stats['sl_after_t']}</td>"
            f"<td style='{td_style}'>{stats['t1_reached']} ({t1_pct}%) / {stats['t2_reached']} ({t2_pct}%) / {stats['t3_exits']} ({t3_pct}%)</td>"
            f"<td style='{td_style}'><b>{stats['win_rate']}%</b></td>"
            f"<td style='{td_style};background:{pnl_bg};color:#000000;'><b>{stats['net_pts']:+.2f} pts</b></td>"
            f"</tr></table>"
        )

    # Active Trades Table
    html_parts.append(f"<h3 style='margin:12px 0 6px;'>Active Trades ({len(active)})</h3>")
    if active:
        html_parts.append(
            f"<table style='border-collapse:collapse;width:100%;margin-bottom:14px;'>"
            f"<tr><th style='{th_style}'>Stock</th><th style='{th_style}'>Dir</th><th style='{th_style}'>ENTRY</th>"
            f"<th style='{th_style}'>SL</th><th style='{th_style}'>T1</th><th style='{th_style}'>T2</th>"
            f"<th style='{th_style}'>T3</th><th style='{th_style}'>LTP</th><th style='{th_style}'>Status</th><th style='{th_style}'>Live PnL</th></tr>"
        )
        for r in active:
            t1_bg = "#69f0ae" if r["t1_hit"] else "#c8e6c9"
            t2_bg = "#69f0ae" if r["t2_hit"] else "#a5d6a7"
            pnl_bg = "#bbf7d0" if r["pnl_pts"] >= 0 else "#fecaca"
            t1_mark = " &#10003;" if r["t1_hit"] else ""
            t2_mark = " &#10003;" if r["t2_hit"] else ""
            html_parts.append(
                f"<tr>"
                f"<td style='{td_style}'><b>{_esc(r['symbol'])}</b></td>"
                f"<td style='{td_style}'><b>{_esc(r['direction'])}</b></td>"
                f"<td style='{td_style};background:#90caf9;color:#000000;'><b>{r['entry']}</b><br><span style='font-size:10px;'>{_esc(r['entry_time'])}</span></td>"
                f"<td style='{td_style};background:#ffcdd2;color:#000000;'><b>{r['sl']}</b></td>"
                f"<td style='{td_style};background:{t1_bg};color:#000000;'><b>{r['t1']}</b>{t1_mark}</td>"
                f"<td style='{td_style};background:{t2_bg};color:#000000;'><b>{r['t2']}</b>{t2_mark}</td>"
                f"<td style='{td_style};background:#81c784;color:#000000;'><b>{r['t3']}</b></td>"
                f"<td style='{td_style}'>{r['ltp']}</td>"
                f"<td style='{td_style}'><b>{_esc(r['status'])}</b></td>"
                f"<td style='{td_style};background:{pnl_bg};color:#000000;'><b>{r['pnl_pts']:+.2f}</b></td>"
                f"</tr>"
            )
        html_parts.append("</table>")
    else:
        html_parts.append("<p style='font-size:12px;color:#6b7280;'>Abhi koi active breakout trade nahi hai.</p>")

    # Watching Bald List Table
    html_parts.append(f"<h3 style='margin:12px 0 6px;'>First 15 Min Bald Watchlist ({len(watching)})</h3>")
    if watching:
        html_parts.append(
            f"<table style='border-collapse:collapse;width:100%;margin-bottom:14px;'>"
            f"<tr><th style='{th_style}'>Stock</th><th style='{th_style}'>Bald Type</th><th style='{th_style}'>OR Low</th>"
            f"<th style='{th_style}'>OR High</th><th style='{th_style}'>H-C / C-L</th><th style='{th_style}'>LTP</th><th style='{th_style}'>Trigger</th></tr>"
        )
        for r in watching:
            b_bg = "#ccfbf1" if r["bald_type"] == "BALD BULL" else "#fee2e2"
            html_parts.append(
                f"<tr>"
                f"<td style='{td_style}'><b>{_esc(r['symbol'])}</b></td>"
                f"<td style='{td_style};background:{b_bg};color:#000000;'><b>{_esc(r['bald_type'])}</b></td>"
                f"<td style='{td_style}'>{r['orb_low']}</td>"
                f"<td style='{td_style}'>{r['orb_high']}</td>"
                f"<td style='{td_style}'>{r['top_wick']} / {r['bot_wick']}</td>"
                f"<td style='{td_style}'>{r['ltp']}</td>"
                f"<td style='{td_style}'>{_esc(r['status'])}</td>"
                f"</tr>"
            )
        html_parts.append("</table>")
    else:
        html_parts.append("<p style='font-size:12px;color:#6b7280;'>Koi pending Bald Candle watchlist stock nahi hai.</p>")

    # Closed Trades Table
    if closed:
        html_parts.append(f"<h3 style='margin:12px 0 6px;'>Closed Trades Today ({len(closed)})</h3>")
        html_parts.append(
            f"<table style='border-collapse:collapse;width:100%;margin-bottom:14px;'>"
            f"<tr><th style='{th_style}'>Stock</th><th style='{th_style}'>Dir</th><th style='{th_style}'>Entry</th>"
            f"<th style='{th_style}'>SL</th><th style='{th_style}'>Exit</th><th style='{th_style}'>Status</th><th style='{th_style}'>PnL Pts</th></tr>"
        )
        for r in closed:
            st_bg = "#69f0ae" if r["exit_reason"] == "T3 HIT" else ("#ff8a80" if r["exit_reason"] == "SL HIT" else "#fed7aa")
            html_parts.append(
                f"<tr>"
                f"<td style='{td_style}'><b>{_esc(r['symbol'])}</b></td>"
                f"<td style='{td_style}'>{_esc(r['direction'])}</td>"
                f"<td style='{td_style}'>{r['entry']} ({_esc(r['entry_time'])})</td>"
                f"<td style='{td_style}'>{r['sl']}</td>"
                f"<td style='{td_style}'>{r['exit_price']}</td>"
                f"<td style='{td_style};background:{st_bg};color:#000000;'><b>{_esc(r['status'])}</b></td>"
                f"<td style='{td_style}'><b>{r['pnl_pts']:+.2f}</b></td>"
                f"</tr>"
            )
        html_parts.append("</table>")

    html_parts.append(
        "<p style='font-size:11px;color:#6b7280;margin-top:10px;'>"
        "Note: Yahoo Finance (.NS) 5m data delayed ya incomplete ho sakta hai. "
        "Orders lene se pehle broker chart par levels verify karein. Full CSV attached hai.</p></div>"
    )
    return subject, plain_body, "".join(html_parts)


def send_email(subject: str, plain_body: str, html_body: str, csv_bytes: bytes, csv_filename: str) -> None:
    sender = os.getenv("SENDER_EMAIL", "").strip()
    app_password = os.getenv("EMAIL_APP_PASSWORD", "").strip()
    receiver_raw = os.getenv("RECEIVER_EMAIL", "").strip()

    if not sender or not app_password or not receiver_raw:
        print(plain_body)
        raise RuntimeError(
            "Missing email secrets! Set SENDER_EMAIL, EMAIL_APP_PASSWORD, and RECEIVER_EMAIL (or use DRY_RUN=true)."
        )

    receivers = [e.strip() for e in receiver_raw.split(",") if e.strip()]

    msg = MIMEMultipart("mixed")
    msg["From"] = sender
    msg["To"] = ", ".join(receivers)
    msg["Subject"] = subject

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(plain_body, "plain", "utf-8"))
    alt.attach(MIMEText(html_body, "html", "utf-8"))
    msg.attach(alt)

    part = MIMEBase("text", "csv")
    part.set_payload(csv_bytes)
    encoders.encode_base64(part)
    part.add_header("Content-Disposition", f'attachment; filename="{csv_filename}"')
    msg.attach(part)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as server:
        server.login(sender, app_password)
        server.sendmail(sender, receivers, msg.as_string())

    print(f"[INFO] Email sent successfully to {receivers}: {subject}")


def main() -> None:
    now_ist = datetime.now(IST)
    print(
        f"[INFO] Starting ORB Bald Candle scan at {now_ist.strftime('%Y-%m-%d %H:%M:%S IST')} "
        f"(FORCE_RUN={FORCE_RUN}, DRY_RUN={DRY_RUN})"
    )
    write_github_output("state_updated", "false")

    # Skip weekends & out-of-market hours unless FORCE_RUN=true
    if not FORCE_RUN:
        if now_ist.weekday() >= 5:
            print("[INFO] Weekend detected. Exiting.")
            return
        if not (dtime(9, 30) <= now_ist.time() <= dtime(15, 35)):
            print("[INFO] Outside IST scan window (09:30-15:35). Exiting.")
            return

    symbols, source_label = load_fno_symbols()
    all_data = download_all_5m(symbols)
    if not all_data:
        print("[WARN] No market data returned.")
        return

    # Choose target trading date
    if FORCE_RUN:
        target_date = max(df.index[-1].date() for df in all_data.values())
    else:
        target_date = now_ist.date()
        has_today = any((df.index.date == target_date).any() for df in all_data.values())
        if not has_today:
            print(f"[INFO] No bars found for {target_date} (likely market holiday). Exiting.")
            return

    print(f"[INFO] Evaluating trading date: {target_date}")

    results: list[dict[str, Any]] = []
    for sym, df in all_data.items():
        res = evaluate_symbol(sym, df, target_date, now_ist)
        if res is not None:
            results.append(res)

    # Sort: ACTIVE first, then WATCHING, then CLOSED
    stage_order = {"ACTIVE": 0, "WATCHING": 1, "CLOSED": 2}
    results.sort(key=lambda r: (stage_order.get(r["stage"], 9), r["symbol"]))
    print(f"[INFO] Bald Candle setups found: {len(results)}")

    target_date_str = target_date.isoformat()
    state = load_state(target_date_str)
    seen_set = set(state.get("seen_events", []))
    new_events = detect_new_events(results, seen_set)
    new_event_msgs = [msg for _, msg in new_events]

    should_send = FORCE_RUN or DRY_RUN or (SEND_MODE == "always") or bool(new_events)
    if not should_send:
        print("[INFO] No new setups/events since last email. Skipping email.")
        return

    subject, plain_body, html_body = build_email_content(
        target_date=target_date,
        now_ist=now_ist,
        source_label=source_label,
        scanned_count=len(all_data),
        results=results,
        new_event_msgs=new_event_msgs,
    )
    csv_bytes = build_csv(results)
    csv_name = f"orb_bald_{target_date_str}.csv"

    if DRY_RUN:
        html_name = f"orb_report_{target_date_str}.html"
        Path(csv_name).write_bytes(csv_bytes)
        Path(html_name).write_text(html_body, encoding="utf-8")
        print(plain_body)
        print(f"[INFO] DRY_RUN complete. Saved {csv_name} and {html_name}.")
        return

    send_email(subject, plain_body, html_body, csv_bytes, csv_name)

    # Don't pollute daily dedup state during manual holiday/after-hours test runs
    if not FORCE_RUN and new_events:
        for ek, _ in new_events:
            seen_set.add(ek)
        state["seen_events"] = sorted(seen_set)
        save_state(state)
        write_github_output("state_updated", "true")


if __name__ == "__main__":
    main()
