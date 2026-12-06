"""Collect stories from Google News, filter junk, merge duplicates, drop repeats, fetch article text."""
import datetime as dt
import html
import re
from urllib.parse import quote_plus, urlparse

import feedparser
import requests
import trafilatura
from googlenewsdecoder import gnewsdecoder

import config

UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept-Language": "en-AU,en;q=0.9",
}

STOPWORDS = set(
    "a an the and or of to in on for at by with from as is are was were be been it its this that "
    "after over into than up down out new says said will could would can may amid how why what "
    "who when s".split()
)

MATCH_THRESHOLD = 0.5   # share of title words two headlines need in common to count as one story
ARTICLE_CHARS = 5000    # how much of each article Claude reads

# Headlines that are almost always retail, quote or machine written pages
JUNK_TITLE = re.compile(
    r"stock price prediction|price target|price today|share price forecast|seasonal returns|"
    r"company profile and facts|buys back [\d,]+ shares|shares? (?:slide|jump|rise|fall|surge|sink)s? [\d.]+%|"
    r"\betfs? investing in\b|stock list|what's behind the (?:drop|rise|move)|top \d+ (?:asx|stocks)|"
    r"\b(?:otc|nasdaq|nyse|pink)\s*:|\bADR\b",
    re.I,
)
JUNK_URL = re.compile(r"/quote/|/symbols?/|/price/|/stocks\?|/forecast|/seasonality|/etfs?/", re.I)
ASX_CODE = re.compile(r"\(ASX:\s*([A-Z0-9]{3,4})\)")


def title_words(title: str) -> frozenset:
    words = re.findall(r"[a-z0-9$%]+", title.lower())
    return frozenset(w for w in words if w not in STOPWORDS and len(w) > 1)


def similarity(a, b) -> float:
    a, b = frozenset(a), frozenset(b)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def is_blocked(text: str, blocked: list[str]) -> bool:
    text = text.lower()
    return any(b in text for b in blocked)


def is_junk(item: dict, coverage_tickers: set[str], blocked: list[str]) -> str | None:
    """Returns why an item is junk, or None if it is fine."""
    if is_blocked(f"{item['source']} {item.get('url', '')}", blocked):
        return "blocked site"
    if JUNK_TITLE.search(item["title"]):
        return "retail or quote page"
    if JUNK_URL.search(item.get("url", "")):
        return "quote page"
    codes = set(ASX_CODE.findall(item["title"]))
    if codes and not codes & coverage_tickers:
        return "about another ASX stock"
    return None


def _clean_title(title: str, source: str) -> str:
    suffix = f" - {source}"
    if source and title.endswith(suffix):
        title = title[: -len(suffix)]
    return html.unescape(title).strip()


def fetch_query(query: str, now_utc: dt.datetime) -> list[dict]:
    url = (
        "https://news.google.com/rss/search?q="
        + quote_plus(f"{query} when:1d")
        + "&hl=en-AU&gl=AU&ceid=AU:en"
    )
    try:
        resp = requests.get(url, headers=UA, timeout=20)
        resp.raise_for_status()
    except requests.RequestException as exc:
        print(f"  ! query failed: {query} ({exc})")
        return []
    feed = feedparser.parse(resp.content)
    items = []
    cutoff = now_utc - dt.timedelta(hours=config.LOOKBACK_HOURS)
    for entry in feed.entries[: config.RESULTS_PER_QUERY]:
        if not entry.get("published_parsed"):
            continue
        published = dt.datetime(*entry.published_parsed[:6], tzinfo=dt.timezone.utc)
        if published < cutoff:
            continue
        source = entry.get("source", {}).get("title", "") or ""
        items.append({
            "title": _clean_title(entry.get("title", ""), source),
            "source": source,
            "source_site": entry.get("source", {}).get("href", "") or "",
            "link": entry.get("link", ""),
            "published": published.isoformat(),
            "query": query,
        })
    return items


