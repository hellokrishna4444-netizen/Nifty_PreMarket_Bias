import os
import json
import time
import zipfile
import io
from datetime import datetime, timedelta, timezone
import requests
import pandas as pd
import numpy as np
import yfinance as yf
import pyotp
import gspread
from google.oauth2.service_account import Credentials
from SmartApi import SmartConnect
import xml.etree.ElementTree as ET

# ==========================================
# 1. TIMEZONE & RUN MODE DETECTION (IST)
# ==========================================
IST = timezone(timedelta(hours=5, minutes=30))
now_ist = datetime.now(IST)
today_str = now_ist.strftime("%Y-%m-%d")
time_str = now_ist.strftime("%H:%M IST")

# Manual override via GitHub workflow input, else auto-detect by IST hour
forced_mode = os.environ.get("RUN_MODE", "").strip().upper()
if forced_mode in ["EVENING", "MORNING"]:
    RUN_MODE = forced_mode
else:
    RUN_MODE = "EVENING" if now_ist.hour >= 15 else "MORNING"

print(f"[{today_str} {time_str}] Running Nifty Bias Engine in {RUN_MODE} mode...")

# ==========================================
# 2. GOOGLE SHEETS CONNECTION
# ==========================================
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]
creds_dict = json.loads(os.environ["GCP_SERVICE_ACCOUNT_JSON"])
creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
gc = gspread.authorize(creds)

SHEET_NAME = os.environ.get("GOOGLE_SHEET_NAME", "Nifty_PreMarket_Bias")
TAB_NAME = "Daily_Data"
sh = gc.open(SHEET_NAME)
try:
    ws = sh.worksheet(TAB_NAME)
except gspread.WorksheetNotFound:
    ws = sh.add_worksheet(title=TAB_NAME, rows=1000, cols=22)

HEADERS = [
    "Date",
    "Last Run Mode & Time",
    "Prev Nifty Close (Pts & %)",
    "PDH / PDL / Equilibrium (50%)",
    "India VIX & % Change",
    "FII/DII Cash Net (Cr)",
    "FII F&O Long-Short % & Bias",
    "US Markets (Dow / S&P / Nasdaq %)",
    "Indian ADRs (INFY / HDB / IBN %)",
    "DXY & US 10Y Yield",
    "Crude Oil (WTI/Brent) & USD/INR",
    "GIFT Nifty & Implied Gap",
    "9:08 Pre-Open Nifty (Pts & %)",
    "Heavyweights Pre-Open (REL/HDFC/ICICI/INFY)",
    "Curr Wk Expiry (Max Call/Put OI & Vol)",
    "Curr Wk PCR & Max Pain",
    "Next Wk Expiry (Max Call/Put OI & Vol)",
    "3rd Wk Expiry (Max Call/Put OI & Vol)",
    "Monthly Expiry (Max Call/Put OI & Vol)",
    "Nifty Stock Results Today",
    "Key NSE Impact News",
    "Final Automated Bias Score"
]

existing_headers = ws.row_values(1)
if existing_headers != HEADERS:
    ws.update("A1:V1", [HEADERS])

# ==========================================
# 3. ANGEL ONE SMARTAPI LOGIN & QUOTES
# ==========================================
def init_smartapi():
    api_key = os.environ["ANGEL_API_KEY"]
    client_id = os.environ["ANGEL_CLIENT_ID"]
    mpin = os.environ["ANGEL_MPIN"]
    totp_secret = os.environ["ANGEL_TOTP_SECRET"]

    smart_api = SmartConnect(api_key=api_key)
    totp = pyotp.TOTP(totp_secret).now()
    session = smart_api.generateSession(client_id, mpin, totp)
    if not session.get("status"):
        raise RuntimeError(f"SmartAPI Login Failed: {session}")
    return smart_api

smart_api = init_smartapi()

