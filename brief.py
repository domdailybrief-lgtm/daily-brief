"""Daily Brief: collect news and primary sources, screen and summarise with Claude, email it.

  python brief.py              normal run (sends once a day after the send time)
  python brief.py --force      send now even if already sent today
  python brief.py --no-send    full run with Claude, saves preview.html, sends nothing
  python brief.py --dry-run    no Claude and no email, just builds preview.html
"""
import argparse
import datetime as dt
import json
import os
import smtplib
import sys
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo

import ai
import config
import news
import watch
from render import render

SYD = ZoneInfo("Australia/Sydney")
ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
ARCHIVE = ROOT / "archive"


def load(name: str, default):
    path = STATE / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save(name: str, data) -> None:
    STATE.mkdir(exist_ok=True)
    (STATE / name).write_text(json.dumps(data, indent=1), encoding="utf-8")


def send_email(subject: str, page: str, sender_name: str = "Daily Brief") -> None:
    sender = os.environ["GMAIL_ADDRESS"].strip()
    to = [a.strip() for a in os.environ["BRIEF_TO"].split(",") if a.strip()]
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"{sender_name} <{sender}>"
    msg["To"] = ", ".join(to)
    msg.attach(MIMEText("Your email app needs HTML to show this brief.", "plain", "utf-8"))
    msg.attach(MIMEText(page, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
        smtp.login(sender, os.environ["GMAIL_APP_PASSWORD"].replace(" ", ""))
        smtp.sendmail(sender, to, msg.as_string())
    print(f"Sent to {len(to)} recipient(s)")


def friendly(error: str) -> str:
    e = error.lower()
    if "credit balance" in e:
        return "Anthropic credit has run out. Top up at console.anthropic.com."
    if "401" in e or "api key" in e or "x-api-key" in e or "anthropic_api_key" in e:
        return "Anthropic rejected the API key. Re-paste the ANTHROPIC_API_KEY secret on GitHub."
    if "404" in e and "model" in e:
        return f"Anthropic did not recognise the model ({config.MODEL})."
    return error


WHAT_WAS_LOST = {
    "screening": "{name} stories were picked by company name instead of by Claude",
    "summaries": "{name} stories have no summaries",
    "updated websites": "website updates show raw new text instead of a summary",
    "AGEM comparison": "the AGEM table has no written comparison",
    "top stories": "the top 5 was picked by how many outlets covered each story",
}


def problem_notice(errors: list[tuple[str, str]]) -> str:
    """One plain sentence per failed step: what is missing from today's email, and why."""
    parts = []
    for label, reason in errors:
        step, _, name = label.partition(" ")
        key = label if label in WHAT_WAS_LOST else step
        lost = WHAT_WAS_LOST.get(key, label).format(name=name)
        parts.append(f"{lost[0].upper()}{lost[1:]} ({friendly(reason)}).")
    return "Claude had a problem with part of today's brief. " + " ".join(parts)


def backup_top(sections: list[dict], n: int) -> list[dict]:
    """If Claude's top 5 fails, use the stories most outlets covered, with their key implication."""
    pool = [
        (len(s["also"]), f"{sec['key']}-{i}", s)
        for sec in sections for i, s in enumerate(sec["stories"])
    ]
    pool.sort(key=lambda x: x[0], reverse=True)
    return [
        {"ref": ref, "line": s.get("implication") or s["source"], "story": s}
        for _, ref, s in pool[:n]
    ]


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

    # The schedule fires twice (for daylight saving). Only the first run after send time does the work.
    last = load("last_sent.json", {})
    if sending and not args.force:
        if (now.hour, now.minute) < (config.SEND_HOUR, config.SEND_MINUTE - 15):
            print(f"Too early ({now:%H:%M} Sydney). Nothing to do.")
            return 0
        if last.get("date") == today.isoformat():
            print("Already sent today. Nothing to do.")
            return 0

    coverage, coverage_problem = config.load_coverage()
    want = coverage["stories_per_section"]
    all_companies = {t: c for g in coverage["groups"] for t, c in g["companies"].items()}
    costs = load("costs.json", {})
    sent = load("sent.json", [])
    wstate = load("watch.json", {})
    budget = ai.Budget(costs, today, coverage["monthly_budget_usd"])
    print(f"AI allowance today: US${budget.allowance:.4f}")
    now_utc = dt.datetime.now(dt.timezone.utc)

    # ---- primary sources ----
    print("\n== Updated websites")
    since = now_utc - dt.timedelta(hours=24)
    if last.get("at"):
        since = min(since, max(dt.datetime.fromisoformat(last["at"]), now_utc - dt.timedelta(hours=72)))
    asx_items, asx_failed = watch.asx_announcements(list(all_companies), since)
    print(f"  ASX: {len(asx_items)} announcements" + (f", failed for {', '.join(asx_failed)}" if asx_failed else ""))
    agem_data, site_changes = None, []
    for site in coverage["watch"]:
        kind = site.get("type", "page")
        try:
            if kind == "agem":
                agem_data = watch.agem(wstate, site.get("tickers", ["ALL", "LNW"]))
                print(f"  AGEM: {'new month ' + agem_data['month'] if agem_data else 'no new month'}")
            elif kind == "page" and site.get("url"):
                change = watch.page_changes(site, wstate)
                print(f"  {'CHANGED' if change else 'same   '} {site['name']}")
                if change:
                    site_changes.append(change)
        except Exception as exc:
            print(f"  ! {site.get('name')}: {type(exc).__name__} {exc}")
    if use_ai:
        ai.site_notes(budget, site_changes, all_companies)
        if agem_data:
            ai.agem_note(budget, agem_data)

    # ---- news ----
    sections, chosen_words = [], []
    for group in coverage["groups"]:
        print(f"\n== {group['name']}")
        stories = news.merge_duplicates(news.collect_group(group, coverage, now_utc))
        stories = news.drop_already_sent(stories, sent, today)
        stories = [
            s for s in stories
            if not any(news.similarity(s["words"], w) >= news.MATCH_THRESHOLD for w in chosen_words)
        ]
        print(f"  {len(stories)} new stories after merging and removing repeats")

        # Ask for a few spare picks: some get dropped once the article is opened (too old, blocked site).
        picked = ai.screen(budget, group, stories, want + 5) if use_ai and stories else None
        if picked is None:
            picked = ai.fallback_screen(group, stories, want + 5, news.tag_tickers)
        picked = news.attach_article_text(picked, coverage, today)[:want]
        print(f"  kept {len(picked)}, full text for {sum(1 for s in picked if s['text'])}")
        if use_ai and picked:
            ai.summarise(budget, group, picked)

        chosen_words.extend(s["words"] for s in picked)
        sections.append({
            "key": group["key"], "name": group["name"],
            "tickers": list(group["companies"]), "stories": picked,
        })

    top = ai.top_stories(budget, sections, config.TOP_STORIES) if use_ai else []
    if use_ai and not top:
        top = backup_top(sections, config.TOP_STORIES)

    # ---- email ----
    budget.commit()
    notices = []
    if coverage_problem:
        notices.append(coverage_problem)
    if budget.errors:
        notices.append(problem_notice(budget.errors))
    if budget.skipped:
        notices.append(
            f"Some summaries were skipped to stay inside the US${budget.monthly_usd:.2f} monthly AI budget "
            f"({', '.join(budget.skipped)})."
        )
    if budget.month_total >= 0.9 * budget.monthly_usd:
        notices.append(f"AI spend this month is US${budget.month_total:.2f} of the US${budget.monthly_usd:.2f} limit.")
    cost_line = (
        f"AI cost today US${budget.spent_today:.3f}, this month US${budget.month_total:.2f} "
        f"of US${budget.monthly_usd:.2f}. Model {config.MODEL}. "
        "News from the last 24 hours only. Stories sent in the last 7 days are left out."
    )
    watch_block = {"agem": agem_data, "sites": site_changes, "asx": asx_items}
    subject, page = render(today, sections, top, watch_block, cost_line, notices)

    if not sending:
        if use_ai:
            save("costs.json", costs)   # test runs still count toward the monthly limit
        out = ROOT / "preview.html"
        out.write_text(page, encoding="utf-8")
        print(f"\nPreview written to {out}")
        return 0

    send_email(subject, page)

    # Only remember what was sent once the email has actually gone.
    window_start = today - dt.timedelta(days=config.REPEAT_WINDOW_DAYS)
    sent = [s for s in sent if dt.date.fromisoformat(s["date"]) >= window_start]
    for sec in sections:
        for s in sec["stories"]:
            sent.append({"date": today.isoformat(), "title": s["title"], "words": sorted(s["words"])})
    save("sent.json", sent)
    save("costs.json", costs)
    save("watch.json", wstate)
    save("last_sent.json", {"date": today.isoformat(), "at": now_utc.isoformat()})
    ARCHIVE.mkdir(exist_ok=True)
    (ARCHIVE / f"{today.isoformat()}.html").write_text(page, encoding="utf-8")
    for old in ARCHIVE.glob("*.html"):
        if old.stem < (today - dt.timedelta(days=30)).isoformat():
            old.unlink()
    return 0


if __name__ == "__main__":
    sys.exit(main())
