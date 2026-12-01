import os
import json
import time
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
# 1. TIMEZONE, RUN MODE & TARGET TRADING DATE
# ==========================================
IST = timezone(timedelta(hours=5, minutes=30))
now_ist = datetime.now(IST)
time_str = now_ist.strftime("%H:%M IST")

forced_mode = os.environ.get("RUN_MODE", "").strip().upper()
if forced_mode in ["EVENING", "MORNING"]:
    RUN_MODE = forced_mode
else:
    RUN_MODE = "EVENING" if now_ist.hour >= 15 else "MORNING"

def get_target_trading_date(dt, mode):
    # Evening run prepares the row for the NEXT trading day (skipping Sat/Sun)
    if mode == "EVENING":
        next_dt = dt + timedelta(days=1)
        while next_dt.weekday() >= 5:  # 5 = Saturday, 6 = Sunday
            next_dt += timedelta(days=1)
        return next_dt.strftime("%Y-%m-%d")
    else:
        return dt.strftime("%Y-%m-%d")

target_date_str = get_target_trading_date(now_ist, RUN_MODE)
print(f"[{now_ist.strftime('%Y-%m-%d')} {time_str}] Mode: {RUN_MODE} | Target Row Date: {target_date_str}")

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
    "Trading Date",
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

HEAVYWEIGHT_TOKENS = {
    "RELIANCE": "2885",
    "HDFCBANK": "1333",
    "ICICIBANK": "4963",
    "INFY": "1594",
    "TCS": "11536"
}

def fetch_angel_nse_quotes():
    try:
        tokens = ["99926000", "99926017"] + list(HEAVYWEIGHT_TOKENS.values())
        resp = smart_api.getMarketData("FULL", {"NSE": tokens})
        fetched = resp.get("data", {}).get("fetched", [])
        return {str(item["symbolToken"]): item for item in fetched}
    except Exception as e:
        print(f"Angel NSE Quote Error: {e}")
        return {}

quotes = fetch_angel_nse_quotes()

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

