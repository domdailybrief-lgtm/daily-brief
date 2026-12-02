"""Claude calls (screening, summaries, top stories) with a hard spending guard."""
import calendar
import datetime as dt
import json
import os
from typing import Literal

import anthropic
from pydantic import BaseModel

import config

STYLE = (
    "Write in plain, punchy English for an equity analyst. "
    "Never use semicolons, en dashes or em dashes. Use commas or full stops instead."
)


# ---------- spending guard ----------

class Budget:
    """Tracks real spend from the API's own token counts and refuses calls past today's share."""

    def __init__(self, costs: dict, today: dt.date):
        self.costs = costs
        self.today = today
        self.month = today.strftime("%Y-%m")
        self.spent_today = 0.0
        spent_month = costs.get(self.month, 0.0)
        days_in_month = calendar.monthrange(today.year, today.month)[1]
        days_left = days_in_month - today.day + 1
        self.allowance = max(0.0, (config.MONTHLY_BUDGET_USD - spent_month) / days_left)
        self.skipped: list[str] = []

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
        _client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    return _client


def _ask(budget: Budget, label: str, prompt: str, schema, max_out: int):
    """One structured call. Returns the parsed result, or None if skipped or failed."""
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
    except anthropic.APIStatusError as exc:
        print(f"  ! {label} failed: {exc.status_code} {exc.message}")
        budget.skipped.append(label)
        return None
    except anthropic.APIConnectionError as exc:
        print(f"  ! {label} failed: connection ({exc})")
        budget.skipped.append(label)
        return None
    budget.record(resp.usage)
    print(f"  $ {label}: {resp.usage.input_tokens} in, {resp.usage.output_tokens} out")
    if resp.stop_reason != "end_turn" or resp.parsed_output is None:
        print(f"  ! {label} ended with {resp.stop_reason}")
        budget.skipped.append(label)
        return None
    return resp.parsed_output


# ---------- 1. screening ----------

class Pick(BaseModel):
    id: int
    tickers: list[str]


class Picks(BaseModel):
    picks: list[Pick]


def _company_lines(group: dict) -> str:
    return "\n".join(f"{t}: {n}" for t, n in group["companies"].items())


def screen(budget: Budget, group: dict, stories: list[dict]) -> list[dict] | None:
    lines = "\n".join(
        f"{i} | {s['title']} | {s['source']} | {len(s['also']) + 1} outlets"
        for i, s in enumerate(stories)
    )
    prompt = f"""You screen news for an Australian equity analyst covering these {group['name']} stocks:
{_company_lines(group)}

Pick up to {config.STORIES_PER_GROUP} stories that could move or inform a view on these stocks, best first.
Prefer company specific news, regulation, pricing, demand data, competitor moves and results.
Skip listicles, promos, sport, celebrity, opinion with no facts, and stories about unrelated companies with similar names.
Never pick two stories about the same event. For each pick give the tickers it affects (from the list above only).

Stories (id | headline | outlet | number of outlets covering it):
{lines}"""
    out = _ask(budget, f"screen {group['key']}", prompt, Picks, max_out=3000)
    if out is None:
        return None
    valid = set(group["companies"])
    chosen, seen = [], set()
    for p in out.picks:
        if 0 <= p.id < len(stories) and p.id not in seen:
            seen.add(p.id)
            story = stories[p.id]
            story["tickers"] = [t for t in p.tickers if t in valid]
            chosen.append(story)
    return chosen[: config.STORIES_PER_GROUP]


def fallback_screen(group: dict, stories: list[dict]) -> list[dict]:
    """No AI available: rank by how many outlets covered it and whether a company is named."""
    names = {t: n.lower().split()[0] for t, n in group["companies"].items()}

    def score(s):
        text = s["title"].lower()
        hits = [t for t, n in names.items() if n in text]
        s["tickers"] = hits
        return (len(hits) > 0, len(s["also"]))

    return sorted(stories, key=score, reverse=True)[: config.STORIES_PER_GROUP]


# ---------- 2. summaries ----------

class Summary(BaseModel):
    id: int
    what: str
    why: str
    sentiment: Literal["positive", "negative", "neutral"]


class Summaries(BaseModel):
    items: list[Summary]


def summarise(budget: Budget, group: dict, stories: list[dict]) -> bool:
    blocks = []
    for i, s in enumerate(stories):
        body = s.get("text") or "(Full article not available. Use the headline only and do not invent details.)"
        blocks.append(
            f"### Story {i}\nHeadline: {s['title']}\nOutlet: {s['source']}\n"
            f"Tickers: {', '.join(s.get('tickers') or []) or 'sector wide'}\n\n{body}"
        )
    prompt = f"""You write a daily brief for an Australian equity analyst covering:
{_company_lines(group)}

For every story below write:
what: one sentence, at most 25 words, saying what actually happened. Include the key number if there is one.
why: one sentence, at most 30 words, on the implication for the named ticker(s). Be specific about earnings, demand, costs, regulation or competition. Name the ticker.
sentiment: positive, negative or neutral for those tickers.
Only use facts from the text given. {STYLE}

{chr(10).join(blocks)}"""
    out = _ask(budget, f"summaries {group['key']}", prompt, Summaries, max_out=8000)
    if out is None:
        return False
    for item in out.items:
        if 0 <= item.id < len(stories):
            stories[item.id].update(what=item.what, why=item.why, sentiment=item.sentiment)
    return True


# ---------- 3. top stories ----------

class Top(BaseModel):
    ref: str
    line: str


class TopList(BaseModel):
    items: list[Top]


def top_stories(budget: Budget, sections: list[dict]) -> list[dict]:
    lookup, lines = {}, []
    for sec in sections:
        for i, s in enumerate(sec["stories"]):
            ref = f"{sec['key']}-{i}"
            lookup[ref] = s
            lines.append(f"{ref} | {', '.join(s.get('tickers') or [])} | {s['title']} | {s.get('why', '')}")
    if not lines:
        return []
    prompt = f"""From today's stories across gaming, transport and infrastructure, choose the {config.TOP_STORIES} that matter most for the share prices covered.
For each give its ref and one line of at most 20 words saying why it leads today. {STYLE}

ref | tickers | headline | why it matters
{chr(10).join(lines)}"""
    out = _ask(budget, "top stories", prompt, TopList, max_out=2000)
    if out is None:
        return []
    return [
        {"ref": t.ref, "line": t.line, "story": lookup[t.ref]}
        for t in out.items[: config.TOP_STORIES]
        if t.ref in lookup
    ]
