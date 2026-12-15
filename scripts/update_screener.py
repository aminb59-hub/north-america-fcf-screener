"""
Automated Monthly North America FCF & Valuation Screener
Universe: S&P 500 + Nasdaq 100 + S&P/TSX 60 (deduplicated, USD-aligned)
Sources:
  - Constituents: Official Nasdaq API (Nasdaq-100) + Wikipedia (S&P 500, S&P/TSX 60)
  - Primary Financials, Live EV, FX & +1Y Revenue/EPS Consensus: Yahoo Finance (LSEG / S&P Global)
  - Independent Cross-Check (EV / TTM FCF for US stocks): Finnhub (via FINNHUB_API_KEY env var)
  - Mega-Cap +1Y EBITDA Consensus: Financial Modeling Prep (via FMP_API_KEY env var)

Outputs to `docs/` for automatic GitHub Pages publishing:
  - docs/index.html
  - docs/north_america_fcf_screener.csv
  - docs/data.json
"""

import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests
import yfinance as yf

ROOT_DIR = Path(__file__).resolve().parent.parent
DOCS_DIR = ROOT_DIR / "docs"
DOCS_DIR.mkdir(parents=True, exist_ok=True)

HTML_PATH = DOCS_DIR / "index.html"
CSV_PATH = DOCS_DIR / "north_america_fcf_screener.csv"
JSON_PATH = DOCS_DIR / "data.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    )
}
TRUE_DUAL_LISTED = {"SHOP", "TRI"}


def safe_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def fetch_sp500() -> Dict[str, Dict[str, str]]:
    r = requests.get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", headers=HEADERS, timeout=20)
    r.raise_for_status()
    df = pd.read_html(StringIO(r.text))[0]
    out = {}
    for _, row in df.iterrows():
        raw = str(row["Symbol"]).strip()
        if not raw or raw.lower() == "nan":
            continue
        out[raw.replace(".", "-")] = {
            "name": str(row.get("Security", "")).strip(),
            "sector": str(row.get("GICS Sector", "")).strip(),
        }
    return out


def fetch_nasdaq100() -> Dict[str, Dict[str, str]]:
    r = requests.get("https://api.nasdaq.com/api/quote/list-type/nasdaq100", headers=HEADERS, timeout=20)
    r.raise_for_status()
    rows = r.json().get("data", {}).get("data", {}).get("rows", [])
    out = {}
    for row in rows:
        raw = str(row.get("symbol", "")).strip()
        if not raw:
            continue
        out[raw.replace(".", "-")] = {
            "name": str(row.get("companyName", "")).strip(),
            "sector": str(row.get("sector", "")).strip(),
        }
    return out


def fetch_tsx60() -> Dict[str, Dict[str, str]]:
    r = requests.get("https://en.wikipedia.org/wiki/S%26P/TSX_60", headers=HEADERS, timeout=20)
    r.raise_for_status()
    tables = pd.read_html(StringIO(r.text))
    target = next((t for t in tables if "Symbol" in [str(c) for c in t.columns] and any(k in [str(c) for c in t.columns] for k in ("Company", "Name"))), None)
    if target is None:
        raise RuntimeError("Could not locate S&P/TSX 60 constituents table on Wikipedia")
    out = {}
    for _, row in target.iterrows():
        raw = str(row["Symbol"]).strip()
        if not raw or raw.lower() == "nan":
            continue
        base = raw.replace(".", "-")
        out[base + ".TO"] = {
            "base_symbol": base,
            "name": str(row.get("Company", row.get("Name", ""))).strip(),
            "sector": str(row.get("Sector", "")).strip(),
        }
    return out


def build_universe() -> List[Dict[str, Any]]:
    print("Fetching official index constituent lists...")
    sp500 = fetch_sp500()
    ndx100 = fetch_nasdaq100()
    tsx60 = fetch_tsx60()
    print(f"  S&P 500: {len(sp500)} | Nasdaq 100: {len(ndx100)} | S&P/TSX 60: {len(tsx60)}")

    universe: Dict[str, Dict[str, Any]] = {}
    for sym, meta in sp500.items():
        universe[sym] = {"ticker": sym, "name": meta["name"], "sector_hint": meta["sector"], "country": "USA", "indices": ["S&P 500"]}
    for sym, meta in ndx100.items():
        if sym in universe:
            universe[sym]["indices"].append("Nasdaq 100")
        else:
            universe[sym] = {"ticker": sym, "name": meta["name"], "sector_hint": meta["sector"], "country": "USA", "indices": ["Nasdaq 100"]}
    for sym, meta in tsx60.items():
        base = meta["base_symbol"]
        if base in TRUE_DUAL_LISTED and base in universe:
            universe[base]["indices"].append("TSX 60")
            universe[base]["country"] = "Canada"
        else:
            universe[sym] = {"ticker": sym, "name": meta["name"], "sector_hint": meta["sector"], "country": "Canada", "indices": ["TSX 60"]}
    print(f"  Total unique companies: {len(universe)}")
    return list(universe.values())


