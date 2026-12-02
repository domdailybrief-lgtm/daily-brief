"""Turn the day's stories into a clean HTML email (inline styles so Outlook and Gmail agree)."""
import datetime as dt
from html import escape
from zoneinfo import ZoneInfo

SYD = ZoneInfo("Australia/Sydney")

INK = "#1a1f2b"
MUTED = "#6b7280"
LINE = "#e5e7eb"
ACCENT = "#1d4ed8"
FONT = "'Segoe UI', Helvetica, Arial, sans-serif"

SENTIMENT = {
    "positive": ("#047857", "#d1fae5", "Positive"),
    "negative": ("#b91c1c", "#fee2e2", "Negative"),
    "neutral": ("#4b5563", "#f3f4f6", "Neutral"),
}


def _when_safe(iso: str) -> str:
    t = dt.datetime.fromisoformat(iso).astimezone(SYD)
    hour = t.hour % 12 or 12
    return f"{t.strftime('%a')} {t.day} {t.strftime('%b')}, {hour}:{t.minute:02d}{'am' if t.hour < 12 else 'pm'}"


def _chip(text: str, fg: str, bg: str) -> str:
    return (
        f'<span style="display:inline-block;padding:1px 7px;margin-right:4px;border-radius:9px;'
        f'font-size:11px;font-weight:600;color:{fg};background:{bg};">{escape(text)}</span>'
    )


def _story(s: dict, anchor: str) -> str:
    link = escape(s.get("url") or s["link"])
    chips = "".join(_chip(t, ACCENT, "#dbeafe") for t in s.get("tickers") or [])
    if s.get("sentiment"):
        fg, bg, label = SENTIMENT[s["sentiment"]]
        chips += _chip(label, fg, bg)
    meta = f"{escape(s['source'])} &nbsp;|&nbsp; {_when_safe(s['published'])}"

    body = ""
    if s.get("what"):
        body += (
            f'<p style="margin:6px 0 0;font-size:14px;line-height:1.5;color:{INK};">'
            f'<b>What it says.</b> {escape(s["what"])}</p>'
            f'<p style="margin:4px 0 0;font-size:14px;line-height:1.5;color:{INK};">'
            f'<b>Why it matters.</b> {escape(s["why"])}</p>'
        )
        if not s.get("text"):
            body += (
                f'<p style="margin:4px 0 0;font-size:12px;color:{MUTED};font-style:italic;">'
                "Based on the headline only, the article was paywalled.</p>"
            )
    if s.get("also"):
        names = ", ".join(escape(a["source"]) for a in s["also"][:4])
        more = f" and {len(s['also']) - 4} more" if len(s["also"]) > 4 else ""
        body += f'<p style="margin:4px 0 0;font-size:12px;color:{MUTED};">Also covered by {names}{more}</p>'

    return f"""
<tr><td id="{anchor}" style="padding:14px 0;border-bottom:1px solid {LINE};">
  <a href="{link}" style="font-size:15px;font-weight:600;line-height:1.35;color:{INK};text-decoration:none;">{escape(s['title'])}</a>
  <div style="margin-top:4px;font-size:12px;color:{MUTED};">{meta}</div>
  <div style="margin-top:6px;">{chips}</div>
  {body}
</td></tr>"""


def render(today: dt.date, sections: list[dict], top: list[dict], cost_line: str, notices: list[str]) -> tuple[str, str]:
    total = sum(len(sec["stories"]) for sec in sections)
    date_text = f"{today.strftime('%A')} {today.day} {today.strftime('%B %Y')}"
    subject = f"Daily Brief | Gaming, Transport, Infrastructure | {today.strftime('%a')} {today.day} {today.strftime('%b')}"

    notice_html = "".join(
        f'<tr><td style="padding:10px 14px;background:#fef3c7;border-radius:6px;font-size:13px;color:#92400e;">{escape(n)}</td></tr>'
        '<tr><td style="height:10px;"></td></tr>'
        for n in notices
    )

    top_html = ""
    if top:
        rows = ""
        for n, t in enumerate(top, 1):
            s = t["story"]
            tick = " ".join(s.get("tickers") or [])
            rows += (
                f'<tr><td style="padding:6px 0;font-size:14px;line-height:1.45;color:{INK};">'
                f'<b style="color:{ACCENT};">{n}.</b> <a href="#{t["ref"]}" style="color:{INK};text-decoration:none;font-weight:600;">'
                f'{escape(s["title"])}</a> <span style="color:{MUTED};font-size:12px;">{escape(tick)}</span><br>'
                f'<span style="color:{MUTED};">{escape(t["line"])}</span></td></tr>'
            )
        top_html = f"""
<tr><td style="padding:16px 18px;background:#f8fafc;border:1px solid {LINE};border-radius:8px;">
  <div style="font-size:12px;font-weight:700;letter-spacing:1px;color:{MUTED};text-transform:uppercase;">Today's top {len(top)}</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table>
</td></tr>
<tr><td style="height:18px;"></td></tr>"""

    nav = " &nbsp;&nbsp; ".join(
        f'<a href="#{sec["key"]}" style="color:{ACCENT};text-decoration:none;font-weight:600;">{escape(sec["name"])} ({len(sec["stories"])})</a>'
        for sec in sections
    )

    section_html = ""
    for sec in sections:
        stories = "".join(_story(s, f"{sec['key']}-{i}") for i, s in enumerate(sec["stories"]))
        if not stories:
            stories = f'<tr><td style="padding:12px 0;color:{MUTED};font-size:14px;">No new stories today.</td></tr>'
        tickers = ", ".join(sec["tickers"])
        section_html += f"""
<tr><td id="{sec['key']}" style="padding:22px 0 4px;border-bottom:2px solid {INK};">
  <span style="font-size:19px;font-weight:700;color:{INK};">{escape(sec['name'])}</span>
  <span style="font-size:12px;color:{MUTED};">&nbsp; {escape(tickers)}</span>
</td></tr>
<tr><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{stories}</table></td></tr>"""

    page = f"""<!doctype html>
<html><body style="margin:0;padding:0;background:#ffffff;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#ffffff;">
<tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="680" cellpadding="0" cellspacing="0" style="max-width:680px;width:100%;font-family:{FONT};color:{INK};">
  <tr><td style="padding-bottom:4px;font-size:24px;font-weight:700;">Daily Brief</td></tr>
  <tr><td style="padding-bottom:14px;font-size:13px;color:{MUTED};">{date_text} &nbsp;|&nbsp; {total} stories</td></tr>
  <tr><td style="padding-bottom:16px;font-size:14px;">{nav}</td></tr>
  {notice_html}
  {top_html}
  {section_html}
  <tr><td style="padding-top:22px;font-size:11px;color:{MUTED};">{escape(cost_line)}</td></tr>
</table>
</td></tr></table>
</body></html>"""
    return subject, page
