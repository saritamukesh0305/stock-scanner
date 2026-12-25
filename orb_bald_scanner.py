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

# ── Strategy & Live Runtime Config (override via GitHub Workflow env vars) ───
IST = ZoneInfo("Asia/Kolkata")

BALD_TOL = float(os.getenv("BALD_TOL", "2.0"))            # Fixed 2.0 pts tolerance
SL_BUFFER = float(os.getenv("SL_BUFFER", "2.0"))          # Fixed 2.0 pts SL buffer
T1_RR = float(os.getenv("T1_RR", "1.0"))
T2_RR = float(os.getenv("T2_RR", "2.0"))
T3_RR = float(os.getenv("T3_RR", "3.0"))
ALLOW_BOTH_DIRS = os.getenv("ALLOW_BOTH_DIRS", "false").lower() == "true"
ONE_TRADE_PER_DAY = os.getenv("ONE_TRADE_PER_DAY", "true").lower() == "true"

DRY_RUN = os.getenv("DRY_RUN", "false").lower() == "true"

BATCH_SIZE = int(os.getenv("BATCH_SIZE", "50"))
BATCH_SLEEP_SEC = float(os.getenv("BATCH_SLEEP_SEC", "1.5"))

SYMBOLS_FILE = Path("fno_symbols.txt")
STATE_FILE = Path("state.json")

# Strictly Same-Day Live Market Timings (IST)
ORB_START = dtime(9, 15)      # 09:15, 09:20, 09:25 bars = First 15 Min Candle (closes 09:30)
ORB_END = dtime(9, 30)
ENTRY_START = dtime(9, 30)    # First breakout bar is 09:30-09:35 (confirms at 09:35)
ENTRY_END = dtime(14, 0)      # Last evaluated bar starts 13:55 (closes at 14:00)

SCAN_START = dtime(9, 35)     # Scanner starts at 09:35 IST
SCAN_END = dtime(14, 5)       # 5-min grace so 14:00 run isn't skipped if GitHub lags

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
    return FALLBACK_FNO_SYMBOLS, "Fallback starter list"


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


