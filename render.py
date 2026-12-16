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


def _when(iso: str) -> str:
    t = dt.datetime.fromisoformat(iso).astimezone(SYD)
    hour = t.hour % 12 or 12
    return f"{t.strftime('%a')} {t.day} {t.strftime('%b')}, {hour}:{t.minute:02d}{'am' if t.hour < 12 else 'pm'}"


def _chip(text: str, fg: str, bg: str) -> str:
    return (
        f'<span style="display:inline-block;padding:1px 7px;margin-right:4px;border-radius:9px;'
        f'font-size:11px;font-weight:600;color:{fg};background:{bg};">{escape(text)}</span>'
    )


def _tickers(tickers) -> str:
    return "".join(_chip(t, ACCENT, "#dbeafe") for t in tickers or [])


def _para(label: str, text: str) -> str:
    return (
        f'<p style="margin:5px 0 0;font-size:14px;line-height:1.5;color:{INK};">'
        f'<b>{label}</b> {escape(text)}</p>'
    )


def _heading(anchor: str, title: str, note: str = "") -> str:
    return f"""
<tr><td id="{anchor}" style="padding:24px 0 4px;border-bottom:2px solid {INK};">
  <span style="font-size:19px;font-weight:700;color:{INK};">{escape(title)}</span>
  <span style="font-size:12px;color:{MUTED};">&nbsp; {escape(note)}</span>
</td></tr>"""


def _story(s: dict, anchor: str) -> str:
    chips = _tickers(s.get("tickers"))
    if s.get("sentiment"):
        fg, bg, label = SENTIMENT[s["sentiment"]]
        chips += _chip(label, fg, bg)
    body = ""
    if s.get("summary"):
        body += _para("Summary.", s["summary"]) + _para("Key implication.", s["implication"])
        if not s.get("text"):
            body += (
                f'<p style="margin:4px 0 0;font-size:12px;color:{MUTED};font-style:italic;">'
                "Based on the headline only, the article could not be read.</p>"
            )
    if s.get("also"):
        names = ", ".join(escape(a["source"]) for a in s["also"][:4])
        more = f" and {len(s['also']) - 4} more" if len(s["also"]) > 4 else ""
        body += f'<p style="margin:4px 0 0;font-size:12px;color:{MUTED};">Also covered by {names}{more}</p>'
    return f"""
<tr><td id="{anchor}" style="padding:14px 0;border-bottom:1px solid {LINE};">
  <a href="{escape(s.get('url') or s['link'])}" style="font-size:15px;font-weight:600;line-height:1.35;color:{INK};text-decoration:none;">{escape(s['title'])}</a>
  <div style="margin-top:4px;font-size:12px;color:{MUTED};">{escape(s['source'])} &nbsp;|&nbsp; {_when(s['published'])}</div>
  <div style="margin-top:6px;">{chips}</div>
  {body}
</td></tr>"""


def _agem(a: dict) -> str:
    cell = f"padding:6px 8px;font-size:13px;border-bottom:1px solid {LINE};"

    def pct(v):
        colour = "#047857" if v > 0 else "#b91c1c" if v < 0 else MUTED
        return f'<span style="color:{colour};font-weight:600;">{v:+.1f}%</span>'

    rows = f'<tr><td style="{cell}"><b>AGEM Index</b></td><td style="{cell}text-align:right;">{escape(a["index_value"])}</td><td style="{cell}text-align:right;">{pct(a["index_mom"])}</td><td style="{cell}text-align:right;">{pct(a["index_yoy"])}</td></tr>'
    for r in a["rows"]:
        rows += f'<tr><td style="{cell}">{escape(r["ticker"])} {escape(r["name"])}</td><td style="{cell}text-align:right;">{escape(r["price"])}</td><td style="{cell}text-align:right;">{pct(r["mom"])}</td><td style="{cell}text-align:right;">{pct(r["yoy"])}</td></tr>'
    head = f"padding:6px 8px;font-size:11px;color:{MUTED};text-transform:uppercase;text-align:right;border-bottom:1px solid {LINE};"
    comparison = _para("Comparison.", a["comparison"]) if a.get("comparison") else ""
    return f"""
<tr><td style="padding:14px 0;border-bottom:1px solid {LINE};">
  <a href="{a['url']}" style="font-size:15px;font-weight:600;color:{INK};text-decoration:none;">AGEM Index, {escape(a['month'])} update</a>
  <div style="margin-top:6px;">{_tickers(['ALL', 'LNW'])}</div>
  <table role="presentation" cellpadding="0" cellspacing="0" style="margin-top:8px;border-collapse:collapse;min-width:420px;">
    <tr><td style="{head}text-align:left;"></td><td style="{head}">Price</td><td style="{head}">Month</td><td style="{head}">Year</td></tr>
    {rows}
  </table>
  {comparison}
</td></tr>"""


