import os
from datetime import date

NUM_SEASONS = 5           # current season + the 4 before it
SEASON_ROLLOVER_MONTH = 9  # the new season takes over on Sept 1 (preseason starts early October)


def season_for(day: date) -> int:
    """ESPN labels seasons by the year they end: 2027 = the 2026-27 season."""
    return day.year + 1 if day.month >= SEASON_ROLLOVER_MONTH else day.year


# Worked out from today's date so the site rolls over each year on its own.
# NBA_SEASON pins it (e.g. NBA_SEASON=2026) for testing or rebuilding an old season.
CURRENT_SEASON = int(os.environ.get("NBA_SEASON") or season_for(date.today()))
SEASONS = list(range(CURRENT_SEASON - NUM_SEASONS + 1, CURRENT_SEASON + 1))

IGNORE_TO_FIRST_SECS = 120  # timeouts in the first 2:00 of a quarter aren't Timeout 1 / 2
TO_WINDOW_SECS = 60     # subs within this much game clock before/after a timeout count as that timeout
RECENT_GAMES = 10       # "last N games" window shown next to season rates
MIN_RATE_SHOWN = 0.50   # cards need this in Season OR L10 ...
MIN_RATE_FLOOR = 0.25   # ... and at least this in both (past seasons, no L10: Season >= MIN_RATE_SHOWN)
MIN_MPG = 24            # Players tab only lists players averaging more than this


def season_label(season: int) -> str:
    return f"{season - 1}-{str(season)[-2:]}"
