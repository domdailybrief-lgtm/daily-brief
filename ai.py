"""Claude calls (screening, summaries, website notes, AGEM, top stories) with a hard spending guard."""
import calendar
import datetime as dt
import os
from typing import Literal

import anthropic
from pydantic import BaseModel, ValidationError

import config

STYLE = (
    "Write in plain, punchy English for an equity analyst. "
    "Never use semicolons, en dashes or em dashes. Use commas or full stops instead."
)


# ---------- spending guard ----------

class Budget:
    """Tracks real spend from the API's own token counts and refuses calls past today's share."""

    def __init__(self, costs: dict, today: dt.date, monthly_usd: float):
        self.costs = costs
        self.month = today.strftime("%Y-%m")
        self.monthly_usd = monthly_usd
        self.spent_today = 0.0
        days_in_month = calendar.monthrange(today.year, today.month)[1]
        days_left = days_in_month - today.day + 1
        left = max(0.0, monthly_usd - costs.get(self.month, 0.0))
        # A day may use up to 3x its even share (calls are checked against their worst case,
        # which is far above what they really cost), but never more than what is left this month.
        self.allowance = min(left, 3 * left / days_left)
        self.skipped: list[str] = []     # skipped to stay in budget
        self.errors: list[tuple[str, str]] = []   # (step, reason) for calls that failed

    @staticmethod
    def cost(tokens_in: int, tokens_out: int) -> float:
        return tokens_in * config.PRICE_IN_PER_M / 1e6 + tokens_out * config.PRICE_OUT_PER_M / 1e6

    def can_afford(self, prompt_chars: int, max_out: int) -> bool:
        # Worst case: about 3.5 characters per token in, and the full output cap used.
        worst = self.cost(int(prompt_chars / 3.5) + 500, max_out)
        return self.spent_today + worst <= self.allowance

    def record(self, usage) -> None:
        self.spent_today += self.cost(usage.input_tokens, usage.output_tokens)

    def commit(self) -> None:
        self.costs[self.month] = round(self.costs.get(self.month, 0.0) + self.spent_today, 6)

    @property
    def month_total(self) -> float:
        return self.costs.get(self.month, 0.0)


_client = None


def client():
    global _client
    if _client is None:
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not key:
            raise RuntimeError("the ANTHROPIC_API_KEY secret is missing or empty on GitHub")
        _client = anthropic.Anthropic(api_key=key)
    return _client


def _ask(budget: Budget, label: str, prompt: str, schema, max_out: int):
    """One structured call, retried once with double room if the answer gets cut off.
    Returns the parsed result, or None if skipped or failed (the failure is noted, never raised)."""
    reason = ""
    for attempt in (1, 2):
        if not budget.can_afford(len(prompt), max_out):
            print(f"  $ skipped {label}: over today's budget")
            budget.skipped.append(label)
            return None
        try:
            resp = client().messages.parse(
                model=config.MODEL,
                max_tokens=max_out,
                output_config={"effort": "low"},
                messages=[{"role": "user", "content": prompt}],
                output_format=schema,
            )
        except RuntimeError as exc:                  # missing key: retrying will not help
            reason = str(exc)
            break
        except anthropic.APIStatusError as exc:
            reason = f"Anthropic said {exc.status_code}: {exc.message}"
            if exc.status_code in (400, 401, 403, 404):
                break                                # bad key, no credit, wrong model: retrying will not help
        except anthropic.APIConnectionError:
            reason = "could not reach Anthropic"
        except ValidationError:
            # The JSON was cut off mid answer (Haiku's thinking shares the max_tokens room).
            # The tokens were still billed, so count the worst case.
            budget.spent_today += budget.cost(int(len(prompt) / 3.5) + 500, max_out)
            reason = "the answer was cut off"
            max_out *= 2
        except Exception as exc:                     # never let one call stop the brief
            reason = f"{type(exc).__name__}: {str(exc)[:200]}"
        else:
            budget.record(resp.usage)
            print(f"  $ {label}: {resp.usage.input_tokens} in, {resp.usage.output_tokens} out")
            if resp.stop_reason == "end_turn" and resp.parsed_output is not None:
                return resp.parsed_output
            reason = f"the answer ended early ({resp.stop_reason})"
            if resp.stop_reason == "max_tokens":
                max_out *= 2
        print(f"  ! {label} attempt {attempt} failed: {reason}")
    budget.errors.append((label, reason))
    return None