def download_today_5m(symbols: list[str]) -> dict[str, pd.DataFrame]:
    result: dict[str, pd.DataFrame] = {}
    yf_symbols = [f"{s}.NS" for s in symbols]
    sym_map = {f"{s}.NS": s for s in symbols}

    for i in range(0, len(yf_symbols), BATCH_SIZE):
        chunk = yf_symbols[i : i + BATCH_SIZE]
        try:
            raw = yf.download(
                tickers=chunk,
                period="1d",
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


def evaluate_entry(
    sym: str, df: pd.DataFrame, today_date: Any, now_ist: datetime
) -> dict[str, Any] | None:
    """Returns dict ONLY when a confirmed 5-min close ENTRY happened today (09:30-14:00 IST)."""
    day_df = df[df.index.date == today_date]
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

    # Evaluate ONLY 09:30-09:35 up to 13:55-14:00 closed candles
    post_df = closed_df[(closed_df.index.time >= ENTRY_START) & (closed_df.index.time < ENTRY_END)]
    if post_df.empty:
        return None

    latest_pool = closed_df[closed_df.index.time < ENTRY_END]
    ltp = round(float(latest_pool["Close"].iloc[-1]), 2)

    pos_dir = 0
    trade_dir = ""
    trade_taken = False
    entry_price = sl = t1 = t2 = t3 = None
    entry_time = ""
    t1_hit = t2_hit = False
    status = "OPEN"

    for ts, row in post_df.iterrows():
        b_high = round(float(row["High"]), 2)
        b_low = round(float(row["Low"]), 2)
        b_close = round(float(row["Close"]), 2)
        bar_close_time = (ts + pd.Timedelta(minutes=5)).strftime("%H:%M")

        if pos_dir != 0:
            if pos_dir == 1:
                if not t1_hit and b_high >= t1:
                    t1_hit = True
                    status = f"T1 HIT ({bar_close_time})"
                if not t2_hit and b_high >= t2:
                    t2_hit = True
                    status = f"T2 HIT ({bar_close_time})"
                if b_high >= t3:
                    status = f"T3 HIT ({bar_close_time})"
                    pos_dir = 0
                elif b_close < sl:
                    status = f"SL HIT ({bar_close_time})"
                    pos_dir = 0
            else:
                if not t1_hit and b_low <= t1:
                    t1_hit = True
                    status = f"T1 HIT ({bar_close_time})"
                if not t2_hit and b_low <= t2:
                    t2_hit = True
                    status = f"T2 HIT ({bar_close_time})"
                if b_low <= t3:
                    status = f"T3 HIT ({bar_close_time})"
                    pos_dir = 0
                elif b_close > sl:
                    status = f"SL HIT ({bar_close_time})"
                    pos_dir = 0
            continue

        # Confirmed 5m close beyond ORB zone
        if not ONE_TRADE_PER_DAY or not trade_taken:
            if allow_long and b_close > orb_high:
                sl_cand = round(b_low - SL_BUFFER, 2)
                risk = b_close - sl_cand
                if risk > 0:
                    pos_dir = 1
                    trade_dir = "LONG"
                    trade_taken = True
                    entry_price = b_close
                    entry_time = bar_close_time  # Candle close time (e.g. 09:35 for 09:30-09:35 bar)
                    sl = sl_cand
                    t1 = round(b_close + risk * T1_RR, 2)
                    t2 = round(b_close + risk * T2_RR, 2)
                    t3 = round(b_close + risk * T3_RR, 2)
                    status = "OPEN"
            elif allow_short and b_close < orb_low:
                sl_cand = round(b_high + SL_BUFFER, 2)
                risk = sl_cand - b_close
                if risk > 0:
                    pos_dir = -1
                    trade_dir = "SHORT"
                    trade_taken = True
                    entry_price = b_close
                    entry_time = bar_close_time
                    sl = sl_cand
                    t1 = round(b_close - risk * T1_RR, 2)
                    t2 = round(b_close - risk * T2_RR, 2)
                    t3 = round(b_close - risk * T3_RR, 2)
                    status = "OPEN"

    # Skip stocks that have NOT given a confirmed entry yet
    if not trade_taken:
        return None

    wick_val = top_wick if bald_type == "BALD BULL" else bot_wick
    event_key = f"{sym}:ENTRY:{trade_dir}:{entry_time}"

    return {
        "event_key": event_key,
        "symbol": sym,
        "direction": trade_dir,
        "bald_type": bald_type,
        "entry": entry_price,
        "entry_time": entry_time,
        "sl": sl,
        "t1": t1,
        "t2": t2,
        "t3": t3,
        "orb_low": orb_low,
        "orb_high": orb_high,
        "wick": wick_val,
        "ltp": ltp,
        "status": status,
    }


def load_state(today_date_str: str) -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if data.get("date") == today_date_str:
                data.setdefault("seen_entries", [])
                return data
        except Exception:
            pass
    return {"date": today_date_str, "seen_entries": []}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def build_csv(new_entries: list[dict[str, Any]]) -> bytes:
    fieldnames = [
        "symbol", "direction", "bald_type", "entry_time",
        "entry", "sl", "t1", "t2", "t3",
        "orb_low", "orb_high", "wick", "ltp", "status",
    ]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for r in new_entries:
        writer.writerow({k: r.get(k, "") for k in fieldnames})
    return buf.getvalue().encode("utf-8-sig")


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val))