def fetch_fx_rates_to_usd() -> Dict[str, float]:
    rates = {"USD": 1.0}
    pairs = {"CAD": "CADUSD=X", "EUR": "EURUSD=X", "GBP": "GBPUSD=X", "CHF": "CHFUSD=X", "AUD": "AUDUSD=X", "CNY": "CNYUSD=X", "JPY": "JPYUSD=X"}
    for curr, sym in pairs.items():
        try:
            fi = yf.Ticker(sym).fast_info
            px = safe_float(fi.get("lastPrice")) or safe_float(fi.get("previousClose"))
            if px and px > 0:
                rates[curr] = px
        except Exception:
            pass
    rates.setdefault("CAD", 0.71)
    rates.setdefault("EUR", 1.08)
    rates.setdefault("GBP", 1.27)
    print(f"  Live FX: CAD->USD={rates['CAD']:.4f}, EUR->USD={rates['EUR']:.4f}")
    return rates


def extract_ttm_fcf(ticker: yf.Ticker, info: Dict[str, Any]) -> Tuple[Optional[float], str]:
    try:
        qcf = ticker.quarterly_cashflow
        if qcf is not None and not qcf.empty:
            if "Free Cash Flow" in qcf.index:
                s = qcf.loc["Free Cash Flow"].dropna()
                if len(s) >= 4:
                    return float(s.iloc[:4].sum()), "4Q GAAP TTM"
            ocf_k = next((k for k in ["Operating Cash Flow", "Cash Flow From Continuing Operating Activities"] if k in qcf.index), None)
            capex_k = next((k for k in ["Capital Expenditure", "Capital Expenditures"] if k in qcf.index), None)
            if ocf_k and capex_k:
                ocf, capex = qcf.loc[ocf_k].dropna(), qcf.loc[capex_k].dropna()
                common = ocf.index.intersection(capex.index)
                if len(common) >= 4:
                    return sum(float(ocf[c]) - abs(float(capex[c])) for c in common[:4]), "4Q OCF-CapEx"
    except Exception:
        pass
    fcf_info = safe_float(info.get("freeCashflow"))
    if fcf_info is not None:
        return fcf_info, "Yahoo Info"
    try:
        acf = ticker.cashflow
        if acf is not None and not acf.empty and "Free Cash Flow" in acf.index:
            s = acf.loc["Free Cash Flow"].dropna()
            if len(s) >= 1:
                return float(s.iloc[0]), "Annual GAAP"
    except Exception:
        pass
    return None, "N/A"


