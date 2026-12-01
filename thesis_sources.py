"""
thesis_sources.py — Macro / Geopolitical / News / Fundamentals "Thesis Engine"
===============================================================================

Gives every bot a written, evidence-backed THESIS to attach to a trade alert.
The bot's own strategy still finds the trade; this module answers:
  "Does the world agree with this trade, what could kill it, and why?"

LAYERS (each scored -2 .. +2, positive = bullish for the ticker)
  1. macro      FRED: inflation trend, Sahm-style labor stress, credit spreads,
                financial conditions (NFCI)                      [market-wide]
  2. vol        Cboe VIX / VIX3M term structure                   [market-wide]
  3. events     High-impact US releases inside the option's life (flag, not score)
  4. geo        GDELT coverage volume + tone by theme, AI-GPR index, mapped to
                the ticker's sector exposure
  5. news       GDELT company coverage: tone shift, volume spike, and whether
                outlets across the political spectrum confirm the story
  6. fundamentals  SEC EDGAR: quarterly diluted EPS YoY (CANSLIM "C"), recent
                material 8-K items

SOURCES AND LICENSES (what you may show paying Telegram clients)
  client_ok   public-domain US government data or open data with citation
              (FRED gov series, Fed RSS, SEC EDGAR, EIA, GDELT, AI-GPR CC-BY)
  check_terms usable internally; confirm the provider's terms before showing raw
              values to clients (Cboe vol CSVs, ForexFactory calendar,
              ICE BofA spreads on FRED, AllSides ratings)
  personal    personal-use-only free tiers (Finnhub, Marketaux). NOT wired into
              client theses. build_thesis(..., allow_personal=True) marks the
              thesis personal and the Telegram formatter refuses audience="client".

ENVIRONMENT VARIABLES
  FRED_API_KEY      free  https://fredaccount.stlouisfed.org/apikey
  EIA_API_KEY       free  https://www.eia.gov/opendata/register.php
  SEC_USER_AGENT    required by SEC, e.g. "Aaron Diaz aaron@example.com"
  FINNHUB_TOKEN     optional, personal use only  https://finnhub.io/register
  MARKETAUX_TOKEN   optional, personal use only  https://www.marketaux.com/register
  ANTHROPIC_API_KEY optional, only for polish_with_claude()

USAGE
  from thesis_sources import build_thesis, format_telegram
  t = build_thesis("XLE", direction="CALL", dte=21,
                   company_query='"Exxon" OR "Chevron" OR "oil prices"',
                   strategy_reason="Pullback to 21 EMA in weekly+daily uptrend",
                   invalidation="Daily close below 88.40")
  msg = format_telegram(t, audience="client")   # send with THIS bot's own token

BACKTESTING NOTE
  FRED calls accept as_of= (ALFRED vintages) and GDELT accepts end= so a
  backtest only sees what was known that day. Never let an LLM score
  historical headlines: it already knows how they turned out.

Educational research tooling, not investment advice.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import math
import os
import pickle
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")

import numpy as np
import pandas as pd
import requests

UTC = dt.timezone.utc
CACHE_DIR = Path(os.environ.get("THESIS_CACHE_DIR", Path.home() / ".thesis_cache"))
DISCLAIMER = ("Educational market research, not personalized investment advice. "
              "Options carry risk of total loss. Do your own analysis.")

# ---------------------------------------------------------------------------
# Source registry — where everything lives
# ---------------------------------------------------------------------------
REGISTRY = {
    "fred": dict(
        what="US macro: CPI, jobs, rates, yield curve, credit spreads, NFCI, oil, dollar",
        endpoint="https://api.stlouisfed.org/fred/series/observations",
        signup="https://fredaccount.stlouisfed.org/apikey", cost="free key",
        license="client_ok (gov series); ICE BofA spreads = check_terms",
        cite="Source: FRED, Federal Reserve Bank of St. Louis"),
    "gdelt": dict(
        what="Global news in 65 languages, 15-min updates: articles, volume, tone",
        endpoint="https://api.gdeltproject.org/api/v2/doc/doc",
        signup="none (no key); be polite: ~1 request / 5 s", cost="free",
        license="client_ok with citation", cite="Source: The GDELT Project"),
    "ai_gpr": dict(
        what="Daily geopolitical risk index read by LLMs (1960-present), oil-region series",
        endpoint="https://www.matteoiacoviello.com/ai_gpr_files/ai_gpr_data_daily.csv",
        fallback="https://www.matteoiacoviello.com/gpr_files/data_gpr_daily_recent.xls",
        signup="none", cost="free", license="client_ok (CC BY, credit authors)",
        cite="AI-GPR Index, Iacoviello & Tong (2026); GPR, Caldara & Iacoviello (2022)"),
    "fed_rss": dict(
        what="Fed press releases, FOMC statements, speeches, testimony",
        endpoint="https://www.federalreserve.gov/feeds/press_monetary.xml",
        others=["https://www.federalreserve.gov/feeds/press_all.xml",
                "https://www.federalreserve.gov/feeds/speeches_and_testimony.xml"],
        signup="none", cost="free", license="client_ok", cite="Source: Federal Reserve Board"),
    "econ_calendar": dict(
        what="This week's releases with forecast (consensus) and previous",
        endpoint="https://nfs.faireconomy.media/ff_calendar_thisweek.json",
        official_dates=["https://www.bls.gov/schedule/news_release/",
                        "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
                        "https://www.bea.gov/news/schedule"],
        signup="none", cost="free",
        license="check_terms (consensus figures are proprietary; dates are public)",
        paid_upgrade="Trading Economics API or Benzinga calendar for licensed consensus"),
    "sec_edgar": dict(
        what="Filings (8-K material events), XBRL financials (EPS)",
        endpoint="https://data.sec.gov/submissions/CIK##########.json",
        others=["https://data.sec.gov/api/xbrl/companyconcept/CIK##########/us-gaap/EarningsPerShareDiluted.json",
                "https://www.sec.gov/files/company_tickers.json"],
        signup="none; send User-Agent with name+email; max 10 req/s", cost="free",
        license="client_ok", cite="Source: SEC EDGAR"),
    "eia": dict(
        what="Weekly US crude inventories (oil supply shocks)",
        endpoint="https://api.eia.gov/v2/petroleum/stoc/wstk/data/",
        signup="https://www.eia.gov/opendata/register.php", cost="free key",
        license="client_ok", cite="Source: U.S. Energy Information Administration"),
    "cboe": dict(
        what="VIX, VIX3M, VIX9D, OVX daily history (vol regime / term structure)",
        endpoint="https://cdn.cboe.com/api/global/us_indices/daily_prices/{SYM}_History.csv",
        signup="none", cost="free", license="check_terms (show derived state, not raw feed)"),
    "media_bias": dict(
        what="Publisher-level left/right ratings, used only to test cross-spectrum confirmation",
        endpoint="https://raw.githubusercontent.com/favstats/AllSideR/master/data/allsides_data.csv",
        signup="none", cost="free", license="check_terms (internal weighting only; may be dated)"),
    "finnhub": dict(
        what="Company news, market news, earnings calendar, EPS surprises, insider sentiment",
        endpoint="https://finnhub.io/api/v1/company-news", signup="https://finnhub.io/register",
        cost="free 60 calls/min; news-sentiment & economic calendar are Premium",
        license="personal (commercial display needs Enterprise)"),
    "marketaux": dict(
        what="Ticker news with entity sentiment (-1..+1)",
        endpoint="https://api.marketaux.com/v1/news/all", signup="https://www.marketaux.com/register",
        cost="free tier (100 req/day)", license="personal (check terms for client display)"),
}

# ---------------------------------------------------------------------------
# HTTP with disk cache + per-host throttle
# ---------------------------------------------------------------------------
_last_hit: dict[str, float] = {}
_cooldown: dict[str, float] = {}
_MIN_GAP = {"api.gdeltproject.org": 5.5, "data.sec.gov": 0.15, "www.sec.gov": 0.15}


class SourceError(RuntimeError):
    pass


def _ua() -> str:
    return os.environ.get("SEC_USER_AGENT", "ThesisEngine research contact@example.com")


def _get(url: str, params: Optional[dict] = None, ttl: int = 900, kind: str = "json",
         headers: Optional[dict] = None):
    """GET with cache (ttl seconds) and polite throttling. kind: json|text|bytes."""
    key = hashlib.sha1((url + json.dumps(params or {}, sort_keys=True) + kind).encode()).hexdigest()
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cpath = CACHE_DIR / f"{key}.pkl"
    if ttl > 0 and cpath.exists() and time.time() - cpath.stat().st_mtime < ttl:
        with open(cpath, "rb") as f:
            return pickle.load(f)
    host = urlparse(url).netloc
    if _cooldown.get(host, 0) > time.time():
        raise SourceError(f"{host}: rate-limited, skipping for {int(_cooldown[host] - time.time())}s")
    gap = _MIN_GAP.get(host, 0.0)
    wait = gap - (time.time() - _last_hit.get(host, 0))
    if wait > 0:
        time.sleep(wait)
    h = {"User-Agent": _ua()}
    h.update(headers or {})
    try:
        r = requests.get(url, params=params, headers=h, timeout=30)
        for wait_s in (8, 16, 32):   # polite backoff when a free API rate-limits (HTTP 429)
            if r.status_code != 429:
                break
            time.sleep(wait_s)
            r = requests.get(url, params=params, headers=h, timeout=30)
    except requests.RequestException as e:
        raise SourceError(f"{host}: {e}") from e
    _last_hit[host] = time.time()
    if r.status_code == 429:
        _cooldown[host] = time.time() + 600      # circuit breaker: stop hammering a throttled API
    if r.status_code != 200:
        raise SourceError(f"{host}: HTTP {r.status_code} {r.text[:200]}")
    if kind == "json":
        try:
            out = r.json()
        except ValueError:
            raise SourceError(f"{host}: non-JSON reply: {r.text[:200]}")
    elif kind == "text":
        out = r.text
    else:
        out = r.content
    with open(cpath, "wb") as f:
        pickle.dump(out, f)
    return out


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------
@dataclass
class Evidence:
    text: str
    source: str          # registry key
    license: str         # client_ok | check_terms | personal
    as_of: str = ""


@dataclass
class Layer:
    name: str
    score: Optional[float]               # -2..+2 bullish for ticker; None = no data
    weight: float
    evidence: list[Evidence] = field(default_factory=list)
    error: str = ""

    @property
    def contribution(self) -> float:
        return 0.0 if self.score is None else self.score * self.weight


@dataclass
class Thesis:
    ticker: str
    direction: str
    dte: int
    created: str
    layers: list[Layer]
    events: list[dict]
    bias_score: float
    coverage: float
    verdict: str
    headline: str
    reasons_for: list[dict]        # {"layer", "full", "client"}
    reasons_against: list[dict]
    invalidation: list[str]
    strategy_reason: str
    personal_data_used: bool
    base_rate: Optional[dict] = None

    def to_dict(self):
        return asdict(self)


def _clip(x, lo=-2.0, hi=2.0):
    return float(max(lo, min(hi, x)))


def _now():
    return dt.datetime.now(UTC)


def _z_last(series: pd.Series, recent: int, min_base: int = 10) -> Optional[float]:
    """z-score of mean(last `recent` points) vs the earlier baseline."""
    s = series.dropna()
    if len(s) < recent + min_base:
        return None
    base, last = s.iloc[:-recent], s.iloc[-recent:]
    sd = base.std(ddof=1)
    if not sd or math.isnan(sd):
        return None
    return float((last.mean() - base.mean()) / sd)


# ---------------------------------------------------------------------------
# 1. FRED  (point-in-time capable)
# ---------------------------------------------------------------------------
FRED_SERIES = {
    "CPIAUCSL": "CPI all items", "CPILFESL": "Core CPI", "UNRATE": "Unemployment rate",
    "PAYEMS": "Nonfarm payrolls", "DFF": "Fed funds (effective)", "DGS2": "2y Treasury",
    "DGS10": "10y Treasury", "T10Y2Y": "10y-2y curve", "NFCI": "Chicago Fed NFCI",
    "BAMLH0A0HYM2": "High-yield OAS (ICE BofA)", "DCOILWTICO": "WTI crude",
    "DTWEXBGS": "Broad US dollar index",
}


def fred_series(series_id: str, start: str = "2015-01-01", as_of: Optional[str] = None) -> pd.Series:
    key = os.environ.get("FRED_API_KEY")
    if not key:
        raise SourceError("FRED_API_KEY not set (free: https://fredaccount.stlouisfed.org/apikey)")
    p = dict(series_id=series_id, api_key=key, file_type="json", observation_start=start)
    if as_of:  # ALFRED vintage: values as they were known on that date
        p.update(realtime_start=as_of, realtime_end=as_of)
    js = _get(REGISTRY["fred"]["endpoint"], p, ttl=3600 * 6)
    obs = js.get("observations", [])
    s = pd.Series({pd.Timestamp(o["date"]): (np.nan if o["value"] in (".", "") else float(o["value"]))
                   for o in obs}, dtype=float).sort_index()
    if as_of:
        s = s[s.index <= pd.Timestamp(as_of)]
    s.name = series_id
    return s


def macro_layer(as_of: Optional[str] = None, fetch: Callable = fred_series) -> Layer:
    L = Layer("macro", None, 0.25)
    try:
        cpi, core, ur = fetch("CPIAUCSL", as_of=as_of), fetch("CPILFESL", as_of=as_of), fetch("UNRATE", as_of=as_of)
        nfci = fetch("NFCI", as_of=as_of)
    except SourceError as e:
        L.error = str(e)
        return L
    pts, ev, asof = 0.0, [], str(cpi.dropna().index[-1].date())

    # Inflation momentum: core 3m annualized vs 12m
    c = core.dropna()
    if len(c) >= 13:
        a3 = ((c.iloc[-1] / c.iloc[-4]) ** 4 - 1) * 100
        a12 = (c.iloc[-1] / c.iloc[-13] - 1) * 100
        if a3 > a12 + 0.5:
            pts -= 0.5
            ev.append(f"Core inflation re-accelerating: 3m annualized {a3:.1f}% vs 12m {a12:.1f}% (hawkish risk)")
        elif a3 < a12 - 0.5:
            pts += 0.5
            ev.append(f"Core inflation cooling: 3m annualized {a3:.1f}% vs 12m {a12:.1f}%")
        else:
            ev.append(f"Core inflation steady: 3m annualized {a3:.1f}% vs 12m {a12:.1f}%")
    # Labor stress (Sahm-style): 3m avg unemployment minus 12m low of 3m avg
    u = ur.dropna()
    if len(u) >= 15:
        m3 = u.rolling(3).mean()
        sahm = m3.iloc[-1] - m3.iloc[-13:-1].min()
        if sahm >= 0.5:
            pts -= 1.0
            ev.append(f"Labor market recession signal: Sahm-style gap {sahm:.2f} pp (>= 0.50)")
        elif sahm >= 0.3:
            pts -= 0.5
            ev.append(f"Labor market softening: Sahm-style gap {sahm:.2f} pp")
        else:
            pts += 0.5
            ev.append(f"Labor market stable: Sahm-style gap {sahm:.2f} pp")
    # Financial conditions
    n = nfci.dropna()
    if len(n) >= 5:
        chg = n.iloc[-1] - n.iloc[-5]
        if n.iloc[-1] < 0:
            pts += 0.5
        else:
            pts -= 0.5
        if chg > 0.10:
            pts -= 0.5
        ev.append(f"Financial conditions {'looser' if n.iloc[-1] < 0 else 'tighter'} than average "
                  f"(NFCI {n.iloc[-1]:+.2f}, 4-wk change {chg:+.2f})")
    # Credit spreads (ICE data -> check_terms)
    try:
        hy = fetch("BAMLH0A0HYM2", as_of=as_of).dropna()
        z = _z_last(hy.iloc[-260:], 5)
        if z is not None:
            if z > 1.0:
                pts -= 1.0
                L.evidence.append(Evidence(f"Credit stress rising: high-yield spreads widening (z {z:+.1f})",
                                           "fred", "check_terms", asof))
            elif z < -0.5:
                pts += 0.5
                L.evidence.append(Evidence(f"Credit calm: high-yield spreads tightening (z {z:+.1f})",
                                           "fred", "check_terms", asof))
    except SourceError:
        pass
    L.score = _clip(pts)
    L.evidence = [Evidence(t, "fred", "client_ok", asof) for t in ev] + L.evidence
    return L


# ---------------------------------------------------------------------------
# 2. Cboe volatility regime
# ---------------------------------------------------------------------------
def cboe_series(sym: str) -> pd.Series:
    txt = _get(REGISTRY["cboe"]["endpoint"].format(SYM=sym), ttl=3600 * 3, kind="text")
    from io import StringIO
    df = pd.read_csv(StringIO(txt))
    df.columns = [c.strip().upper() for c in df.columns]
    dcol = "DATE" if "DATE" in df.columns else df.columns[0]
    vcol = "CLOSE" if "CLOSE" in df.columns else df.columns[-1]
    s = pd.Series(pd.to_numeric(df[vcol], errors="coerce").values,
                  index=pd.to_datetime(df[dcol], errors="coerce")).dropna().sort_index()
    s.name = sym
    return s


def vol_layer(fetch: Callable = cboe_series) -> Layer:
    L = Layer("vol", None, 0.15)
    try:
        vix, v3m = fetch("VIX"), fetch("VIX3M")
    except SourceError as e:
        L.error = str(e)
        return L
    j = pd.concat([vix, v3m], axis=1, join="inner").dropna()
    if j.empty:
        L.error = "no overlapping VIX/VIX3M data"
        return L
    ratio = j.iloc[-1, 0] / j.iloc[-1, 1]
    pct = float((vix.iloc[-252:] <= vix.iloc[-1]).mean() * 100)
    if ratio > 1.0:
        sc, txt = -1.5, f"Volatility curve inverted (VIX/VIX3M {ratio:.2f}): market pricing near-term stress"
    elif ratio > 0.92:
        sc, txt = -0.5, f"Volatility curve flattening (VIX/VIX3M {ratio:.2f}): caution"
    else:
        sc, txt = 0.5, f"Volatility curve normal (VIX/VIX3M {ratio:.2f}): calm backdrop"
    L.score = sc
    asof = str(j.index[-1].date())
    L.evidence = [Evidence(txt, "cboe", "check_terms", asof),
                  Evidence(f"VIX at {pct:.0f}th percentile of the past year "
                           f"({'options relatively rich' if pct > 70 else 'options relatively cheap' if pct < 30 else 'mid-range'})",
                           "cboe", "check_terms", asof)]
    return L


# ---------------------------------------------------------------------------
# 3. Economic calendar (events inside the option's life)
# ---------------------------------------------------------------------------
def _num(s) -> Optional[float]:
    """'0.3%' -> 0.3 ; '180K' -> 180000 ; '-1.2B' -> -1.2e9."""
    if s is None:
        return None
    m = re.match(r"^\s*([<>]?)(-?\d+(?:\.\d+)?)\s*([%KMBT]?)", str(s))
    if not m:
        return None
    v = float(m.group(2))
    return v * {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}.get(m.group(3), 1)


def econ_calendar(country: str = "USD", impacts=("High",)) -> list[dict]:
    js = _get(REGISTRY["econ_calendar"]["endpoint"], ttl=1800)
    out = []
    for e in js if isinstance(js, list) else []:
        if e.get("country") != country or e.get("impact") not in impacts:
            continue
        t = pd.to_datetime(e.get("date"), utc=True, errors="coerce")
        if pd.isna(t):
            continue
        out.append(dict(time=t.to_pydatetime(), title=e.get("title", ""), impact=e.get("impact"),
                        forecast=e.get("forecast") or None, previous=e.get("previous") or None))
    return sorted(out, key=lambda d: d["time"])


def events_in_window(dte: int, fetch: Callable = econ_calendar, now: Optional[dt.datetime] = None) -> list[dict]:
    now = now or _now()
    end = now + dt.timedelta(days=dte)
    try:
        evs = fetch()
    except SourceError:
        return []
    return [e for e in evs if now <= e["time"] <= end]


def surprise(actual, forecast) -> Optional[float]:
    a, f = _num(actual), _num(forecast)
    if a is None or f is None:
        return None
    return a - f


# ---------------------------------------------------------------------------
# 4. GDELT (news volume / tone) + geopolitical themes + AI-GPR
# ---------------------------------------------------------------------------
GDELT = REGISTRY["gdelt"]["endpoint"]


def _gdelt_window(params: dict, timespan: str, end: Optional[dt.datetime]):
    if end is None:
        params["timespan"] = timespan
    else:  # point-in-time window for backtests
        days = int(re.sub(r"\D", "", timespan) or 30) * (30 if timespan.endswith("m") else 1)
        params["enddatetime"] = end.strftime("%Y%m%d%H%M%S")
        params["startdatetime"] = (end - dt.timedelta(days=days)).strftime("%Y%m%d%H%M%S")


def gdelt_timeline(query: str, mode: str = "timelinetone", timespan: str = "30d",
                   end: Optional[dt.datetime] = None, english_only: bool = True) -> pd.Series:
    q = (f"({query})" if " OR " in query and not query.lstrip().startswith("(") else query) + (" sourcelang:english" if english_only else "")
    p = dict(query=q, mode=mode, format="json", timelinesmooth=0)
    _gdelt_window(p, timespan, end)
    js = _get(GDELT, p, ttl=900)
    tl = js.get("timeline") or []
    if not tl:
        return pd.Series(dtype=float)
    data = tl[0].get("data", [])
    s = pd.Series({pd.to_datetime(d["date"], format="%Y%m%dT%H%M%SZ", utc=True): float(d["value"])
                   for d in data}, dtype=float).sort_index()
    # resample to daily so z-scores compare days, not 15-min bins
    return s.resample("1D").mean().dropna()


def gdelt_articles(query: str, n: int = 75, timespan: str = "3d", english_only: bool = True) -> list[dict]:
    q = (f"({query})" if " OR " in query and not query.lstrip().startswith("(") else query) + (" sourcelang:english" if english_only else "")
    p = dict(query=q, mode="artlist", format="json", maxrecords=min(n, 250), sort="datedesc", timespan=timespan)
    js = _get(GDELT, p, ttl=900)
    return js.get("articles", []) or []


GEO_THEMES = {
    "Middle East / oil supply": dict(
        query='(Iran OR Israel OR "Strait of Hormuz" OR "Red Sea" OR OPEC OR Saudi) (oil OR tanker OR attack OR strike OR sanctions)',
        exposure={"energy": 1.0, "defense": 0.5, "airlines": -1.0, "broad_market": -0.5, "gold": 0.5}),
    "Russia / Ukraine / NATO": dict(
        query='(Russia OR Ukraine OR NATO) (attack OR missile OR offensive OR escalation OR sanctions)',
        exposure={"defense": 1.0, "energy": 0.5, "europe": -1.0, "broad_market": -0.5, "gold": 0.5}),
    "China / Taiwan / chips": dict(
        query='(China OR Taiwan OR Beijing) (semiconductor OR chips OR "export controls" OR military OR blockade)',
        exposure={"semis": -1.0, "broad_market": -0.5, "defense": 0.5}),
    "Tariffs / trade war": dict(
        query='(tariff OR tariffs OR "trade war" OR "export controls" OR retaliation)',
        exposure={"broad_market": -0.5, "industrials": -0.5, "semis": -0.5, "retail": -0.5}),
    "US fiscal / political shock": dict(
        query='("government shutdown" OR "debt ceiling" OR "credit rating downgrade" OR "Treasury default")',
        exposure={"broad_market": -0.5, "gold": 0.5}),
}

SECTOR_OF = {
    **{t: "energy" for t in ["XLE", "XOP", "USO", "OIH", "XOM", "CVX", "OXY", "COP", "VLO", "MPC", "PSX", "SLB", "HAL"]},
    **{t: "defense" for t in ["ITA", "XAR", "LMT", "NOC", "RTX", "GD", "LHX"]},
    **{t: "semis" for t in ["SMH", "SOXX", "NVDA", "AMD", "TSM", "AVGO", "INTC", "MU", "QCOM", "AMAT", "LRCX", "ASML"]},
    **{t: "airlines" for t in ["JETS", "DAL", "UAL", "AAL", "LUV"]},
    **{t: "gold" for t in ["GLD", "IAU", "GDX", "NEM"]},
    **{t: "industrials" for t in ["XLI", "CAT", "DE", "HON", "GE", "BA"]},
    **{t: "retail" for t in ["XRT", "WMT", "TGT", "COST", "AMZN"]},
    **{t: "europe" for t in ["VGK", "EWG", "EZU", "FEZ"]},
    **{t: "broad_market" for t in ["SPY", "QQQ", "IWM", "DIA", "VOO"]},
}


def theme_tension(theme: str, end: Optional[dt.datetime] = None) -> Optional[dict]:
    q = GEO_THEMES[theme]["query"]
    vol = gdelt_timeline(q, "timelinevol", "30d", end)
    tone = gdelt_timeline(q, "timelinetone", "30d", end)
    zv, zt = _z_last(vol, 2), _z_last(tone, 2)
    if zv is None or zt is None:
        return None
    return dict(theme=theme, vol_z=zv, tone_z=zt, tension=zv - zt,
                last_tone=float(tone.iloc[-1]), as_of=str(vol.index[-1].date()))


def ai_gpr_daily() -> pd.Series:
    from io import StringIO, BytesIO
    try:
        df = pd.read_csv(StringIO(_get(REGISTRY["ai_gpr"]["endpoint"], ttl=3600 * 12, kind="text")))
    except Exception:
        df = pd.read_excel(BytesIO(_get(REGISTRY["ai_gpr"]["fallback"], ttl=3600 * 12, kind="bytes")))
    cols = {c.lower(): c for c in df.columns}
    dcol = next((cols[c] for c in cols if c in ("date", "day")), None) or \
        next((cols[c] for c in cols if "date" in c), df.columns[0])
    pref = [c for c in cols if c in ("ai_gpr", "gpr", "gprd")]
    vcand = pref or [c for c in cols if "gpr" in c and not any(k in c for k in ("threat", "act", "ma", "oil"))]
    if not vcand:
        raise SourceError(f"AI-GPR: no GPR column in {list(df.columns)[:10]}")
    vcol = cols[vcand[0]]
    idx = pd.to_datetime(df[dcol].astype(str), errors="coerce", format="mixed")
    s = pd.Series(pd.to_numeric(df[vcol], errors="coerce").values, index=idx).dropna().sort_index()
    s.name = "GPR"
    return s


def geo_layer(ticker: str, sector: Optional[str] = None, end: Optional[dt.datetime] = None,
              tension_fn: Callable = theme_tension, gpr_fn: Callable = ai_gpr_daily) -> Layer:
    L = Layer("geo", None, 0.15)
    sector = sector or SECTOR_OF.get(ticker.upper(), "broad_market")
    total, used = 0.0, 0
    for theme, cfg in GEO_THEMES.items():
        expo = cfg["exposure"].get(sector, 0.0)
        if sector != "broad_market" and expo == 0.0:
            expo = 0.5 * cfg["exposure"].get("broad_market", 0.0)   # every stock carries some market beta
        if expo == 0.0:
            continue
        try:
            t = tension_fn(theme, end)
        except SourceError as e:
            L.error += f"{theme}: {e}; "
            continue
        if not t:
            continue
        used += 1
        push = _clip(t["tension"] / 2.0, -1, 1)          # >0 = tension rising
        total += expo * push
        if abs(t["tension"]) >= 1.0:
            word = "rising" if t["tension"] > 0 else "easing"
            effect = "tailwind" if expo * push > 0 else "headwind"
            L.evidence.append(Evidence(
                f"{theme}: coverage {word} (volume z {t['vol_z']:+.1f}, tone z {t['tone_z']:+.1f}) "
                f"→ {effect} for {sector.replace('_', ' ')}", "gdelt", "client_ok", t["as_of"]))
    try:
        g = gpr_fn()
        pct = float((g.iloc[-365:] <= g.iloc[-1]).mean() * 100)
        L.evidence.append(Evidence(f"Geopolitical Risk Index at {pct:.0f}th percentile of the past year",
                                   "ai_gpr", "client_ok", str(g.index[-1].date())))
        if pct >= 90 and sector in ("broad_market", "airlines", "europe", "semis"):
            total -= 0.5
        if pct >= 90 and sector in ("defense", "energy", "gold"):
            total += 0.5
    except Exception as e:
        L.error += f"GPR: {e}; "
    if used or L.evidence:
        L.score = _clip(total)
    return L


# ---------------------------------------------------------------------------
# 5. Media bias (cross-spectrum confirmation)
# ---------------------------------------------------------------------------
_BIAS_CACHE: dict[str, str] = {}
WIRE_DOMAINS = {"reuters.com", "apnews.com", "bloomberg.com", "wsj.com", "ft.com", "cnbc.com",
                "marketwatch.com", "barrons.com", "finance.yahoo.com", "investing.com"}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def load_media_bias(override_csv: Optional[str] = None) -> dict[str, str]:
    """Map normalized outlet name -> left|lean_left|center|lean_right|right.
    override_csv (domain,bias) lets you pin domains the name match misses."""
    if _BIAS_CACHE:
        return _BIAS_CACHE
    from io import StringIO
    try:
        df = pd.read_csv(StringIO(_get(REGISTRY["media_bias"]["endpoint"], ttl=86400 * 7, kind="text")))
        rcol = next(c for c in df.columns if c.lower() in ("rating", "bias_rating", "bias"))
        ncol = next(c for c in df.columns if c.lower() in ("news_source", "name", "source"))
        for n, r in zip(df[ncol], df[rcol]):
            r = str(r).lower().replace("-", " ")
            b = ("lean_left" if "lean left" in r else "lean_right" if "lean right" in r else
                 "left" if "left" in r else "right" if "right" in r else "center" if "center" in r else None)
            if b:
                _BIAS_CACHE[_norm(re.sub(r"\(.*?\)", "", str(n)))] = b
    except Exception:
        pass
    if override_csv and Path(override_csv).exists():
        for _, row in pd.read_csv(override_csv).iterrows():
            _BIAS_CACHE[_norm(str(row["domain"]).split(".")[0])] = str(row["bias"])
    return _BIAS_CACHE


def domain_bias(domain: str, table: dict[str, str]) -> Optional[str]:
    d = domain.lower().removeprefix("www.")
    if d in WIRE_DOMAINS:
        return "center"
    label = _norm(d.split(".")[0])
    return table.get(label)


def spectrum_check(articles: list[dict], table: dict[str, str]) -> dict:
    sides = {"left": 0, "center": 0, "right": 0}
    for a in articles:
        b = domain_bias(a.get("domain", ""), table)
        if b in ("left", "lean_left"):
            sides["left"] += 1
        elif b in ("right", "lean_right"):
            sides["right"] += 1
        elif b == "center":
            sides["center"] += 1
    rated = sum(sides.values())
    covered = sum(1 for v in sides.values() if v > 0)
    return dict(sides=sides, rated=rated, confirmed=covered >= 2 and rated >= 3,
                one_sided=rated >= 3 and covered == 1 and sides["center"] == 0)


# ---------------------------------------------------------------------------
# 6. Company news flow (GDELT, client-safe)
# ---------------------------------------------------------------------------
def news_layer(company_query: Optional[str], end: Optional[dt.datetime] = None,
               timeline_fn: Callable = gdelt_timeline, articles_fn: Callable = gdelt_articles,
               bias_fn: Callable = load_media_bias) -> Layer:
    L = Layer("news", None, 0.25)
    if not company_query:
        L.error = "no company_query given"
        return L
    try:
        tone = timeline_fn(company_query, "timelinetone", "30d", end)
        vol = timeline_fn(company_query, "timelinevol", "30d", end)
    except SourceError as e:
        L.error = str(e)
        return L
    zt, zv = _z_last(tone, 2), _z_last(vol, 2)
    if zt is None:
        L.error = "not enough coverage history"
        return L
    sc = _clip(zt / 2.0, -1.5, 1.5)
    asof = str(tone.index[-1].date())
    L.evidence.append(Evidence(
        f"News tone {'improving' if zt > 0 else 'deteriorating'} vs 30-day norm (z {zt:+.1f}, "
        f"latest avg tone {tone.iloc[-1]:+.2f})", "gdelt", "client_ok", asof))
    if zv is not None and zv > 2:
        sc *= 1.3
        L.evidence.append(Evidence(f"Coverage spike: volume z {zv:+.1f} (story is moving the narrative)",
                                   "gdelt", "client_ok", asof))
    try:
        arts = articles_fn(company_query, 75, "3d")
        chk = spectrum_check(arts, bias_fn())
        if chk["confirmed"]:
            L.evidence.append(Evidence("Story reported across the political spectrum (higher confidence)",
                                       "media_bias", "client_ok", asof))
        elif chk["one_sided"]:
            sc *= 0.5
            L.evidence.append(Evidence("Coverage comes mostly from one side of the spectrum (confidence halved)",
                                       "media_bias", "client_ok", asof))
        heads = [a.get("title", "").strip() for a in arts[:3] if a.get("title")]
        for h in heads:
            L.evidence.append(Evidence(f"Headline: {h[:120]}", "gdelt", "client_ok", asof))
    except SourceError:
        pass
    L.score = _clip(sc)
    return L


def finnhub_company_news(ticker: str, days: int = 3) -> list[dict]:
    """PERSONAL USE ONLY (free tier license)."""
    tok = os.environ.get("FINNHUB_TOKEN")
    if not tok:
        raise SourceError("FINNHUB_TOKEN not set")
    to = dt.date.today()
    params = {"symbol": ticker, "from": str(to - dt.timedelta(days=days)), "to": str(to), "token": tok}
    return _get(REGISTRY["finnhub"]["endpoint"], params, ttl=900)


def marketaux_news(ticker: str, days: int = 3) -> list[dict]:
    """PERSONAL USE ONLY unless your plan allows display. Returns entity sentiment -1..+1."""
    tok = os.environ.get("MARKETAUX_TOKEN")
    if not tok:
        raise SourceError("MARKETAUX_TOKEN not set")
    after = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    js = _get(REGISTRY["marketaux"]["endpoint"], dict(symbols=ticker, filter_entities="true", language="en",
                                                      published_after=after, api_token=tok), ttl=1800)
    return js.get("data", [])


def personal_news_layer(ticker: str) -> Layer:
    L = Layer("news_personal", None, 0.10)
    try:
        data = marketaux_news(ticker)
        scores = [e.get("sentiment_score") for a in data for e in a.get("entities", [])
                  if e.get("symbol") == ticker and e.get("sentiment_score") is not None]
        if scores:
            m = float(np.mean(scores))
            L.score = _clip(m * 3)
            L.evidence.append(Evidence(f"Marketaux entity sentiment {m:+.2f} over {len(scores)} mentions",
                                       "marketaux", "personal"))
    except SourceError as e:
        L.error = str(e)
    return L


# ---------------------------------------------------------------------------
# 7. Fundamentals (SEC EDGAR)
# ---------------------------------------------------------------------------
_CIK: dict[str, str] = {}
MATERIAL_8K = {"1.01": ("Material agreement", 0.0), "1.03": ("Bankruptcy", -2.0),
               "2.02": ("Earnings results", 0.0), "2.05": ("Restructuring costs", -0.5),
               "2.06": ("Asset impairment", -1.0), "3.01": ("Delisting notice", -1.5),
               "4.02": ("Prior financials unreliable", -1.5), "5.02": ("Executive/director change", -0.25),
               "8.01": ("Other material event", 0.0)}


def sec_cik(ticker: str) -> str:
    if not _CIK:
        js = _get("https://www.sec.gov/files/company_tickers.json", ttl=86400 * 7)
        for v in js.values():
            _CIK[v["ticker"].upper()] = str(v["cik_str"]).zfill(10)
    t = ticker.upper().replace(".", "-")
    if t not in _CIK:
        raise SourceError(f"SEC: no CIK for {ticker} (ETFs have none)")
    return _CIK[t]


def quarterly_eps(units: list[dict]) -> pd.Series:
    rows = []
    for u in units:
        if not (u.get("start") and u.get("end")):
            continue
        d = (pd.Timestamp(u["end"]) - pd.Timestamp(u["start"])).days
        if 80 <= d <= 100:
            rows.append((pd.Timestamp(u["end"]), u.get("filed", ""), float(u["val"])))
    if not rows:
        return pd.Series(dtype=float)
    df = pd.DataFrame(rows, columns=["end", "filed", "val"]).sort_values(["end", "filed"])
    return df.groupby("end")["val"].last()


def eps_yoy(q: pd.Series) -> list[tuple[pd.Timestamp, float]]:
    out = []
    for end, v in q.items():
        prior = q[(q.index >= end - pd.Timedelta(days=380)) & (q.index <= end - pd.Timedelta(days=350))]
        if len(prior) and prior.iloc[0] != 0:
            out.append((end, (v - prior.iloc[0]) / abs(prior.iloc[0]) * 100))
    return out


def fundamentals_layer(ticker: str) -> Layer:
    L = Layer("fundamentals", None, 0.20)
    try:
        cik = sec_cik(ticker)
    except SourceError as e:
        L.error = str(e)
        return L
    pts, have = 0.0, False
    for concept in ("EarningsPerShareDiluted", "EarningsPerShareBasic"):
        try:
            js = _get(f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik}/us-gaap/{concept}.json", ttl=86400)
        except SourceError:
            continue
        units = js.get("units", {}).get("USD/shares", [])
        g = eps_yoy(quarterly_eps(units))
        if g:
            have = True
            end, last = g[-1]
            prev = g[-2][1] if len(g) > 1 else None
            if last >= 25:
                pts += 1.0
                txt = f"Quarterly EPS up {last:.0f}% YoY (meets CANSLIM 'C' >= 25%)"
            elif last >= 0:
                pts += 0.25
                txt = f"Quarterly EPS up {last:.0f}% YoY (below CANSLIM 25% bar)"
            else:
                pts -= 1.0
                txt = f"Quarterly EPS down {abs(last):.0f}% YoY"
            if prev is not None and last > prev + 5:
                pts += 0.5
                txt += f", accelerating from {prev:.0f}%"
            L.evidence.append(Evidence(txt + f" (quarter ended {end.date()})", "sec_edgar", "client_ok", str(end.date())))
            break
    try:
        sub = _get(f"https://data.sec.gov/submissions/CIK{cik}.json", ttl=3600)
        r = sub.get("filings", {}).get("recent", {})
        cutoff = dt.date.today() - dt.timedelta(days=7)
        for form, date, items in zip(r.get("form", []), r.get("filingDate", []), r.get("items", [])):
            if form != "8-K" or dt.date.fromisoformat(date) < cutoff:
                continue
            have = True
            for it in str(items).split(","):
                it = it.strip()
                if it in MATERIAL_8K:
                    name, w = MATERIAL_8K[it]
                    pts += w
                    L.evidence.append(Evidence(f"8-K filed {date}: {name} (item {it})", "sec_edgar", "client_ok", date))
    except SourceError as e:
        L.error += str(e)
    if have:
        L.score = _clip(pts)
    return L


# ---------------------------------------------------------------------------
# 8. Fed communications + EIA oil (context evidence)
# ---------------------------------------------------------------------------
def rss_items(url: str, max_items: int = 10) -> list[dict]:
    root = ET.fromstring(_get(url, ttl=900, kind="bytes").lstrip())
    out = []
    for it in root.iter("item"):
        out.append(dict(title=(it.findtext("title") or "").strip(), link=(it.findtext("link") or "").strip(),
                        published=pd.to_datetime(it.findtext("pubDate"), utc=True, errors="coerce")))
        if len(out) >= max_items:
            break
    return out


def fed_context(hours: int = 48, fetch: Callable = rss_items) -> list[Evidence]:
    try:
        items = fetch(REGISTRY["fed_rss"]["endpoint"])
    except Exception:
        return []
    cut = pd.Timestamp(_now() - dt.timedelta(hours=hours))
    return [Evidence(f"Fed: {i['title']}", "fed_rss", "client_ok", str(i["published"].date()))
            for i in items if pd.notna(i["published"]) and i["published"] >= cut]


def eia_crude_change() -> Optional[Evidence]:
    key = os.environ.get("EIA_API_KEY")
    if not key:
        return None
    p = {"api_key": key, "frequency": "weekly", "data[0]": "value", "facets[series][]": "WCESTUS1",
         "sort[0][column]": "period", "sort[0][direction]": "desc", "length": 60}
    try:
        rows = _get(REGISTRY["eia"]["endpoint"], p, ttl=3600 * 6)["response"]["data"]
    except (SourceError, KeyError):
        return None
    s = pd.Series({r["period"]: float(r["value"]) for r in rows}).sort_index()
    ch = s.diff().dropna()
    if len(ch) < 20:
        return None
    z = (ch.iloc[-1] - ch.iloc[:-1].mean()) / ch.iloc[:-1].std()
    kind = "draw" if ch.iloc[-1] < 0 else "build"
    return Evidence(f"US crude inventories: {kind} of {abs(ch.iloc[-1]) / 1000:.1f}M bbl week of {s.index[-1]} "
                    f"(z {z:+.1f} vs past year)", "eia", "client_ok", s.index[-1])


# ---------------------------------------------------------------------------
# 9. Historical base rates (event study)
# ---------------------------------------------------------------------------
def conditional_forward_returns(close: pd.Series, condition: pd.Series, horizons=(1, 5, 20),
                                declutter: bool = True) -> dict:
    """What happened next on days the condition was true, vs all days.
    close: daily closes; condition: bool Series on the same dates.
    declutter keeps only the first day of each cluster so one episode isn't counted 10 times."""
    close = close.dropna().sort_index()
    cond = condition.reindex(close.index).fillna(False).astype(bool)
    out = {}
    for h in horizons:
        fwd = close.shift(-h) / close - 1
        days = cond[cond].index
        if declutter:
            keep, last = [], None
            for d in days:
                i = close.index.get_loc(d)
                if last is None or i - last > h:
                    keep.append(d)
                    last = i
            days = pd.DatetimeIndex(keep)
        r = fwd.reindex(days).dropna()
        base = fwd.dropna()
        if len(r) == 0:
            out[h] = dict(n=0)
            continue
        out[h] = dict(n=int(len(r)), hit_up=float((r > 0).mean()), median=float(r.median()),
                      p10=float(r.quantile(.1)), p90=float(r.quantile(.9)),
                      base_hit_up=float((base > 0).mean()), base_median=float(base.median()),
                      small_sample=len(r) < 20)
    return out