def collect_group(group: dict, coverage: dict, now_utc: dt.datetime) -> list[dict]:
    queries = [f"\"{c['name']}\"" for c in group["companies"].values()]
    for c in group["companies"].values():
        queries += [f"\"{a}\"" for a in c["aliases"][:2] if a.lower() not in c["name"].lower()]
    queries += group["themes"]

    tickers = {t for g in coverage["groups"] for t in g["companies"]}
    items, dropped = [], 0
    for query in dict.fromkeys(queries):
        for item in fetch_query(query, now_utc):
            item["url"] = item["source_site"]
            if is_junk(item, tickers, coverage["blocked"]):
                dropped += 1
            else:
                items.append(item)
    print(f"  {len(queries)} searches, {len(items)} results kept, {dropped} junk dropped")
    return items


def merge_duplicates(items: list[dict]) -> list[dict]:
    """Group the same story from different outlets. Newest copy leads, others go to 'also'."""
    stories: list[dict] = []
    for item in sorted(items, key=lambda i: i["published"], reverse=True):
        words = title_words(item["title"])
        for story in stories:
            if item["link"] == story["link"] or similarity(words, story["words"]) >= MATCH_THRESHOLD:
                if item["source"] not in {story["source"], *[a["source"] for a in story["also"]]}:
                    story["also"].append(item)
                break
        else:
            stories.append({**item, "words": words, "also": []})
    return stories


def drop_already_sent(stories: list[dict], sent: list[dict], today: dt.date) -> list[dict]:
    window_start = today - dt.timedelta(days=config.REPEAT_WINDOW_DAYS)
    recent = [s["words"] for s in sent if dt.date.fromisoformat(s["date"]) >= window_start]
    return [
        s for s in stories
        if not any(similarity(s["words"], old) >= MATCH_THRESHOLD for old in recent)
    ]


def tag_tickers(story: dict, group: dict) -> list[str]:
    """Tickers whose name or alias appears in the headline, matched as whole words."""
    hits = []
    for ticker, c in group["companies"].items():
        for name in [c["name"], *c["aliases"]]:
            if re.search(rf"(?<![A-Za-z]){re.escape(name)}(?![A-Za-z])", story["title"], re.I):
                hits.append(ticker)
                break
    return hits


def _extract(url: str) -> tuple[str | None, str | None]:
    """Returns (text, publish date as YYYY-MM-DD) for an article, or Nones."""
    try:
        resp = requests.get(url, headers=UA, timeout=15)
        if resp.status_code != 200:
            return None, None
        doc = trafilatura.bare_extraction(resp.text, url=url, with_metadata=True)
    except Exception:
        return None, None
    if doc is None:
        return None, None
    get = (lambda k: doc.get(k)) if isinstance(doc, dict) else (lambda k: getattr(doc, k, None))
    text, date = get("text"), get("date")
    if not text or len(text) < 400:   # too short means a paywall or cookie wall
        text = None
    return (text[:ARTICLE_CHARS] if text else None), date


def attach_article_text(stories: list[dict], coverage: dict, today: dt.date) -> list[dict]:
    """Resolve real links, read each article, and drop stale or blocked ones. Returns survivors."""
    links = []
    for story in stories:
        links.append(story["link"])
        links.extend(a["link"] for a in story["also"][:2])
    try:
        decoded = gnewsdecoder(links, interval=1)
    except Exception as exc:
        print(f"  ! could not resolve Google News links ({exc})")
        decoded = [{"success": False}] * len(links)
    real = {
        link: d.get("decoded_url")
        for link, d in zip(links, decoded)
        if isinstance(d, dict) and d.get("success")
    }
    oldest = today - dt.timedelta(days=coverage["max_article_age_days"])
    tickers = {t for g in coverage["groups"] for t in g["companies"]}
    kept = []
    for story in stories:
        story["text"] = None
        story["url"] = real.get(story["link"], story["link"])
        if is_junk(story, tickers, coverage["blocked"]):
            print(f"  - dropped (site): {story['title'][:70]}")
            continue
        stale = False
        for candidate in [story["link"], *[a["link"] for a in story["also"][:2]]]:
            url = real.get(candidate)
            if not url or is_blocked(url, coverage["blocked"]):
                continue
            text, date = _extract(url)
            if date and candidate == story["link"]:
                try:
                    if dt.date.fromisoformat(date[:10]) < oldest:
                        stale = True
                        break
                except ValueError:
                    pass
            if text:
                story["text"] = text
                break
        if stale:
            print(f"  - dropped (old article): {story['title'][:70]}")
            continue
        kept.append(story)
    return kept