def fetch_single_yahoo(item: Dict[str, Any], fx_rates: Dict[str, float]) -> Dict[str, Any]:
    sym = item["ticker"]
    time.sleep(0.18)
    for attempt in range(4):
        try:
            t = yf.Ticker(sym)
            info = t.info or {}
            name = info.get("shortName") or info.get("longName") or item["name"] or sym
            sector = info.get("sector") or item["sector_hint"] or "Unknown"
            industry = info.get("industry") or ""
            country = "Canada" if (item["country"] == "Canada" or info.get("country") == "Canada") else "USA"

            trade_curr = (info.get("currency") or ("CAD" if sym.endswith(".TO") else "USD")).upper()
            fin_curr = (info.get("financialCurrency") or trade_curr).upper()
            trade_fx = fx_rates.get(trade_curr, 1.0)
            fin_fx = fx_rates.get(fin_curr, 1.0)

            price = safe_float(info.get("currentPrice") or info.get("regularMarketPrice") or info.get("previousClose"))
            mcap_raw = safe_float(info.get("marketCap"))
            ev_raw = safe_float(info.get("enterpriseValue"))

            mcap_usd = mcap_raw * trade_fx if mcap_raw is not None else None
            ev_usd = ev_raw * trade_fx if ev_raw is not None else None

            if (ev_usd is None or (mcap_usd and mcap_usd > 0 and ev_usd > 8.0 * mcap_usd)) and mcap_usd is not None:
                debt = safe_float(info.get("totalDebt")) or 0.0
                cash = safe_float(info.get("totalCash")) or 0.0
                ev_usd = mcap_usd + (debt - cash) * fin_fx

            ttm_fcf_raw, fcf_source = extract_ttm_fcf(t, info)
            ttm_fcf_usd = ttm_fcf_raw * fin_fx if ttm_fcf_raw is not None else None

            rev_g, eps_g = None, None
            try:
                re_df = t.revenue_estimate
                if re_df is not None and not re_df.empty and "+1y" in re_df.index and "growth" in re_df.columns:
                    rev_g = safe_float(re_df.loc["+1y", "growth"])
            except Exception:
                pass
            try:
                ee_df = t.earnings_estimate
                if ee_df is not None and not ee_df.empty and "+1y" in ee_df.index and "growth" in ee_df.columns:
                    eps_g = safe_float(ee_df.loc["+1y", "growth"])
            except Exception:
                pass

            primary_g = rev_g if rev_g is not None else eps_g
            fwd_fcf_usd, ev_ttm_fcf, ev_fwd_fcf, fcf_yield = None, None, None, None
            if ttm_fcf_usd is not None and ttm_fcf_usd > 0:
                if ev_usd is not None and ev_usd > 0:
                    ev_ttm_fcf = ev_usd / ttm_fcf_usd
                    fcf_yield = (ttm_fcf_usd / ev_usd) * 100.0
                if primary_g is not None and (1.0 + primary_g) > 0:
                    fwd_fcf_usd = ttm_fcf_usd * (1.0 + primary_g)
                    if ev_usd is not None and ev_usd > 0 and fwd_fcf_usd > 0:
                        ev_fwd_fcf = ev_usd / fwd_fcf_usd

            is_fin = sector in ("Financial Services", "Financials") or "Bank" in industry or "Insurance" in industry

            return {
                "ticker": sym,
                "name": name,
                "country": country,
                "indices": ", ".join(item["indices"]),
                "sector": sector,
                "industry": industry,
                "is_financial": is_fin,
                "trade_currency": trade_curr,
                "financial_currency": fin_curr,
                "price": round(price, 2) if price is not None else None,
                "market_cap_usd_b": round(mcap_usd / 1e9, 3) if mcap_usd is not None else None,
                "ev_usd_b": round(ev_usd / 1e9, 3) if ev_usd is not None else None,
                "ttm_fcf_usd_b": round(ttm_fcf_usd / 1e9, 3) if ttm_fcf_usd is not None else None,
                "rev_growth_1y_pct": round(rev_g * 100.0, 2) if rev_g is not None else None,
                "eps_growth_1y_pct": round(eps_g * 100.0, 2) if eps_g is not None else None,
                "forecast_growth_pct": round(primary_g * 100.0, 2) if primary_g is not None else None,
                "fwd_fcf_usd_b": round(fwd_fcf_usd / 1e9, 3) if fwd_fcf_usd is not None else None,
                "ev_to_ttm_fcf": round(ev_ttm_fcf, 2) if ev_ttm_fcf is not None else None,
                "ev_to_fwd_fcf": round(ev_fwd_fcf, 2) if ev_fwd_fcf is not None else None,
                "fcf_yield_pct": round(fcf_yield, 2) if fcf_yield is not None else None,
                "fcf_source": fcf_source,
                "fmp_ebitda_growth_1y_pct": None,
                "finnhub_ev_usd_b": None,
                "finnhub_ev_to_ttm_fcf": None,
                "ev_fcf_diff_pct": None,
                "verification_status": "Yahoo Only (TSX)" if sym.endswith(".TO") else "Yahoo Only",
                "status": "ok",
            }
        except Exception as e:
            if attempt < 3:
                time.sleep(2.5 ** (attempt + 1) if ("Rate limited" in str(e) or "429" in str(e)) else 1.2)
            else:
                return {
                    "ticker": sym, "name": item["name"] or sym, "country": item["country"],
                    "indices": ", ".join(item["indices"]), "sector": item["sector_hint"] or "Unknown",
                    "industry": "", "is_financial": False, "trade_currency": "", "financial_currency": "",
                    "price": None, "market_cap_usd_b": None, "ev_usd_b": None, "ttm_fcf_usd_b": None,
                    "rev_growth_1y_pct": None, "eps_growth_1y_pct": None, "forecast_growth_pct": None,
                    "fwd_fcf_usd_b": None, "ev_to_ttm_fcf": None, "ev_to_fwd_fcf": None, "fcf_yield_pct": None,
                    "fcf_source": "Error", "fmp_ebitda_growth_1y_pct": None, "finnhub_ev_usd_b": None,
                    "finnhub_ev_to_ttm_fcf": None, "ev_fcf_diff_pct": None, "verification_status": "Error",
                    "status": f"error: {str(e)[:80]}",
                }