def base_rate_text(br: dict, label: str) -> str:
    parts = []
    for h, d in br.items():
        if not d.get("n"):
            continue
        parts.append(f"{h}d: up {d['hit_up'] * 100:.0f}% of {d['n']} cases (normal {d['base_hit_up'] * 100:.0f}%), "
                     f"median {d['median'] * 100:+.1f}%, range {d['p10'] * 100:+.1f}%..{d['p90'] * 100:+.1f}%"
                     + (" [small sample]" if d["small_sample"] else ""))
    return f"History when {label}: " + "; ".join(parts) if parts else ""


# ---------------------------------------------------------------------------
# 10. Assemble the thesis
# ---------------------------------------------------------------------------
def build_thesis(ticker: str, direction: str, dte: int, company_query: Optional[str] = None,
                 sector: Optional[str] = None, strategy_reason: str = "", invalidation: str = "",
                 long_premium: bool = True, allow_personal: bool = False,
                 base_rate: Optional[dict] = None, base_rate_label: str = "",
                 layer_fns: Optional[dict] = None) -> Thesis:
    """direction: CALL (bullish) or PUT (bearish). long_premium: buying options (True) or selling (False).
    layer_fns lets tests or backtests swap any layer: keys macro, vol, geo, news, fundamentals, events, fed."""
    direction = direction.upper()
    sign = 1 if direction in ("CALL", "BULL", "LONG") else -1
    f = dict(macro=macro_layer, vol=vol_layer, geo=lambda: geo_layer(ticker, sector),
             news=lambda: news_layer(company_query), fundamentals=lambda: fundamentals_layer(ticker),
             events=lambda: events_in_window(dte), fed=fed_context)
    f.update(layer_fns or {})
    layers = [f["macro"](), f["vol"](), f["geo"](), f["news"](), f["fundamentals"]()]
    if allow_personal:
        layers.append(personal_news_layer(ticker))
    events = f["events"]()
    try:
        extra = list(f["fed"]())
    except Exception:
        extra = []
    if (sector or SECTOR_OF.get(ticker.upper())) == "energy":
        e = eia_crude_change()
        if e:
            extra.append(e)

    live = [l for l in layers if l.score is not None]
    total_w = sum(l.weight for l in layers)
    cov = sum(l.weight for l in live) / total_w if total_w else 0
    bias = sum(l.contribution for l in live) / (sum(l.weight for l in live) or 1)
    aligned = bias * sign

    reasons_for, reasons_against = [], []
    generic = {"macro": "economic backdrop", "vol": "volatility backdrop", "geo": "geopolitical backdrop",
               "news": "news flow", "fundamentals": "company fundamentals", "news_personal": "news sentiment"}
    for l in sorted(live, key=lambda l: -abs(l.contribution)):
        good = l.score * sign > 0.2
        if not good and l.score * sign >= -0.2:
            continue
        full = l.evidence[0].text if l.evidence else generic.get(l.name, l.name)
        safe = next((x.text for x in l.evidence if x.license == "client_ok"),
                    f"{generic.get(l.name, l.name).capitalize()} {'supports' if good else 'works against'} this side")
        (reasons_for if good else reasons_against).append(
            {"layer": l.name, "full": f"[{l.name}] {full}", "client": f"[{l.name}] {safe}"})

    if cov < 0.5:
        verdict = "LOW DATA"
    elif aligned >= 0.4:
        verdict = "SUPPORTED"
    elif aligned <= -0.4:
        verdict = "CONFLICT → WAIT"
    else:
        verdict = "NEUTRAL (strategy only)"
    if events and long_premium and verdict == "SUPPORTED":
        verdict = "SUPPORTED, EVENT RISK"
    side = "bullish" if sign > 0 else "bearish"
    headline = {
        "SUPPORTED": f"Macro, news and fundamentals back the {side} {ticker} setup.",
        "SUPPORTED, EVENT RISK": f"Backdrop supports the {side} {ticker} setup, but a scheduled event lands inside the option's life.",
        "CONFLICT → WAIT": f"The world is leaning against this {side} {ticker} setup. Wait for agreement.",
        "NEUTRAL (strategy only)": f"No macro or news edge either way. {ticker} trade rests on the strategy alone.",
        "LOW DATA": f"Not enough fresh data to form a {ticker} thesis.",
    }[verdict]

    inval = [invalidation] if invalidation else []
    for e in events[:4]:
        tag = f" (forecast {e['forecast']}, previous {e['previous']})" if e.get("forecast") else ""
        inval.append(f"{e['title']} {e['time'].astimezone(NY_TZ).strftime('%a %b %d %I:%M %p ET')}{tag}: a surprise against the thesis invalidates it")
    if events and long_premium:
        inval.append("Long options into a scheduled event: implied volatility usually drops right after it (IV crush)")
    vol_l = next((l for l in layers if l.name == "vol"), None)
    if vol_l and vol_l.score is not None and vol_l.score <= -1.5:
        inval.append("Volatility curve inverted: exit or cut size if it stays inverted")

    br = None
    if base_rate:
        br = dict(label=base_rate_label, stats=base_rate, text=base_rate_text(base_rate, base_rate_label))
    # attach context evidence to a pseudo-layer (unscored)
    if extra:
        layers.append(Layer("context", None, 0.0, extra))
    return Thesis(ticker.upper(), direction, dte, _now().astimezone(NY_TZ).strftime("%Y-%m-%d %I:%M %p ET"), layers, events,
                  round(bias, 2), round(cov, 2), verdict, headline, reasons_for, reasons_against, inval,
                  strategy_reason, allow_personal, br)


