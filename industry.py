"""Industry Watch: a second morning email of LinkedIn posts, trade blogs and website updates.

  python industry.py              normal run (sends once a day after the send time)
  python industry.py --force      send now even if already sent today
  python industry.py --no-send    full run with Claude, saves industry_preview.html, sends nothing
  python industry.py --dry-run    no Claude and no email, just builds industry_preview.html

Nothing here logs in to LinkedIn. It reads public company pages (which show their latest posts to
anyone) and public posts that Google News has indexed.
"""
import argparse
import datetime as dt
import html
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import feedparser
import requests
import yaml
from googlenewsdecoder import gnewsdecoder
from pydantic import BaseModel

import ai
import config
import news
import watch
from brief import friendly, send_email
from render import ACCENT, FONT, INK, LINE, MUTED, _chip, _heading, _para, _when

SYD = ZoneInfo("Australia/Sydney")
ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
ARCHIVE = ROOT / "archive"
SEEN_DAYS = 21
LINKEDIN_GAP_SECONDS = 4      # LinkedIn refuses quick bursts of requests, so space them out

# Machine written market report spam, job ads and profile pages, which flood LinkedIn search results
JUNK = re.compile(
    r"\bCAGR\b|market (?:size|share|report|analysis|forecast|scope|segments?|outlook|research)|"
    r"forecast to 20\d\d|20\d\d\s*[-–]\s*20\d\d|LinkedIn Jobs|\bhiring\b|\bjob opening|"
    r"manufacturers?: ranking|top \d+ .* (?:manufacturers|suppliers|companies)",
    re.I,
)


# ---------- state ----------

def load(name: str, default):
    path = STATE / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save(name: str, data) -> None:
    STATE.mkdir(exist_ok=True)
    (STATE / name).write_text(json.dumps(data, indent=1), encoding="utf-8")


def load_settings() -> tuple[dict, str | None]:
    path, backup = ROOT / "industry.yml", STATE / "industry_last_good.yml"
    problem = None
    try:
        text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        if not isinstance(data, dict) or not data.get("topics"):
            raise yaml.YAMLError("no topics found")
        STATE.mkdir(exist_ok=True)
        backup.write_text(text, encoding="utf-8")
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" near line {mark.line + 1}" if mark else ""
        problem = f"industry.yml could not be read{where}, so yesterday's version was used. Check the indentation there."
        data = yaml.safe_load(backup.read_text(encoding="utf-8")) if backup.exists() else {"topics": []}
    s = data.get("settings") or {}
    return {
        "per_section": int(s.get("posts_per_section", 12)),
        "max_age_days": int(s.get("max_post_age_days", 3)),
        "topics": [t for t in data.get("topics") or [] if isinstance(t, dict) and t.get("key")],
        "blocked": [str(b).lower() for b in data.get("blocked") or []],
    }, problem


# ---------- LinkedIn ----------

def activity_time(activity_id: str) -> dt.datetime:
    """LinkedIn post ids carry their own timestamp (milliseconds since 1970 in the top bits)."""
    return dt.datetime.fromtimestamp((int(activity_id) >> 22) / 1000, dt.timezone.utc)