# Master Scrip Lookup for Nifty 50, India VIX & Heavyweights
# Tokens: NIFTY 50 = 99926000 (NSE), INDIA VIX = 99926017 (NSE)
HEAVYWEIGHT_TOKENS = {
    "RELIANCE": "2885",
    "HDFCBANK": "1333",
    "ICICIBANK": "4963",
    "INFY": "1594",
    "TCS": "11536"
}

def fetch_angel_quotes():
    try:
        tokens = ["99926000", "99926017"] + list(HEAVYWEIGHT_TOKENS.values())
        resp = smart_api.getMarketData("FULL", {"NSE": tokens})
        fetched = resp.get("data", {}).get("fetched", [])
        quote_map = {str(item["symbolToken"]): item for item in fetched}
        return quote_map
    except Exception as e:
        print(f"Angel Quote Error: {e}")
        return {}

quotes = fetch_angel_quotes()

# ==========================================
# 4. DATA FETCHING MODULES
# ==========================================
def get_yf_change(ticker):
    try:
        df = yf.Ticker(ticker).history(period="5d")
        if len(df) >= 2:
            prev = df["Close"].iloc[-2]
            curr = df["Close"].iloc[-1]
            pct = ((curr - prev) / prev) * 100
            return round(curr, 2), round(pct, 2)
        elif len(df) == 1:
            return round(df["Close"].iloc[-1], 2), 0.0
    except Exception as e:
        print(f"YF error {ticker}: {e}")
    return None, 0.0

def get_nifty_and_vix_summary():
    nifty_q = quotes.get("99926000", {})
    vix_q = quotes.get("99926017", {})

    if nifty_q:
        ltp = float(nifty_q.get("ltp", 0))
        prev_close = float(nifty_q.get("close", ltp))
        high = float(nifty_q.get("high", ltp))
        low = float(nifty_q.get("low", ltp))
        pts = round(ltp - prev_close, 2)
        pct = round((pts / prev_close) * 100, 2) if prev_close else 0.0
        eq = round((high + low) / 2, 2)
    else:
        ltp, pct = get_yf_change("^NSEI")
        pts = 0.0
        high = low = eq = ltp

    if vix_q:
        vix_ltp = float(vix_q.get("ltp", 0))
        vix_prev = float(vix_q.get("close", vix_ltp))
        vix_pct = round(((vix_ltp - vix_prev) / vix_prev) * 100, 2) if vix_prev else 0.0
    else:
        vix_ltp, vix_pct = get_yf_change("^INDIAVIX")

    close_str = f"{ltp} ({pts:+.2f} / {pct:+.2f}%)"
    pdh_pdl_str = f"H:{high} | L:{low} | EQ:{eq}"
    vix_str = f"{vix_ltp} ({vix_pct:+.2f}%)"
    return ltp, close_str, pdh_pdl_str, vix_str, vix_pct

def get_nse_session():
    s = requests.Session()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.nseindia.com/"
    }
    s.headers.update(headers)
    try:
        s.get("https://www.nseindia.com", timeout=10)
        time.sleep(1)
    except Exception:
        pass
    return s

nse_session = get_nse_session()

def get_fii_dii_data():
    cash_str = "N/A"
    fno_str = "N/A"
    fii_bias_score = 0

    # 1. FII/DII Cash Market
    try:
        r = nse_session.get("https://www.nseindia.com/api/fiidiiTradeReact", timeout=10)
        if r.status_code == 200:
            data = r.json()
            fii_net = next((x["netValue"] for x in data if "FII" in x.get("category", "")), "0")
            dii_net = next((x["netValue"] for x in data if "DII" in x.get("category", "")), "0")
            cash_str = f"FII: {fii_net} Cr | DII: {dii_net} Cr"
    except Exception as e:
        print(f"FII Cash Error: {e}")

    # 2. FII Participant-wise OI (Index Futures Long/Short)
    try:
        for delta in range(0, 4):
            dt = (now_ist - timedelta(days=delta)).strftime("%d%m%Y")
            url = f"https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_{dt}.csv"
            resp = nse_session.get(url, timeout=10)
            if resp.status_code == 200 and "Client Type" in resp.text:
                lines = resp.text.splitlines()
                header_idx = next(i for i, line in enumerate(lines) if "Client Type" in line)
                df = pd.read_csv(io.StringIO("\n".join(lines[header_idx:])))
                df.columns = [c.strip() for c in df.columns]
                fii_row = df[df["Client Type"].str.contains("FII", na=False)].iloc[0]
                idx_long = float(fii_row["Future Index Long"])
                idx_short = float(fii_row["Future Index Short"])
                total = idx_long + idx_short
                long_pct = round((idx_long / total) * 100, 1) if total else 50.0
                short_pct = round(100 - long_pct, 1)
                if long_pct >= 55:
                    bias = "BULLISH"
                    fii_bias_score = 1
                elif long_pct <= 45:
                    bias = "BEARISH"
                    fii_bias_score = -1
                else:
                    bias = "NEUTRAL"
                fno_str = f"Long: {long_pct}% | Short: {short_pct}% ({bias})"
                break
    except Exception as e:
        print(f"FII F&O Error: {e}")

    return cash_str, fno_str, fii_bias_score

