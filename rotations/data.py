"""Download ESPN play-by-play / box scores and extract substitutions at each quarter's
1st and 2nd timeout.

NBA rules make the first two timeouts of every quarter the mandatory (TV) timeouts: if
no team has called one by 6:59 (and a second by 2:59) the officials take it at the next
dead ball and charge it to a team. ESPN logs those charged timeouts like any other, so
"TO1" and "TO2" are simply the first two timeout stoppages in each quarter. The WNBA has one
mandatory media timeout per quarter, so only TO1 is tracked there (League.timeouts).

Only ~25% of mid-quarter subs happen at TO1/TO2 themselves, so each quarter is split into
phases anchored on them and every substitution lands in exactly one:
    start | pre1 (before TO1) | to1 | mid (TO1 -> TO2) | to2 | post (after TO2)
"""
import json
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import requests

from .config import IGNORE_TO_FIRST_SECS, LEAGUES, TO_WINDOW_SECS, League

ROOT = Path(__file__).resolve().parent.parent
_RAW = ROOT / "data" / "raw"
_PROCESSED = ROOT / "data" / "processed"


def raw_dir(lg: League) -> Path:
    # NBA keeps the original top-level folders; other leagues get a subfolder
    return _RAW if lg.key == "nba" else _RAW / lg.key


def processed_dir(lg: League) -> Path:
    return _PROCESSED if lg.key == "nba" else _PROCESSED / lg.key


RELEASES = "https://github.com/sportsdataverse/sportsdataverse-data/releases/download"
SOURCES = {
    "play_by_play": RELEASES + "/espn_{lg}_pbp/play_by_play_{season}.parquet",
    "player_box": RELEASES + "/espn_{lg}_player_boxscores/player_box_{season}.parquet",
}

REGULAR_SEASON = 2
PLAYOFFS = 3
PLAY_IN = 5

SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/{lg}/scoreboard?dates={date}"
ROSTER = "https://site.api.espn.com/apis/site/v2/sports/basketball/{lg}/teams/{team_id}/roster"


class SeasonNotPublished(Exception):
    """sportsdataverse hasn't released this season's files yet (early in a new season)."""


def download(lg: League, season: int, force: bool = False) -> None:
    raw = raw_dir(lg)
    raw.mkdir(parents=True, exist_ok=True)
    for kind, url in SOURCES.items():
        dest = raw / f"{kind}_{season}.parquet"
        if dest.exists() and not force:
            continue
        print(f"  downloading {lg.name} {dest.name} ...")
        resp = requests.get(url.format(lg=lg.key, season=season), timeout=300)
        if resp.status_code == 404:
            raise SeasonNotPublished(season)
        resp.raise_for_status()
        dest.write_bytes(resp.content)


def net_changes(subs: pd.DataFrame) -> tuple[list[str], list[str], list[tuple[str, str]]]:
    """Resolve a dead ball's substitutions (in order) into net ins, net outs and pairs.

    Chains collapse: "A in for B" then "C in for A" -> C in, B out, pair (C, B).
    """
    replaced: dict[str, str] = {}  # player on court now -> who they replaced at this stoppage
    for p_in, p_out in zip(subs.athlete_id_1, subs.athlete_id_2):
        orig = replaced.pop(p_out, p_out)
        if orig != p_in:  # re-entering for whoever just replaced them is no net change
            replaced[p_in] = orig
    # A player can be both a key and a value (went out, came back in for someone else)
    ins = set(replaced) - set(replaced.values())
    outs = set(replaced.values()) - set(replaced)
    pairs = []
    for p in ins:
        orig = replaced[p]
        while orig in replaced:
            orig = replaced[orig]
        pairs.append((p, orig))
    return sorted(ins), sorted(outs), sorted(pairs)


def phase_of(secs: float, to1: float, to2: float, quarter_start: float) -> str:
    """Place a stoppage (seconds left in quarter) relative to that quarter's TO1/TO2.
    Subs within TO_WINDOW_SECS of game clock of a timeout count as that timeout (nearest one
    if both are close). Quarter-break subs (12:00 NBA, 10:00 WNBA) always stay "start".
    to1/to2 are NaN when the quarter had fewer timeouts (comparisons are then False); in the
    WNBA to2 is always NaN, so everything after TO1 is "mid"."""
    if secs == quarter_start:
        return "start"
    d1, d2 = abs(secs - to1), abs(secs - to2)
    if d1 <= TO_WINDOW_SECS or d2 <= TO_WINDOW_SECS:
        return "to2" if d2 < d1 else "to1"
    if secs < to2:
        return "post"
    if secs < to1:
        return "mid"
    return "pre1"


