"""Collect stories from Google News, merge duplicates, drop repeats, fetch article text."""
import datetime as dt
import html
import re
from urllib.parse import quote_plus

import feedparser
import requests
import trafilatura
from googlenewsdecoder import gnewsdecoder

import config

UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    )
}

STOPWORDS = set(
    "a an the and or of to in on for at by with from as is are was were be been it its this that "
    "after over into than up down out new says said will could would can may amid how why what "
    "who when s".split()
)

MATCH_THRESHOLD = 0.5   # share of title words two headlines need in common to count as one story
ARTICLE_CHARS = 5000    # how much of each article Claude reads


def title_words(title: str) -> frozenset:
    words = re.findall(r"[a-z0-9$%]+", title.lower())
    return frozenset(w for w in words if w not in STOPWORDS and len(w) > 1)


def similarity(a: frozenset, b: frozenset) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _clean_title(title: str, source: str) -> str:
    suffix = f" - {source}"
    if source and title.endswith(suffix):
        title = title[: -len(suffix)]
    return html.unescape(title).strip()


def fetch_query(query: str, now_utc: dt.datetime) -> list[dict]:
    url = (
        "https://news.google.com/rss/search?q="
        + quote_plus(f"{query} when:2d")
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
        source = entry.get("source", {}).get("title", "") or ""
        if not entry.get("published_parsed"):
            continue
        published = dt.datetime(*entry.published_parsed[:6], tzinfo=dt.timezone.utc)
        if published < cutoff:
            continue
        title = _clean_title(entry.get("title", ""), source)
        items.append(
            {
                "title": title,
                "source": source,
                "link": entry.get("link", ""),
                "published": published.isoformat(),
                "query": query,
            }
        )
    return items


def collect_group(group: dict, now_utc: dt.datetime) -> list[dict]:
    items = []
    for query in group["queries"]:
        found = fetch_query(query, now_utc)
        print(f"  {len(found):3d}  {query}")
        items.extend(found)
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
    recent = [
        frozenset(s["words"])
        for s in sent
        if dt.date.fromisoformat(s["date"]) >= window_start
    ]
    return [
        s for s in stories
        if not any(similarity(s["words"], old) >= MATCH_THRESHOLD for old in recent)
    ]


def _extract(url: str) -> str | None:
    try:
        resp = requests.get(url, headers=UA, timeout=15)
        if resp.status_code != 200:
            return None
        text = trafilatura.extract(resp.text, include_comments=False, include_tables=False)
    except Exception:
        return None
    if not text or len(text) < 400:   # too short means a paywall or cookie wall
        return None
    return text[:ARTICLE_CHARS]


def attach_article_text(stories: list[dict]) -> None:
    """Try the lead outlet, then up to two other outlets covering the same story."""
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
    for story in stories:
        story["text"] = None
        story["url"] = real.get(story["link"], story["link"])
        for candidate in [story["link"], *[a["link"] for a in story["also"][:2]]]:
            url = real.get(candidate)
            if url:
                text = _extract(url)
                if text:
                    story["text"] = text
                    break
