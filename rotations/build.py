"""Render the static site into site/ (deploy that folder to Netlify / Vercel / Cloudflare Pages)."""
import os
import shutil
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import stats
from .config import LEAGUES, MIN_RATE_FLOOR, MIN_RATE_SHOWN, RECENT_GAMES, NBA, League
from .data import ROOT

SITE = ROOT / "site"
SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/{lg}/scoreboard?dates={date}"
EASTERN = ZoneInfo("America/New_York")  # NBA / WNBA game dates are Eastern

env = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=select_autoescape(),
                  trim_blocks=True, lstrip_blocks=True)
env.filters["pct"] = lambda x: f"{x * 100:.0f}%" if x else ""
env.globals.update(
    # URL prefix when hosted in a subfolder, e.g. "/nba-rotations" on GitHub Pages
    base=os.environ.get("SITE_BASE", "").rstrip("/"),
    ordinal=stats.ordinal, RECENT_GAMES=RECENT_GAMES, MIN_RATE_SHOWN=MIN_RATE_SHOWN,
    MIN_RATE_FLOOR=MIN_RATE_FLOOR, short_name=stats.short_name, the_diff=stats.the_diff,
    LEAGUES=LEAGUES,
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


@dataclass(frozen=True)
class SiteLeague:
    """What the templates need about one league: `lg` in every page's context."""
    league: League
    current: int          # newest season with data (stats.latest_season)
    seasons: tuple

    def __getattr__(self, name):  # name, key, prefix, min_mpg, ... come from the League
        return getattr(self.league, name)

    def season_label(self, season: int) -> str:
        return self.league.season_label(season)

    def season_path(self, season: int) -> str:
        return "" if season == self.current else f"{self.season_label(season)}/"


def games_on(lg: League, day) -> list[dict]:
    try:
        url = SCOREBOARD.format(lg=lg.key, date=day.strftime("%Y%m%d"))
        events = requests.get(url, timeout=20).json().get("events", [])
    except requests.RequestException:
        return []
    abbr = dict(lg.abbr)
    games = []
    for e in events:
        comp = e["competitions"][0]
        teams = {c["homeAway"]: c for c in comp["competitors"]}
        games.append({
            "id": e["id"],
            "status": e["status"]["type"]["shortDetail"],
            "started": e["status"]["type"]["state"] != "pre",
            "league": lg.name,
            **{side: {"abbr": abbr.get(t["team"]["abbreviation"], t["team"]["abbreviation"]),
                      "name": t["team"]["displayName"], "logo": t["team"].get("logo"),
                      "short": t["team"].get("shortDisplayName") or t["team"]["displayName"],
                      "color": f"#{t['team']['color']}" if t["team"].get("color") else None,
                      "score": t.get("score"), "record": (t.get("records") or [{}])[0].get("summary")}
               for side, t in teams.items()},
        })
    return games


def build_league(lg: SiteLeague, days: list, common: dict) -> None:
    """Every page for one league under lg.prefix ("" for the NBA, "/wnba" for the WNBA)."""
    league = lg.league
    ctx = {**common, "lg": lg, "L": stats.layout(league)}
    root = lg.prefix.lstrip("/")
    out = lambda path: f"{root}/{path}" if root else path

    _, _, teams = stats.load(league, lg.current)
    team_list = sorted(teams.to_dict("records"), key=lambda t: t["team_display_name"])
    players_now = stats.all_players(league, lg.current)

    # Today's games for this league (yesterday / today / tomorrow; the page picks the date)
    for d in days:
        games = [g for g in games_on(league, date.fromisoformat(d["date"]))
                 if {g["away"]["abbr"], g["home"]["abbr"]} <= set(teams.abbr)]
        for g in games:
            away = stats.team_season(league, lg.current, g["away"]["abbr"])
            home = stats.team_season(league, lg.current, g["home"]["abbr"])
            g["href"] = f"{lg.prefix}/games/{g['id']}/"
            write(out(f"games/{g['id']}"), "game.html", g=g, active="home", away=away, home=home,
                  away_cards=stats.vs_opponent_cards(league, away, lg.current, home["abbr"]),
                  home_cards=stats.vs_opponent_cards(league, home, lg.current, away["abbr"]),
                  key_players=stats.key_players(away, home), **ctx)
        d["games"] += games

    write(out("teams"), "teams.html", teams=team_list, active="teams", **ctx)
    # Seasons each team actually played (expansion teams don't have the early ones)
    team_seasons = {}
    for season in lg.seasons:
        for abbr in stats.load(league, season)[2].abbr:
            team_seasons.setdefault(abbr, []).append(season)
    player_ids = set()
    for season in lg.seasons:
        print(f"  {lg.name} {lg.season_label(season)}")
        _, _, season_teams = stats.load(league, season)
        for abbr in sorted(season_teams.abbr):
            write(out(f"teams/{abbr}/{lg.season_path(season)}"), "team.html", season=season,
                  t=stats.team_season(league, season, abbr), team_seasons=team_seasons[abbr],
                  active="teams", **ctx)
        roster = players_now if season == lg.current else stats.all_players(league, season)
        player_ids.update(p["id"] for p in roster)  # every player keeps a page (team pages link to them)
        write(out(f"players/{lg.season_path(season)}"), "players.html", season=season,
              players=[p for p in roster if p["mpg"] > lg.min_mpg], active="players", **ctx)

    for pid in sorted(player_ids):
        if (h := stats.player_history(league, pid)) is not None:
            write(out(f"players/{pid}"), "player.html", p=h, active="players", **ctx)
    print(f"  built {len(player_ids)} {lg.name} player pages")


def build() -> None:
    if SITE.exists():
        shutil.rmtree(SITE)
    shutil.copytree(ROOT / "static", SITE / "static")
    updated = datetime.now(EASTERN).strftime("%b %d, %I:%M %p ET")
    site_leagues = [SiteLeague(lg, stats.latest_season(lg), tuple(stats.available_seasons(lg)))
                    for lg in LEAGUES if stats.latest_season(lg) is not None]
    if not site_leagues or site_leagues[0].league is not NBA:
        raise SystemExit("No NBA data found - run `python run.py update --all` first.")
    common = {"updated": updated, "site_leagues": site_leagues}

    # Yesterday, today and tomorrow: the Today page picks the visitor's current Eastern date in
    # the browser, so it stays right even when a scheduled rebuild runs hours late. Each day
    # lists every league's games (WNBA games only appear May-October).
    today = datetime.now(EASTERN).date()
    days = [{"date": (today + timedelta(days=o)).isoformat(), "is_build_day": o == 0, "games": [],
             "label": f"{today + timedelta(days=o):%A, %B} {(today + timedelta(days=o)).day}"}
            for o in (-1, 0, 1)]
    for lg in site_leagues:
        build_league(lg, days, common)

    nba = site_leagues[0]
    home_ctx = {**common, "lg": nba, "L": stats.layout(nba.league)}
    write("", "index.html", days=days, active="home", **home_ctx)
    write("about", "about.html", active="about", **home_ctx)
    print(f"  site -> {SITE}")
