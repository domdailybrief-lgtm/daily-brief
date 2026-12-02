"""Everything you might want to change lives in this file."""

# Claude model and its price in US dollars per million tokens
MODEL = "claude-haiku-5-5"
PRICE_IN_PER_M = 0.10
PRICE_OUT_PER_M = 0.50

# Hard monthly AI budget in US dollars. The script spreads this evenly over the
# days left in the month and stops calling Claude once a day's share is used.
MONTHLY_BUDGET_USD = 1.00

# Send time in Sydney (the GitHub schedule runs twice so daylight saving is covered)
SEND_HOUR = 7
SEND_MINUTE = 30

STORIES_PER_GROUP = 15
TOP_STORIES = 5
LOOKBACK_HOURS = 48          # only consider news from the last two days
REPEAT_WINDOW_DAYS = 7       # never resend a story sent in the last week
RESULTS_PER_QUERY = 20

GROUPS = [
    {
        "key": "gaming",
        "name": "Gaming",
        "companies": {
            "TAH": "Tabcorp Holdings",
            "TLC": "The Lottery Corporation",
            "JIN": "Jumbo Interactive",
            "SGR": "Star Entertainment Group",
            "SKC": "SkyCity Entertainment",
            "ALL": "Aristocrat Leisure",
            "LNW": "Light & Wonder",
        },
        "queries": [
            "Tabcorp", "\"Lottery Corporation\"", "\"Jumbo Interactive\"",
            "\"Star Entertainment\"", "SkyCity casino", "\"Aristocrat Leisure\"",
            "\"Light & Wonder\"", "poker machine reform Australia",
            "online wagering advertising ban Australia", "casino regulator Australia",
            "Oz Lotto Powerball jackpot", "gaming machine cashless card",
        ],
    },
    {
        "key": "transport",
        "name": "Transport",
        "companies": {
            "QAN": "Qantas Airways",
            "VGN": "Virgin Australia",
            "FLT": "Flight Centre Travel Group",
            "AZJ": "Aurizon Holdings",
            "BXB": "Brambles",
        },
        "queries": [
            "Qantas", "\"Virgin Australia\"", "\"Flight Centre\"", "Aurizon",
            "Brambles CHEP", "Australia airfares", "jet fuel price airlines",
            "Australian outbound travel demand", "rail freight Australia coal grain",
            "pallet pooling supply chain",
        ],
    },
    {
        "key": "infrastructure",
        "name": "Infrastructure",
        "companies": {
            "TCL": "Transurban Group",
            "ALX": "Atlas Arteria",
            "DBI": "Dalrymple Bay Infrastructure",
            "CWY": "Cleanaway Waste Management",
        },
        "queries": [
            "Transurban", "\"Atlas Arteria\"", "\"Dalrymple Bay\"", "Cleanaway",
            "toll road Australia", "APRR toll France", "Chicago Skyway",
            "Queensland metallurgical coal exports", "waste levy Australia",
            "infrastructure regulated asset pricing Australia",
        ],
    },
]