# ---------------------------------------------------------------------------
# 11. Telegram formatting (HTML parse mode, <= 4096 chars)
# ---------------------------------------------------------------------------
def format_telegram(t: Thesis, audience: str = "client", max_evidence: int = 8) -> str:
    if audience == "client" and t.personal_data_used:
        raise PermissionError("Thesis used personal-use-only data; rebuild with allow_personal=False for clients.")
    e = lambda x: html.escape(str(x), quote=False)   # Telegram HTML only needs < > & escaped
    icon = {"SUPPORTED": "🟢", "SUPPORTED, EVENT RISK": "🟡", "CONFLICT → WAIT": "🔴",
            "NEUTRAL (strategy only)": "⚪", "LOW DATA": "⚫"}[t.verdict]
    lines = [f"{icon} <b>{e(t.ticker)} {e(t.direction)}</b> · {t.dte} DTE · <b>{e(t.verdict)}</b>",
             f"<i>{e(t.headline)}</i>", ""]
    if t.strategy_reason:
        lines += [f"<b>Setup:</b> {e(t.strategy_reason)}", ""]
    lines.append(f"<b>Thesis score</b> {t.bias_score:+.2f} (−2 bearish … +2 bullish) · data coverage {t.coverage * 100:.0f}%")
    k = "client" if audience == "client" else "full"
    rf, ra = [r[k] for r in t.reasons_for], [r[k] for r in t.reasons_against]
    if rf:
        lines += ["", "<b>Why</b>"] + [f"• {e(r)}" for r in rf[:4]]
    if ra:
        lines += ["", "<b>Against</b>"] + [f"• {e(r)}" for r in ra[:4]]
    ev = [x for l in t.layers for x in l.evidence
          if audience != "client" or x.license == "client_ok"]
    shown = [x for x in ev if not any(x.text in r for r in rf + ra)]
    if shown:
        lines += ["", "<b>Evidence</b>"] + [f"• {e(x.text)}" for x in shown[:max_evidence]]
    if t.base_rate and t.base_rate.get("text"):
        lines += ["", f"<b>Base rate</b> {e(t.base_rate['text'])}"]
    if t.invalidation:
        lines += ["", "<b>What kills it</b>"] + [f"• {e(x)}" for x in t.invalidation[:5]]
    used = sorted({x.source for l in t.layers for x in l.evidence})
    cites = [REGISTRY[s]["cite"] for s in used if "cite" in REGISTRY.get(s, {})]
    lines += ["", f"<i>{e('; '.join(cites))}</i>" if cites else "", f"<i>{e(DISCLAIMER)}</i>", f"<code>{t.created}</code>"]
    msg = "\n".join(x for x in lines if x is not None)
    return msg[:4090]