def get_option_chain_4_expiries():
    empty_res = ("N/A", "N/A", "N/A", "N/A", "N/A", 0)
    try:
        r = nse_session.get("https://www.nseindia.com/api/option-chain-indices?symbol=NIFTY", timeout=12)
        if r.status_code != 200:
            return empty_res
        payload = r.json()
        records = payload.get("records", {})
        expiries = records.get("expiryDates", [])[:4]
        all_data = records.get("data", [])

        expiry_summaries = []
        curr_pcr_pain = "N/A"
        pcr_score = 0

        for idx, exp in enumerate(expiries):
            rows = [d for d in all_data if d.get("expiryDate") == exp]
            if not rows:
                expiry_summaries.append(f"{exp}: No Data")
                continue

            max_ce_oi, max_ce_strike = 0, 0
            max_pe_oi, max_pe_strike = 0, 0
            max_ce_vol, max_ce_vol_strike = 0, 0
            max_pe_vol, max_pe_vol_strike = 0, 0
            tot_ce_oi, tot_pe_oi = 0, 0

            strikes_data = []
            for row in rows:
                strike = row.get("strikePrice", 0)
                ce = row.get("CE", {})
                pe = row.get("PE", {})

                ce_oi = ce.get("openInterest", 0)
                pe_oi = pe.get("openInterest", 0)
                ce_vol = ce.get("totalTradedVolume", 0)
                pe_vol = pe.get("totalTradedVolume", 0)

                tot_ce_oi += ce_oi
                tot_pe_oi += pe_oi
                strikes_data.append((strike, ce_oi, pe_oi))

                if ce_oi > max_ce_oi:
                    max_ce_oi, max_ce_strike = ce_oi, strike
                if pe_oi > max_pe_oi:
                    max_pe_oi, max_pe_strike = pe_oi, strike
                if ce_vol > max_ce_vol:
                    max_ce_vol, max_ce_vol_strike = ce_vol, strike
                if pe_vol > max_pe_vol:
                    max_pe_vol, max_pe_vol_strike = pe_vol, strike

            summary = (
                f"[{exp}] Res(CE OI): {max_ce_strike} ({max_ce_oi:,}) | "
                f"Sup(PE OI): {max_pe_strike} ({max_pe_oi:,}) | "
                f"MaxVol CE:{max_ce_vol_strike} PE:{max_pe_vol_strike}"
            )
            expiry_summaries.append(summary)

            # Calculate PCR & Max Pain for Current Weekly Expiry
            if idx == 0:
                pcr = round(tot_pe_oi / tot_ce_oi, 2) if tot_ce_oi else 0
                min_pain = float("inf")
                max_pain_strike = 0
                for test_s, _, _ in strikes_data:
                    pain = 0
                    for s, c_oi, p_oi in strikes_data:
                        if test_s > s:
                            pain += (test_s - s) * c_oi
                        elif test_s < s:
                            pain += (s - test_s) * p_oi
                    if pain < min_pain:
                        min_pain = pain
                        max_pain_strike = test_s

                if pcr >= 1.15:
                    pcr_score = 1
                elif pcr <= 0.80:
                    pcr_score = -1
                curr_pcr_pain = f"PCR: {pcr} | Max Pain: {max_pain_strike}"

        while len(expiry_summaries) < 4:
            expiry_summaries.append("N/A")

        return (
            expiry_summaries[0],
            curr_pcr_pain,
            expiry_summaries[1],
            expiry_summaries[2],
            expiry_summaries[3],
            pcr_score
        )
    except Exception as e:
        print(f"Option Chain Error: {e}")
        return empty_res