def enrich_fmp_and_finnhub(records: List[Dict[str, Any]]) -> Tuple[int, int]:
    session = requests.Session()
    fmp_key = os.getenv("FMP_API_KEY", "").strip()
    fh_key = os.getenv("FINNHUB_API_KEY", "").strip()
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    fmp_hits = 0
    if fmp_key:
        top_us = sorted([r for r in records if not r["ticker"].endswith(".TO")], key=lambda x: -(x.get("market_cap_usd_b") or 0))[:100]
        print(f"Fetching FMP +1Y EBITDA consensus for top {len(top_us)} US mega-caps...")
        for row in top_us:
            try:
                r = session.get(f"https://financialmodelingprep.com/stable/analyst-estimates?symbol={row['ticker']}&period=annual&limit=10&apikey={fmp_key}", timeout=12)
                if r.status_code == 200 and isinstance(r.json(), list):
                    valid = sorted([x for x in r.json() if x.get("date") and safe_float(x.get("ebitdaAvg"))], key=lambda x: x["date"])
                    future = [x for x in valid if x["date"] >= today_str]
                    if len(future) >= 2:
                        eb0, eb1 = safe_float(future[0]["ebitdaAvg"]), safe_float(future[1]["ebitdaAvg"])
                        if eb0 and eb1 and eb0 > 0:
                            row["fmp_ebitda_growth_1y_pct"] = round(((eb1 / eb0) - 1.0) * 100.0, 2)
                            fmp_hits += 1
            except Exception:
                pass
            time.sleep(0.18)
        print(f"  FMP EBITDA consensus hits: {fmp_hits}")

    fh_hits = 0
    if fh_key:
        us_rows = [r for r in records if not r["ticker"].endswith(".TO")]
        print(f"Cross-checking {len(us_rows)} US stocks with Finnhub (~55 req/min)...")
        for idx, row in enumerate(us_rows, 1):
            for attempt in range(3):
                try:
                    r = session.get(f"https://finnhub.io/api/v1/stock/metric?symbol={row['ticker']}&metric=all&token={fh_key}", timeout=12)
                    if r.status_code == 429:
                        time.sleep(15 * (attempt + 1))
                        continue
                    if r.status_code == 200:
                        m = r.json().get("metric", {}) or {}
                        ev_m = safe_float(m.get("enterpriseValue"))
                        ev_fcf = safe_float(m.get("currentEv/freeCashFlowTTM"))
                        row["finnhub_ev_usd_b"] = round(ev_m / 1000.0, 3) if ev_m is not None else None
                        row["finnhub_ev_to_ttm_fcf"] = round(ev_fcf, 2) if ev_fcf is not None else None
                        if ev_fcf is not None:
                            fh_hits += 1
                    break
                except Exception:
                    time.sleep(2)
            y_val, f_val = safe_float(row.get("ev_to_ttm_fcf")), safe_float(row.get("finnhub_ev_to_ttm_fcf"))
            if y_val and f_val and y_val > 0 and f_val > 0:
                diff = abs(y_val - f_val) / f_val * 100.0
                row["ev_fcf_diff_pct"] = round(diff, 2)
                row["verification_status"] = "Verified" if diff <= 5.0 else ("Minor Diff" if diff <= 15.0 else "Review")
            time.sleep(1.06)
            if idx % 100 == 0 or idx == len(us_rows):
                print(f"  Finnhub progress: {idx}/{len(us_rows)}")

    return fmp_hits, fh_hits


def build_html(records: List[Dict[str, Any]], meta: Dict[str, Any]) -> str:
    data_json = json.dumps(records, ensure_ascii=False)
    meta_json = json.dumps(meta, ensure_ascii=False)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>North America FCF & Valuation Screener (Auto-Updated Monthly)</title>