def _company_lines(group: dict) -> str:
    return "\n".join(
        f"{t}: {c['name']} (also called {', '.join(c['aliases']) or 'n/a'}). Operates in {', '.join(c['operates_in'])}."
        for t, c in group["companies"].items()
    )


# ---------- 1. screening ----------

class Pick(BaseModel):
    id: int
    tickers: list[str]


class Picks(BaseModel):
    picks: list[Pick]


def screen(budget: Budget, group: dict, stories: list[dict], want: int) -> list[dict] | None:
    lines = "\n".join(
        f"{i} | {s['title']} | {s['source']} | {len(s['also']) + 1} outlets"
        for i, s in enumerate(stories)
    )
    prompt = f"""You screen news for an equity analyst who covers ONLY these ASX listed stocks in {group['name']}:
{_company_lines(group)}

Pick up to {want} stories, best first, that a professional analyst on these stocks would genuinely want to read today.
A story qualifies if it is about one of these companies, or it clearly moves their earnings, demand, costs, regulation or competition even without naming them.
Overseas news only qualifies if it concerns a country where one of these companies operates, as listed above.

Reject: retail investor and stock tip pages, share price or quote pages, buyback notices, listicles and rankings, promotions, sport, celebrity and lifestyle, general politics with no clear link, and stories about other listed companies with similar names.
Never pick two stories about the same event. Picking fewer is better than picking weak stories.
For each pick give the tickers it affects, from this list only: {', '.join(group['companies'])}.

Stories (id | headline | outlet | number of outlets covering it):
{lines}"""
    out = _ask(budget, f"screening {group['name']}", prompt, Picks, max_out=8000)
    if out is None:
        return None
    valid = set(group["companies"])
    chosen, seen = [], set()
    for p in out.picks:
        tickers = [t for t in p.tickers if t in valid]
        if 0 <= p.id < len(stories) and p.id not in seen and tickers:
            seen.add(p.id)
            stories[p.id]["tickers"] = tickers
            chosen.append(stories[p.id])
    return chosen


def fallback_screen(group: dict, stories: list[dict], want: int, tag) -> list[dict]:
    """No AI available: keep only stories that name a covered company, most covered first."""
    named = []
    for s in stories:
        s["tickers"] = tag(s, group)
        if s["tickers"]:
            named.append(s)
    return sorted(named, key=lambda s: len(s["also"]), reverse=True)[:want]


# ---------- 2. summaries and implications ----------

class Summary(BaseModel):
    id: int
    summary: str
    implication: str
    sentiment: Literal["positive", "negative", "neutral"]


class Summaries(BaseModel):
    items: list[Summary]


def summarise(budget: Budget, group: dict, stories: list[dict]) -> bool:
    blocks = []
    for i, s in enumerate(stories):
        body = s.get("text") or "(Full article not available. Work from the headline only and do not invent details.)"
        blocks.append(
            f"### Story {i}\nHeadline: {s['title']}\nOutlet: {s['source']}\n"
            f"Tickers: {', '.join(s.get('tickers') or [])}\n\n{body}"
        )
    prompt = f"""You write the daily brief for an equity analyst covering these ASX listed {group['name']} stocks:
{_company_lines(group)}

For every story below write:
summary: one sentence of at most 25 words on what actually happened. Include the key number if there is one.
implication: the key implication for the stocks covered, at most 35 words. Name the ticker(s), say which way it cuts and through what (revenue, volumes, margins, costs, regulation, competition or valuation). Be specific, not generic.
sentiment: positive, negative or neutral for those tickers.
Only use facts from the text given. {STYLE}

{chr(10).join(blocks)}"""
    out = _ask(budget, f"summaries {group['name']}", prompt, Summaries, max_out=16000)
    if out is None:
        return False
    for item in out.items:
        if 0 <= item.id < len(stories):
            stories[item.id].update(summary=item.summary, implication=item.implication, sentiment=item.sentiment)
    return True


