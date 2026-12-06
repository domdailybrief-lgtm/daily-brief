"""Fixed settings live here. Coverage, searches and watched sites live in coverage.yml."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent

# Claude model and its price in US dollars per million tokens
MODEL = "claude-haiku-5-5"
PRICE_IN_PER_M = 0.10
PRICE_OUT_PER_M = 0.50

SEND_HOUR = 7
SEND_MINUTE = 30
TOP_STORIES = 5
REPEAT_WINDOW_DAYS = 7      # never resend a story sent in the last week
RESULTS_PER_QUERY = 20
LOOKBACK_HOURS = 24         # Google News results must be from the last day


def load_coverage() -> tuple[dict, str | None]:
    """Returns (coverage, problem). A broken file never stops the brief: it says what is wrong."""
    path = ROOT / "coverage.yml"
    backup = ROOT / "state" / "coverage_last_good.yml"
    problems = []
    try:
        text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        if not isinstance(data, dict) or not data.get("groups"):
            raise yaml.YAMLError("no groups found")
        backup.parent.mkdir(exist_ok=True)
        backup.write_text(text, encoding="utf-8")
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" near line {mark.line + 1}" if mark else ""
        problems.append(
            f"coverage.yml could not be read{where}, so yesterday's version was used. "
            "Check the indentation there."
        )
        data = yaml.safe_load(backup.read_text(encoding="utf-8")) if backup.exists() else {}

    settings = data.get("settings") or {}
    groups = []
    for g in data.get("groups") or []:
        companies = {}
        for ticker, info in (g.get("companies") or {}).items():
            info = info or {}
            companies[str(ticker).upper()] = {
                "name": info.get("name") or str(ticker),
                "aliases": [str(a) for a in info.get("aliases") or []],
                "operates_in": [str(c) for c in info.get("operates_in") or ["Australia"]],
            }
        if not g.get("key") or not companies:
            problems.append(f"a group in coverage.yml is missing its key or companies ({g.get('name')})")
            continue
        groups.append({
            "key": str(g["key"]),
            "name": str(g.get("name") or g["key"]).strip(),
            "companies": companies,
            "themes": [str(t) for t in g.get("themes") or []],
        })
    coverage = {
        "stories_per_section": int(settings.get("stories_per_section", 10)),
        "monthly_budget_usd": float(settings.get("monthly_budget_usd", 1.0)),
        "max_article_age_days": int(settings.get("max_article_age_days", 3)),
        "groups": groups,
        "watch": [w for w in data.get("watch") or [] if isinstance(w, dict)],
        "blocked": [str(b).lower() for b in data.get("blocked") or []],
    }
    return coverage, (" ".join(problems) or None)