def build_compact_email(
    today_date: Any,
    now_ist: datetime,
    new_entries: list[dict[str, Any]],
) -> tuple[str, str, str]:
    count = len(new_entries)
    if count == 1:
        r0 = new_entries[0]
        subject = f"ORB ENTRY: {r0['symbol']} ({r0['direction']}) @ {r0['entry']} | {now_ist.strftime('%H:%M')} IST"
    else:
        names = ", ".join(r["symbol"] for r in new_entries[:3])
        extra = f" +{count - 3} more" if count > 3 else ""
        subject = f"ORB ENTRY ({count} New): {names}{extra} | {now_ist.strftime('%H:%M')} IST"

    # Plain-text fallback
    lines = [
        f"ORB Bald Candle - New Entries ({today_date.strftime('%d %b %Y')}, {now_ist.strftime('%H:%M')} IST)",
        f"Rules: Fixed {BALD_TOL} pts | SL Buffer {SL_BUFFER} pts | {fmt_rr(T1_RR)}/{fmt_rr(T2_RR)}/{fmt_rr(T3_RR)}",
        "",
    ]
    for r in new_entries:
        lines.append(
            f"{r['symbol']} ({r['direction']}) @ {r['entry']} ({r['entry_time']}) | "
            f"SL {r['sl']} | T1 {r['t1']} | T2 {r['t2']} | T3 {r['t3']} | "
            f"OR {r['orb_low']}-{r['orb_high']} | Status: {r['status']}"
        )
    plain_body = "\n".join(lines)

    # Compact HTML (ONLY newly triggered confirmed ENTRY setups)
    th_style = (
        "padding:6px 8px;border:1px solid #cbd5e1;background:#e2e8f0;"
        "color:#000000;font-weight:bold;text-align:left;font-size:12px;white-space:nowrap;"
    )
    td_style = (
        "padding:6px 8px;border:1px solid #cbd5e1;color:#111827;"
        "font-size:12px;white-space:nowrap;"
    )

    rows_html = []
    for r in new_entries:
        dir_bg = "#ccfbf1" if r["direction"] == "LONG" else "#fee2e2"
        rows_html.append(
            f"<tr>"
            f"<td style='{td_style}'><b>{_esc(r['symbol'])}</b></td>"
            f"<td style='{td_style};background:{dir_bg};color:#000000;'><b>{_esc(r['direction'])}</b></td>"
            f"<td style='{td_style};background:#90caf9;color:#000000;'><b>{r['entry']}</b> ({_esc(r['entry_time'])})</td>"
            f"<td style='{td_style};background:#ffcdd2;color:#000000;'><b>{r['sl']}</b></td>"
            f"<td style='{td_style};background:#c8e6c9;color:#000000;'><b>{r['t1']}</b></td>"
            f"<td style='{td_style};background:#a5d6a7;color:#000000;'><b>{r['t2']}</b></td>"
            f"<td style='{td_style};background:#81c784;color:#000000;'><b>{r['t3']}</b></td>"
            f"<td style='{td_style}'>{r['orb_low']}–{r['orb_high']}</td>"
            f"<td style='{td_style}'>{r['wick']} pts</td>"
            f"<td style='{td_style}'><b>{_esc(r['status'])}</b></td>"
            f"</tr>"
        )

    html_body = (
        "<div style='font-family:Arial,sans-serif;color:#111827;max-width:920px;'>"
        f"<h3 style='margin:0 0 4px;'>ORB Bald Candle — {count} New Confirmed {'Entry' if count == 1 else 'Entries'} ({_esc(now_ist.strftime('%H:%M'))} IST)</h3>"
        f"<p style='margin:0 0 10px;font-size:12px;color:#374151;'>{_esc(today_date.strftime('%a, %d %b %Y'))} | Tol: <b>{BALD_TOL} pts</b> | SL Buf: <b>{SL_BUFFER} pts</b> | Targets: <b>{fmt_rr(T1_RR)} / {fmt_rr(T2_RR)} / {fmt_rr(T3_RR)}</b></p>"
        "<table style='border-collapse:collapse;width:100%;'>"
        f"<tr>"
        f"<th style='{th_style}'>Stock</th>"
        f"<th style='{th_style}'>Dir</th>"
        f"<th style='{th_style}'>ENTRY</th>"
        f"<th style='{th_style}'>SL</th>"
        f"<th style='{th_style}'>T1 ({fmt_rr(T1_RR)})</th>"
        f"<th style='{th_style}'>T2 ({fmt_rr(T2_RR)})</th>"
        f"<th style='{th_style}'>T3 ({fmt_rr(T3_RR)})</th>"
        f"<th style='{th_style}'>15m Zone</th>"
        f"<th style='{th_style}'>Wick</th>"
        f"<th style='{th_style}'>Status</th>"
        f"</tr>"
        + "".join(rows_html)
        + "</table>"
        "<p style='font-size:11px;color:#6b7280;margin:8px 0 0;'>"
        "Sirf is scan me trigger hue naye confirmed 5-min close entries dikhaye gaye hain. "
        "Order lene se pehle broker chart par levels confirm karein.</p></div>"
    )
    return subject, plain_body, html_body


