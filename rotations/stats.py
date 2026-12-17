"""Turn extracted phase events into per-team / per-player rates for the site."""
import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache

import pandas as pd

from .config import RECENT_GAMES, League
from .data import PLAY_IN, PLAYOFFS, REGULAR_SEASON, processed_dir, raw_dir

PHASE_LABELS = {"start": "Start", "pre1": "Before Timeout 1", "to1": "Timeout 1",
                "mid": "Between Timeouts", "to2": "Timeout 2", "post": "After Timeout 2"}


def ordinal(n: int) -> str:
    return {1: "1st", 2: "2nd", 3: "3rd"}.get(n, f"{n}th")


@dataclass(frozen=True)
class Layout:
    """Which phases, rotation-map columns and card slots a league has. The WNBA tracks one
    timeout per quarter, so after Timeout 1 it has a single "After Timeout 1" phase."""
    phases: tuple
    labels: dict
    columns: tuple
    slots: tuple

    @property
    def slot_keys(self) -> list:
        return [(s["period"], s["phase"]) for s in self.slots]

    def column_label(self, period: int, phase: str) -> str:
        if phase == "start":
            return "Halftime" if period == 3 else "Break"
        return self.labels[phase]

    def is_slot(self, period: int, phase: str) -> bool:
        return (period, phase) in self.slot_keys


def _quarter_label(period: int, phase: str) -> str:
    """Top line of a slot: "1st Quarter", or "1st/2nd Quarter" for a break."""
    if phase == "start":
        return f"{ordinal(period - 1)}/{ordinal(period)} Quarter"
    return f"{ordinal(period)} Quarter"


@lru_cache(maxsize=None)
def layout(lg: League) -> Layout:
    if lg.timeouts == 2:
        phases = ("start", "pre1", "to1", "mid", "to2", "post")
        labels = PHASE_LABELS
        tos = ("to1", "to2")
    else:  # one tracked timeout: everything after it is one phase ("mid" in the data)
        phases = ("start", "pre1", "to1", "mid")
        labels = {**PHASE_LABELS, "mid": "After Timeout 1"}
        tos = ("to1",)
    # Rotation map columns. 1Q start is just the starters.
    columns = tuple((1, ph) for ph in phases[1:]) + tuple((q, ph) for q in (2, 3, 4) for ph in phases)
    # The sub windows tracked on cards, the Players table and game logs, in game order.
    # The 1Q/2Q and 3Q/4Q breaks are logged as the start of 2Q / 4Q.
    order = ([(1, t) for t in tos] + [(2, "start")] + [(2, t) for t in tos] + [(3, t) for t in tos]
             + [(4, "start")] + [(4, t) for t in tos])
    slots = tuple({"period": q, "phase": ph, "is_break": ph == "start",
                   "label": (f"{_quarter_label(q, ph)} Break" if ph == "start"
                             else f"{_quarter_label(q, ph)} – {labels[ph]}"),
                   # two-line form for narrow table headers
                   "top": _quarter_label(q, ph), "bottom": "Break" if ph == "start" else labels[ph]}
                  for q, ph in order)
    return Layout(phases, labels, columns, slots)


def two_three(fgm: float, fg3m: float, gp: int) -> str | None:
    """Made 2s / made 3s per game, e.g. "4.7/1.9"."""
    if not gp:
        return None
    return f"{(fgm - fg3m) / gp:.1f}/{fg3m / gp:.1f}"


def short_name(name: str) -> str:
    first, _, rest = name.partition(" ")
    return f"{first[0]}. {rest}" if rest else name