def get_angel_option_chain_4_expiries(spot_price):
    """
    Fetches live NIFTY Option Chain across 4 expiries directly from Angel One SmartAPI
    (Zero dependency on NSE website scraping).
    """
    empty_res = ("N/A", "N/A", "N/A", "N/A", "N/A", 0)
    try:
        print("Downloading Angel One Scrip Master for NIFTY NFO tokens...")
        master_url = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
        r = requests.get(master_url, timeout=25)
        scrip_data = r.json()

        nifty_opts = [
            s for s in scrip_data
            if s.get("exch_seg") == "NFO"
            and s.get("name") == "NIFTY"
            and s.get("instrumenttype") == "OPTIDX"
        ]
        if not nifty_opts:
            print("No NIFTY OPTIDX instruments found in ScripMaster.")
            return empty_res

        # Parse and sort unique upcoming expiries
        expiry_map = {}
        today_date = now_ist.date()
        for item in nifty_opts:
            exp_str = item.get("expiry", "").strip()
            try:
                exp_dt = datetime.strptime(exp_str, "%d%b%Y").date()
                if exp_dt >= today_date:
                    expiry_map[exp_dt] = exp_str
            except ValueError:
                continue

        sorted_exp_dates = sorted(expiry_map.keys())
        if not sorted_exp_dates:
            return empty_res

        # Pick 1st (Current Wk), 2nd (Next Wk), 3rd (3rd Wk), and Monthly (last expiry of current month)
        curr_wk = sorted_exp_dates[0]
        next_wk = sorted_exp_dates[1] if len(sorted_exp_dates) > 1 else curr_wk
        third_wk = sorted_exp_dates[2] if len(sorted_exp_dates) > 2 else next_wk

        same_month_exps = [d for d in sorted_exp_dates if d.month == curr_wk.month and d.year == curr_wk.year]
        monthly_exp = same_month_exps[-1] if same_month_exps else sorted_exp_dates[-1]

        target_expiries = [
            expiry_map[curr_wk],
            expiry_map[next_wk],
            expiry_map[third_wk],
            expiry_map[monthly_exp]
        ]

        # Filter strikes within ±1500 points of spot price (covers all major OI & Volume strikes)
        atm = round(spot_price / 50) * 50
        min_strike = (atm - 1500) * 100  # Angel scrip master stores strike * 100
        max_strike = (atm + 1500) * 100

        selected_tokens = []
        token_meta = {}
        for item in nifty_opts:
            exp_s = item.get("expiry", "").strip()
            if exp_s in target_expiries:
                strike_raw = float(item.get("strike", 0))
                if min_strike <= strike_raw <= max_strike:
                    tok = str(item["token"])
                    sym = item["symbol"]
                    opt_type = "CE" if sym.endswith("CE") else ("PE" if sym.endswith("PE") else "")
                    if opt_type:
                        selected_tokens.append(tok)
                        token_meta[tok] = {
                            "expiry": exp_s,
                            "strike": int(strike_raw / 100),
                            "type": opt_type
                        }

        # Fetch live FULL market data in batches of 45 tokens (Angel API limit = 50 per call)
        live_nfo = {}
        for i in range(0, len(selected_tokens), 45):
            batch = selected_tokens[i:i + 45]
            resp = smart_api.getMarketData("FULL", {"NFO": batch})
            for row in resp.get("data", {}).get("fetched", []):
                live_nfo[str(row["symbolToken"])] = row
            time.sleep(0.35)  # Respect rate limits

        expiry_summaries = []
        curr_pcr_pain = "N/A"
        pcr_score = 0

        for idx, exp_s in enumerate(target_expiries):
            strike_book = {}
            for tok, meta in token_meta.items():
                if meta["expiry"] != exp_s:
                    continue
                q = live_nfo.get(tok, {})
                oi = int(q.get("opnInterest", 0))
                vol = int(q.get("tradeVolume", 0))
                st = meta["strike"]
                if st not in strike_book:
                    strike_book[st] = {"CE_OI": 0, "PE_OI": 0, "CE_VOL": 0, "PE_VOL": 0}
                if meta["type"] == "CE":
                    strike_book[st]["CE_OI"] = oi
                    strike_book[st]["CE_VOL"] = vol
                else:
                    strike_book[st]["PE_OI"] = oi
                    strike_book[st]["PE_VOL"] = vol

            if not strike_book:
                expiry_summaries.append(f"[{exp_s}] No Data")
                continue

            max_ce_oi, max_ce_st = 0, 0
            max_pe_oi, max_pe_st = 0, 0
            max_ce_vol, max_ce_vol_st = 0, 0
            max_pe_vol, max_pe_vol_st = 0, 0
            tot_ce_oi, tot_pe_oi = 0, 0

            for st, vals in strike_book.items():
                tot_ce_oi += vals["CE_OI"]
                tot_pe_oi += vals["PE_OI"]
                if vals["CE_OI"] > max_ce_oi:
                    max_ce_oi, max_ce_st = vals["CE_OI"], st
                if vals["PE_OI"] > max_pe_oi:
                    max_pe_oi, max_pe_st = vals["PE_OI"], st
                if vals["CE_VOL"] > max_ce_vol:
                    max_ce_vol, max_ce_vol_st = vals["CE_VOL"], st
                if vals["PE_VOL"] > max_pe_vol:
                    max_pe_vol, max_pe_vol_st = vals["PE_VOL"], st

            summary = (
                f"[{exp_s}] Res(CE OI): {max_ce_st} ({max_ce_oi:,}) | "
                f"Sup(PE OI): {max_pe_st} ({max_pe_oi:,}) | "
                f"MaxVol CE:{max_ce_vol_st} PE:{max_pe_vol_st}"
            )
            expiry_summaries.append(summary)

            if idx == 0:
                pcr = round(tot_pe_oi / tot_ce_oi, 2) if tot_ce_oi else 0
                min_pain = float("inf")
                max_pain_st = 0
                for test_s in strike_book.keys():
                    pain = 0
                    for s, vals in strike_book.items():
                        if test_s > s:
                            pain += (test_s - s) * vals["CE_OI"]
                        elif test_s < s:
                            pain += (s - test_s) * vals["PE_OI"]
                    if pain < min_pain:
                        min_pain = pain
                        max_pain_st = test_s

                if pcr >= 1.15:
                    pcr_score = 1
                elif pcr <= 0.80:
                    pcr_score = -1
                curr_pcr_pain = f"PCR: {pcr} | Max Pain: {max_pain_st}"

        return (
            expiry_summaries[0],
            curr_pcr_pain,
            expiry_summaries[1],
            expiry_summaries[2],
            expiry_summaries[3],
            pcr_score
        )
    except Exception as e:
        print(f"Angel Option Chain Error: {e}")
        return empty_res