def _site(c: dict) -> str:
    body = (_para("Summary.", c["summary"]) + _para("Key implication.", c["implication"])) if c.get("summary") else (
        f'<p style="margin:5px 0 0;font-size:13px;color:{MUTED};">{escape(" | ".join(c["new_lines"][:3]))}</p>'
    )
    return f"""
<tr><td style="padding:14px 0;border-bottom:1px solid {LINE};">
  <a href="{escape(c['url'])}" style="font-size:15px;font-weight:600;color:{INK};text-decoration:none;">{escape(c['name'])} updated</a>
  <div style="margin-top:6px;">{_tickers(c['tickers'])}</div>
  {body}
</td></tr>"""


def _asx(items: list[dict]) -> str:
    rows = ""
    for a in items:
        flag = _chip("Price sensitive", "#92400e", "#fef3c7") if a["price_sensitive"] else ""
        rows += (
            f'<tr><td style="padding:5px 0;font-size:13px;line-height:1.45;border-bottom:1px solid {LINE};">'
            f'{_tickers([a["ticker"]])}<a href="{escape(a["url"])}" style="color:{INK};text-decoration:none;'
            f'{"font-weight:600;" if a["price_sensitive"] else ""}">{escape(a["headline"])}</a> {flag}'
            f'<span style="color:{MUTED};font-size:12px;"> {_when(a["date"])}</span></td></tr>'
        )
    return f"""
<tr><td style="padding:14px 0 4px;">
  <div style="font-size:15px;font-weight:600;color:{INK};">ASX announcements since the last brief</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:6px;">{rows}</table>
</td></tr>"""


def render(today: dt.date, sections: list[dict], top: list[dict], watch: dict,
           cost_line: str, notices: list[str]) -> tuple[str, str]:
    total = sum(len(sec["stories"]) for sec in sections)
    date_text = f"{today.strftime('%A')} {today.day} {today.strftime('%B %Y')}"
    names = ", ".join(sec["name"] for sec in sections) or "Gaming, Transport, Infrastructure, Energy"
    subject = f"Daily Brief | {names} | {today.strftime('%a')} {today.day} {today.strftime('%b')}"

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
            rows += (
                f'<tr><td style="padding:6px 0;font-size:14px;line-height:1.45;color:{INK};">'
                f'<b style="color:{ACCENT};">{n}.</b> <a href="#{t["ref"]}" style="color:{INK};text-decoration:none;font-weight:600;">'
                f'{escape(s["title"])}</a> <span style="color:{MUTED};font-size:12px;">{escape(" ".join(s.get("tickers") or []))}</span><br>'
                f'<span style="color:{MUTED};">{escape(t["line"])}</span></td></tr>'
            )
        top_html = f"""
<tr><td style="padding:16px 18px;background:#f8fafc;border:1px solid {LINE};border-radius:8px;">
  <div style="font-size:12px;font-weight:700;letter-spacing:1px;color:{MUTED};text-transform:uppercase;">Today's top {len(top)}</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table>
</td></tr>"""

    sites = [c for c in watch["sites"] if c.get("relevant", True)]
    has_watch = bool(watch.get("agem") or sites or watch["asx"])
    nav_items = []
    if has_watch:
        nav_items.append(("websites", "Updated websites"))
    nav_items += [(sec["key"], f"{sec['name']} ({len(sec['stories'])})") for sec in sections]
    nav = " &nbsp;&nbsp; ".join(
        f'<a href="#{k}" style="color:{ACCENT};text-decoration:none;font-weight:600;">{escape(label)}</a>'
        for k, label in nav_items
    )

    watch_html = ""
    if has_watch:
        inner = (_agem(watch["agem"]) if watch.get("agem") else "") + "".join(_site(c) for c in sites)
        if watch["asx"]:
            inner += _asx(watch["asx"])
        watch_html = _heading("websites", "Updated websites", "from primary sources") + (
            f'<tr><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{inner}</table></td></tr>'
        )

    section_html = ""
    for sec in sections:
        stories = "".join(_story(s, f"{sec['key']}-{i}") for i, s in enumerate(sec["stories"]))
        if not stories:
            stories = f'<tr><td style="padding:12px 0;color:{MUTED};font-size:14px;">No relevant new stories today.</td></tr>'
        section_html += _heading(sec["key"], sec["name"], ", ".join(sec["tickers"])) + (
            f'<tr><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{stories}</table></td></tr>'
        )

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
  {watch_html}
  {section_html}
  <tr><td style="padding-top:22px;font-size:11px;color:{MUTED};">{escape(cost_line)}</td></tr>
</table>
</td></tr></table>
</body></html>"""
    return subject, page