def get_global_and_preopen(prev_nifty_close):
    # US Markets
    _, dow_pct = get_yf_change("^DJI")
    _, sp_pct = get_yf_change("^GSPC")
    _, nas_pct = get_yf_change("^IXIC")
    us_str = f"Dow: {dow_pct:+.2f}% | S&P: {sp_pct:+.2f}% | Nasdaq: {nas_pct:+.2f}%"
    us_score = 1 if (dow_pct + sp_pct + nas_pct) > 0.5 else (-1 if (dow_pct + sp_pct + nas_pct) < -0.5 else 0)

    # Indian ADRs
    _, infy_adr = get_yf_change("INFY")
    _, hdb_adr = get_yf_change("HDB")
    _, ibn_adr = get_yf_change("IBN")
    adr_str = f"INFY: {infy_adr:+.2f}% | HDB: {hdb_adr:+.2f}% | IBN: {ibn_adr:+.2f}%"

    # DXY & US 10Y Yield
    dxy_val, dxy_pct = get_yf_change("DX-Y.NYB")
    us10y_val, us10y_pct = get_yf_change("^TNX")
    dxy_str = f"DXY: {dxy_val} ({dxy_pct:+.2f}%) | US10Y: {us10y_val}% ({us10y_pct:+.2f}%)"

    # Crude Oil & USD/INR
    wti_val, wti_pct = get_yf_change("CL=F")
    brent_val, brent_pct = get_yf_change("BZ=F")
    usdinr_val, usdinr_pct = get_yf_change("INR=X")
    comm_str = f"WTI: ${wti_val} ({wti_pct:+.2f}%) | Brent: ${brent_val} ({brent_pct:+.2f}%) | USDINR: {usdinr_val} ({usdinr_pct:+.2f}%)"

    # 9:08 Pre-Open Nifty & Heavyweights via Angel One
    nifty_q = quotes.get("99926000", {})
    if nifty_q:
        open_ltp = float(nifty_q.get("ltp", prev_nifty_close))
        base_close = float(nifty_q.get("close", prev_nifty_close))
        gap_pts = round(open_ltp - base_close, 2)
        gap_pct = round((gap_pts / base_close) * 100, 2) if base_close else 0.0
        preopen_str = f"{open_ltp} (Gap: {gap_pts:+.2f} / {gap_pct:+.2f}%)"
        gift_str = f"Est. Open: {open_ltp} ({gap_pts:+.2f} pts)"
        gap_score = 1 if gap_pct >= 0.25 else (-1 if gap_pct <= -0.25 else 0)
    else:
        preopen_str = "Pending / Market Closed"
        gift_str = "N/A"
        gap_score = 0

    hw_parts = []
    for sym, tok in HEAVYWEIGHT_TOKENS.items():
        q = quotes.get(tok, {})
        if q:
            ltp = float(q.get("ltp", 0))
            cls = float(q.get("close", ltp))
            chg = round(((ltp - cls) / cls) * 100, 2) if cls else 0.0
            hw_parts.append(f"{sym}:{chg:+.2f}%")
    hw_str = " | ".join(hw_parts) if hw_parts else "N/A"

    return us_str, adr_str, dxy_str, comm_str, gift_str, preopen_str, hw_str, us_score, gap_score