<style>
  :root {{
    --bg: #0b1020; --panel: #131a2e; --panel-2: #1a233d; --border: #263252;
    --text: #e6ecf8; --muted: #93a4c7; --accent: #38bdf8;
    --green: #34d399; --red: #f87171; --amber: #fbbf24;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif; background: var(--bg); color: var(--text); line-height: 1.45; }}
  .container {{ max-width: 1620px; margin: 0 auto; padding: 20px 24px 48px; }}
  header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-end; gap: 16px; border-bottom: 1px solid var(--border); padding-bottom: 16px; margin-bottom: 20px; }}
  h1 {{ margin: 0 0 6px; font-size: 1.55rem; font-weight: 700; letter-spacing: -0.02em; }}
  .subtitle {{ color: var(--muted); font-size: 0.9rem; }}
  .meta-badge {{ background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 8px 14px; font-size: 0.82rem; color: var(--muted); }}
  .meta-badge strong {{ color: var(--text); }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; margin-bottom: 18px; }}
  .kpi {{ background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }}
  .kpi .label {{ font-size: 0.76rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
  .kpi .value {{ font-size: 1.4rem; font-weight: 700; margin-top: 4px; color: var(--text); }}
  .kpi .sub {{ font-size: 0.76rem; color: var(--muted); margin-top: 2px; }}
  .controls {{ background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; margin-bottom: 16px; display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }}
  .control-group {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
  .control-label {{ font-size: 0.8rem; color: var(--muted); font-weight: 600; margin-right: 2px; }}
  input[type="text"], select {{ background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 7px 11px; font-size: 0.85rem; outline: none; }}
  input[type="text"]:focus, select:focus {{ border-color: var(--accent); }}
  .pill {{ background: var(--bg); color: var(--muted); border: 1px solid var(--border); border-radius: 999px; padding: 6px 12px; font-size: 0.81rem; cursor: pointer; transition: all 0.15s ease; }}
  .pill:hover {{ border-color: var(--accent); color: var(--text); }}
  .pill.active {{ background: rgba(56, 189, 248, 0.16); border-color: var(--accent); color: var(--accent); font-weight: 600; }}
  .btn {{ background: var(--accent); color: #06121e; border: none; border-radius: 8px; padding: 8px 14px; font-size: 0.83rem; font-weight: 700; cursor: pointer; margin-left: auto; }}
  .btn:hover {{ opacity: 0.9; }}
  .toggle {{ display: inline-flex; align-items: center; gap: 6px; font-size: 0.82rem; color: var(--text); cursor: pointer; }}
  .table-wrap {{ background: var(--panel); border: 1px solid var(--border); border-radius: 12px; overflow: auto; max-height: 70vh; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.84rem; }}
  thead th {{ position: sticky; top: 0; z-index: 2; background: var(--panel-2); color: var(--muted); text-align: right; padding: 11px 9px; font-weight: 600; border-bottom: 1px solid var(--border); cursor: pointer; user-select: none; white-space: nowrap; }}
  thead th.left {{ text-align: left; }}
  thead th:hover {{ color: var(--text); }}
  thead th.sorted {{ color: var(--accent); }}
  tbody td {{ padding: 9px 9px; border-bottom: 1px solid rgba(38, 50, 82, 0.55); text-align: right; white-space: nowrap; }}
  tbody td.left {{ text-align: left; }}
  tbody tr:hover {{ background: rgba(56, 189, 248, 0.06); }}
  .ticker {{ font-weight: 700; color: var(--accent); }}
  .company-name {{ max-width: 195px; overflow: hidden; text-overflow: ellipsis; display: inline-block; vertical-align: bottom; }}
  .badge {{ display: inline-block; padding: 2px 7px; border-radius: 6px; font-size: 0.71rem; font-weight: 600; background: var(--bg); border: 1px solid var(--border); color: var(--muted); }}
  .badge.ca {{ border-color: rgba(248, 113, 113, 0.45); color: #fca5a5; }}
  .badge.us {{ border-color: rgba(56, 189, 248, 0.45); color: #7dd3fc; }}
  .badge.fin {{ border-color: rgba(251, 191, 36, 0.5); color: var(--amber); margin-left: 4px; }}
  .badge.ok {{ border-color: rgba(52, 211, 153, 0.5); color: var(--green); background: rgba(52, 211, 153, 0.08); }}
  .badge.minor {{ border-color: rgba(56, 189, 248, 0.45); color: #7dd3fc; background: rgba(56, 189, 248, 0.08); }}
  .badge.warn {{ border-color: rgba(251, 191, 36, 0.55); color: var(--amber); background: rgba(251, 191, 36, 0.08); }}
  .pos {{ color: var(--green); font-weight: 600; }}
  .neg {{ color: var(--red); font-weight: 600; }}
  .muted {{ color: var(--muted); }}
  .footer-note {{ margin-top: 16px; background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 14px 18px; font-size: 0.81rem; color: var(--muted); }}
  .footer-note strong {{ color: var(--text); }}
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>North America Free Cash Flow &amp; Valuation Screener</h1>
      <div class="subtitle">S&amp;P 500 &middot; Nasdaq 100 &middot; S&amp;P/TSX 60 &mdash; Auto-Updated on the 1st of Every Month (USD-Aligned)</div>
    </div>
    <div class="meta-badge" id="metaBadge"></div>
  </header>
  <div class="kpi-grid" id="kpiGrid"></div>
  <div class="controls">
    <input type="text" id="searchInput" placeholder="Search ticker or company..." style="width: 195px;" />
    <div class="control-group" id="indexPills">
      <span class="control-label">Index:</span>
      <button class="pill active" data-index="ALL">All</button>
      <button class="pill" data-index="S&P 500">S&amp;P 500</button>
      <button class="pill" data-index="Nasdaq 100">Nasdaq 100</button>
      <button class="pill" data-index="TSX 60">TSX 60 (Canada)</button>
    </div>
    <div class="control-group">
      <span class="control-label">Country:</span>
      <select id="countryFilter"><option value="ALL">All (US + Canada)</option><option value="USA">USA</option><option value="Canada">Canada</option></select>
    </div>
    <div class="control-group">
      <span class="control-label">Sector:</span>
      <select id="sectorFilter"><option value="ALL">All Sectors</option></select>
    </div>
    <div class="control-group">
      <span class="control-label">Forward Growth Basis:</span>
      <select id="growthBasis">
        <option value="rev">Consensus +1Y Revenue Growth (Default)</option>
        <option value="ebitda">FMP +1Y EBITDA Growth (Fallback: Rev Est)</option>
        <option value="eps">Consensus +1Y EPS Growth</option>
        <option value="blend">Blended (50% Rev + 50% EPS)</option>
      </select>
    </div>
    <label class="toggle"><input type="checkbox" id="excludeFin" checked /> Excl. Financials</label>
    <label class="toggle"><input type="checkbox" id="posFcfOnly" /> Positive FCF</label>
    <label class="toggle"><input type="checkbox" id="verifiedOnly" /> Verified Only</label>
    <button class="btn" id="exportBtn">Export Filtered CSV</button>
  </div>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th class="left" data-key="rank">#</th>
          <th class="left" data-key="ticker">Ticker</th>
          <th class="left" data-key="name">Company</th>
          <th class="left" data-key="country">Country</th>
          <th class="left" data-key="indices">Indices</th>
          <th data-key="ttm_fcf_usd_b" class="sorted">TTM FCF ($B) &#9660;</th>
          <th data-key="active_growth_pct">Next-Yr Growth (%)</th>
          <th data-key="active_fwd_fcf_b">Forward FCF ($B)</th>
          <th data-key="ev_usd_b">EV ($B)</th>
          <th data-key="ev_to_ttm_fcf">EV / TTM FCF</th>
          <th data-key="active_ev_fwd_fcf">EV / Fwd FCF</th>
          <th data-key="finnhub_ev_to_ttm_fcf">Finnhub EV/FCF</th>
          <th class="left" data-key="verification_status">Cross-Check</th>
          <th data-key="fmp_ebitda_growth_1y_pct">FMP +1Y EBITDA (%)</th>
          <th data-key="fcf_yield_pct">FCF Yield (%)</th>
        </tr>
      </thead>
      <tbody id="tableBody"></tbody>
    </table>
  </div>
  <div class="footer-note">
    <strong>Automated Monthly Pipeline &amp; Sources:</strong>
    Runs automatically on the 1st of every month via GitHub Actions. Primary 4-Quarter GAAP Free Cash Flow, Live USD Enterprise Value (CAD aligned at live FX), and +1Y Revenue/EPS consensus come from <strong>Yahoo Finance (LSEG / S&amp;P Global)</strong>, cross-checked against <strong>Finnhub</strong> (<span class="badge ok">Verified</span> &le;5%, <span class="badge minor">Minor Diff</span> 5&ndash;15%, <span class="badge warn">Review</span> &gt;15%) and enriched with <strong>FMP</strong> +1Y EBITDA consensus.
  </div>
</div>
<script>
const RAW_DATA = {data_json};
const META = {meta_json};
let state = {{ search: "", index: "ALL", country: "ALL", sector: "ALL", growthBasis: "rev", excludeFin: true, posFcfOnly: false, verifiedOnly: false, sortKey: "ttm_fcf_usd_b", sortDir: "desc" }};
document.getElementById("metaBadge").innerHTML = `Last Updated: <strong>${{META.generated_at_utc}}</strong> &middot; CAD/USD: <strong>${{META.cad_usd_rate.toFixed(4)}}</strong> &middot; Companies: <strong>${{META.total_companies}}</strong> &middot; Finnhub Checked: <strong>${{META.finnhub_checked || 0}}</strong>`;
const sectorSel = document.getElementById("sectorFilter");
[...new Set(RAW_DATA.map(d => d.sector).filter(Boolean))].sort().forEach(s => {{ const o = document.createElement("option"); o.value = s; o.textContent = s; sectorSel.appendChild(o); }});
function computeRow(r) {{
  let g = null;
  if (state.growthBasis === "rev") g = r.rev_growth_1y_pct ?? r.eps_growth_1y_pct;
  else if (state.growthBasis === "ebitda") g = r.fmp_ebitda_growth_1y_pct ?? r.rev_growth_1y_pct ?? r.eps_growth_1y_pct;
  else if (state.growthBasis === "eps") g = r.eps_growth_1y_pct ?? r.rev_growth_1y_pct;
  else g = (r.rev_growth_1y_pct != null && r.eps_growth_1y_pct != null) ? (r.rev_growth_1y_pct + r.eps_growth_1y_pct) / 2 : (r.rev_growth_1y_pct ?? r.eps_growth_1y_pct);
  let fwdFcf = null, evFwd = null;
  if (r.ttm_fcf_usd_b > 0 && g != null && (1 + g / 100) > 0) {{
    fwdFcf = r.ttm_fcf_usd_b * (1 + g / 100);
    if (r.ev_usd_b > 0 && fwdFcf > 0) evFwd = r.ev_usd_b / fwdFcf;
  }}
  return {{ ...r, active_growth_pct: g != null ? Number(g.toFixed(2)) : null, active_fwd_fcf_b: fwdFcf != null ? Number(fwdFcf.toFixed(3)) : null, active_ev_fwd_fcf: evFwd != null ? Number(evFwd.toFixed(2)) : null }};
}}
function getFiltered() {{
  const q = state.search.trim().toLowerCase();
  const rows = RAW_DATA.map(computeRow).filter(r => {{
    if (state.index !== "ALL" && !r.indices.includes(state.index)) return false;
    if (state.country !== "ALL" && r.country !== state.country) return false;
    if (state.sector !== "ALL" && r.sector !== state.sector) return false;
    if (state.excludeFin && r.is_financial) return false;
    if (state.posFcfOnly && !(r.ttm_fcf_usd_b > 0)) return false;
    if (state.verifiedOnly && r.verification_status !== "Verified" && r.verification_status !== "Minor Diff") return false;
    if (q && !(r.ticker.toLowerCase().includes(q) || r.name.toLowerCase().includes(q))) return false;
    return true;
  }});
  const k = state.sortKey, dir = state.sortDir === "asc" ? 1 : -1;
  rows.sort((a, b) => {{ const va = a[k], vb = b[k]; if (va == null) return 1; if (vb == null) return -1; return typeof va === "string" ? va.localeCompare(vb) * dir : (va - vb) * dir; }});
  return rows;
}}
const fmtNum = (v, d=2, p="", s="") => v == null || Number.isNaN(v) ? '<span class="muted">N/A</span>' : `${{p}}${{v.toLocaleString("en-US", {{minimumFractionDigits:d, maximumFractionDigits:d}})}}${{s}}`;
const fmtG = v => v == null ? '<span class="muted">N/A</span>' : `<span class="${{v>=0?'pos':'neg'}}">${{v>0?'+':''}}${{v.toFixed(2)}}%</span>`;
const fmtChk = r => {{ const st = r.verification_status || "Yahoo Only", df = r.ev_fcf_diff_pct != null ? ` (${{r.ev_fcf_diff_pct.toFixed(1)}}%)` : ""; if (st==="Verified") return `<span class="badge ok">Verified${{df}}</span>`; if (st==="Minor Diff") return `<span class="badge minor">Minor Diff${{df}}</span>`; if (st==="Review") return `<span class="badge warn">Review${{df}}</span>`; return `<span class="badge">${{st}}</span>`; }};
const med = a => {{ if (!a.length) return null; const s = [...a].sort((x,y)=>x-y), m = Math.floor(s.length/2); return s.length%2 ? s[m] : (s[m-1]+s[m])/2; }};
function render() {{
  const rows = getFiltered();
  const tot = rows.reduce((a,r)=>a+(r.ttm_fcf_usd_b||0), 0);
  const m1 = med(rows.map(r=>r.ev_to_ttm_fcf).filter(v=>v>0&&v<200)), m2 = med(rows.map(r=>r.active_ev_fwd_fcf).filter(v=>v>0&&v<200));
  const vOk = rows.filter(r=>r.verification_status==="Verified"||r.verification_status==="Minor Diff").length;
  const vTot = rows.filter(r=>["Verified","Minor Diff","Review"].includes(r.verification_status)).length;
  document.getElementById("kpiGrid").innerHTML = `
    <div class="kpi"><div class="label">Companies Shown</div><div class="value">${{rows.length}}</div><div class="sub">Out of ${{RAW_DATA.length}} total</div></div>
    <div class="kpi"><div class="label">Aggregate TTM FCF</div><div class="value">$${{tot.toLocaleString("en-US",{{maximumFractionDigits:1}})}}B</div><div class="sub">Combined USD Free Cash Flow</div></div>
    <div class="kpi"><div class="label">Median EV / TTM FCF</div><div class="value">${{m1!=null?m1.toFixed(1)+"x":"N/A"}}</div><div class="sub">Excl. outliers &gt;200x</div></div>
    <div class="kpi"><div class="label">Median EV / Forward FCF</div><div class="value">${{m2!=null?m2.toFixed(1)+"x":"N/A"}}</div><div class="sub">Based on selected forecast</div></div>
    <div class="kpi"><div class="label">Dual-Source Match</div><div class="value">${{vTot>0?((vOk/vTot)*100).toFixed(0)+"%":"N/A"}}</div><div class="sub">${{vOk}} / ${{vTot}} within 15% (Finnhub)</div></div>`;
  document.querySelectorAll("thead th").forEach(th => {{ const k=th.dataset.key; th.classList.toggle("sorted", k===state.sortKey); const b=th.textContent.replace(/ [▲▼]$/,""); th.textContent = k===state.sortKey ? b+(state.sortDir==="asc"?" ▲":" ▼") : b; }});
  document.getElementById("tableBody").innerHTML = rows.map((r,i)=>`<tr>
    <td class="left muted">${{i+1}}</td>
    <td class="left"><span class="ticker">${{r.ticker}}</span>${{r.is_financial?'<span class="badge fin">Fin</span>':''}}</td>
    <td class="left"><span class="company-name" title="${{r.name}}">${{r.name}}</span></td>
    <td class="left"><span class="badge ${{r.country==='Canada'?'ca':'us'}}">${{r.country}}</span></td>
    <td class="left muted">${{r.indices}}</td>
    <td>${{r.ttm_fcf_usd_b!=null?`<span class="${{r.ttm_fcf_usd_b>=0?'pos':'neg'}}">${{fmtNum(r.ttm_fcf_usd_b,2,"$")}}</span>`:'<span class="muted">N/A</span>'}}</td>
    <td>${{fmtG(r.active_growth_pct)}}</td>
    <td>${{fmtNum(r.active_fwd_fcf_b,2,"$")}}</td>
    <td>${{fmtNum(r.ev_usd_b,2,"$")}}</td>
    <td>${{fmtNum(r.ev_to_ttm_fcf,1,"","x")}}</td>
    <td>${{fmtNum(r.active_ev_fwd_fcf,1,"","x")}}</td>
    <td>${{fmtNum(r.finnhub_ev_to_ttm_fcf,1,"","x")}}</td>
    <td class="left">${{fmtChk(r)}}</td>
    <td>${{fmtG(r.fmp_ebitda_growth_1y_pct)}}</td>
    <td>${{fmtNum(r.fcf_yield_pct,2,"","%")}}</td>
  </tr>`).join("");
}}
["searchInput","countryFilter","sectorFilter","growthBasis"].forEach(id=>document.getElementById(id).addEventListener(id==="searchInput"?"input":"change",e=>{{ const map={{searchInput:"search",countryFilter:"country",sectorFilter:"sector",growthBasis:"growthBasis"}}; state[map[id]]=e.target.value; render(); }}));
["excludeFin","posFcfOnly","verifiedOnly"].forEach(id=>document.getElementById(id).addEventListener("change",e=>{{ state[id]=e.target.checked; render(); }}));
document.querySelectorAll("#indexPills .pill").forEach(b=>b.addEventListener("click",()=>{{ document.querySelectorAll("#indexPills .pill").forEach(x=>x.classList.remove("active")); b.classList.add("active"); state.index=b.dataset.index; render(); }}));
document.querySelectorAll("thead th").forEach(th=>th.addEventListener("click",()=>{{ const k=th.dataset.key; if(!k||k==="rank")return; if(state.sortKey===k) state.sortDir=state.sortDir==="desc"?"asc":"desc"; else {{ state.sortKey=k; state.sortDir=["ev_to_ttm_fcf","active_ev_fwd_fcf","finnhub_ev_to_ttm_fcf","ticker","name"].includes(k)?"asc":"desc"; }} render(); }}));
document.getElementById("exportBtn").addEventListener("click",()=>{{
  const rows=getFiltered(), cols=["ticker","name","country","indices","sector","ttm_fcf_usd_b","active_growth_pct","active_fwd_fcf_b","ev_usd_b","ev_to_ttm_fcf","active_ev_fwd_fcf","finnhub_ev_to_ttm_fcf","verification_status","fmp_ebitda_growth_1y_pct","fcf_yield_pct"];
  const csv="\\uFEFF"+cols.join(",")+"\\n"+rows.map(r=>cols.map(c=>{{ const v=r[c]; if(v==null)return ""; const s=String(v); return s.includes(",")||s.includes('"')?`"${{s.replace(/"/g,'""')}}"`:s; }}).join(",")).join("\\n");
  const a=document.createElement("a"); a.href=URL.createObjectURL(new Blob([csv],{{type:"text/csv;charset=utf-8;"}})); a.download="north_america_fcf_screener.csv"; a.click();
}});
render();
</script>
</body>
</html>"""


def main():
    t0 = time.time()
    universe = build_universe()
    fx_rates = fetch_fx_rates_to_usd()

    print(f"Fetching Yahoo Finance data for {len(universe)} companies (5 threads)...")
    records: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {ex.submit(fetch_single_yahoo, item, fx_rates): item["ticker"] for item in universe}
        for i, fut in enumerate(as_completed(futs), 1):
            records.append(fut.result())
            if i % 100 == 0 or i == len(universe):
                print(f"  Yahoo progress: {i}/{len(universe)} ({time.time() - t0:.1f}s)")

    fmp_hits, fh_hits = enrich_fmp_and_finnhub(records)

    records.sort(key=lambda r: (r["ttm_fcf_usd_b"] is None, -(r["ttm_fcf_usd_b"] or -1e18)))
    meta = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "cad_usd_rate": fx_rates.get("CAD", 0.71),
        "total_companies": len(records),
        "finnhub_checked": fh_hits,
        "fmp_ebitda_covered": fmp_hits,
    }

    pd.DataFrame(records).to_csv(CSV_PATH, index=False, encoding="utf-8-sig")
    JSON_PATH.write_text(json.dumps({"meta": meta, "data": records}, ensure_ascii=False, indent=2), encoding="utf-8")
    HTML_PATH.write_text(build_html(records, meta), encoding="utf-8")
    print(f"Done in {time.time() - t0:.1f}s -> {HTML_PATH}")


if __name__ == "__main__":
    main()
