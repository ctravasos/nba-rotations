import os
from dataclasses import dataclass
from datetime import date

NUM_SEASONS = 5           # current season + the 4 before it

IGNORE_TO_FIRST_SECS = 120  # timeouts in the first 2:00 of a quarter aren't Timeout 1 / 2
TO_WINDOW_SECS = 60     # subs within this much game clock before/after a timeout count as that timeout
RECENT_GAMES = 10       # "last N games" window shown next to season rates
MIN_RATE_SHOWN = 0.50   # cards need this in Season OR L10 ...
MIN_RATE_FLOOR = 0.25   # ... and at least this in both (past seasons, no L10: Season >= MIN_RATE_SHOWN)


@dataclass(frozen=True)
class League:
    key: str               # "nba" / "wnba": data subfolder and env-var prefix
    name: str
    prefix: str            # URL prefix: "" for the default league, "/wnba" otherwise
    quarter_secs: int      # 720 (12:00) / 600 (10:00)
    timeouts: int          # timeouts tracked per quarter: 2 (NBA) or 1 (WNBA's one media timeout)
    rollover_month: int    # the new season takes over on the 1st of this month
    spans_years: bool      # NBA seasons span two calendar years ("2025-26"); the WNBA's don't
    cup_notes: tuple       # ESPN scoreboard note text that marks in-season cup games
    cup_first_season: int
    cup_window: tuple      # ((year offset, month, day), ...) start / end of the cup schedule
    min_mpg: int           # Players tab only lists players averaging more than this
    abbr: tuple = ()       # (ESPN, standard) abbreviation pairs

    def season_for(self, day: date) -> int:
        """ESPN labels seasons by the year they end: NBA 2027 = 2026-27; WNBA 2026 = 2026."""
        if self.spans_years:
            return day.year + 1 if day.month >= self.rollover_month else day.year
        return day.year if day.month >= self.rollover_month else day.year - 1

    @property
    def current_season(self) -> int:
        # Worked out from today's date so the site rolls over each year on its own.
        # NBA_SEASON / WNBA_SEASON pin it for testing or rebuilding an old season.
        return int(os.environ.get(f"{self.key.upper()}_SEASON") or self.season_for(date.today()))

    @property
    def seasons(self) -> list[int]:
        return list(range(self.current_season - NUM_SEASONS + 1, self.current_season + 1))

    def season_label(self, season: int) -> str:
        return f"{season - 1}-{str(season)[-2:]}" if self.spans_years else str(season)


NBA = League(
    key="nba", name="NBA", prefix="", quarter_secs=720, timeouts=2,
    rollover_month=9, spans_years=True,  # Sept 1; preseason starts early October
    cup_notes=("NBA Cup", "In-Season Tournament"), cup_first_season=2024,  # began 2023-24
    cup_window=((-1, 10, 20), (-1, 12, 23)),
    min_mpg=24,
    abbr=(("GS", "GSW"), ("NY", "NYK"), ("SA", "SAS"), ("NO", "NOP"), ("UTAH", "UTA"), ("WSH", "WAS")),
)
WNBA = League(
    key="wnba", name="WNBA", prefix="/wnba", quarter_secs=600, timeouts=1,
    rollover_month=4, spans_years=False,  # April 1; the season tips off in May
    cup_notes=("Commissioner's Cup",), cup_first_season=2021,
    cup_window=((0, 5, 1), (0, 8, 15)),  # the 2022 final was July 26
    min_mpg=20,  # 40-minute games: same share of the game as 24 MPG in the NBA
    abbr=(("CONN", "CON"),),  # Connecticut was "CONN" until 2024
)
LEAGUES = (NBA, WNBA)  # NBA first: it's the default everywhere