def get_results_and_news():
    results_str = "No major Nifty50 results"
    news_str = "No major alerts"

    # NSE Corporate Announcements / Board Meetings
    try:
        r = nse_session.get("https://www.nseindia.com/api/corporate-board-meetings?index=equities", timeout=10)
        if r.status_code == 200:
            items = r.json()
            today_nse = now_ist.strftime("%d-%b-%Y")
            matches = [
                f"{x.get('bm_symbol')} ({x.get('bm_purpose', '')[:25]})"
                for x in items
                if today_nse in x.get("bm_date", "") and "Financial Results" in x.get("bm_purpose", "")
            ]
            if matches:
                results_str = ", ".join(matches[:6])
    except Exception as e:
        print(f"Results Error: {e}")

    # Economic Times Markets RSS for Top NSE Headlines
    try:
        rss_url = "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"
        resp = requests.get(rss_url, timeout=10)
        if resp.status_code == 200:
            root = ET.fromstring(resp.content)
            titles = [item.find("title").text.strip() for item in root.findall(".//item")[:4] if item.find("title") is not None]
            if titles:
                news_str = " • ".join(titles)
    except Exception as e:
        print(f"News RSS Error: {e}")

    return results_str, news_str

# ==========================================
# 5. EXECUTE PIPELINE & UPDATE GOOGLE SHEET
# ==========================================
nifty_ltp, close_str, pdh_pdl_str, vix_str, vix_pct = get_nifty_and_vix_summary()
oc_curr, oc_pcr_pain, oc_next, oc_3rd, oc_month, pcr_score = get_option_chain_4_expiries()
results_str, news_str = get_results_and_news()

# Find if today's row already exists
date_col = ws.col_values(1)
if today_str in date_col:
    row_idx = date_col.index(today_str) + 1
    existing_row = ws.row_values(row_idx)
    while len(existing_row) < 22:
        existing_row.append("")
else:
    row_idx = len(date_col) + 1
    existing_row = [""] * 22
    existing_row[0] = today_str

existing_row[1] = f"{RUN_MODE} @ {time_str}"
existing_row[4] = vix_str
existing_row[14] = oc_curr
existing_row[15] = oc_pcr_pain
existing_row[16] = oc_next
existing_row[17] = oc_3rd
existing_row[18] = oc_month
existing_row[19] = results_str

if RUN_MODE == "EVENING":
    cash_str, fno_str, fii_score = get_fii_dii_data()
    existing_row[2] = close_str
    existing_row[3] = pdh_pdl_str
    existing_row[5] = cash_str
    existing_row[6] = fno_str
    total_score = fii_score + pcr_score
else:
    # MORNING MODE (9:09 AM) - Preserve Evening EOD & FII data, update Global + Pre-Open
    prev_close_val = nifty_ltp
    us_str, adr_str, dxy_str, comm_str, gift_str, preopen_str, hw_str, us_score, gap_score = get_global_and_preopen(prev_close_val)
    existing_row[7] = us_str
    existing_row[8] = adr_str
    existing_row[9] = dxy_str
    existing_row[10] = comm_str
    existing_row[11] = gift_str
    existing_row[12] = preopen_str
    existing_row[13] = hw_str
    existing_row[20] = news_str

    fii_text = existing_row[6]
    fii_score = 1 if "BULLISH" in fii_text else (-1 if "BEARISH" in fii_text else 0)
    total_score = fii_score + pcr_score + us_score + gap_score

if total_score >= 2:
    final_bias = f"STRONG BULLISH (Score: {total_score:+d})"
elif total_score == 1:
    final_bias = f"MILD BULLISH (Score: {total_score:+d})"
elif total_score <= -2:
    final_bias = f"STRONG BEARISH (Score: {total_score:+d})"
elif total_score == -1:
    final_bias = f"MILD BEARISH (Score: {total_score:+d})"
else:
    final_bias = f"SIDEWAYS / NEUTRAL (Score: 0)"

existing_row[21] = final_bias

ws.update(f"A{row_idx}:V{row_idx}", [existing_row])
print(f"Successfully updated Row {row_idx} for {today_str} ({RUN_MODE}) -> {final_bias}")