def extract_season(lg: League, season: int) -> None:
    """Write slots_{season}.parquet (one row per team/game/quarter/phase with changes, plus
    every TO1/TO2 even when nobody subbed) and players_{season}.parquet (who played)."""
    raw, processed = raw_dir(lg), processed_dir(lg)
    quarter_start = float(lg.quarter_secs)
    pbp = pd.read_parquet(raw / f"play_by_play_{season}.parquet")
    box = pd.read_parquet(raw / f"player_box_{season}.parquet")

    pbp = pbp[pbp.season_type.isin([REGULAR_SEASON, PLAYOFFS, PLAY_IN]) & pbp.period_number.between(1, 4)]
    pbp = pbp.sort_values(["game_id", "period_number", "sequence_number"])
    pbp["secs"] = pbp.start_quarter_seconds_remaining

    games = (
        pbp.drop_duplicates("game_id")
        .set_index("game_id")[["game_date", "season_type", "home_team_id", "home_team_abbrev",
                               "away_team_id", "away_team_abbrev"]]
    )
    timeouts = pbp[pbp.type_text.str.contains("timeout", case=False, na=False)
                   & (pbp.secs <= quarter_start - IGNORE_TO_FIRST_SECS)]  # skip first-2:00 timeouts
    # One stoppage = one (game, quarter, clock); both teams calling at the same dead ball counts once
    stoppages = timeouts.drop_duplicates(["game_id", "period_number", "secs"]).copy()
    stoppages["slot"] = stoppages.groupby(["game_id", "period_number"]).cumcount() + 1
    stoppages = stoppages[stoppages.slot <= lg.timeouts]

    to_secs = stoppages.pivot_table(index=["game_id", "period_number"], columns="slot",
                                    values="secs", aggfunc="first")
    to_info = stoppages.set_index(["game_id", "period_number", "secs"])

    subs = pbp[pbp.type_text == "Substitution"].dropna(subset=["athlete_id_1", "athlete_id_2", "team_id"]).copy()
    subs["athlete_id_1"] = subs.athlete_id_1.astype("Int64").astype(str)
    subs["athlete_id_2"] = subs.athlete_id_2.astype("Int64").astype(str)
    subs["team_id"] = subs.team_id.astype("Int64")

    to12 = to_secs.reindex(columns=[1, 2]).rename(columns={1: "to1", 2: "to2"})
    subs = subs.join(to12, on=["game_id", "period_number"])
    subs["phase"] = [phase_of(s, a, b, quarter_start) for s, a, b in zip(subs.secs, subs.to1, subs.to2)]
    # Net changes per timeout window (subs at several dead balls around the timeout net out
    # together); other phases net per stoppage. Then pool by phase.
    subs["unit"] = subs.secs.where(~subs.phase.isin(["to1", "to2"]), -1)
    phases: dict[tuple, dict] = {}
    for (gid, period, phase, team_id, _), grp in subs.groupby(
            ["game_id", "period_number", "phase", "team_id", "unit"], sort=False):
        ins, outs, pairs = net_changes(grp.sort_values("sequence_number"))
        if not ins:
            continue
        rec = phases.setdefault((gid, period, phase, int(team_id)),
                                {"ins": [], "outs": [], "pairs": []})
        rec["ins"] += ins
        rec["outs"] += outs
        rec["pairs"] += [list(p) for p in pairs]
    for st in stoppages.itertuples():  # keep TO1/TO2 rows even when nobody subbed
        for side in ("home", "away"):
            team_id = int(games.at[st.game_id, f"{side}_team_id"])
            phases.setdefault((st.game_id, st.period_number, f"to{st.slot}", team_id),
                              {"ins": [], "outs": [], "pairs": []})

    rows = []
    for (gid, period, phase, team_id), rec in phases.items():
        g = games.loc[gid]
        side = "home" if team_id == int(g.home_team_id) else "away"
        opp = "away" if side == "home" else "home"
        clock, called_by = None, None
        if phase in ("to1", "to2"):
            st = to_info.loc[(gid, period, to_secs.at[(gid, period), int(phase[-1])])]
            clock = st.clock_display_value
            caller = int(st.team_id) if pd.notna(st.team_id) else None
            called_by = ("own" if caller == team_id else "opp") if caller else "official"
        rows.append({
            "season": season,
            "season_type": int(g.season_type),
            "game_id": int(gid),
            "game_date": str(g.game_date)[:10],
            "team_id": team_id,
            "team": g[f"{side}_team_abbrev"],
            "opp": g[f"{opp}_team_abbrev"],
            "home": side == "home",
            "period": int(period),
            "phase": phase,
            "clock": clock,
            "called_by": called_by,
            # A player can enter twice in a window phase (in, out, in again)
            "ins": sorted(set(rec["ins"])),
            "outs": sorted(set(rec["outs"])),
            "pairs": rec["pairs"],
        })
    processed.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(processed / f"slots_{season}.parquet", index=False)

    box = box[box.game_id.isin(games.index)]
    players = pd.DataFrame({
        "season": season,
        "game_id": box.game_id.astype(int),
        "player_id": box.athlete_id.astype("Int64").astype(str),
        "name": box.athlete_display_name,
        "pos": box.athlete_position_abbreviation,
        "headshot": box.athlete_headshot_href,
        "team_id": box.team_id.astype(int),
        "team": box.team_abbreviation,
        "starter": box.starter.fillna(False).astype(bool),
        "minutes": pd.to_numeric(box.minutes, errors="coerce").fillna(0),
        "points": pd.to_numeric(box.points, errors="coerce").fillna(0),
        "fgm": pd.to_numeric(box.field_goals_made, errors="coerce").fillna(0),
        "fg3m": pd.to_numeric(box.three_point_field_goals_made, errors="coerce").fillna(0),
    })
    players = players[players.minutes > 0]
    players.to_parquet(processed / f"players_{season}.parquet", index=False)

    teams = box.drop_duplicates("team_id")[["team_id", "team_abbreviation", "team_display_name",
                                            "team_color", "team_alternate_color", "team_logo"]]
    teams.to_parquet(processed / f"teams_{season}.parquet", index=False)
    print(f"  {lg.name} {lg.season_label(season)}: {games.shape[0]} games, {len(stoppages)} timeout slots")