def get_nse_session():
    s = requests.Session()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Referer": "https://www.nseindia.com/"
    }
    s.headers.update(headers)
    try:
        s.get("https://www.nseindia.com", timeout=10)
    except Exception:
        pass
    return s

nse_session = get_nse_session()

def get_fii_dii_data():
    cash_str = "N/A"
    fno_str = "N/A"
    fii_bias_score = 0

    try:
        r = nse_session.get("https://www.nseindia.com/api/fiidiiTradeReact", timeout=10)
        if r.status_code == 200:
            data = r.json()
            fii_net = next((x["netValue"] for x in data if "FII" in x.get("category", "")), "0")
            dii_net = next((x["netValue"] for x in data if "DII" in x.get("category", "")), "0")
            cash_str = f"FII: {fii_net} Cr | DII: {dii_net} Cr"
    except Exception as e:
        print(f"FII Cash Error: {e}")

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

def get_global_and_preopen(prev_nifty_close):
    _, dow_pct = get_yf_change("^DJI")
    _, sp_pct = get_yf_change("^GSPC")
    _, nas_pct = get_yf_change("^IXIC")
    us_str = f"Dow: {dow_pct:+.2f}% | S&P: {sp_pct:+.2f}% | Nasdaq: {nas_pct:+.2f}%"
    us_score = 1 if (dow_pct + sp_pct + nas_pct) > 0.5 else (-1 if (dow_pct + sp_pct + nas_pct) < -0.5 else 0)

    _, infy_adr = get_yf_change("INFY")
    _, hdb_adr = get_yf_change("HDB")
    _, ibn_adr = get_yf_change("IBN")
    adr_str = f"INFY: {infy_adr:+.2f}% | HDB: {hdb_adr:+.2f}% | IBN: {ibn_adr:+.2f}%"

    dxy_val, dxy_pct = get_yf_change("DX-Y.NYB")
    us10y_val, us10y_pct = get_yf_change("^TNX")
    dxy_str = f"DXY: {dxy_val} ({dxy_pct:+.2f}%) | US10Y: {us10y_val}% ({us10y_pct:+.2f}%)"

    wti_val, wti_pct = get_yf_change("CL=F")
    brent_val, brent_pct = get_yf_change("BZ=F")
    usdinr_val, usdinr_pct = get_yf_change("INR=X")
    comm_str = f"WTI: ${wti_val} ({wti_pct:+.2f}%) | Brent: ${brent_val} ({brent_pct:+.2f}%) | USDINR: {usdinr_val} ({usdinr_pct:+.2f}%)"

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
        preopen_str = "Pending"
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

    try:
        r = nse_session.get("https://www.nseindia.com/api/corporate-board-meetings?index=equities", timeout=10)
        if r.status_code == 200:
            items = r.json()
            target_nse_dt = datetime.strptime(target_date_str, "%Y-%m-%d").strftime("%d-%b-%Y")
            matches = [
                f"{x.get('bm_symbol')} ({x.get('bm_purpose', '')[:25]})"
                for x in items
                if target_nse_dt in x.get("bm_date", "") and "Financial Results" in x.get("bm_purpose", "")
            ]
            if matches:
                results_str = ", ".join(matches[:6])
    except Exception as e:
        print(f"Results Error: {e}")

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
oc_curr, oc_pcr_pain, oc_next, oc_3rd, oc_month, pcr_score = get_angel_option_chain_4_expiries(nifty_ltp)
results_str, news_str = get_results_and_news()