def polish_with_claude(t: Thesis, model: str = "claude-sonnet-5-5") -> str:
    """Optional: rewrite the thesis as 3-4 plain sentences using ONLY the facts given."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise SourceError("ANTHROPIC_API_KEY not set")
    facts = json.dumps({k: v for k, v in t.to_dict().items() if k != "layers"} |
                       {"evidence": [x.text for l in t.layers for x in l.evidence if x.license == "client_ok"]},
                       default=str)
    body = {"model": model, "max_tokens": 300,
            "system": "Rewrite the trade thesis in 3-4 plain sentences for retail traders. Use ONLY the facts in "
                      "the JSON. Add no new facts, numbers, predictions or advice. Keep the verdict unchanged.",
            "messages": [{"role": "user", "content": facts}]}
    r = requests.post("https://api.anthropic.com/v1/messages", json=body, timeout=60,
                      headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    if r.status_code != 200:
        raise SourceError(f"Anthropic API: HTTP {r.status_code} {r.text[:200]}")
    return "".join(b.get("text", "") for b in r.json().get("content", []))


def health_check() -> dict:
    """Run once on your Mac/Colab after setting keys: tells you which sources answer."""
    checks = {
        "fred": lambda: fred_series("DFF", start="2026-01-01").iloc[-1],
        "cboe": lambda: cboe_series("VIX").iloc[-1],
        "gdelt": lambda: len(gdelt_timeline("Federal Reserve", "timelinevol", "7d")),
        "ai_gpr": lambda: ai_gpr_daily().iloc[-1],
        "econ_calendar": lambda: len(econ_calendar()),
        "fed_rss": lambda: len(rss_items(REGISTRY["fed_rss"]["endpoint"])),
        "sec_edgar": lambda: sec_cik("MSFT"),
        "media_bias": lambda: len(load_media_bias()),
        "eia": lambda: (eia_crude_change() or Evidence("no key", "eia", "")).text,
    }
    out = {}
    for k, fn in checks.items():
        try:
            out[k] = f"OK ({fn()})"
        except Exception as e:
            out[k] = f"FAIL: {str(e)[:120]}"
    return out


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "health":
        for k, v in health_check().items():
            print(f"{k:14s} {v}")
    elif len(sys.argv) > 2:
        th = build_thesis(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 21,
                          company_query=sys.argv[4] if len(sys.argv) > 4 else None)
        print(format_telegram(th, audience="client"))
    else:
        print("usage: python thesis_sources.py health\n"
              "       python thesis_sources.py XLE CALL 21 '\"Exxon\" OR \"oil prices\"'")