# ---------- 3. updated websites ----------

class SiteNote(BaseModel):
    id: int
    relevant: bool
    summary: str
    implication: str


class SiteNotes(BaseModel):
    items: list[SiteNote]


def site_notes(budget: Budget, changes: list[dict], all_companies: dict) -> None:
    if not changes:
        return
    blocks = [
        f"### Site {i}: {c['name']} (relevant to {', '.join(c['tickers'])})\nNew text since yesterday:\n"
        + "\n".join(f"- {l}" for l in c["new_lines"])
        for i, c in enumerate(changes)
    ]
    companies = "\n".join(f"{t}: {c['name']}" for t, c in all_companies.items())
    prompt = f"""These primary-source websites changed since yesterday. The analyst covers these ASX stocks:
{companies}

For each site: relevant is false if the new text is only menus, dates, cookie notices or other housekeeping.
Otherwise write summary (at most 25 words, what was published) and implication (at most 30 words, key implication for the named tickers).
{STYLE}

{chr(10).join(blocks)}"""
    out = _ask(budget, "updated websites", prompt, SiteNotes, max_out=8000)
    if out is None:
        return
    for n in out.items:
        if 0 <= n.id < len(changes):
            changes[n.id].update(relevant=n.relevant, summary=n.summary, implication=n.implication)


class AgemNote(BaseModel):
    comparison: str


def agem_note(budget: Budget, agem: dict) -> None:
    rows = "\n".join(
        f"{r['ticker']} {r['name']}: {r['mom']:+.1f}% month, {r['yoy']:+.1f}% year, index contribution {r['contribution']} points"
        for r in agem["rows"]
    )
    prompt = f"""AGEM Index for {agem['month']}: {agem['index_value']}, {agem['index_mom']:+.1f}% on the month, {agem['index_yoy']:+.1f}% on the year.
{rows}
AGEM's own commentary: {agem['narrative'][:1500]}

In at most 60 words, compare ALL and LNW share price performance with the AGEM Index for the month, and say what drove the gap (for example currency or a specific peer such as Konami). Use the numbers. {STYLE}"""
    out = _ask(budget, "AGEM comparison", prompt, AgemNote, max_out=4000)
    if out is not None:
        agem["comparison"] = out.comparison


# ---------- 4. top stories ----------

class Top(BaseModel):
    ref: str
    line: str


class TopList(BaseModel):
    items: list[Top]


def top_stories(budget: Budget, sections: list[dict], n: int) -> list[dict]:
    lookup, lines = {}, []
    for sec in sections:
        for i, s in enumerate(sec["stories"]):
            ref = f"{sec['key']}-{i}"
            lookup[ref] = s
            lines.append(f"{ref} | {', '.join(s.get('tickers') or [])} | {s['title']} | {s.get('implication', '')}")
    if not lines:
        return []
    prompt = f"""From today's stories, choose the {n} that matter most for the share prices covered.
For each give its ref and one line of at most 20 words on why it leads today. {STYLE}

ref | tickers | headline | key implication
{chr(10).join(lines)}"""
    out = _ask(budget, "top stories", prompt, TopList, max_out=6000)
    if out is None:
        return []
    return [
        {"ref": t.ref, "line": t.line, "story": lookup[t.ref]}
        for t in out.items[:n]
        if t.ref in lookup
    ]