date_col = ws.col_values(1)
if target_date_str in date_col:
    row_idx = date_col.index(target_date_str) + 1
    existing_row = ws.row_values(row_idx)
    while len(existing_row) < 22:
        existing_row.append("")
else:
    row_idx = len(date_col) + 1
    existing_row = [""] * 22
    existing_row[0] = target_date_str

existing_row[1] = f"{RUN_MODE} @ {time_str}"
existing_row[4] = vix_str
existing_row[14] = oc_curr
existing_row[15] = oc_pcr_pain
existing_row[16] = oc_next
existing_row[17] = oc_3rd
existing_row[18] = oc_month
existing_row[19] = results_str
existing_row[20] = news_str

if RUN_MODE == "EVENING":
    cash_str, fno_str, fii_score = get_fii_dii_data()
    existing_row[2] = close_str
    existing_row[3] = pdh_pdl_str
    existing_row[5] = cash_str
    existing_row[6] = fno_str
    total_score = fii_score + pcr_score
else:
    prev_close_val = nifty_ltp
    us_str, adr_str, dxy_str, comm_str, gift_str, preopen_str, hw_str, us_score, gap_score = get_global_and_preopen(prev_close_val)
    existing_row[7] = us_str
    existing_row[8] = adr_str
    existing_row[9] = dxy_str
    existing_row[10] = comm_str
    existing_row[11] = gift_str
    existing_row[12] = preopen_str
    existing_row[13] = hw_str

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

# ==========================================
# 6. AUTO COLOR CODING (MILD RED / MILD GREEN)
# ==========================================
MILD_RED = {"red": 0.99, "green": 0.91, "blue": 0.90}
MILD_GREEN = {"red": 0.90, "green": 0.96, "blue": 0.92}
WHITE = {"red": 1.0, "green": 1.0, "blue": 1.0}

# Columns to auto-color based on sentiment/sign (0-indexed: C=2, E=4, F=5, G=6, H=7, I=8, J=9, K=10, L=11, M=12, N=13, V=21)
COLOR_COLS = [2, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 21]
requests_batch = []

for col_i in COLOR_COLS:
    val = str(existing_row[col_i])
    bg = WHITE
    if not val or val in ["N/A", "Pending"]:
        bg = WHITE
    elif col_i == 4:  # VIX: rising VIX (+) is bearish/caution (Red), falling VIX (-) is Green
        bg = MILD_RED if "(+" in val else (MILD_GREEN if "(-" in val else WHITE)
    elif col_i == 5:  # FII Cash: FII: - is Red, FII: + or positive number is Green
        bg = MILD_RED if "FII: -" in val else (MILD_GREEN if "FII:" in val else WHITE)
    elif "BEARISH" in val or "(-" in val or "Gap: -" in val or ":-" in val:
        bg = MILD_RED
    elif "BULLISH" in val or "(+" in val or "Gap: +" in val or ":+" in val:
        bg = MILD_GREEN

    requests_batch.append({
        "repeatCell": {
            "range": {
                "sheetId": ws.id,
                "startRowIndex": row_idx - 1,
                "endRowIndex": row_idx,
                "startColumnIndex": col_i,
                "endColumnIndex": col_i + 1
            },
            "cell": {
                "userEnteredFormat": {
                    "backgroundColor": bg
                }
            },
            "fields": "userEnteredFormat.backgroundColor"
        }
    })

if requests_batch:
    sh.batch_update({"requests": requests_batch})

print(f"Successfully updated Row {row_idx} for {target_date_str} ({RUN_MODE}) -> {final_bias}")
