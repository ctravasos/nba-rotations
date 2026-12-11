"""Render the static site into site/ (deploy that folder to Netlify / Vercel / Cloudflare Pages)."""
import os
import shutil
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import stats
from .config import MIN_MPG, MIN_RATE_FLOOR, MIN_RATE_SHOWN, RECENT_GAMES, season_label
from .data import ROOT

SITE = ROOT / "site"
SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={date}"
EASTERN = ZoneInfo("America/New_York")  # NBA game dates are Eastern

env = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=select_autoescape(),
                  trim_blocks=True, lstrip_blocks=True)
env.filters["pct"] = lambda x: f"{x * 100:.0f}%" if x else ""
# The current season is the newest one with data (see stats.latest_season)
CURRENT_SEASON = stats.latest_season() if stats.available_seasons() else None

env.globals.update(
    # URL prefix when hosted in a subfolder, e.g. "/nba-rotations" on GitHub Pages
    base=os.environ.get("SITE_BASE", "").rstrip("/"),
    COLUMNS=stats.COLUMNS, SLOTS=stats.SLOTS, column_label=stats.column_label, ordinal=stats.ordinal,
    CURRENT_SEASON=CURRENT_SEASON, RECENT_GAMES=RECENT_GAMES, MIN_RATE_SHOWN=MIN_RATE_SHOWN,
    MIN_RATE_FLOOR=MIN_RATE_FLOOR,
    MIN_MPG=MIN_MPG,
    season_label=season_label, short_name=stats.short_name,
    is_slot=lambda period, phase: (period, phase) in stats.SLOT_KEYS,
    the_diff=stats.the_diff,
)


def heat(rate: float, kind: str) -> str:
    """Inline background for a rate cell: green for check-ins, red for check-outs."""
    if not rate:
        return ""
    rgb = "34,168,74" if kind == "in" else "224,48,48"
    return f"background: rgba({rgb},{min(rate, 1) * 0.85:.2f})"


env.globals["heat"] = heat


def text_heat(rate: float, kind: str) -> str:
    """Inline text colour (no background) for secondary rate columns: brighter = higher rate."""
    if rate is None:
        return ""
    rgb = "91,208,122" if kind == "in" else "240,112,112"
    return f"color: rgba({rgb},{0.35 + 0.65 * min(rate, 1):.2f})"


env.globals["text_heat"] = text_heat


def sign_color(x: float) -> str:
    """Green for a positive Diff, red for negative, plain for (rounded) zero."""
    if round(x, 1) > 0:
        return "color: var(--color-in-text)"
    if round(x, 1) < 0:
        return "color: var(--color-out-text)"
    return ""


env.globals["sign_color"] = sign_color


def listed(rows: list[dict], show_recent: bool) -> list[dict]:
    """Card rows that make the cut, highest PPG first.
    Current season: 50%+ in Season or L10, and 25%+ in both. Past seasons: 50%+ Season."""
    def keep(r):
        if not show_recent:
            return r["rate"] >= MIN_RATE_SHOWN
        return (max(r["rate"], r["recent"]) >= MIN_RATE_SHOWN
                and min(r["rate"], r["recent"]) >= MIN_RATE_FLOOR)
    return sorted((r for r in rows if keep(r)), key=lambda r: -r["ppg"])


env.globals["listed"] = listed


def write(path: str, template: str, **ctx) -> None:
    out = SITE / path / "index.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(env.get_template(template).render(**ctx), encoding="utf-8")


def season_path(season: int) -> str:
    return "" if season == CURRENT_SEASON else f"{season_label(season)}/"


env.globals["season_path"] = season_path


def games_on(day) -> list[dict]:
    try:
        events = requests.get(SCOREBOARD.format(date=day.strftime("%Y%m%d")), timeout=20).json().get("events", [])
    except requests.RequestException:
        return []
    games = []
    for e in events:
        comp = e["competitions"][0]
        teams = {c["homeAway"]: c for c in comp["competitors"]}
        games.append({
            "id": e["id"],
            "status": e["status"]["type"]["shortDetail"],
            "started": e["status"]["type"]["state"] != "pre",
            **{side: {"abbr": stats.ABBR.get(t["team"]["abbreviation"], t["team"]["abbreviation"]),
                      "name": t["team"]["displayName"], "logo": t["team"].get("logo"),
                      "short": t["team"].get("shortDisplayName") or t["team"]["displayName"],
                      "color": f"#{t['team']['color']}" if t["team"].get("color") else None,
                      "score": t.get("score"), "record": (t.get("records") or [{}])[0].get("summary")}
               for side, t in teams.items()},
        })
    return games


def build() -> None:
    if SITE.exists():
        shutil.rmtree(SITE)
    shutil.copytree(ROOT / "static", SITE / "static")
    seasons = stats.available_seasons()
    updated = datetime.now(EASTERN).strftime("%b %d, %I:%M %p ET")
    common = {"seasons": seasons, "updated": updated}

    _, _, teams = stats.load(CURRENT_SEASON)
    team_list = sorted(teams.to_dict("records"), key=lambda t: t["team_display_name"])

    players_now = stats.all_players(CURRENT_SEASON)
    # Yesterday, today and tomorrow: the Today page picks the visitor's current Eastern date in
    # the browser, so it stays right even when a scheduled rebuild runs hours late
    today = datetime.now(EASTERN).date()
    days = []
    for offset in (-1, 0, 1):
        day = today + timedelta(days=offset)
        games = [g for g in games_on(day) if {g["away"]["abbr"], g["home"]["abbr"]} <= set(teams.abbr)]
        days.append({"date": day.isoformat(), "label": f"{day:%A, %B} {day.day}", "games": games,
                     "is_build_day": offset == 0})
        for g in games:
            away = stats.team_season(CURRENT_SEASON, g["away"]["abbr"])
            home = stats.team_season(CURRENT_SEASON, g["home"]["abbr"])
            write(f"games/{g['id']}", "game.html", g=g, active="home", away=away, home=home,
                  away_cards=stats.vs_opponent_cards(away, CURRENT_SEASON, home["abbr"]),
                  home_cards=stats.vs_opponent_cards(home, CURRENT_SEASON, away["abbr"]),
                  key_players=stats.key_players(away, home), **common)
    write("", "index.html", days=days, active="home", **common)
    write("teams", "teams.html", teams=team_list, active="teams", **common)
    write("about", "about.html", active="about", **common)

    player_ids = set()
    for season in seasons:
        print(f"  {season_label(season)}")
        _, _, season_teams = stats.load(season)
        for abbr in sorted(season_teams.abbr):
            write(f"teams/{abbr}/{season_path(season)}", "team.html", season=season,
                  t=stats.team_season(season, abbr), active="teams", **common)
        roster = players_now if season == CURRENT_SEASON else stats.all_players(season)
        player_ids.update(p["id"] for p in roster)  # every player keeps a page (team pages link to them)
        write(f"players/{season_path(season)}", "players.html", season=season,
              players=[p for p in roster if p["mpg"] > MIN_MPG], active="players", **common)

    for pid in sorted(player_ids):
        if (h := stats.player_history(pid)) is not None:
            write(f"players/{pid}", "player.html", p=h, active="players", **common)
    print(f"  built {len(player_ids)} player pages -> {SITE}")
