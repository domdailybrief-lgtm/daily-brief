"""Daily Brief: collect news, screen and summarise with Claude, email it.

  python brief.py              normal run (sends once a day after the send time)
  python brief.py --force      send now even if already sent today
  python brief.py --no-send    full run with Claude, saves preview.html, sends nothing
  python brief.py --dry-run    no Claude and no email, just collects news into preview.html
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


def send_email(subject: str, page: str) -> None:
    sender = os.environ["GMAIL_ADDRESS"]
    to = [a.strip() for a in os.environ["BRIEF_TO"].split(",") if a.strip()]
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"Daily Brief <{sender}>"
    msg["To"] = ", ".join(to)
    msg.attach(MIMEText("Your email app needs HTML to show this brief.", "plain", "utf-8"))
    msg.attach(MIMEText(page, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
        smtp.login(sender, os.environ["GMAIL_APP_PASSWORD"])
        smtp.sendmail(sender, to, msg.as_string())
    print(f"Sent to {len(to)} recipient(s)")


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
    if sending and not args.force:
        if (now.hour, now.minute) < (config.SEND_HOUR, config.SEND_MINUTE - 15):
            print(f"Too early ({now:%H:%M} Sydney). Nothing to do.")
            return 0
        if load("last_sent.json", {}).get("date") == today.isoformat():
            print("Already sent today. Nothing to do.")
            return 0

    costs = load("costs.json", {})
    sent = load("sent.json", [])
    budget = ai.Budget(costs, today)
    print(f"AI allowance today: US${budget.allowance:.4f}")

    now_utc = dt.datetime.now(dt.timezone.utc)
    sections, chosen_words = [], []
    for group in config.GROUPS:
        print(f"\n== {group['name']}")
        stories = news.merge_duplicates(news.collect_group(group, now_utc))
        stories = news.drop_already_sent(stories, sent, today)
        stories = [
            s for s in stories
            if not any(news.similarity(s["words"], w) >= news.MATCH_THRESHOLD for w in chosen_words)
        ]
        print(f"  {len(stories)} new stories after merging and removing repeats")

        picked = ai.screen(budget, group, stories) if use_ai and stories else None
        if picked is None:
            picked = ai.fallback_screen(group, stories)
        news.attach_article_text(picked)
        print(f"  full text for {sum(1 for s in picked if s['text'])} of {len(picked)}")
        if use_ai and picked:
            ai.summarise(budget, group, picked)

        chosen_words.extend(s["words"] for s in picked)
        sections.append({
            "key": group["key"],
            "name": group["name"],
            "tickers": list(group["companies"]),
            "stories": picked,
        })

    top = ai.top_stories(budget, sections) if use_ai else []

    budget.commit()
    notices = []
    if budget.skipped:
        notices.append(
            "Summaries were partly skipped today to stay inside the monthly AI budget "
            f"({', '.join(budget.skipped)}). Headlines and links are complete."
        )
    if budget.month_total >= 0.9 * config.MONTHLY_BUDGET_USD:
        notices.append(
            f"AI spend this month is US${budget.month_total:.2f} of the US${config.MONTHLY_BUDGET_USD:.2f} limit."
        )
    cost_line = (
        f"AI cost today US${budget.spent_today:.3f}, this month US${budget.month_total:.2f} "
        f"of US${config.MONTHLY_BUDGET_USD:.2f}. Model {config.MODEL}. "
        "Stories already sent in the last 7 days are left out."
    )
    subject, page = render(today, sections, top, cost_line, notices)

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
    save("last_sent.json", {"date": today.isoformat(), "at": now.isoformat()})
    ARCHIVE.mkdir(exist_ok=True)
    (ARCHIVE / f"{today.isoformat()}.html").write_text(page, encoding="utf-8")
    for old in ARCHIVE.glob("*.html"):
        if old.stem < (today - dt.timedelta(days=30)).isoformat():
            old.unlink()
    return 0


if __name__ == "__main__":
    sys.exit(main())