@lru_cache(maxsize=None)
def _read(lg: League, season: int) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Every game of the season (regular, play-in, playoffs), All-Star exhibitions removed."""
    folder = processed_dir(lg)
    slots = pd.read_parquet(folder / f"slots_{season}.parquet")
    players = pd.read_parquet(folder / f"players_{season}.parquet")
    teams = pd.read_parquet(folder / f"teams_{season}.parquet")
    abbr = dict(lg.abbr)
    # All-Star / Rising Stars games are logged as regular season under one-off team codes
    regular = slots[slots.season_type == REGULAR_SEASON]
    team_games = regular.groupby("team").game_id.nunique()
    exhibition = team_games[team_games < 0.2 * team_games.max()].index
    slots = slots[~slots.team.isin(exhibition) & ~slots.opp.isin(exhibition)].copy()
    players = players[players.game_id.isin(slots.game_id)].copy()
    for df, cols in ((slots, ["team", "opp"]), (players, ["team"])):
        for c in cols:
            df[c] = df[c].replace(abbr)
    teams["abbr"] = teams.team_abbreviation.replace(abbr)
    teams = teams[teams.abbr.isin(slots.team)]  # after the exhibition filter
    return slots, players, teams


@lru_cache(maxsize=None)
def load(lg: League, season: int) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Regular season only (cup games included, as they count in the standings)."""
    slots, players, teams = _read(lg, season)
    slots = slots[slots.season_type == REGULAR_SEASON]
    return slots, players[players.game_id.isin(slots.game_id)], teams


def cup_ids(lg: League, season: int) -> set[int]:
    path = raw_dir(lg) / f"cup_{season}.json"
    return set(json.loads(path.read_text())) if path.exists() else set()