def send_email(subject: str, plain_body: str, html_body: str, csv_bytes: bytes, csv_filename: str) -> None:
    sender = os.getenv("SENDER_EMAIL", "").strip()
    app_password = os.getenv("EMAIL_APP_PASSWORD", "").strip()
    receiver_raw = os.getenv("RECEIVER_EMAIL", "").strip()

    if not sender or not app_password or not receiver_raw:
        print(plain_body)
        raise RuntimeError(
            "Missing email secrets! Set SENDER_EMAIL, EMAIL_APP_PASSWORD, and RECEIVER_EMAIL."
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

    print(f"[INFO] Compact email sent to {receivers}: {subject}")


def main() -> None:
    now_ist = datetime.now(IST)
    today_date = now_ist.date()
    print(
        f"[INFO] Live ORB Entry-Only check at {now_ist.strftime('%Y-%m-%d %H:%M:%S IST')} "
        f"(09:35-14:00 IST | Fixed {BALD_TOL} pts)"
    )
    write_github_output("state_updated", "false")

    # Strict Weekday + Live Window Guard (NO previous-day fallback)
    if now_ist.weekday() >= 5:
        print("[INFO] Weekend detected. Exiting without email.")
        return
    if not (SCAN_START <= now_ist.time() <= SCAN_END):
        print("[INFO] Outside live window (09:35-14:00 IST). Exiting without email.")
        return

    symbols, source_label = load_fno_symbols()
    all_data = download_today_5m(symbols)
    if not all_data:
        print("[INFO] Abhi koi market data nahi mila. Exiting.")
        return

    has_today = any((df.index.date == today_date).any() for df in all_data.values())
    if not has_today:
        print(f"[INFO] Aaj ({today_date}) ka koi live bar nahi mila (holiday ya delay). Exiting.")
        return

    today_str = today_date.isoformat()
    state = load_state(today_str)
    seen_entries = set(state.get("seen_entries", []))

    new_entries: list[dict[str, Any]] = []
    for sym, df in all_data.items():
        res = evaluate_entry(sym, df, today_date, now_ist)
        if res is not None and res["event_key"] not in seen_entries:
            new_entries.append(res)

    if not new_entries:
        print(f"[INFO] No new confirmed entries found (Source: {source_label}). Skipping email.")
        return

    new_entries.sort(key=lambda r: (r["entry_time"], r["symbol"]))
    print(f"[INFO] New confirmed entries found: {len(new_entries)}")

    subject, plain_body, html_body = build_compact_email(today_date, now_ist, new_entries)
    csv_bytes = build_csv(new_entries)
    csv_name = f"orb_entries_{today_str}_{now_ist.strftime('%H%M')}.csv"

    if DRY_RUN:
        html_name = f"orb_entries_{today_str}_{now_ist.strftime('%H%M')}.html"
        Path(csv_name).write_bytes(csv_bytes)
        Path(html_name).write_text(html_body, encoding="utf-8")
        print(plain_body)
        print(f"[INFO] DRY_RUN complete. Saved {csv_name} and {html_name}.")
        return

    send_email(subject, plain_body, html_body, csv_bytes, csv_name)

    for r in new_entries:
        seen_entries.add(r["event_key"])
    state["seen_entries"] = sorted(seen_entries)
    save_state(state)
    write_github_output("state_updated", "true")


if __name__ == "__main__":
    main()
