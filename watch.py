"""Primary sources checked every morning: ASX announcements, the AGEM index and watched web pages."""
import datetime as dt
import hashlib
import html
import re

import requests
import trafilatura

from news import UA

ASX_API = "https://asx.api.markitdigital.com/asx-research/1.0/companies/{code}/announcements"
ASX_PDF = "https://www.asx.com.au/asx/v2/statistics/displayAnnouncement.do?display=pdf&idsId={ids}"
AGEM_API = "https://agemindex.com/files/home.php"
AGEM_TEXT = "https://agemindex.com/agem/home"
MIN_LINE = 40          # shorter lines are menus and buttons, not content
MAX_LINES_KEPT = 1500
YEAR = re.compile(r"\b20[2-3]\d\b")


def asx_announcements(tickers: list[str], since: dt.datetime) -> tuple[list[dict], list[str]]:
    items, failed = [], []
    for code in tickers:
        try:
            r = requests.get(ASX_API.format(code=code), headers=UA, timeout=20)
            r.raise_for_status()
            data = r.json()["data"]["items"]
        except Exception:
            failed.append(code)
            continue
        for a in data:
            when = dt.datetime.fromisoformat(a["date"].replace("Z", "+00:00"))
            if when < since:
                continue
            ids = (a.get("documentKey") or "").split("-")
            items.append({
                "ticker": code,
                "headline": a["headline"],
                "type": a.get("announcementType", ""),
                "price_sensitive": bool(a.get("isPriceSensitive")),
                "date": when.isoformat(),
                "url": ASX_PDF.format(ids=ids[1]) if len(ids) > 1 else f"https://www.asx.com.au/markets/company/{code}",
            })
    items.sort(key=lambda a: (not a["price_sensitive"], a["ticker"], a["date"]))
    return items, failed


def agem(state: dict, tickers: list[str]) -> dict | None:
    """Returns the new month's AGEM figures, or None if the month has not changed since last time."""
    d = requests.get(AGEM_API, headers=UA, timeout=20).json()["data"]
    index = d["index"][0]
    month = index["rDate"]
    if state.get("agem_month") == month:
        return None
    try:
        narrative = requests.get(AGEM_TEXT, headers=UA, timeout=20).json()["narratives"]["narrative"]
        narrative = trafilatura.extract(f"<html><body><p>{narrative}</p></body></html>") or narrative
    except Exception:
        narrative = ""
    names = {"ALL": "Aristocrat", "LNW": "Light & Wonder"}
    rows = []
    for row in d["agem"]:
        for t in tickers:
            if names.get(t, t).lower() in row["Name"].lower():
                rows.append({
                    "ticker": t, "name": row["Name"],
                    "price": row["ValueFormatted"], "prior": row["PriorPeriod"],
                    "mom": float(row["PriorPeriodChg"]), "yoy": float(row["PriorYearChg"]),
                    "contribution": row["contri"],
                })
    state["agem_month"] = month
    return {
        "month": d["dates"]["cDate"].replace(" '", " 20"),
        "index_value": index["ValueFormatted"],
        "index_mom": float(index["PriorPeriodChg"]),
        "index_yoy": float(index["PriorYearChg"]),
        "rows": rows,
        "narrative": narrative,
        "url": "https://agemindex.com/",
    }


def page_changes(site: dict, state: dict) -> dict | None:
    """Compares a page's readable text with yesterday's copy. Returns the new lines, if any."""
    url = site["url"]
    r = requests.get(url, headers=UA, timeout=25)
    r.raise_for_status()
    text = trafilatura.extract(r.text, include_tables=True, favor_recall=True) or ""
    lines = [l.strip() for l in text.splitlines() if len(l.strip()) >= MIN_LINE]
    # Data pages often only add a new dated download link ("GRI Oct 2026"), so count those too.
    for raw in re.findall(r"<a\b[^>]*>(.*?)</a>", r.text, re.S):
        label = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", raw))).strip()
        if YEAR.search(label) and 6 <= len(label) <= 200:
            lines.append(f"New link: {label}")
    lines = list(dict.fromkeys(lines))
    pages = state.setdefault("pages", {})
    before = pages.get(url)
    pages[url] = {
        "hash": hashlib.sha256("\n".join(lines).encode()).hexdigest(),
        "lines": lines[:MAX_LINES_KEPT],
        "checked": dt.datetime.now(dt.timezone.utc).isoformat(),
        "v": 2,
    }
    if before is None or before.get("v") != 2 or len(lines) > MAX_LINES_KEPT:
        return None          # first visit (or page too big to compare safely): nothing to compare yet
    if before["hash"] == pages[url]["hash"]:
        return None
    old = set(before["lines"])
    new_lines = [l for l in lines if l not in old]
    if not new_lines:
        return None
    return {"name": site["name"], "url": url, "tickers": site.get("tickers", []), "new_lines": new_lines[:40]}