@lru_cache(maxsize=None)
def load_big(lg: League, season: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """High-leverage games: playoffs, play-in and the in-season cup (NBA Cup / Commissioner's Cup)."""
    slots, players, _ = _read(lg, season)
    big = slots.season_type.isin([PLAYOFFS, PLAY_IN]) | slots.game_id.isin(cup_ids(lg, season))
    slots = slots[big]
    return slots, players[players.game_id.isin(slots.game_id)]


def available_seasons(lg: League) -> list[int]:
    return [s for s in lg.seasons if (processed_dir(lg) / f"slots_{s}.parquet").exists()]


def latest_season(lg: League) -> int | None:
    """The season the site treats as current: the newest one with data. Normally that's
    lg.current_season; right after the rollover, before the new season's files exist, it's
    still the season that just ended. None if the league has no data yet."""
    seasons = available_seasons(lg)
    return seasons[-1] if seasons else None


def _rates(events: pd.DataFrame, gp: pd.Series, key: str, only: dict[str, set] | None = None) -> dict:
    """{player: {(period, phase): share of games}} for players listed in events[key].
    Counts games, not events, so a player is counted at most once per game and phase.
    `only` limits each player to their own set of games (e.g. their last 10 played)."""
    out: dict[str, dict[tuple, set]] = {}
    for gid, period, phase, ids in zip(events.game_id, events.period, events.phase, events[key]):
        for pid in ids:
            if only is not None and gid not in only.get(pid, ()):
                continue
            out.setdefault(pid, {}).setdefault((period, phase), set()).add(gid)
    return {pid: {col: len(g) / gp[pid] for col, g in cols.items()}
            for pid, cols in out.items() if pid in gp.index}


def _team_game_order(ev: pd.DataFrame) -> list:
    return sorted(ev.game_id.unique(), key=lambda g: ev.loc[ev.game_id == g, "game_date"].iloc[0])


LIVE_SEASON_DAYS = 30  # a season with a game this recently is still in progress


@lru_cache(maxsize=None)
def current_teams(lg: League, season: int) -> dict[str, str | None]:
    """Each player's current team, so traded players are only listed on their new team.

    While the season is in progress, ESPN's live rosters decide (data.rosters): they change
    the moment a trade goes through. A player on no roster has been waived or released (None).
    Otherwise (rosters missing, stale or partial, or the season is over) it's the team of the
    player's most recent game, which keeps a finished season's final rosters intact through
    the offseason."""
    slots, players, teams = load(lg, season)
    dates = slots.drop_duplicates("game_id").set_index("game_id").game_date
    by_game = (players.assign(date=players.game_id.map(dates)).sort_values("date")
               .groupby("player_id").team.last().to_dict())
    in_progress = date.fromisoformat(max(dates)) >= date.today() - timedelta(days=LIVE_SEASON_DAYS)
    path = raw_dir(lg) / "rosters.json"
    if not (in_progress and path.exists()):
        return by_game
    live = json.loads(path.read_text())
    if live["season"] != season or date.fromisoformat(live["fetched"]) < date.today() - timedelta(days=2):
        return by_game
    abbr_of = dict(zip(teams.team_id.astype(int), teams.abbr))
    return {pid: abbr_of.get(live["players"].get(pid)) for pid in by_game}


def _active(lg: League, season: int, abbr: str, roster: pd.DataFrame, game_ids: list) -> set:
    """Players to list for a team. Current season: those who played in one of the team's last
    10 games (drops injured and out-of-rotation players) and are still on the team (drops
    traded and released players). Past seasons: everyone."""
    if season != latest_season(lg):
        return set(roster.player_id)
    current = current_teams(lg, season)
    recent = set(roster.loc[roster.game_id.isin(game_ids[-RECENT_GAMES:]), "player_id"])
    return {pid for pid in recent if current.get(pid) == abbr}


@lru_cache(maxsize=None)  # team pages and game pages share these
def team_season(lg: League, season: int, abbr: str) -> dict:
    slots, players, teams = load(lg, season)
    ev = slots[slots.team == abbr]
    roster = players[players.team == abbr]
    game_ids = _team_game_order(ev)
    active = _active(lg, season, abbr, roster, game_ids)
    # L10 = each player's own last 10 games played, skipping games they missed
    order = {gid: i for i, gid in enumerate(game_ids)}
    last_played = (roster.assign(order=roster.game_id.map(order)).sort_values("order")
                   .groupby("player_id").game_id.agg(lambda g: set(g.iloc[-RECENT_GAMES:])).to_dict())

    info = roster.groupby("player_id").agg(
        name=("name", "first"), pos=("pos", "first"), headshot=("headshot", "first"),
        gp=("game_id", "nunique"), gs=("starter", "sum"), mpg=("minutes", "mean"),
        ppg=("points", "mean"), fgm=("fgm", "sum"), fg3m=("fg3m", "sum"))
    info["two_three"] = [two_three(a, b, g) for a, b, g in zip(info.fgm, info.fg3m, info.gp)]
    info["gp_recent"] = pd.Series({pid: len(g) for pid, g in last_played.items()}).reindex(info.index)
    info = info.sort_values(["gs", "mpg"], ascending=False)

    big_slots, big_players = load_big(lg, season)
    big_ev = big_slots[big_slots.team == abbr]
    info["gp_big"] = (big_players[big_players.team == abbr].groupby("player_id").game_id.nunique()
                      .reindex(info.index).fillna(0).astype(int))
    rates = {
        "season": {"in": _rates(ev, info.gp, "ins"), "out": _rates(ev, info.gp, "outs")},
        "recent": {"in": _rates(ev, info.gp_recent, "ins", only=last_played),
                   "out": _rates(ev, info.gp_recent, "outs", only=last_played)},
        "big": {"in": _rates(big_ev, info.gp_big[info.gp_big > 0], "ins"),
                "out": _rates(big_ev, info.gp_big[info.gp_big > 0], "outs")},
    }
    names = info.name.to_dict()
    # Short names ("S. Curry") unless two teammates share one (Stephen and Seth Curry)
    shorts = Counter(short_name(n) for n in names.values())
    display = {pid: short_name(n) if shorts[short_name(n)] == 1 else n for pid, n in names.items()}

    # Slot cards: who comes in / goes out at each timeout and quarter break
    cards = []
    for slot in layout(lg).slots:
        period, phase = slot["period"], slot["phase"]
        rows = ev[(ev.period == period) & (ev.phase == phase)]
        # Every timeout gets a row even with no subs; breaks only have rows when someone subbed
        n = len(game_ids) if slot["is_break"] else len(rows)

        def top(key):
            season_rates = rates["season"]["in" if key == "ins" else "out"]
            recent_rates = rates["recent"]["in" if key == "ins" else "out"]
            big_rates = rates["big"]["in" if key == "ins" else "out"]
            counts = Counter(p for ids in rows[key] for p in ids)
            out = [{"id": pid, "name": display[pid], "n": c, "gp": int(info.gp[pid]),
                    "ppg": info.ppg[pid], "two_three": info.two_three[pid],
                    # made 2s / 3s per game, summed by The Diff
                    "m2": (info.fgm[pid] - info.fg3m[pid]) / info.gp[pid], "m3": info.fg3m[pid] / info.gp[pid],
                    "rate": season_rates[pid][(period, phase)],
                    "recent": recent_rates.get(pid, {}).get((period, phase), 0),
                    # None = no playoff / play-in / Cup games with this team yet
                    "big": big_rates.get(pid, {}).get((period, phase), 0) if info.gp_big[pid] else None,
                    "big_gp": int(info.gp_big[pid])}
                   for pid, c in counts.items() if pid in active]
            return sorted(out, key=lambda r: -r["rate"])

        clocks = rows.clock.dropna().map(_clock_secs)
        cards.append({
            **slot, "n": n, "no_sub": n - int((rows.ins.str.len() > 0).sum()),
            "median_clock": _fmt_clock(clocks.median()) if len(clocks) else None,
            "ins": top("ins"), "outs": top("outs"),
        })
        # One list for the card: check-ins and check-outs together, tagged by direction
        cards[-1]["rows"] = ([{**r, "kind": "in"} for r in cards[-1]["ins"]]
                             + [{**r, "kind": "out"} for r in cards[-1]["outs"]])

    # Game log: changes at each slot for every game, newest first
    log = []
    by_game = ev.set_index(["game_id", "period", "phase"])
    for gid in reversed(game_ids):
        g = ev[ev.game_id == gid].iloc[0]
        cells = []
        for slot in layout(lg).slots:
            key = (gid, slot["period"], slot["phase"])
            if key in by_game.index:
                r = by_game.loc[key]
                cells.append({"clock": r.clock if pd.notna(r.clock) else None,  # breaks have no clock
                              "ins": [display.get(p, "?") for p in r.ins],
                              "outs": [display.get(p, "?") for p in r.outs]})
            elif slot["is_break"]:  # the break always happens; nobody subbed
                cells.append({"clock": None, "ins": [], "outs": []})
            else:  # quarter had fewer than two timeouts
                cells.append(None)
        log.append({"date": g.game_date, "opp": g.opp, "home": bool(g.home), "cells": cells})

    t = teams[teams.abbr == abbr].iloc[0]
    return {"abbr": abbr, "name": t.team_display_name, "logo": t.team_logo,
            "color": f"#{t.team_color}" if t.team_color else None,
            "games": len(game_ids), "big_games": int(big_ev.game_id.nunique()),
            "players": info[info.index.isin(active)].reset_index().to_dict("records"),
            "rates": rates, "cards": cards, "log": log}


def _clock_secs(clock: str) -> float:
    """ESPN clocks are "7:39", or "45.2" under a minute."""
    minutes, _, secs = clock.rpartition(":")
    return int(minutes or 0) * 60 + float(secs)


def _fmt_clock(secs: float) -> str:
    secs = int(secs)
    return f"{secs // 60}:{secs % 60:02d}"


def all_players(lg: League, season: int) -> list[dict]:
    """One row per player-team with in/out rates at each slot (for the Players table)."""
    slots, players, _ = load(lg, season)
    slot_keys = layout(lg).slot_keys
    rows = []
    for abbr, roster in players.groupby("team"):
        ev = slots[slots.team == abbr]
        active = _active(lg, season, abbr, roster, _team_game_order(ev))
        roster = roster[roster.player_id.isin(active)]
        gp = roster.groupby("player_id").game_id.nunique()
        ins, outs = _rates(ev, gp, "ins"), _rates(ev, gp, "outs")
        info = roster.groupby("player_id").agg(name=("name", "first"), gs=("starter", "sum"),
                                               mpg=("minutes", "mean"), ppg=("points", "mean"),
                                               fgm=("fgm", "sum"), fg3m=("fg3m", "sum"))
        for pid, r in info.iterrows():
            rows.append({"id": pid, "name": r["name"], "team": abbr, "gp": int(gp[pid]),
                         "gs": int(r.gs), "mpg": r.mpg, "ppg": r.ppg,
                         "two_three": two_three(r.fgm, r.fg3m, gp[pid]),
                         "ins": [ins.get(pid, {}).get(c, 0) for c in slot_keys],
                         "outs": [outs.get(pid, {}).get(c, 0) for c in slot_keys]})
    return sorted(rows, key=lambda r: -r["mpg"] * r["gp"])


def player_history(lg: League, player_id: str) -> dict | None:
    """Every season/team stint for one player with full phase rates."""
    stints = []
    meta = None
    for season in reversed(available_seasons(lg)):
        slots, players, _ = load(lg, season)
        mine = players[players.player_id == player_id]
        for abbr, games in mine.groupby("team"):
            if meta is None:  # seasons run newest first, so this is the latest info
                meta = games.iloc[0]
            ev = slots[(slots.team == abbr) & slots.game_id.isin(games.game_id)]
            gp = pd.Series({player_id: games.game_id.nunique()})
            stints.append({
                "season": season, "team": abbr, "gp": int(gp[player_id]),
                "gs": int(games.starter.sum()), "mpg": games.minutes.mean(),
                "in": _rates(ev, gp, "ins").get(player_id, {}),
                "out": _rates(ev, gp, "outs").get(player_id, {}),
            })
    if meta is None:
        return None
    return {"id": player_id, "name": meta["name"], "pos": meta.pos, "headshot": meta.headshot,
            "stints": stints}


def key_players(*team_stats: dict) -> list[dict]:
    """Both teams' listed players with their rotation-map rates, highest PPG first
    (for the game page's Key Players picker)."""
    rows = []
    for t in team_stats:
        r = t["rates"]
        for p in t["players"]:
            pid = p["player_id"]
            rows.append({**p, "team": t["abbr"],
                         "season_in": r["season"]["in"].get(pid, {}), "season_out": r["season"]["out"].get(pid, {}),
                         "recent_in": r["recent"]["in"].get(pid, {}), "recent_out": r["recent"]["out"].get(pid, {})})
    return sorted(rows, key=lambda p: -p["ppg"])


def vs_opponent_cards(lg: League, t: dict, season: int, opp: str) -> list[dict]:
    """Copy of a team's slot cards with each row's rate in this season's games against `opp`
    (all game types). Used for the "vs OPP" column on game pages."""
    slots, players, _ = _read(lg, season)
    ev = slots[(slots.team == t["abbr"]) & (slots.opp == opp)]
    games = players[(players.team == t["abbr"]) & players.game_id.isin(ev.game_id)]
    gp = games.groupby("player_id").game_id.nunique()
    rates = {"in": _rates(ev, gp, "ins"), "out": _rates(ev, gp, "outs")}
    cards = []
    for c in t["cards"]:
        key = (c["period"], c["phase"])
        rows = [{**r, "vs_gp": int(gp.get(r["id"], 0)),
                 "vs": rates[r["kind"]].get(r["id"], {}).get(key, 0) if r["id"] in gp.index else None}
                for r in c["rows"]]
        cards.append({**c, "rows": rows})
    return cards


def the_diff(rows: list[dict]) -> dict | None:
    """Subheader of a slot card: the listed players coming in vs going out, per game.
    ppg   = total PPG in - total PPG out
    split = made 2s in - out / made 3s in - out, e.g. "−5.3/−1.4"."""
    if not rows:
        return None
    # Sum the rounded values shown on the card so the rows visibly add up to the total
    net = lambda field: (sum(round(r[field], 1) for r in rows if r["kind"] == "in")
                         - sum(round(r[field], 1) for r in rows if r["kind"] == "out"))
    fmt = lambda x: "0.0" if round(x, 1) == 0 else f"{x:+.1f}".replace("-", "−")
    m2, m3 = net("m2"), net("m3")
    return {"ppg": net("ppg"), "m2": m2, "m3": m3, "m2_text": fmt(m2), "m3_text": fmt(m3)}
