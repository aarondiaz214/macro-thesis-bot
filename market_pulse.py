"""
market_pulse.py — Macro Thesis bot news monitor (runs on GitHub Actions every 30 min)

What it sends to @MACRO_THESIS_BOT (times are US Central):
  ☀️ Morning brief   weekdays ~7:00   overnight headlines, today's economic events,
                                       volatility / war-tension / macro backdrop, Fed news
  🕐 Hourly digest   weekdays 8:00-3:00  new market-moving headlines since the last hour
  🌙 Evening wrap    weekdays ~4:30   the day's biggest stories + tomorrow's calendar
  🚨 Breaking alert  any run, any day  Fed policy statements, big data releases, and
                                       high-severity headlines confirmed by 2+ outlets

News sources (no repeats: every headline is remembered in state/pulse_state.json):
  GDELT (65 languages, 15-min updates)   Google News RSS (fallback if GDELT throttles)
  Federal Reserve RSS (statements, speeches)   BLS release RSS (CPI, jobs report)
  + backdrop from thesis_sources: econ calendar, VIX/VIX3M, AI-GPR, FRED macro, EIA crude

Environment: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, FRED_API_KEY, EIA_API_KEY, SEC_USER_AGENT
Usage:  python market_pulse.py --mode auto|morning|hourly|evening|breaking [--dry-run]
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote_plus, urlparse
from zoneinfo import ZoneInfo

import requests

import thesis_sources as ts

CT = ZoneInfo("America/Chicago")
UTC = dt.timezone.utc
STATE_PATH = Path(os.environ.get("PULSE_STATE", "state/pulse_state.json"))
CLIENT_MODE = os.environ.get("CLIENT_MODE", "0") == "1"   # 1 = drop Google News (personal-use feed)

THEMES = {
    "Fed & rates": dict(weight=3, icon="🏦",
        q='("Federal Reserve" OR Powell OR "interest rates" OR "rate cut" OR "rate hike" OR "Treasury yields")',
        impact="rates, banks, growth stocks, option IV"),
    "Inflation & jobs": dict(weight=3, icon="📊",
        q='(inflation OR CPI OR "consumer prices" OR "jobs report" OR payrolls OR unemployment OR recession OR GDP)',
        impact="rates, the whole market"),
    "War & geopolitics": dict(weight=3, icon="⚔️",
        q='(war OR missile OR invasion OR airstrike OR ceasefire OR sanctions OR "military strike" OR blockade)',
        impact="energy, defense, gold up; airlines and broad market down"),
    "Oil & energy": dict(weight=2, icon="🛢️",
        q='(OPEC OR "oil prices" OR "crude oil" OR "natural gas" OR refinery OR gasoline)',
        impact="XLE/XOP, refiners, airlines, inflation expectations"),
    "Tariffs & trade": dict(weight=2, icon="🚢",
        q='(tariff OR tariffs OR "trade war" OR "trade deal" OR "export controls")',
        impact="industrials, semis, retail, broad market"),
    "Tech, AI & chips": dict(weight=2, icon="💻",
        q='(Nvidia OR semiconductor OR chipmaker OR "AI spending" OR "data center" OR "artificial intelligence")',
        impact="QQQ, SMH, AI-infrastructure names"),
    "Markets": dict(weight=2, icon="📈",
        q='("stock market" OR "Wall Street" OR "S&P 500" OR Nasdaq OR "Dow Jones" OR selloff OR "market rally")',
        impact="broad market"),
}

HOT_WORDS = ["emergency", "unexpected", "surprise", "plunge", "crash", "soar", "surge", "record high",
             "record low", "halt", "default", "collapse", "invade", "invasion", "attack", "explosion",
             "nuclear", "assassinat", "bankrupt", "downgrade", "rate cut", "rate hike", "cuts rates",
             "raises rates", "ceasefire", "declares war", "trading halt", "circuit breaker", "resigns",
             "shutdown", "blockade", "sanction", "tariff"]
SEVERE = {"emergency", "invade", "invasion", "attack", "explosion", "nuclear", "assassinat", "default",
          "collapse", "crash", "declares war", "trading halt", "circuit breaker", "blockade",
          "rate cut", "rate hike", "cuts rates", "raises rates", "bankrupt"}

QUALITY = {  # domain fragment -> display name
    "reuters": "Reuters", "apnews": "AP", "bloomberg": "Bloomberg", "cnbc": "CNBC", "wsj": "WSJ",
    "ft.com": "Financial Times", "marketwatch": "MarketWatch", "barrons": "Barron's",
    "finance.yahoo": "Yahoo Finance", "nytimes": "NY Times", "washingtonpost": "Washington Post",
    "bbc.": "BBC", "theguardian": "Guardian", "foxbusiness": "Fox Business", "foxnews": "Fox News",
    "cnn.com": "CNN", "npr.org": "NPR", "axios": "Axios", "politico": "Politico", "thehill": "The Hill",
    "aljazeera": "Al Jazeera", "economist": "Economist", "forbes": "Forbes", "businessinsider": "Business Insider",
    "fortune": "Fortune", "investing.com": "Investing.com", "nasdaq.com": "Nasdaq", "usatoday": "USA Today",
    "cbsnews": "CBS News", "nbcnews": "NBC News", "abcnews": "ABC News", "oilprice": "OilPrice",
    "defensenews": "Defense News", "seekingalpha": "Seeking Alpha", "fxstreet": "FXStreet",
    "federalreserve.gov": "Federal Reserve", "bls.gov": "BLS", "sec.gov": "SEC", "treasury.gov": "Treasury",
}
STOP = set("the a an of to in on for and or with as at by from is are was be after amid over into its it this "
           "that new says said will could may more than up down us u.s. report reports".split())

FED_FEEDS = {"policy": "https://www.federalreserve.gov/feeds/press_monetary.xml",
             "speeches": "https://www.federalreserve.gov/feeds/speeches_and_testimony.xml"}
BLS_FEED = "https://www.bls.gov/feed/bls_latest.rss"
BLS_MAJOR = ("Consumer Price Index", "Employment Situation", "Producer Price Index", "Job Openings",
             "Employment Cost Index", "Real Earnings")


# ---------------------------------------------------------------- state
def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except ValueError:
            pass
    return {"seen": {}, "recent": [], "sent": {}, "day_log": [], "feeds_seen": {}}


def save_state(st: dict, now: dt.datetime):
    cutoff = (now - dt.timedelta(days=3)).isoformat()
    st["seen"] = {k: v for k, v in st["seen"].items() if v >= cutoff}
    st["recent"] = [r for r in st["recent"] if r[1] >= (now - dt.timedelta(hours=36)).isoformat()][-800:]
    st["sent"] = {k: v for k, v in st["sent"].items() if v >= cutoff}
    st["day_log"] = [d for d in st["day_log"] if d["t"] >= (now - dt.timedelta(hours=30)).isoformat()][-300:]
    for k in st["feeds_seen"]:
        st["feeds_seen"][k] = st["feeds_seen"][k][-200:]
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(st, indent=1, sort_keys=True))


# ---------------------------------------------------------------- helpers
def tokens(title: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) > 2 and w not in STOP}


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def key(title: str) -> str:
    return hashlib.sha1(" ".join(sorted(tokens(title))).encode()).hexdigest()[:16]


def quality_name(domain_or_name: str):
    d = (domain_or_name or "").lower()
    for frag, name in QUALITY.items():
        if frag in d or name.lower() == d:
            return name
    return None


def hot_hits(title: str):
    t = title.lower()
    return [w for w in HOT_WORDS if w in t]


# ---------------------------------------------------------------- collectors
def from_gdelt(theme: str, timespan: str) -> list[dict]:
    arts = ts.gdelt_articles(THEMES[theme]["q"], n=75, timespan=timespan)
    out = []
    for a in arts:
        src = quality_name(a.get("domain", ""))
        if not src or not a.get("title"):
            continue
        t = ts.pd.to_datetime(a.get("seendate"), format="%Y%m%dT%H%M%SZ", utc=True, errors="coerce")
        out.append(dict(title=a["title"].strip(), url=a.get("url", ""), source=src, domain=a.get("domain", ""),
                        theme=theme, t=(t.isoformat() if t is not ts.pd.NaT else None), via="GDELT"))
    return out


def from_google_news(theme: str, window: str = "1d") -> list[dict]:
    q = THEMES[theme]["q"].strip("()") + f" when:{window}"
    url = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=en-US&gl=US&ceid=US:en"
    out = []
    for it in ts.rss_items(url, max_items=40):
        title = it["title"]
        m = re.match(r"^(.*) - ([^-]+)$", title)
        head, src_name = (m.group(1).strip(), m.group(2).strip()) if m else (title, "")
        src = quality_name(src_name)
        if not src:
            continue
        out.append(dict(title=head, url=it["link"], source=src, domain=src_name, theme=theme,
                        t=(it["published"].isoformat() if ts.pd.notna(it["published"]) else None), via="Google News"))
    return out


def from_feeds(st: dict) -> tuple[list[dict], list[dict]]:
    """New items from Fed + BLS feeds. Returns (items, breaking_items)."""
    items, breaking = [], []
    feeds = [("fed_policy", FED_FEEDS["policy"]), ("fed_speeches", FED_FEEDS["speeches"]), ("bls", BLS_FEED)]
    for name, url in feeds:
        try:
            rows = ts.rss_items(url, max_items=15)
        except Exception as e:
            items.append(dict(error=f"{name}: {str(e)[:60]}"))
            continue
        seen = st["feeds_seen"].setdefault(name, [])
        first_run = not seen
        for r in rows:
            if r["link"] in seen:
                continue
            seen.append(r["link"])
            if first_run:            # don't flood on the very first run
                continue
            src = "Federal Reserve" if name.startswith("fed") else "BLS"
            row = dict(title=r["title"], url=r["link"], source=src, theme="Fed & rates" if src != "BLS" else "Inflation & jobs",
                       t=(r["published"].isoformat() if ts.pd.notna(r["published"]) else None), via=src, official=True)
            items.append(row)
            if name == "fed_policy" or (name == "bls" and any(k in r["title"] for k in BLS_MAJOR)):
                breaking.append(row)
    return items, breaking


def collect(st: dict, window_hours: int, now: dt.datetime) -> tuple[list[dict], list[str]]:
    """Pull every theme from GDELT, top up from Google News, return (articles, source_errors)."""
    arts, errors = [], []
    span = f"{max(window_hours, 1)}h" if window_hours <= 24 else "2d"
    gdelt_down = False
    for theme in THEMES:
        got = []
        if not gdelt_down:
            try:
                got = from_gdelt(theme, span)
            except ts.SourceError as e:
                gdelt_down = True
                errors.append(f"GDELT throttled ({str(e)[:40]}…), using Google News")
        if not CLIENT_MODE and len(got) < 3:
            try:
                got += from_google_news(theme, "1d" if window_hours <= 24 else "2d")
            except Exception as e:
                errors.append(f"Google News {theme}: {str(e)[:40]}")
        arts += got
    cut = (now - dt.timedelta(hours=window_hours)).isoformat()
    arts = [a for a in arts if not a.get("t") or a["t"] >= cut]
    return arts, errors


def cluster(arts: list[dict]) -> list[dict]:
    """Merge the same story from different outlets; score it."""
    clusters = []
    for a in arts:
        tk = tokens(a["title"])
        for c in clusters:
            if jaccard(tk, c["tokens"]) >= 0.5:
                c["items"].append(a)
                c["tokens"] |= tk
                break
        else:
            clusters.append(dict(tokens=set(tk), items=[a]))
    out = []
    for c in clusters:
        lead = sorted(c["items"], key=lambda x: (x.get("official", False), x["source"] in ("Reuters", "AP", "Bloomberg")),
                      reverse=True)[0]
        sources = sorted({i["source"] for i in c["items"]})
        hits = hot_hits(lead["title"])
        severe = any(h in SEVERE for h in hits)
        w = THEMES.get(lead["theme"], {}).get("weight", 1)
        score = w + 1.5 * len(hits) + 1.0 * min(len(sources) - 1, 4) + (2 if lead.get("official") else 0)
        out.append(dict(lead=lead, sources=sources, n=len(sources), hits=hits, severe=severe, score=score,
                        key=key(lead["title"]), tokens=c["tokens"]))
    return sorted(out, key=lambda c: -c["score"])


def only_new(clusters: list[dict], st: dict, now: dt.datetime) -> list[dict]:
    recent = [(set(r[0]), r[1]) for r in st["recent"]]
    fresh = []
    for c in clusters:
        if c["key"] in st["seen"] or any(jaccard(c["tokens"], r[0]) >= 0.5 for r in recent):
            continue
        fresh.append(c)
    return fresh


def remember(clusters: list[dict], st: dict, now: dt.datetime):
    for c in clusters:
        st["seen"][c["key"]] = now.isoformat()
        st["recent"].append([sorted(c["tokens"]), now.isoformat()])
        L = c["lead"]
        st["day_log"].append(dict(title=L["title"], url=L["url"], source=L["source"], theme=L["theme"],
                                  n=c["n"], score=c["score"], t=now.isoformat()))


def is_breaking(c: dict) -> bool:
    if c["lead"].get("official"):
        return False   # official feeds handled separately
    return c["severe"] and c["n"] >= 2


# ---------------------------------------------------------------- formatting
def e(x) -> str:
    return html.escape(str(x), quote=False)


def link(title: str, url: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}">{e(title)}</a>' if url else e(title)


def headline_line(c: dict, show_impact: bool = True) -> str:
    L = c["lead"]
    th = THEMES.get(L["theme"], {})
    extra = f" · {c['n']} outlets" if c["n"] > 1 else ""
    flag = "🚨 " if is_breaking(c) else ""
    line = f"{flag}{th.get('icon', '•')} {link(L['title'], L['url'])} <i>({e(L['source'])}{extra})</i>"
    if show_impact and (c["severe"] or c["score"] >= 5):
        line += f"\n    ↳ <i>watch: {e(th.get('impact', 'broad market'))}</i>"
    return line


def events_block(events: list[dict], title: str) -> list[str]:
    if not events:
        return []
    lines = [f"<b>{title}</b>"]
    for ev in events[:8]:
        tag = f" (forecast {e(ev['forecast'])}, prior {e(ev['previous'])})" if ev.get("forecast") else ""
        lines.append(f"• {ev['time'].astimezone(CT).strftime('%a %I:%M %p CT')}: {e(ev['title'])}{tag}")
    return lines + [""]


def backdrop_lines() -> list[str]:
    out = []
    try:
        v = ts.vol_layer()
        out += [f"• {e(x.text)}" for x in v.evidence]
    except Exception:
        pass
    try:
        g = ts.ai_gpr_daily()
        pct = float((g.iloc[-365:] <= g.iloc[-1]).mean() * 100)
        out.append(f"• Geopolitical Risk Index at {pct:.0f}th percentile of the past year")
    except Exception:
        pass
    try:
        m = ts.macro_layer()
        out += [f"• {e(x.text)}" for x in m.evidence[:3]]
    except Exception:
        pass
    eia = None
    try:
        eia = ts.eia_crude_change()
    except Exception:
        pass
    if eia:
        out.append(f"• {e(eia.text)}")
    return (["<b>Backdrop</b>"] + out + [""]) if out else []


def footer(errors: list[str]) -> list[str]:
    f = []
    if errors:
        f.append("<i>⚠️ " + e("; ".join(dict.fromkeys(errors))[:300]) + "</i>")
    f.append("<i>Sources: GDELT, Google News, Federal Reserve, BLS, FRED, Cboe, AI-GPR, EIA. "
             "Educational research, not investment advice.</i>")
    return f


def calendar_between(start: dt.datetime, end: dt.datetime) -> list[dict]:
    try:
        return [ev for ev in ts.econ_calendar() if start <= ev["time"] <= end]
    except Exception:
        return []


# ---------------------------------------------------------------- message builders
def build_breaking(new: list[dict], feed_breaking: list[dict]) -> str | None:
    hot = [c for c in new if is_breaking(c)]
    if not hot and not feed_breaking:
        return None
    lines = ["🚨 <b>BREAKING: market-moving news</b>", ""]
    for r in feed_breaking:
        lines.append(f"🏛️ {link(r['title'], r['url'])} <i>({e(r['source'])}, official)</i>")
    for c in hot[:5]:
        lines.append(headline_line(c))
    lines += ["", "<i>Re-check open positions and IV before acting. Not investment advice.</i>"]
    return "\n".join(lines)


def build_morning(now, new, feed_items, errors) -> str:
    lines = [f"☀️ <b>Morning Market Brief</b> · {now.strftime('%a %b %d')}", ""]
    day_end = now.replace(hour=23, minute=59)
    lines += events_block(calendar_between(now - dt.timedelta(hours=2), day_end), "Today's US economic events")
    lines += backdrop_lines()
    fed = [r for r in feed_items if "error" not in r]
    if fed:
        lines += ["<b>Official releases</b>"] + [f"🏛️ {link(r['title'], r['url'])} <i>({e(r['source'])})</i>" for r in fed[:5]] + [""]
    lines += ["<b>Top headlines overnight</b>"]
    lines += [headline_line(c) for c in new[:10]] or ["• Quiet night: no major new headlines."]
    return "\n".join(lines + [""] + footer(errors))


def build_hourly(now, new, feed_items, errors) -> str:
    lines = [f"🕐 <b>Hourly Market Update</b> · {now.strftime('%I:%M %p CT')}", ""]
    fed = [r for r in feed_items if "error" not in r]
    if fed:
        lines += [f"🏛️ {link(r['title'], r['url'])} <i>({e(r['source'])})</i>" for r in fed[:4]] + [""]
    if new:
        lines += ["<b>New since last update</b>"] + [headline_line(c) for c in new[:8]]
    else:
        lines += ["• No major new market-moving headlines this hour."]
    lines += [""] + events_block(calendar_between(now, now + dt.timedelta(hours=3)), "Coming up (next 3 hours)")
    return "\n".join(lines + footer(errors))


def build_evening(now, st, new, errors) -> str:
    lines = [f"🌙 <b>Evening Market Wrap</b> · {now.strftime('%a %b %d')}", ""]
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    today = sorted([d for d in st["day_log"] if d["t"] >= start], key=lambda d: -d["score"])
    seen_titles, top = set(), []
    for d in today:
        if d["title"] in seen_titles:
            continue
        seen_titles.add(d["title"])
        top.append(d)
    lines += ["<b>Today's biggest stories</b>"]
    for d in top[:10]:
        icon = THEMES.get(d["theme"], {}).get("icon", "•")
        more = f" · {d['n']} outlets" if d.get("n", 1) > 1 else ""
        lines.append(f"{icon} {link(d['title'], d['url'])} <i>({e(d['source'])}{more})</i>")
    if not top:
        lines.append("• Quiet day: no major stories logged.")
    if new:
        lines += ["", "<b>Late headlines</b>"] + [headline_line(c) for c in new[:5]]
    tomorrow = (now + dt.timedelta(days=1)).replace(hour=0, minute=0)
    lines += [""] + events_block(calendar_between(tomorrow, tomorrow + dt.timedelta(days=1)), "Tomorrow's US economic events")
    return "\n".join(lines + footer(errors))


# ---------------------------------------------------------------- telegram
def send_telegram(text: str, dry: bool = False) -> bool:
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3900:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    if dry:
        for c in chunks:
            print(c, "\n---")
        return True
    tok, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    for c in chunks:
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=30,
                          data={"chat_id": chat, "text": c, "parse_mode": "HTML", "disable_web_page_preview": "true"})
        if not r.ok:   # fall back to plain text if Telegram rejects the HTML
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=30,
                              data={"chat_id": chat, "text": re.sub(r"<[^>]+>", "", c), "disable_web_page_preview": "true"})
        if not r.ok:
            raise RuntimeError(f"Telegram send failed: {r.status_code} {r.text[:200]}")
    return True


# ---------------------------------------------------------------- scheduler
def pick_mode(now: dt.datetime, st: dict) -> str:
    """Decide what this run should send, so late GitHub cron runs still deliver each slot once."""
    if now.weekday() >= 5:
        return "breaking"
    d, h, m = now.strftime("%Y-%m-%d"), now.hour, now.minute
    if not st["sent"].get(f"morning:{d}") and 7 <= h < 11:
        return "morning"
    if 8 <= h <= 15 and not st["sent"].get(f"hourly:{d}T{h:02d}"):
        return "hourly"
    if not st["sent"].get(f"evening:{d}") and ((h == 16 and m >= 30) or 17 <= h < 19):
        return "evening"
    return "breaking"


def run(mode: str = "auto", dry: bool = False, now: dt.datetime | None = None) -> dict:
    now = (now or dt.datetime.now(UTC)).astimezone(CT)
    st = load_state()
    if mode == "auto":
        mode = pick_mode(now, st)
    window = {"morning": 16, "hourly": 2, "evening": 10, "breaking": 2}[mode]
    arts, errors = collect(st, window, now)
    feed_items, feed_breaking = from_feeds(st)
    errors += [f["error"] for f in feed_items if "error" in f]
    clusters = cluster(arts)
    new = only_new(clusters, st, now)
    sent = []

    alert = build_breaking(new, feed_breaking)
    if alert and mode == "breaking":
        send_telegram(alert, dry)
        sent.append("breaking")
    if mode == "morning":
        send_telegram(build_morning(now, new, feed_items, errors), dry)
        st["sent"][f"morning:{now:%Y-%m-%d}"] = now.isoformat()
        if now.hour == 8:   # a late morning run also counts as the 8:00 hourly
            st["sent"][f"hourly:{now:%Y-%m-%d}T08"] = now.isoformat()
        sent.append("morning")
    elif mode == "hourly":
        if alert:
            send_telegram(alert, dry)
            sent.append("breaking")
        send_telegram(build_hourly(now, new, feed_items, errors), dry)
        st["sent"][f"hourly:{now:%Y-%m-%d}T{now.hour:02d}"] = now.isoformat()
        sent.append("hourly")
    elif mode == "evening":
        send_telegram(build_evening(now, st, new, errors), dry)
        st["sent"][f"evening:{now:%Y-%m-%d}"] = now.isoformat()
        sent.append("evening")

    # breaking-only runs remember only what they alerted on, so the next digest still lists the rest
    remember(new if mode != "breaking" else [c for c in new if is_breaking(c)], st, now)
    save_state(st, now)
    summary = dict(mode=mode, articles=len(arts), stories=len(clusters), new=len(new), sent=sent, errors=errors)
    print(json.dumps(summary))
    return summary


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="auto", choices=["auto", "morning", "hourly", "evening", "breaking"])
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    try:
        run(a.mode, a.dry_run)
    except Exception as ex:   # make failures visible in GitHub (red X + email)
        print(f"FAILED: {ex}", file=sys.stderr)
        raise