def cup_games(lg: League, season: int, force: bool = False) -> None:
    """Save the ESPN game ids of in-season cup games (NBA Cup, WNBA Commissioner's Cup) to
    cup_{season}.json. The play-by-play files don't flag them, but ESPN's daily scoreboard
    notes do ("NBA Cup - Group Play", "WNBA Commissioner's Cup", ...)."""
    dest = raw_dir(lg) / f"cup_{season}.json"
    (y0, m0, d0), (y1, m1, d1) = lg.cup_window
    window_end = date(season + y1, m1, d1)
    # Once the cup window has passed, the list can't change: keep it instead of rescanning
    if season < lg.cup_first_season or (dest.exists() and (not force or date.today() > window_end)):
        return
    ids = []
    day, last = date(season + y0, m0, d0), min(window_end, date.today())
    print(f"  scanning {lg.name} {lg.season_label(season)} schedule for cup games ...")
    while day <= last:
        resp = requests.get(SCOREBOARD.format(lg=lg.key, date=f"{day:%Y%m%d}"), timeout=30)
        resp.raise_for_status()
        for e in resp.json().get("events", []):
            notes = " ".join(n.get("headline", "") for n in e["competitions"][0].get("notes", []))
            if any(tag in notes for tag in lg.cup_notes):
                ids.append(int(e["id"]))
        day += timedelta(days=1)
        time.sleep(0.25)
    dest.write_text(json.dumps(sorted(ids)))


def rosters(lg: League, season: int) -> None:
    """Save every team's live ESPN roster to rosters.json ({player id: ESPN team id}).
    ESPN updates rosters as soon as a trade or signing goes through, so this is how the site
    knows a traded player's new team before they've played for it (see stats.current_teams).
    If any team fails to download, nothing is written: a partial list would hide players."""
    teams = pd.read_parquet(processed_dir(lg) / f"teams_{season}.parquet")
    # Real teams only: All-Star exhibition teams play a game or two and have no roster
    slots = pd.read_parquet(processed_dir(lg) / f"slots_{season}.parquet")
    games = slots[slots.season_type == REGULAR_SEASON].groupby("team_id").game_id.nunique()
    teams = teams[teams.team_id.isin(games[games >= 0.2 * games.max()].index)]
    players = {}
    for team_id in teams.team_id.dropna().astype(int):
        try:
            resp = requests.get(ROSTER.format(lg=lg.key, team_id=team_id), timeout=30)
            resp.raise_for_status()
        except requests.RequestException as e:
            print(f"  {lg.name} roster download failed ({e}); using each player's latest game instead")
            return
        athletes = resp.json().get("athletes", [])
        if athletes and "items" in athletes[0]:  # some feeds group players by position
            athletes = [a for group in athletes for a in group["items"]]
        for a in athletes:
            players[str(a["id"])] = int(team_id)
        time.sleep(0.2)
    dest = raw_dir(lg) / "rosters.json"
    dest.write_text(json.dumps({"fetched": date.today().isoformat(), "season": season, "players": players}))
    print(f"  {lg.name} rosters: {len(players)} players on {len(teams)} teams")


def prune(lg: League) -> None:
    """Delete data for seasons that have rolled out of the league's season window."""
    keep = {str(s) for s in lg.seasons}
    for folder in (raw_dir(lg), processed_dir(lg)):
        for f in folder.glob("*_*.*") if folder.exists() else []:
            season = f.stem.rsplit("_", 1)[-1]
            if f.is_file() and season.isdigit() and len(season) == 4 and season not in keep:
                print(f"  removing {lg.name} {f.name} (outside the {len(keep)}-season window)")
                f.unlink()


def update(all_seasons: bool = False, force: bool = False) -> None:
    for lg in LEAGUES:
        current = lg.current_season
        for season in (lg.seasons if all_seasons else [current]):
            try:
                # Current season changes daily; past seasons only need downloading once
                download(lg, season, force=force or season == current)
            except SeasonNotPublished:
                # Right after the rollover the new season's files may not exist yet; the site
                # keeps showing the latest season that does (see stats.latest_season)
                print(f"  {lg.name} {lg.season_label(season)} data isn't published yet - skipping")
                continue
            cup_games(lg, season, force=force or season == current)
            extract_season(lg, season)
            if season == current:
                rosters(lg, season)
        prune(lg)