def _clean(fragment: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", fragment)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()


def linkedin_get(url: str) -> requests.Response | None:
    for attempt in (1, 2):
        time.sleep(LINKEDIN_GAP_SECONDS)
        try:
            r = requests.get(url, headers=news.UA, timeout=25)
        except requests.RequestException:
            continue
        if r.status_code == 429 and attempt == 1:
            time.sleep(30)
            continue
        return r
    return None


def company_posts(page: dict, seen: dict, oldest: dt.datetime) -> tuple[list[dict], str | None]:
    """New posts on a public company page. Returns (posts, problem)."""
    r = linkedin_get(f"https://www.linkedin.com/company/{page['slug']}/")
    if r is None or r.status_code != 200:
        return [], f"{page['name']} ({r.status_code if r is not None else 'no answer'})"
    if "main-feed-activity-card" not in r.text:
        return [], f"{page['name']} (LinkedIn showed a sign in page)"
    posts = []
    for card in r.text.split('<article')[1:]:
        m = re.search(r'data-activity-urn="urn:li:activity:(\d+)"', card) or re.search(r"urn:li:activity:(\d+)", card)
        body = re.search(r'main-feed-activity-card__commentary[^>]*>(.*?)</p>', card, re.S)
        if not m or not body:
            continue
        pid = m.group(1)
        when = activity_time(pid)
        if f"li:{pid}" in seen or when < oldest:
            continue
        posts.append({
            "id": f"li:{pid}",
            "kind": "company",
            "who": page["name"],
            "title": _clean(body.group(1)),
            "text": _clean(body.group(1)),
            "url": f"https://www.linkedin.com/feed/update/urn:li:activity:{pid}/",
            "published": when.isoformat(),
        })
    # the same activity id can appear twice on a page (reposts); keep the first
    return list({p["id"]: p for p in posts}.values()), None


def post_author(url: str) -> str:
    m = re.search(r"linkedin\.com/posts/([^_/?]+)_", url)
    if not m:
        return "LinkedIn"
    parts = m.group(1).split("-")
    if len(parts) > 1 and re.search(r"\d", parts[-1]):
        parts = parts[:-1]                      # people's addresses end in a random code
    return " ".join(p.capitalize() for p in parts) or "LinkedIn"


def post_text(url: str) -> str | None:
    """Full text of a public post, from the page LinkedIn shows logged out visitors."""
    r = linkedin_get(url)
    if r is None or r.status_code != 200:
        return None
    body = re.search(r'attributed-text-segment-list__content[^>]*>(.*?)</p>', r.text, re.S)
    if body:
        return _clean(body.group(1))[:3000]
    meta = re.search(r'<meta (?:name|property)="(?:og:)?description" content="([^"]*)"', r.text)
    return html.unescape(meta.group(1))[:3000] if meta else None


# ---------- Google News (LinkedIn posts and news) ----------

def google_news(query: str, cutoff: dt.datetime) -> list[dict]:
    url = (
        "https://news.google.com/rss/search?q=" + quote_plus(f"{query} when:2d")
        + "&hl=en-US&gl=US&ceid=US:en"
    )
    try:
        resp = requests.get(url, headers=news.UA, timeout=20)
        resp.raise_for_status()
    except requests.RequestException as exc:
        print(f"  ! search failed: {query} ({exc})")
        return []
    items = []
    for e in feedparser.parse(resp.content).entries[:40]:
        if not e.get("published_parsed"):
            continue
        published = dt.datetime(*e.published_parsed[:6], tzinfo=dt.timezone.utc)
        if published < cutoff:
            continue
        source = e.get("source", {}).get("title", "") or ""
        items.append({
            "title": news._clean_title(e.get("title", ""), source),
            "source": source,
            "source_site": e.get("source", {}).get("href", "") or "",
            "link": e.get("link", ""),
            "published": published.isoformat(),
        })
    return items


def search_items(topic: dict, kind: str, cutoff: dt.datetime, seen: dict, blocked: list[str]) -> list[dict]:
    queries = topic.get("linkedin_searches" if kind == "linkedin" else "news_searches") or []
    found, junk = {}, 0
    for q in queries:
        q = str(q)
        for it in google_news(f"site:linkedin.com {q}" if kind == "linkedin" else q, cutoff):
            is_linkedin = "linkedin" in (it["source"] + it["source_site"]).lower()
            if kind == "linkedin" and not is_linkedin:
                continue
            if kind == "news" and is_linkedin:
                continue
            if JUNK.search(it["title"]) or news.is_blocked(f"{it['source']} {it['source_site']}", blocked):
                junk += 1
                continue
            words = news.title_words(it["title"])
            if it["link"] in seen or any(news.similarity(words, f["words"]) >= news.MATCH_THRESHOLD for f in found.values()):
                continue
            if any(news.similarity(words, w) >= news.MATCH_THRESHOLD for _, w in seen.get("_words", [])):
                continue
            found[it["link"]] = {**it, "kind": kind, "words": words, "id": it["link"], "who": it["source"], "text": None}
    print(f"  {kind}: {len(queries)} searches, {len(found)} new, {junk} junk dropped")
    return list(found.values())


def resolve(items: list[dict], max_age: dt.datetime) -> list[dict]:
    """Turn Google News links into real addresses, drop LinkedIn job and profile pages, date LinkedIn posts."""
    if not items:
        return []
    try:
        decoded = gnewsdecoder([i["link"] for i in items], interval=1)
    except Exception as exc:
        print(f"  ! could not resolve links ({exc})")
        decoded = [{}] * len(items)
    kept = []
    for it, d in zip(items, decoded):
        url = d.get("decoded_url") if isinstance(d, dict) and d.get("success") else None
        it["url"] = url or it["link"]
        if it["kind"] == "linkedin":
            if url and not re.search(r"linkedin\.com/(?:posts|pulse|feed/update)/", url):
                continue                                    # jobs, profiles and company pages, not posts
            m = re.search(r"activity[-:](\d{18,20})", it["url"])
            if m:
                it["published"] = activity_time(m.group(1)).isoformat()
                it["id"] = f"li:{m.group(1)}"
                if activity_time(m.group(1)) < max_age:
                    continue
            if url:
                it["who"] = post_author(url)
        kept.append(it)
    return kept


# ---------- feeds and pages ----------

def feed_items(feed: dict, cutoff: dt.datetime, seen: dict) -> list[dict]:
    try:
        r = requests.get(feed["url"], headers=news.UA, timeout=20)
        r.raise_for_status()
    except requests.RequestException as exc:
        print(f"  ! feed failed: {feed['name']} ({exc})")
        return []
    must = [str(w).lower() for w in feed.get("only_if") or []]
    items = []
    for e in feedparser.parse(r.content).entries:
        stamp = e.get("published_parsed") or e.get("updated_parsed")
        if not stamp:
            continue
        published = dt.datetime(*stamp[:6], tzinfo=dt.timezone.utc)
        link = e.get("link", "")
        if published < cutoff or link in seen:
            continue
        summary = _clean(e.get("summary", ""))[:1500]
        if must and not any(w in f"{e.get('title', '')} {summary}".lower() for w in must):
            continue
        items.append({
            "id": link, "kind": "feed", "who": feed["name"], "title": html.unescape(e.get("title", "")),
            "text": summary or None, "url": link, "link": link, "published": published.isoformat(),
            "words": news.title_words(e.get("title", "")),
        })
    return items


# ---------- Claude ----------

class Pick(BaseModel):
    id: int


class Picks(BaseModel):
    picks: list[Pick]


class Note(BaseModel):
    id: int
    keep: bool
    takeaway: str
    people: list[str]       # named people quoted or speaking, e.g. "Jane Smith, VP Supply Chain, Kimberly-Clark"
    customers: list[str]    # named customers or partners of the industry's companies


class Notes(BaseModel):
    key_takeaways: list[str]
    notes: list[Note]


def screen(budget, topic: dict, items: list[dict], want: int) -> list[dict] | None:
    lines = "\n".join(
        f"{i} | {'LinkedIn post' if s['kind'] == 'linkedin' else 'News'} | {s['who']} | {s['title'][:200]}"
        for i, s in enumerate(items)
    )
    prompt = f"""You screen LinkedIn posts and news for an equity analyst covering {topic['name']} (ASX: {topic.get('ticker', '')}).
What matters: {topic.get('focus', '')}

Pick up to {want} items, best first, that tell the analyst something about this industry: volumes, prices, costs, capacity, customers, competitors, people moves, or what people working in it are saying.
Reject: market research report ads, job ads, generic marketing, motivational posts, unrelated uses of the same words (for example brambles the plant, warehouse racking, pallet jacks, product shipping deals), and anything about a different industry.
The company names in the focus text are only examples. There are thousands of pallet makers, repairers, recyclers, lumber and cant suppliers, pooling and rental firms, freight and warehouse operators and customers, so judge every item on what it says, never on whether the company is on a list.
The analyst's main goal is finding NEW people to speak to. Rank highest: posts by individuals (owners, plant managers, sales and operations staff, self-employed or former industry people, consultants, brokers) talking from experience about pallet capacity, repairs, availability, lead times, prices, lumber costs, demand or customers, and articles or blogs that quote a named person. Rank company marketing and press releases lower, unless they carry numbers or name customers.
Never pick two items about the same thing. Picking fewer is better than picking weak items.

Items (id | type | author or outlet | text):
{lines}"""
    out = ai._ask(budget, f"screening {topic['name']}", prompt, Picks, max_out=8000)
    if out is None:
        return None
    ids = list(dict.fromkeys(p.id for p in out.picks if 0 <= p.id < len(items)))
    return [items[i] for i in ids]


def write_notes(budget, topic: dict, items: list[dict], changes: list[dict]) -> list[str] | None:
    blocks = []
    for i, s in enumerate(items):
        body = s.get("text") or "(Only the opening line is available. Do not invent details.)"
        author = ""
        if s["kind"] == "linkedin" and "/posts/" in (s.get("url") or ""):
            author = f"\nPost written by an individual; the name in the post address is: {post_author(s['url'])}"
        blocks.append(f"### Item {i} ({s['kind']}, {s['who']})\nHeadline: {s['title'][:300]}{author}\n{body[:2500]}")
    n = len(items)
    for j, c in enumerate(changes):
        blocks.append(f"### Item {n + j} (website update, {c['name']})\n" + "\n".join(f"- {l}" for l in c["new_lines"]))
    prompt = f"""You write a morning industry email for an equity analyst covering {topic['name']} (ASX: {topic.get('ticker', '')}).
What matters: {topic.get('focus', '')}

For every item below give:
keep: false only if it says nothing useful (holiday greetings, awareness days, generic recruiting or award fluff, website housekeeping). Posts by the covered company itself are kept unless they are pure fluff.
takeaway: at most 25 words on what it means for the stock, naming the driver (volumes, pricing, lumber or repair costs, transport costs, competition, customers, people). Plain facts only, no hype.
people: every named person who is quoted, speaks in, or wrote the item, as "Full name, job title, organisation", adding " (quoted)" or " (author)". For a LinkedIn post written by an individual, list that person as "(author)" using the name in the post address or text, adding their job and organisation only if the post says them (for example "self-employed" or "former CHEP"). Use only names that appear in the text. Leave out press offices and anyone whose name is not given. Empty list if none.
customers: every named customer, client, retailer, brand or partner that the item says uses or works with a pallet or logistics company (for example a grocer or consumer goods maker using CHEP), as "Customer name, how it is linked". Only what the text says. Empty list if none.
Then key_takeaways: 3 to 6 bullet points, each at most 25 words, the most important read throughs for the stock today, most important first. Say "no material read" where that is the honest answer.
Only use facts from the text given. {ai.STYLE}

{chr(10).join(blocks)}"""
    out = ai._ask(budget, f"notes {topic['name']}", prompt, Notes, max_out=16000)
    if out is None:
        return None
    for note in out.notes:
        if 0 <= note.id < n:
            items[note.id].update(keep=note.keep, takeaway=note.takeaway, people=note.people, customers=note.customers)
        elif n <= note.id < n + len(changes):
            changes[note.id - n].update(relevant=note.keep, summary=note.takeaway, implication="",
                                        people=note.people, customers=note.customers)
    return out.key_takeaways


def fallback_pick(topic: dict, items: list[dict], want: int) -> list[dict]:
    """No AI: keep items that mention one of the topic's must_mention words, newest first."""
    words = [str(w).lower() for w in topic.get("must_mention") or [p["name"] for p in topic.get("company_pages") or []]]
    hits = [s for s in items if any(re.search(rf"\b{re.escape(w)}\b", s["title"].lower()) for w in words)]
    return sorted(hits, key=lambda s: s["published"], reverse=True)[:want]


# ---------- email ----------

def _item(s: dict) -> str:
    text = s["title"] if s["kind"] != "company" else s["text"]
    text = text if len(text) <= 320 else text[:317].rsplit(" ", 1)[0] + "..."
    label = "View post" if s["kind"] in ("company", "linkedin") else "Read"
    takeaway = _para("Takeaway.", s["takeaway"]) if s.get("takeaway") else ""
    if s.get("people"):
        takeaway += _para("People named.", "; ".join(s["people"]))
    if s.get("customers"):
        takeaway += _para("Customers named.", "; ".join(s["customers"]))
    return f"""
<tr><td style="padding:12px 0;border-bottom:1px solid {LINE};">
  <div style="font-size:12px;color:{MUTED};">{_chip(s['who'], ACCENT, '#dbeafe')} {_when(s['published'])}</div>
  <div style="margin-top:5px;font-size:14px;line-height:1.5;color:{INK};">{html.escape(text)}</div>
  {takeaway}
  <div style="margin-top:4px;font-size:12px;"><a href="{html.escape(s['url'])}" style="color:{ACCENT};">{label}</a></div>
</td></tr>"""


def _part(title: str, rows: str) -> str:
    if not rows:
        return ""
    return (
        f'<tr><td style="padding:16px 0 2px;font-size:13px;font-weight:700;letter-spacing:0.5px;color:{MUTED};'
        f'text-transform:uppercase;">{html.escape(title)}</td></tr>'
        f'<tr><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table></td></tr>'
    )


def _contacts(sec: dict) -> str:
    """One box listing every person and customer named in today's kept items, with a link to where they appeared."""
    people, customers = {}, {}
    for s in sec["company"] + sec["linkedin"] + sec["news"]:        # only items actually shown in the email
        for name in s.get("people") or []:
            people.setdefault(name, s["url"])
        for name in s.get("customers") or []:
            customers.setdefault(name, s["url"])
    if not people and not customers:
        return ""

    def block(title: str, found: dict) -> str:
        if not found:
            return ""
        lis = "".join(
            f'<li style="margin:3px 0;">{html.escape(n)} (<a href="{html.escape(u)}" style="color:{ACCENT};">source</a>)</li>'
            for n, u in found.items()
        )
        return (f'<div style="margin-top:8px;font-size:12px;font-weight:700;letter-spacing:1px;color:{MUTED};'
                f'text-transform:uppercase;">{title}</div>'
                f'<ul style="margin:4px 0 0;padding-left:18px;font-size:14px;line-height:1.5;color:{INK};">{lis}</ul>')

    return (f'<tr><td style="height:10px;"></td></tr><tr><td style="padding:12px 16px;background:#f0fdf4;'
            f'border:1px solid {LINE};border-radius:8px;">'
            + block("People to talk to (quoted or posting)", people) + block("Customers named", customers) + "</td></tr>")


def render(today: dt.date, sections: list[dict], notices: list[str], cost_line: str) -> tuple[str, str]:
    names = ", ".join(s["name"] for s in sections)
    subject = f"Industry Watch | {names} | {today.strftime('%a')} {today.day} {today.strftime('%b')}"
    notice_html = "".join(
        f'<tr><td style="padding:10px 14px;background:#fef3c7;border-radius:6px;font-size:13px;color:#92400e;">{html.escape(n)}</td></tr>'
        '<tr><td style="height:10px;"></td></tr>' for n in notices
    )
    body = ""
    for sec in sections:
        body += _heading(sec["key"], sec["name"], sec.get("ticker", ""))
        if sec["takeaways"]:
            bullets = "".join(f'<li style="margin:3px 0;">{html.escape(t)}</li>' for t in sec["takeaways"])
            body += (
                f'<tr><td style="padding:12px 16px;background:#f8fafc;border:1px solid {LINE};border-radius:8px;">'
                f'<div style="font-size:12px;font-weight:700;letter-spacing:1px;color:{MUTED};text-transform:uppercase;">Key takeaways</div>'
                f'<ul style="margin:6px 0 0;padding-left:18px;font-size:14px;line-height:1.5;color:{INK};">{bullets}</ul></td></tr>'
            )
        body += _contacts(sec)
        body += _part("Company LinkedIn posts", "".join(_item(s) for s in sec["company"]))
        body += _part("Other LinkedIn posts", "".join(_item(s) for s in sec["linkedin"]))
        body += _part("Trade blogs and news", "".join(_item(s) for s in sec["news"]))
        sites = "".join(
            f'<tr><td style="padding:12px 0;border-bottom:1px solid {LINE};"><a href="{html.escape(c["url"])}" '
            f'style="font-size:14px;font-weight:600;color:{INK};text-decoration:none;">{html.escape(c["name"])} updated</a>'
            + (_para("Takeaway.", c["summary"]) if c.get("summary") else
               f'<div style="font-size:13px;color:{MUTED};">{html.escape(" | ".join(c["new_lines"][:3]))}</div>')
            + "</td></tr>"
            for c in sec["pages"] if c.get("relevant", True)
        )
        body += _part("Updated websites", sites)
        if not (sec["company"] or sec["linkedin"] or sec["news"] or sites):
            body += f'<tr><td style="padding:12px 0;color:{MUTED};font-size:14px;">Nothing new today.</td></tr>'
    page = f"""<!doctype html>
<html><body style="margin:0;padding:0;background:#ffffff;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="680" cellpadding="0" cellspacing="0" style="max-width:680px;width:100%;font-family:{FONT};color:{INK};">
  <tr><td style="padding-bottom:4px;font-size:24px;font-weight:700;">Industry Watch</td></tr>
  <tr><td style="padding-bottom:14px;font-size:13px;color:{MUTED};">{today.strftime('%A')} {today.day} {today.strftime('%B %Y')} &nbsp;|&nbsp; LinkedIn, trade blogs and websites</td></tr>
  {notice_html}
  {body}
  <tr><td style="padding-top:22px;font-size:11px;color:{MUTED};">{html.escape(cost_line)}</td></tr>
</table></td></tr></table>
</body></html>"""
    return subject, page


# ---------- main ----------

def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-send", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    now = dt.datetime.now(SYD)
    today = now.date()
    use_ai = not args.dry_run
    sending = not (args.dry_run or args.no_send)
    last = load("industry_last_sent.json", {})
    if sending and not args.force:
        if (now.hour, now.minute) < (config.SEND_HOUR, config.SEND_MINUTE - 15):
            print(f"Too early ({now:%H:%M} Sydney). Nothing to do.")
            return 0
        if last.get("date") == today.isoformat():
            print("Industry Watch already sent today. Nothing to do.")
            return 0

    settings, problem = load_settings()
    coverage, _ = config.load_coverage()
    settings["blocked"] += coverage["blocked"]
    costs = load("costs.json", {})
    seen = load("industry_seen.json", {})
    wstate = load("industry_watch.json", {})
    budget = ai.Budget(costs, today, coverage["monthly_budget_usd"])
    now_utc = dt.datetime.now(dt.timezone.utc)
    oldest = now_utc - dt.timedelta(days=settings["max_age_days"])
    since = now_utc - dt.timedelta(hours=36)
    if last.get("at"):
        since = min(since, max(dt.datetime.fromisoformat(last["at"]), now_utc - dt.timedelta(hours=72)))
    seen.setdefault("_words", [])
    print(f"AI allowance today: US${budget.allowance:.4f}")

    want = settings["per_section"]
    sections, notices, failed_pages = [], [problem] if problem else [], []
    for topic in settings["topics"]:
        print(f"\n== {topic.get('name')}")
        company = []
        for page in topic.get("company_pages") or []:
            posts, err = company_posts(page, seen, oldest)
            print(f"  {page['name']}: {len(posts)} new posts" + (f" ! {err}" if err else ""))
            company += posts
            if err:
                failed_pages.append(err)
        company.sort(key=lambda s: s["published"], reverse=True)

        candidates = search_items(topic, "linkedin", since, seen, settings["blocked"])
        candidates += search_items(topic, "news", since, seen, settings["blocked"])
        feed_new = []
        for f in topic.get("feeds") or []:
            got = feed_items(f, since, seen)
            print(f"  feed {f['name']}: {len(got)} new")
            feed_new += got
        candidates += feed_new

        picked = screen(budget, topic, candidates, want * 2 + 4) if use_ai and candidates else None
        if picked is None:
            picked = fallback_pick(topic, candidates, want * 2)
        picked = resolve([s for s in picked if s["kind"] in ("linkedin", "news")], oldest) + [s for s in picked if s["kind"] == "feed"]
        opened = 0
        for s in picked:
            if s["kind"] == "linkedin" and s["url"].startswith("https://www.linkedin.com/") and opened < want:
                opened += 1                         # each one is another LinkedIn request, so cap them
                s["text"] = post_text(s["url"])
            elif s["kind"] in ("news", "feed") and len(s.get("text") or "") < 1200:
                full, _ = news._extract(s["url"])       # quotes and customer names sit in the full article
                s["text"] = full or s.get("text")

        changes = []
        for pg in topic.get("pages") or []:
            try:
                c = watch.page_changes(pg, wstate)
                if c:
                    changes.append(c)
            except Exception as exc:
                print(f"  ! page {pg.get('name')}: {type(exc).__name__}")

        everything = company + picked
        takeaways = write_notes(budget, topic, everything, changes) if use_ai and (everything or changes) else None
        keep = [s for s in everything if s.get("keep", True)]
        sections.append({
            "key": topic["key"], "name": topic.get("name", topic["key"]), "ticker": topic.get("ticker", ""),
            "takeaways": takeaways or [],
            "company": [s for s in keep if s["kind"] == "company"][: want * 2],
            "linkedin": [s for s in keep if s["kind"] == "linkedin"][:want],
            "news": [s for s in keep if s["kind"] in ("news", "feed")][:want],
            "pages": changes,
            "all": everything,
        })

    budget.commit()
    if failed_pages:
        notices.append("Some LinkedIn company pages could not be read today: " + ", ".join(failed_pages) + ".")
    if budget.errors:
        notices.append("Claude had a problem with part of this email, so some takeaways are missing ("
                       + " ".join(friendly(r) for _, r in budget.errors) + ").")
    if budget.skipped:
        notices.append("Some takeaways were skipped to stay inside the monthly AI budget.")
    cost_line = (
        f"AI cost today US${budget.spent_today:.3f}, this month US${budget.month_total:.2f} of "
        f"US${budget.monthly_usd:.2f} (shared with the Daily Brief). Public LinkedIn posts only, nothing here logs in."
    )
    subject, page = render(today, sections, notices, cost_line)

    if not sending:
        if use_ai:
            save("costs.json", costs)
        out = ROOT / "industry_preview.html"
        out.write_text(page, encoding="utf-8")
        print(f"\nPreview written to {out}")
        return 0

    send_email(subject, page, sender_name="Industry Watch")

    # Remember everything looked at (shown or not) so it is never repeated.
    cutoff = (today - dt.timedelta(days=SEEN_DAYS)).isoformat()
    words = [w for w in seen.pop("_words", []) if w[0] >= cutoff]
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    for sec in sections:
        for s in sec["all"]:
            seen[s["id"]] = today.isoformat()
            if s.get("link"):
                seen[s["link"]] = today.isoformat()
            if s.get("words"):
                words.append([today.isoformat(), sorted(s["words"])])
    seen["_words"] = words
    save("industry_seen.json", seen)
    save("costs.json", costs)
    save("industry_watch.json", wstate)
    save("industry_last_sent.json", {"date": today.isoformat(), "at": now_utc.isoformat()})
    ARCHIVE.mkdir(exist_ok=True)
    (ARCHIVE / f"industry-{today.isoformat()}.html").write_text(page, encoding="utf-8")
    for old in ARCHIVE.glob("industry-*.html"):
        if old.stem.removeprefix("industry-") < cutoff:
            old.unlink()
    return 0


if __name__ == "__main__":
    sys.exit(main())
