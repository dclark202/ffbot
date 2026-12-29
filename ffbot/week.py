"""The in-season weekly manager — the runtime analog of `ffbot.edge`.

Where `edge.py` answers "who should I draft," this answers "who should I
start, add, or drop this week." Same governing rule as the draft's intel
layer, because it is the right rule twice: **what is verifiable moves the
number, what is speculative stays a note.** An official status designation,
a confirmed forecast — these multiply into the projection. A beat writer's
read on a game plan is a note in the WHY column, never a silent thumb on the
scale.

Everything here is a pure function of already-loaded data — no network calls,
matching the pattern `board.py` and `draft.py` already use. Fetching weekly
projections, weather, Vegas lines, and researched notes is the job of
whatever populates a `weekly/week-NN.yml` file (today, the `/gameday` Claude
command; a live Yahoo pull is M3). This module never cares which one did it.

The weights below are, like `edge.py`, fractions of a *decision scale* rather
than absolute points — the gap between a team's best and roughly its
bench-boundary player that week — so a spice bonus calibrated for a
blowout-projection week cannot accidentally swamp a coin-flip week, or vice
versa. See `decision_scale`.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Sequence

import yaml

from .board import Board, BoardPlayer, to_player
from .config import Config, SeasonConfig
from .demand import WaiverDemand
from .league_rosters import LeagueRosters
from .lineup import LineupPlan, optimize
from .models import (
    BENCH,
    IR_SLOTS,
    STATUS_OUT,
    Player,
    ir_slots,
    roster_capacity,
)
from .names import canonical_team, defense_key, normalize_name, search_scored

# Used when no games carry a real Vegas total to average — a plausible
# league-wide implied total, not a load-bearing constant. Whenever any real
# totals are present in the loaded week, the actual mean is used instead.
_DEFAULT_LEAGUE_AVG_TOTAL = 22.0

_MIN_DECISION_SCALE = 1.0
_DECISION_BENCH_DEPTH = 6  # how far into the roster the "gap" is measured

# How many below-the-bar candidates `ScanTrace` keeps a full row for. A
# diagnostic sample size that moves no recommendation, so it is code rather
# than a config dial -- the same call `_WIND_CALIBRATED_MPH` makes. The
# COUNT of filtered candidates is always exact; only the retained detail is
# capped.
_ZERO_GAIN_SAMPLE = 10


# --- Stadiums -----------------------------------------------------------


@dataclass(frozen=True)
class StadiumInfo:
    dome: bool
    lat: float | None = None
    lon: float | None = None


def load_stadiums(path: str | Path = "data/stadiums.yml") -> dict[str, StadiumInfo]:
    """Team abbreviation -> roof/location info. Missing file = empty map,
    which makes every game "unknown roof" and therefore weather-neutral
    (see `is_dome_game`) rather than a crash.
    """
    p = Path(path)
    if not p.exists():
        return {}
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    out: dict[str, StadiumInfo] = {}
    for team, info in raw.items():
        if not isinstance(info, dict):
            continue
        out[canonical_team(str(team))] = StadiumInfo(
            dome=bool(info.get("dome", False)),
            lat=info.get("lat"),
            lon=info.get("lon"),
        )
    return out


# --- Weekly intel schema -------------------------------------------------


@dataclass(frozen=True)
class WeeklyPlayerIntel:
    """One player's researched weekly picture."""

    name: str  # as written in the file, for error messages
    status: str = ""  # Yahoo-style code override; "" = no override, use the board's
    note: str = ""  # plain-English "why", shown in the brief
    # URL backing `status`. Unattended research must cite one on an official
    # league/team site or its status is kept as a note -- see ffbot.research.
    source: str = ""
    risk: float | None = None  # 0-100 availability risk, same contract as draft intel
    upside: float | None = None  # 0-100 spike-week potential this week specifically
    volatility: float | None = None  # 0-100 explicit boom/bust rating
    usage_trend: float | None = None  # 0-100 recent target/air-yards share trend (see usage_score)
    momentum: float | None = None  # 0-100 recent SCORING trend vs. season avg (see momentum_score)
    divergence: float | None = None  # 0-100 role trend outrunning production, or vice versa (see divergence_score)
    # 0-100 market-vs-projection divergence rank, within position (see
    # kalshi_score) -- how much more (or less) bullish Kalshi's public NFL
    # prop markets are on this player than the shipped projection already
    # is. Populated live by ffbot.live's spice-level-4-only Kalshi wiring,
    # or hand-writable in weekly/week-NN.yml like every other 0-100 field.
    kalshi: float | None = None
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class GameInfo:
    """One team's game this week, as researched — never assumed from a
    typical weekday slot. See docs/GUIDE.md's weekly rhythm: Saturday games
    and international early kickoffs make a fixed schedule wrong often
    enough to matter.
    """

    opponent: str
    kickoff_et: str = ""  # ISO datetime string, e.g. "2026-09-14T13:00"
    home: bool = True
    wind_mph: float | None = None
    precip_pct: float | None = None
    team_total: float | None = None  # this team's Vegas implied total
    opp_total: float | None = None  # opponent's Vegas implied total

    # Richer weather, from `ffbot.history.openmeteo` (historical replay) or a
    # future live researched source -- deliberately separate from
    # `wind_mph`/`precip_pct` above rather than replacing them, since those
    # two are what a LIVE `weekly/week-NN.yml` forecast can carry and these
    # three are only ever populated from an actual observation. `precip_mm`
    # is real accumulated precipitation, unlike `precip_pct`'s probability.
    temp_f: float | None = None
    wind_gust_mph: float | None = None
    precip_mm: float | None = None

    # A neutral-site/international venue key into `data/stadiums.yml` (e.g.
    # "LONDON_TOT"), overriding the usual home/away-derived stadium lookup.
    # "" (the default) means "derive from home/opponent," same as before
    # this field existed.
    venue: str = ""

    # Playing outside a typical NFL setting (international sites, unfamiliar
    # time zones/travel) — a real but genuinely weak signal, distinct from
    # the venue's roof. See `SeasonConfig.venue_disruption_weight`.
    international: bool = False

    # One-line researched game-level color -- shootout script, short week,
    # backup QB under center, a coach's public "we're resting starters"
    # comment. Never a risk-bearing field (nothing here moves any score);
    # shown verbatim on the GUI's read-only matchup row, same "speculative
    # color stays a note a human reads" rule as `WeeklyPlayerIntel.note`.
    note: str = ""


class WeeklyIntelError(ValueError):
    """The weekly intel file exists but could not be understood."""


@dataclass
class WeeklyIntel:
    week: int | None = None
    generated: str = ""
    source_notes: str = ""
    players: dict[str, WeeklyPlayerIntel] = field(default_factory=dict)  # normalized name -> entry
    games: dict[str, GameInfo] = field(default_factory=dict)  # team abbr -> this week's game


def _score_field(name: str, entry_label: str, raw: dict) -> float | None:
    val = raw.get(name)
    if val is None:
        return None
    try:
        val = float(val)
    except (TypeError, ValueError):
        raise WeeklyIntelError(f"{entry_label!r}: {name} must be a number, got {val!r}") from None
    if not 0.0 <= val <= 100.0:
        raise WeeklyIntelError(f"{entry_label!r}: {name} must be 0-100, got {val}")
    return val


def _parse_player_entry(name: str, raw) -> WeeklyPlayerIntel:
    if raw is None:
        return WeeklyPlayerIntel(name=name)
    if isinstance(raw, str):
        return WeeklyPlayerIntel(name=name, note=raw.strip())
    if not isinstance(raw, dict):
        raise WeeklyIntelError(f"{name!r}: expected a mapping or a string, got {type(raw).__name__}")

    flags = raw.get("flags") or []
    if isinstance(flags, str):
        flags = [flags]
    if not isinstance(flags, list):
        raise WeeklyIntelError(f"{name!r}: flags must be a list, got {type(flags).__name__}")

    note = " ".join(str(raw.get("note") or "").split())
    status = str(raw.get("status") or "").strip().upper()

    return WeeklyPlayerIntel(
        name=name,
        status=status,
        note=note,
        source=str(raw.get("source") or "").strip(),
        risk=_score_field("risk", name, raw),
        upside=_score_field("upside", name, raw),
        volatility=_score_field("volatility", name, raw),
        usage_trend=_score_field("usage_trend", name, raw),
        momentum=_score_field("momentum", name, raw),
        divergence=_score_field("divergence", name, raw),
        kalshi=_score_field("kalshi", name, raw),
        flags=tuple(str(f) for f in flags),
    )


def _parse_game_entry(team: str, raw: dict) -> GameInfo:
    if not isinstance(raw, dict) or "opponent" not in raw:
        raise WeeklyIntelError(f"games.{team!r}: needs at least an 'opponent'")
    return GameInfo(
        opponent=str(raw["opponent"]).upper(),
        kickoff_et=str(raw.get("kickoff_et") or ""),
        home=bool(raw.get("home", True)),
        wind_mph=raw.get("wind_mph"),
        precip_pct=raw.get("precip_pct"),
        team_total=raw.get("team_total"),
        opp_total=raw.get("opp_total"),
        venue=str(raw.get("venue") or "").strip().upper(),
        international=bool(raw.get("international", False)),
        note=" ".join(str(raw.get("note") or "").split()),
    )


def load_weekly_intel(path: str | Path) -> WeeklyIntel:
    """Parse a `weekly/week-NN.yml` file. A missing file returns an empty,
    inert `WeeklyIntel` — every adjustment in this module treats "no entry"
    as "no change," so a week with no research still runs on projections and
    status alone rather than failing.
    """
    p = Path(path)
    if not p.exists():
        return WeeklyIntel()

    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise WeeklyIntelError(f"{p}: expected a mapping at the top level")

    players_raw = raw.get("players") or {}
    if not isinstance(players_raw, dict):
        raise WeeklyIntelError(f"{p}: 'players' must be a mapping of name -> intel")
    players = {
        normalize_name(str(name)): _parse_player_entry(str(name), body)
        for name, body in players_raw.items()
    }

    games_raw = raw.get("games") or {}
    if not isinstance(games_raw, dict):
        raise WeeklyIntelError(f"{p}: 'games' must be a mapping of team -> game info")
    # Canonical, not merely upper-cased. This file is HAND-TYPED (by
    # `/gameday`), and `live.conditions.merge_conditions` merges a hand-typed
    # team with the auto-fetched one by team key -- so a human who
    # writes `JAC:` while the fetched dict is keyed `JAX:` doesn't override
    # anything, they add an orphan key nobody ever reads, and their research
    # silently never reaches the optimizer. That is the same failure
    # `unmatched_player_warnings` exists to prevent for players; games had no
    # equivalent, so the spelling is normalized at the door instead.
    games = {canonical_team(str(team)): _parse_game_entry(str(team), body) for team, body in games_raw.items()}

    return WeeklyIntel(
        week=raw.get("week"),
        generated=str(raw.get("generated") or ""),
        source_notes=str(raw.get("source_notes") or ""),
        players=players,
        games=games,
    )


def unmatched_player_warnings(players: Sequence[Player], weekly: WeeklyIntel) -> list[str]:
    """Weekly intel entries that matched nobody on the roster.

    A silent miss here is the dangerous case: research about "your" player
    that never actually reaches the optimizer because the name didn't quite
    match reads, on the surface, exactly like a week with no news at all.
    """
    rostered = {normalize_name(p.name) for p in players}
    out = []
    for key, entry in weekly.players.items():
        if key in rostered:
            continue
        hits = search_scored(entry.name, players)
        hint = f" — did you mean {hits[0][1].name!r}?" if hits else ""
        out.append(f"{entry.name!r} in weekly intel matched nobody on the roster{hint}")
    return out


# --- Status ---------------------------------------------------------------


def apply_status_overrides(players: Sequence[Player], weekly: WeeklyIntel) -> list[Player]:
    """Weekly intel's `status` wins over whatever the roster source supplied.

    This is the manual-route equivalent of Yahoo's live status field: without
    API access, a designation only reaches the optimizer if research put it
    in `weekly/week-NN.yml`. A blank status in the entry means "no override,"
    not "healthy" — it leaves whatever the player already had.
    """
    out = []
    for p in players:
        entry = weekly.players.get(normalize_name(p.name))
        if entry and entry.status:
            out.append(replace(p, status=entry.status))
        else:
            out.append(p)
    return out


# --- Weather ----------------------------------------------------------------


def is_dome_game(team: str, game: GameInfo | None, stadiums: dict[str, StadiumInfo]) -> bool:
    """Whether the STADIUM for this team's game this week is enclosed.

    `game.venue` wins when set — a neutral-site/international game (see
    `data/stadiums.yml`'s dedicated venue rows) is played nowhere near either
    team's home stadium, so deriving the lookup from home/opponent would
    check the wrong building entirely. Absent that override, depends on who
    is hosting, not on the player's own team — an away game at a dome is
    weather-neutral even for a team whose home stadium is outdoors. Unknown
    roof (missing stadium data) is treated as neutral rather than penalized,
    since a missing lookup is a data gap, not evidence of bad weather.
    """
    if game is None:
        return True
    venue_team = game.venue if game.venue else (team if game.home else game.opponent)
    info = stadiums.get(venue_team)
    return info.dome if info else True


def weather_severity(game: GameInfo | None, cfg: SeasonConfig) -> float:
    """0..1 how bad the forecast is, independent of position.

    Below both thresholds this is exactly 0.0, not a small positive number —
    a 6mph breeze is not weather, and treating it as a tiny discount would
    make every single player quietly underrated for no real reason.

    `wind_mph`/`precip_pct` of `None` (never researched, live) and of `0.0`
    (researched and calm) are deliberately collapsed to the same 0.0
    severity — same fail-open convention as `is_dome_game`'s "a missing
    lookup is a data gap, not evidence of bad weather." This is a real
    caveat for backtest measurement, though, not just live decisions: a
    good chunk of `games.csv`'s outdoor games have a blank `wind` column
    (missing data, not confirmed calm), and averaging those in as 0mph
    would understate the true calm-weather baseline `weather_severity` is
    calibrated against. Diagnostics reading historical wind (e.g.
    `scripts/backtest_weather.py`) must exclude unknown-wind rows from the
    calm bucket rather than folding them in via this same collapse.

    The wind ramp reaches full severity at THREE TIMES the threshold, not
    two — see `scripts/backtest_weather.py`'s diagnostic (docs/dev/BACKTEST.md,
    milestone B4): realized-vs-projected point ratios at 15-20mph wind, the
    best-populated above-threshold bucket (n=152-468 across QB/RB/WR/TE,
    2021-2024), were only ~6-15% below the calm-weather baseline — the
    previous 2x-threshold ramp implied roughly double that discount at the
    same wind speed for any given `weather_weight`. Buckets above 20mph were
    too thin a sample (n<70, often <30) to calibrate a steeper ramp against,
    so this stays a deliberately gentle, conservative curve rather than
    extrapolating past what the data actually supports. Doesn't touch
    `wind_threshold_mph` itself (the "is this weather at all" cutoff) or
    `weather_weight == 0.0`'s exact-no-op contract.
    """
    if game is None:
        return 0.0
    wind = game.wind_mph or 0.0
    precip = game.precip_pct or 0.0

    wind_sev = 0.0
    if wind > cfg.wind_threshold_mph:
        span = 2.0 * cfg.wind_threshold_mph  # full severity at 3x threshold
        wind_sev = min(1.0, (wind - cfg.wind_threshold_mph) / span)

    precip_sev = 0.0
    if precip > cfg.precip_threshold_pct:
        span = max(1.0, 100.0 - cfg.precip_threshold_pct)
        precip_sev = min(1.0, (precip - cfg.precip_threshold_pct) / span)

    return max(wind_sev, precip_sev)


def weather_multiplier(
    position: str, team: str, game: GameInfo | None, cfg: SeasonConfig, stadiums: dict[str, StadiumInfo]
) -> float:
    """Weekly score multiplier from weather, in [1 - weather_weight, 1.0].

    Dome games and DEF are always exactly 1.0. RB takes `rb_weather_relief`
    of the discount everyone else takes, since bad weather typically shifts a
    game plan toward the run rather than suppressing offense outright.
    """
    if cfg.weather_weight == 0.0 or position == "DEF":
        return 1.0
    if is_dome_game(team, game, stadiums):
        return 1.0
    severity = weather_severity(game, cfg)
    if severity <= 0.0:
        return 1.0

    discount = cfg.weather_weight * severity
    if position == "RB":
        discount *= cfg.rb_weather_relief
    return max(0.0, 1.0 - discount)


def venue_disruption_multiplier(position: str, game: GameInfo | None, cfg: SeasonConfig) -> float:
    """Weekly score multiplier for playing outside a typical NFL setting, in
    [1 - venue_disruption_weight, 1.0]. Applies to both teams alike (an
    international game disrupts the home team's routine too, not just the
    traveling team) and, like weather, exempts DEF.
    """
    if cfg.venue_disruption_weight == 0.0 or position == "DEF":
        return 1.0
    if game is None or not game.international:
        return 1.0
    return max(0.0, 1.0 - cfg.venue_disruption_weight)


# --- Vegas ------------------------------------------------------------------


def league_avg_total(weekly: WeeklyIntel) -> float:
    """Mean implied team total across every game with a real number, so the
    tilt is calibrated to this week's actual slate rather than a guessed
    constant. Falls back to `_DEFAULT_LEAGUE_AVG_TOTAL` only when nothing at
    all was researched.
    """
    totals = [g.team_total for g in weekly.games.values() if g.team_total is not None]
    return statistics.fmean(totals) if totals else _DEFAULT_LEAGUE_AVG_TOTAL


def vegas_multiplier(position: str, team: str, weekly: WeeklyIntel, cfg: SeasonConfig) -> float:
    """Weekly score multiplier from the Vegas environment, centered on 1.0.

    Offensive positions scale with their OWN team's implied total — a
    high-scoring environment lifts the ceiling for everyone in it. DEF scales
    with the OPPONENT's implied total, inverted — a defense benefits when the
    team across from it is projected to score little, and its own offense's
    total is irrelevant to its own scoring. Floored at 0.5 so no environment,
    however extreme, can zero out or invert a player's value outright.
    """
    if cfg.vegas_weight == 0.0:
        return 1.0
    game = weekly.games.get(team)
    if game is None:
        return 1.0

    avg = league_avg_total(weekly)
    if avg <= 0:
        return 1.0

    if position == "DEF":
        total = game.opp_total
        if total is None:
            return 1.0
        delta = (avg - total) / avg
    else:
        total = game.team_total
        if total is None:
            return 1.0
        delta = (total - avg) / avg

    return max(0.5, 1.0 + cfg.vegas_weight * delta)


# Per-position lean on GAME SCRIPT (favored vs. underdog), independent of the
# implied-total tilt above -- two players with an identical team total have
# opposite outlooks at -10 vs. +10: the favorite runs clock (more RB volume,
# less pass volume), the underdog throws from behind (more QB/WR volume, less
# RB). +1.0 = fully favors being the favorite, -1.0 = fully favors being the
# underdog, 0.0 = no lean either way. K excluded (kicking volume doesn't
# track game script the way rushing/passing volume does).
GAME_SCRIPT_LEAN: dict[str, float] = {
    "RB": 1.0,
    "QB": -0.5,
    "WR": -1.0,
    "TE": -0.5,
    "DEF": 0.5,
    "K": 0.0,
}


def game_script_multiplier(position: str, team: str, game: GameInfo | None, cfg: SeasonConfig) -> float:
    """Weekly score multiplier from game script (the SPREAD), centered on 1.0.

    Needs no new data: `team_total`/`opp_total` are already computed
    everywhere `GameInfo` is (live and historical alike) — this is simply a
    dimension of the same numbers `vegas_multiplier` reads that nothing
    consumed before. `game_script_scale` is the point margin at which the
    lean reaches full strength; beyond it the multiplier stops moving
    rather than diverging without bound.

    `lean` is `GAME_SCRIPT_LEAN[position]`, independently scaled by
    `game_script_favorite_scale` (positive leans: RB, DEF) or
    `game_script_underdog_scale` (negative leans: QB, WR, TE) — both
    default 1.0, an exact no-op reproducing the original single-table
    behavior. This is what makes "drop the pass-catcher discount, keep
    only the RB lean" a config sweep instead of a source edit.

    `cfg.game_script_weight` defaults to 0.0 and should stay there — see
    its docstring in `ffbot/config.py` for the backtest finding and
    docs/dev/BACKTEST.md's B5 section for the full writeup.
    """
    if cfg.game_script_weight == 0.0:
        return 1.0
    if game is None or game.team_total is None or game.opp_total is None:
        return 1.0
    lean = GAME_SCRIPT_LEAN.get(position, 0.0)
    if lean == 0.0:
        return 1.0
    lean *= cfg.game_script_favorite_scale if lean > 0.0 else cfg.game_script_underdog_scale
    if lean == 0.0:
        return 1.0

    margin = game.team_total - game.opp_total  # positive = favored
    scale = max(1.0, cfg.game_script_scale)
    normalized = max(-1.0, min(1.0, margin / scale))
    return max(0.0, 1.0 + cfg.game_script_weight * lean * normalized)


# --- Spice: volatility + upside lean ----------------------------------------


def volatility_score(entry: WeeklyPlayerIntel | None) -> float:
    """0..1 researched boom/bust rating, or 0.0 when nothing was claimed."""
    if entry is None or entry.volatility is None:
        return 0.0
    return max(0.0, min(100.0, entry.volatility)) / 100.0


def upside_score(entry: WeeklyPlayerIntel | None) -> float:
    """0..1 researched spike-week potential, or 0.0 when nothing was claimed."""
    if entry is None or entry.upside is None:
        return 0.0
    return max(0.0, min(100.0, entry.upside)) / 100.0


def usage_score(entry: WeeklyPlayerIntel | None) -> float:
    """0..1 recent target/air-yards share TREND (see
    `ffbot.history.signals.usage_form`), or 0.0 when nothing was claimed —
    same contract as `volatility_score`/`upside_score`."""
    if entry is None or entry.usage_trend is None:
        return 0.0
    return max(0.0, min(100.0, entry.usage_trend)) / 100.0


def momentum_score(entry: WeeklyPlayerIntel | None) -> float:
    """0..1 recent SCORING trend vs. season average (see
    `ffbot.history.signals.scoring_form`), or 0.0 when nothing was claimed —
    same contract as `usage_score`. Deliberately a separate field from
    `usage_trend`: a points streak and a role/opportunity trend are
    different measurements (see `scoring_form`'s docstring on why), not two
    names for the same thing."""
    if entry is None or entry.momentum is None:
        return 0.0
    return max(0.0, min(100.0, entry.momentum)) / 100.0


def divergence_score(entry: WeeklyPlayerIntel | None) -> float:
    """0..1 role-trend-minus-production-trend (see
    `ffbot.history.signals.usage_divergence`), or 0.0 when nothing was
    claimed — same contract as `usage_score`/`momentum_score`."""
    if entry is None or entry.divergence is None:
        return 0.0
    return max(0.0, min(100.0, entry.divergence)) / 100.0


def kalshi_score(entry: WeeklyPlayerIntel | None) -> float:
    """0..1 market-vs-projection divergence rank (see the module-level note
    on `WeeklyPlayerIntel.kalshi`), or 0.0 when nothing was claimed — same
    contract as `usage_score`/`momentum_score`/`divergence_score`. Priced
    like a trend fact (`kalshi_weight`, spice-level-4-only), never lean-
    scaled: a market read is a fact about the player this week, not a
    variance bet the way `volatility_weight`/`upside_lean_weight` are."""
    if entry is None or entry.kalshi is None:
        return 0.0
    return max(0.0, min(100.0, entry.kalshi)) / 100.0


_MIN_MATCHUP_VARIANCE_MULTIPLIER = 0.0
_MAX_MATCHUP_VARIANCE_MULTIPLIER = 2.0


def matchup_lean(my_total: float, opp_total: float) -> float:
    """-1..1: how much of an underdog (-1) or favorite (+1) this week's
    matchup makes you, from season-scale optimal-lineup strength on both
    rosters — a heuristic proxy for a real per-week margin, since no Vegas
    line exists for a fantasy-vs-fantasy matchup. 0.0 (no lean) whenever
    neither total is positive — nothing to compare.
    """
    if my_total <= 0.0 and opp_total <= 0.0:
        return 0.0
    denom = max(my_total, opp_total, 1.0)
    return max(-1.0, min(1.0, (my_total - opp_total) / denom))


def _variance_multiplier(lean: float, cfg: SeasonConfig) -> float:
    """Scales volatility_weight/upside_lean_weight by how big an underdog
    (favors variance -- amplify) or favorite (favors floor -- dampen) this
    week's matchup makes you. `matchup_variance_weight == 0.0` (the
    default) or `lean == 0.0` (matchup unknown) both leave this at exactly
    1.0 — an unconditioned, exact no-op in either case.
    """
    if cfg.matchup_variance_weight == 0.0 or lean == 0.0:
        return 1.0
    return max(
        _MIN_MATCHUP_VARIANCE_MULTIPLIER,
        min(_MAX_MATCHUP_VARIANCE_MULTIPLIER, 1.0 - cfg.matchup_variance_weight * lean),
    )


def team_projected_total(
    roster_keys: Sequence[str], board: Board, roster_positions: dict[str, int], cfg: Config
) -> float:
    """Season-scale optimal-lineup total for a set of board keys — the same
    computation `draft.need`'s valuation is built on, reused here to build a
    comparable number for an OPPONENT roster (which the draft module's own
    functions are never hand `league_rosters.yml` names for; see
    `denial.rival_roster_keys`, the same pattern this borrows)."""
    players = [to_player(board.by_key[k], uid) for uid, k in enumerate(roster_keys, start=1) if k in board.by_key]
    plan = optimize(players, roster_positions, None, cfg)
    return sum(p.projected_points for _, p in plan.assignments)


def decision_scale(players: Sequence[Player]) -> float:
    """How much value separates this roster's real options this week.

    The gap between the best projected player and roughly the bench-depth-th
    (default 6th-from-top) player. This is the unit spice weights are
    expressed in — the same reasoning as `edge.decision_scale`: a flat bonus
    calibrated for a week where every option is close would swamp a week
    where the roster's real order is obvious, and vice versa. Floored so a
    roster with almost no spread (bye-week-depleted, say) still lets a small,
    proportionate spice effect through rather than going to exactly zero.
    """
    pts = sorted((p.projected_points or 0.0) for p in players)
    if not pts:
        return _MIN_DECISION_SCALE
    if len(pts) == 1:
        return max(pts[0], _MIN_DECISION_SCALE)
    idx = max(0, len(pts) - 1 - _DECISION_BENCH_DEPTH)
    spread = pts[-1] - pts[idx]
    return max(spread, _MIN_DECISION_SCALE)


def spice_bonus(
    player: Player, weekly: WeeklyIntel, cfg: SeasonConfig, scale: float, lean: float = 0.0
) -> float:
    """Additive points adjustment from volatility + upside lean + usage
    trend + scoring momentum + usage/production divergence.

    This exists specifically so a genuinely close start/sit call can still go
    to the higher-ceiling player on a week with no notable weather or Vegas
    story — without it, a calm week collapses to "whatever the projection
    already said," which reads as just re-deriving consensus.

    `lean` (from `matchup_lean`, default 0.0 = unknown/no-op) scales the
    volatility/upside_lean pieces via `_variance_multiplier` — a big
    underdog wants ceiling and correlation, a big favorite wants floor.
    `usage_weight`/`momentum_weight`/`divergence_weight` are deliberately
    NOT lean-scaled: a real trend is a fact about the player, not a
    variance bet, so each applies the same whether you're up or down.
    """
    entry = weekly.players.get(normalize_name(player.name))
    variance_mult = _variance_multiplier(lean, cfg)
    fraction = variance_mult * (
        cfg.volatility_weight * volatility_score(entry) + cfg.upside_lean_weight * upside_score(entry)
    )
    fraction += cfg.usage_weight * usage_score(entry)
    fraction += cfg.momentum_weight * momentum_score(entry)
    fraction += cfg.divergence_weight * divergence_score(entry)
    fraction += cfg.kalshi_weight * kalshi_score(entry)
    return fraction * scale


def _momentum_multiplier(entry: WeeklyPlayerIntel | None, cfg: SeasonConfig) -> float:
    """Multiplicative bump to a THIS-WEEK point estimate from usage/momentum/
    divergence trend — the `rank_streamers`/`waiver_candidates` analog of
    `spice_bonus`'s additive term. Multiplicative rather than additive
    because those two callers have no per-decision `week.decision_scale` to
    anchor an additive fraction against the way `adjusted_players` does
    (`rank_streamers` already builds its `matchup_value` as a product of
    multipliers, not a base-plus-bonus, for the same reason). `entry is
    None` or every weight at 0.0 (the default) is an exact 1.0 no-op,
    floored at 0.0 so a stacked negative weight can't invert a point
    estimate's sign. Deliberately excludes `volatility_weight`/
    `upside_lean_weight` — those are matchup-lean-conditioned variance bets
    for a START/SIT decision between players already on the roster, not a
    fact about whether a free agent is worth adding; the trend signals here
    (usage/momentum/divergence) are.
    """
    if entry is None:
        return 1.0
    bonus = cfg.usage_weight * usage_score(entry) + cfg.momentum_weight * momentum_score(entry)
    bonus += cfg.divergence_weight * divergence_score(entry)
    bonus += cfg.kalshi_weight * kalshi_score(entry)
    return max(0.0, 1.0 + bonus)


# --- Assembling adjusted players ---------------------------------------


def adjusted_players(
    players: Sequence[Player],
    weekly: WeeklyIntel,
    cfg: SeasonConfig,
    stadiums: dict[str, StadiumInfo] | None = None,
    lean: float = 0.0,
    opponent_starters: Sequence[OpponentStarter] | None = None,
) -> list[Player]:
    """The full weekly transform: status override, then weather x vegas x
    game-script x venue-disruption multipliers, then the additive spice
    bonus, then the opponent-correlation nudge — feed the result straight
    into `lineup.optimize()` unchanged, exactly as the draft path feeds
    `edge`-adjusted candidates into the same optimizer.

    `lean` is this week's `matchup_lean` (default 0.0 = unknown/no-op) —
    see `spice_bonus`. `opponent_starters` (default `None`) is this week's
    live head-to-head opponent's actual started lineup (see
    `OpponentStarter`/`opponent_overlap`) — `None` (no fetch, or
    `opponent_correlation_weight == 0.0` at the caller that gates the fetch)
    is an exact bit-identical no-op, same contract as every other optional
    live input this function already takes.
    """
    out, _breakdown = adjusted_players_with_breakdown(
        players, weekly, cfg, stadiums, lean, opponent_starters,
    )
    return out


# Researched wind above this is outside anything `weather_severity`'s ramp was
# calibrated on (B4's buckets thin out past 20 mph), so its adjustment line
# says so. A label, not a cap -- changing the ramp needs evidence.
_WIND_CALIBRATED_MPH = 30.0


def adjusted_players_with_breakdown(
    players: Sequence[Player],
    weekly: WeeklyIntel,
    cfg: SeasonConfig,
    stadiums: dict[str, StadiumInfo] | None = None,
    lean: float = 0.0,
    opponent_starters: Sequence[OpponentStarter] | None = None,
) -> tuple[list[Player], dict[str, list[tuple[str, float]]]]:
    """`adjusted_players`, plus what each step did to each player's number:
    `{normalized name: [(label, delta_pts), ...]}` in application order.

    The deltas sum exactly to `adjusted - projected`, so a human can see why
    "our" number differs from the one the Sleeper app shows -- a 40 mph wind
    cut that used to disappear silently into the one number displayed.
    Players with no change get no entry.
    """
    stadiums = stadiums if stadiums is not None else {}
    with_status = apply_status_overrides(players, weekly)
    scale = decision_scale(with_status)
    opp_index = opponent_stack_index(opponent_starters) if opponent_starters else {}

    out: list[Player] = []
    breakdown: dict[str, list[tuple[str, float]]] = {}
    for p in with_status:
        if p.projected_points is None:
            out.append(p)
            continue
        points = p.projected_points
        steps: list[tuple[str, float]] = []

        def step(label: str, new_points: float) -> float:
            if new_points != points:
                steps.append((label, new_points - points))
            return new_points

        pos = _primary_position(p)
        team = _resolve_team(pos, p.team, p.name)
        game = weekly.games.get(team)
        points = step(_weather_label(game), points * weather_multiplier(pos, team, game, cfg, stadiums))
        points = step(_vegas_label(pos, team, game), points * vegas_multiplier(pos, team, weekly, cfg))
        points = step("game script", points * game_script_multiplier(pos, team, game, cfg))
        points = step("international venue", points * venue_disruption_multiplier(pos, game, cfg))
        points = step("research trend/volatility", points + spice_bonus(p, weekly, cfg, scale, lean))
        if opp_index and cfg.opponent_correlation_weight != 0.0:
            corr, why = opponent_overlap(pos, team, opp_index)
            points = step(f"opponent: {why}" if why else "opponent", points - cfg.opponent_correlation_weight * scale * corr)
        out.append(replace(p, projected_points=points))
        if steps:
            breakdown[normalize_name(p.name)] = steps
    return out, breakdown


def _weather_label(game: GameInfo | None) -> str:
    parts = []
    if game is not None and game.wind_mph:
        parts.append(f"wind {game.wind_mph:g} mph")
    if game is not None and game.precip_pct:
        parts.append(f"{game.precip_pct:g}% rain")
    label = "weather" + (f": {', '.join(parts)}" if parts else "")
    if game is not None and (game.wind_mph or 0.0) > _WIND_CALIBRATED_MPH:
        label += " (check: above calibrated range)"
    return label


def _vegas_label(position: str, team: str, game: GameInfo | None) -> str:
    if game is None:
        return "Vegas"
    if position == "DEF" and game.opp_total is not None:
        return f"Vegas: opponent implied {game.opp_total:g}"
    if game.team_total is not None:
        return f"Vegas: {team} implied {game.team_total:g}"
    return "Vegas"


def _primary_position(player: Player) -> str:
    return player.eligible_positions[0] if player.eligible_positions else ""


def _resolve_team(position: str, team: str, name: str) -> str:
    """The abbreviation to key weather/vegas/games lookups on.

    Defenses routinely carry a blank or full-city-name `team` field rather
    than a clean abbreviation — `names.py` documents this same mess for the
    draft path ("FantasyPros writes 'Ravens D/ST'; Yahoo writes the city").
    `data/stadiums.yml` and a researched `games:` section are both keyed by
    abbreviation, so without this resolution a defense's matchup silently
    fails to be found even when it was genuinely researched — which is
    exactly what happened the first time this was run end to end.

    Canonical on both branches: this is the single function every
    weather/Vegas/games lookup for a `Player` routes through, so normalizing
    here closes the gap for a `Player.team` that reached us from a source
    this repo doesn't parse (Sleeper's `apply_sleeper_identity` deliberately
    never touches `team`) as well as for the board/CSV rows already
    canonicalized upstream.
    """
    if position != "DEF":
        return canonical_team(team)
    return canonical_team(defense_key(name, team) or team)


# --- Opponent awareness -------------------------------------------------
#
# Everything above this point values a player against the field in general.
# This section is the one place the weekly path looks at a SPECIFIC other
# roster -- your live head-to-head opponent's actual started lineup this
# week (see `ffbot.sleeper_standings.fetch_opponent_starters`) -- and asks
# whether a move that nets YOU the most points also happens to help or hurt
# THEM. Two distinct mechanisms exist for two distinct questions:
#
# - `opponent_overlap` (below): does this player's own output correlate or
#   anti-correlate with the opponent's actual starters this week (same-team
#   stacking, or my DEF suppressing their skill players)? Applied as a
#   valuation nudge in `adjusted_players` (lineup) and by `ffbot.gameplan`
#   (add/claim candidates).
# - Drop-side "handoff" risk -- a player I drop goes to waivers, where my
#   OPPONENT could claim him first -- is handled by `ffbot.gameplan` reusing
#   `denial.denial_value` directly (already threat-weighted, already
#   opponent-boosted via `denial_opponent_boost`), not duplicated here.


@dataclass(frozen=True)
class OpponentStarter:
    """One player your live head-to-head opponent is actually starting this
    week, per Sleeper's matchups endpoint (see
    `ffbot.sleeper_standings.fetch_opponent_starters`/`starters_identity`).
    """

    player_id: str
    name: str
    team: str
    position: str


# Positions whose correlation with an opponent's same-team starter is worth
# pricing at all -- a QB/pass-catcher stack (or the DEF/skill-position
# anti-stack below) has a real, well-understood mechanism; RB/K carry no
# comparable same-team correlation with a teammate's output.
_CORRELATED_POSITIONS = frozenset({"QB", "WR", "TE", "RB"})
_CORRELATED_SKILL_POSITIONS = frozenset({"QB", "WR", "RB", "TE"})


def opponent_stack_index(starters: Sequence[OpponentStarter]) -> dict[str, dict[str, set[str]]]:
    """`{team: {position: {names}}}` for the opponent's started lineup --
    the lookup `opponent_overlap` probes. Empty input (no fetch, or the
    weight that gates the fetch is 0.0) yields an empty index, which makes
    `opponent_overlap` an exact no-op below.
    """
    index: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for s in starters:
        if not s.team:
            continue
        index[s.team][s.position].add(s.name)
    return index


def opponent_overlap(position: str, team: str, index: dict[str, dict[str, set[str]]]) -> tuple[float, str]:
    """Correlation score (-1..+1) and a short human-readable reason between a
    player at `position`/`team` and the opponent's ACTUAL started lineup this
    week -- "does helping myself also help (or hurt) my opponent."

    +1.0 -- same-team QB<->WR/TE pairing with an opponent starter: their
      receiver benefits from my QB's volume (or vice versa), pure positive
      correlation with the team I need to outscore this week.
    +0.5 -- any other same-team pairing with an opponent starter (shared
      scoring environment, weaker correlation than the direct passing-game
      link above).
    -0.5 -- my DEF started against a team where the opponent starts a skill
      position: my DEF's success directly suppresses their production, pure
      leverage.

    Exactly `(0.0, "")` whenever `team` is blank or the index has nothing
    for it -- including always, when `opponent_starters` was never fetched
    (the index is then empty by construction).
    """
    if not team or not index:
        return 0.0, ""
    by_pos = index.get(team)
    if not by_pos:
        return 0.0, ""

    if position == "DEF":
        opp_skill = {name for pos in _CORRELATED_SKILL_POSITIONS for name in by_pos.get(pos, ())}
        if opp_skill:
            return -0.5, f"faces their started {', '.join(sorted(opp_skill))}"
        return 0.0, ""

    if position not in _CORRELATED_POSITIONS:
        return 0.0, ""

    if position == "QB":
        catchers = {name for pos in ("WR", "TE") for name in by_pos.get(pos, ())}
        if catchers:
            return 1.0, f"shares {team} with their {', '.join(sorted(catchers))}"
    elif position in ("WR", "TE"):
        qbs = by_pos.get("QB") or set()
        if qbs:
            return 1.0, f"shares {team} with their QB {', '.join(sorted(qbs))}"

    others = {name for pos, names in by_pos.items() for name in names if pos != position}
    if others:
        return 0.5, f"shares {team} with their {', '.join(sorted(others))}"
    return 0.0, ""


SAME_GAME_MARKER = "is started against your own"


def same_game_conflicts(plan: LineupPlan, weekly: WeeklyIntel) -> list[str]:
    """Warn when your own started DEF and a started offensive player are on
    opposite sides of the same game — the DEF's whole job is stopping the
    offense you also started, so this is directly self-defeating regardless
    of anyone's projection. A warning, not a valuation penalty: whether the
    correlation is worth avoiding is a variance judgment (see
    `matchup_lean`/`_variance_multiplier`), not a fact this function can
    settle on its own.
    """
    def_starters: list[tuple[str, Player]] = []
    offense_by_team: dict[str, list[Player]] = defaultdict(list)
    for _slot, p in plan.assignments:
        pos = _primary_position(p)
        team = _resolve_team(pos, p.team, p.name)
        if not team:
            continue
        if pos == "DEF":
            def_starters.append((team, p))
        else:
            offense_by_team[team].append(p)

    out: list[str] = []
    for def_team, def_player in def_starters:
        # A game that has kicked off is a fact, not a lineup defect: nothing
        # can be changed, so naming it is noise (2026-11-16).
        if def_player.game_locked:
            continue
        game = weekly.games.get(def_team)
        if game is None or not game.opponent:
            continue
        conflicting = [p for p in offense_by_team.get(game.opponent, ()) if not p.game_locked]
        if conflicting:
            names = ", ".join(sorted(p.name for p in conflicting))
            out.append(f"{def_player.name} (DEF) {SAME_GAME_MARKER} {names}")
    return out


# --- The brief ---------------------------------------------------------


@dataclass(frozen=True)
class PlayerNote:
    player_id: int
    name: str
    note: str
    flags: tuple[str, ...] = ()


@dataclass
class WeekBrief:
    week: int
    lineup: LineupPlan
    notes: list[PlayerNote] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    unmatched_warnings: list[str] = field(default_factory=list)


def _this_week_matchup_lean(
    roster: Sequence[Player],
    roster_positions: dict[str, int],
    cfg: Config,
    board: Board | None,
    league_rosters: "LeagueRosters | None",
) -> float:
    """0.0 (no-op) unless `board`, `league_rosters`, `league.yml`'s
    `my_opponent`, and that opponent's roster are ALL available — see
    `matchup_lean`'s own docstring for what the number means."""
    if board is None or league_rosters is None or cfg.league is None or not cfg.league.my_opponent:
        return 0.0
    opponent_names = league_rosters.teams.get(cfg.league.my_opponent)
    if not opponent_names:
        return 0.0

    from .denial import rival_roster_keys  # local import: avoids a cycle, same convention as denial.py's own

    my_keys, _missing = roster_board_keys(roster, board)
    opp_keys = rival_roster_keys(opponent_names, board)
    my_total = team_projected_total(my_keys, board, roster_positions, cfg)
    opp_total = team_projected_total(opp_keys, board, roster_positions, cfg)
    return matchup_lean(my_total, opp_total)


def kickoffs_by_team(weekly: WeeklyIntel | None) -> dict[str, str]:
    """`{team: ISO kickoff}` for `lineup.optimize`'s seating rule.

    Only the kickoff is taken from each researched `GameInfo` -- the seating
    rule needs to know which teams play before the week's main block and
    nothing else. Missing or unresearched games simply drop out; the rule
    degrades to its schedule-free half (see `lineup._flex_seating_order`)
    rather than guessing.
    """
    if weekly is None:
        return {}
    return {
        team: game.kickoff_et
        for team, game in weekly.games.items()
        if game.kickoff_et
    }


def build_week_brief(
    roster: Sequence[Player],
    roster_positions: dict[str, int],
    week: int,
    cfg: Config,
    weekly: WeeklyIntel | None = None,
    stadiums: dict[str, StadiumInfo] | None = None,
    board: Board | None = None,
    league_rosters: "LeagueRosters | None" = None,
    opponent_starters: Sequence[OpponentStarter] | None = None,
) -> WeekBrief:
    """The end-to-end weekly call: adjust the roster, run the same exact
    optimizer the draft path already proved deterministic, and package the
    result with the notes and alerts a human needs to act on it.

    `board`/`league_rosters` are optional and used only to compute this
    week's `matchup_lean` for `SeasonConfig.matchup_variance_weight` —
    omitted (the default), the lean stays 0.0 and every existing call site
    stays bit-identical to before this parameter existed. `opponent_starters`
    (default `None`) is forwarded straight to `adjusted_players` — see its
    own docstring for the no-op contract.
    """
    weekly = weekly if weekly is not None else WeeklyIntel()
    unmatched = unmatched_player_warnings(roster, weekly)
    lean = _this_week_matchup_lean(roster, roster_positions, cfg, board, league_rosters)

    adjusted = adjusted_players(roster, weekly, cfg.season, stadiums, lean, opponent_starters)
    plan = optimize(adjusted, roster_positions, week, cfg, kickoffs=kickoffs_by_team(weekly))

    notes: list[PlayerNote] = []
    for p in roster:
        entry = weekly.players.get(normalize_name(p.name))
        if entry and (entry.note or entry.flags):
            notes.append(PlayerNote(p.player_id, p.name, entry.note, entry.flags))

    alerts = list(unmatched)
    if weekly.week is not None and weekly.week != week:
        alerts.append(
            f"weekly intel file is for week {weekly.week}, but this report is for week {week} — "
            "probably a stale file; re-run /intel-refresh"
        )
    # `adjusted`, not `roster`: a status override supplied only by weekly
    # intel (never present on the roster-source `Player` itself) already
    # reached scoring via `apply_status_overrides`, but checking `roster`
    # here would miss it — `adjusted`'s players carry the same post-override
    # `.status` while `selected_position` is untouched by any of this
    # module's transforms, so the "was this a starter going into this run"
    # comparison still means what it always did.
    for p in adjusted:
        if p.status in STATUS_OUT and p.selected_position not in (BENCH,):
            alerts.append(f"{p.name} is {p.status or 'OUT'} and was benched")
    alerts.extend(same_game_conflicts(plan, weekly))

    return WeekBrief(week=week, lineup=plan, notes=notes, alerts=alerts, unmatched_warnings=unmatched)


# --- Streaming (K/DEF by matchup) -------------------------------------


@dataclass(frozen=True)
class StreamCandidate:
    name: str
    position: str
    team: str
    weekly_value: float
    reason: str


def rank_streamers(
    pool: Sequence[BoardPlayer],
    position: str,
    weekly: WeeklyIntel,
    cfg: SeasonConfig,
    limit: int | None = None,
    week: int | None = None,
    stadiums: dict[str, StadiumInfo] | None = None,
) -> list[StreamCandidate]:
    """Rank free-agent K/DEF by this week's matchup rather than season-long
    value — a streamer's entire point is that the matchup dominates their
    track record. `streaming_weight` blends season floor (0.0) with pure
    matchup value (1.0); at the default preset this leans heavily toward
    matchup, which is the point of streaming at all.

    `week` excludes anyone on bye that week outright — a streamer who can't
    play this week isn't a candidate at all, not merely a discounted one.

    Matchup value also carries `weather_multiplier`, not just Vegas — a
    kicker's weekly value is exactly the kind of matchup-dominated read this
    function exists for, and `weather_weight`'s own config comment already
    documents K taking the full discount alongside QB/WR/TE. Missing
    `stadiums` (default `{}`) is the same fail-open no-op as everywhere else
    this dict is threaded through — every game reads as weather-neutral.

    Also carries `_momentum_multiplier` (usage/momentum/divergence trend) —
    note `usage_form`/`usage_divergence` are RB/WR/TE-only, so for K/DEF
    (this function's only real callers) only `scoring_form`'s `momentum`
    can ever be nonzero here; the other two are structurally always a
    no-op for a streamer regardless of weight.
    """
    limit = limit if limit is not None else cfg.recommend_count
    stadiums = stadiums if stadiums is not None else {}
    candidates = [
        bp for bp in pool
        if bp.position == position and not (week is not None and bp.bye_week == week)
    ]

    scored: list[tuple[float, StreamCandidate]] = []
    for bp in candidates:
        team = _resolve_team(position, bp.team, bp.name)
        game = weekly.games.get(team)
        entry = weekly.players.get(normalize_name(bp.name))
        vegas_mult = vegas_multiplier(position, team, weekly, cfg)
        weather_mult = weather_multiplier(position, team, game, cfg, stadiums)
        script_mult = game_script_multiplier(position, team, game, cfg)
        momentum_mult = _momentum_multiplier(entry, cfg)
        matchup_value = bp.points * vegas_mult * weather_mult * script_mult * momentum_mult
        floor_value = bp.points
        blended = cfg.streaming_weight * matchup_value + (1 - cfg.streaming_weight) * floor_value

        reason = f"vs {game.opponent}" if game else "matchup unresearched — season value only"
        if game and game.opp_total is not None:
            reason += f" (opp implied {game.opp_total:.1f})"

        scored.append((blended, StreamCandidate(bp.name, bp.position, bp.team, blended, reason)))

    scored.sort(key=lambda t: -t[0])
    return [c for _, c in scored[:limit]]


# --- Waivers -------------------------------------------------------------


@dataclass(frozen=True)
class WaiverCandidate:
    add_name: str
    position: str
    value: float  # gross gain: replacement-adjusted marginal lineup value
    net: float  # value - drop_cost - claim_cost -- the actual ranking key
    drop_name: str | None
    drop_reason: str
    claim_note: str  # priority-cost verdict, e.g. "CLAIM (priority 6/12)" or "HOLD PRIORITY"
    reason: str

    # Typed components of `net`, additive so no existing constructor call
    # breaks -- `ffbot.gameplan` reads these directly instead of re-parsing
    # `reason`'s formatted text, which used to be the ONLY place these
    # numbers survived (see week.py's history before this existed).
    ros_gain: float = 0.0
    week_gain: float = 0.0
    paired_drop_cost: float = 0.0
    claim_cost: float = 0.0
    urgency: float = 0.0
    on_bye: bool = False
    is_claim: bool = False  # the typed verdict `claim_note`'s text describes
    # "add" (free agent, do it now) | "claim" (on waivers, worth priority) |
    # "wait" (on waivers and not worth priority, or locked by a live game).
    kind: str = ""
    availability: "PlayerAvailability | None" = None


def roster_board_keys(roster: Sequence[Player], pool: Board) -> tuple[list[str], list[str]]:
    """Each rostered player's key on the season-long board, or the name in
    `missing` when nothing matches — the lookup `waiver_candidates`'
    season-scale comparison (`draft._season_score` and friends) builds on;
    see that function's own docstring for why matching the board's scale
    matters. Factored out so callers that need board *keys* don't have to
    rebuild synthetic `Player`s to get them.
    """
    keys: list[str] = []
    missing: list[str] = []
    for p in roster:
        key = f"{normalize_name(p.name)}:{_primary_position(p)}"
        if key in pool.by_key:
            keys.append(key)
        else:
            missing.append(p.name)
    return keys, missing


# --- Roster capacity and core vs. streaming ---------------------------------
#
# The user's own framing: a bench spot isn't storage, it's an option. Its
# value is what you'd get from it if you didn't hold this player — which,
# given a waiver wire, is streaming. `board.replacement[pos]` is already, by
# construction, "the best player at pos who doesn't crack the aggregate
# optimal lineup across every team in the league" — the best guy reliably
# sitting on the wire — so no new machinery is needed to answer "is this
# player worth more than what I could rotate through his spot instead,"
# only a re-application of `draft.need`'s own marginal-lineup-value trick.
# Core/stream is a DERIVED classification, never a hardcoded slot count.


@dataclass(frozen=True)
class RosterSpace:
    capacity: int  # starters + bench, IR excluded (see models.roster_capacity)
    occupied: int  # rostered players NOT parked on IR
    ir_parked: int  # rostered players currently in an IR slot
    open_spots: int  # capacity - occupied, floored at 0
    must_drop: int  # drops one add of a full roster would require (0 or 1)


def roster_space(roster: Sequence[Player], roster_positions: dict[str, int]) -> RosterSpace:
    """How much room is actually on the roster right now.

    IR is excluded from `occupied`/`capacity` on purpose — an IR-parked
    player isn't using a usable roster spot (`lineup.optimize` already holds
    them in place regardless), so freeing up IR players a claim would then
    need doesn't cost anything here.
    """
    capacity = roster_capacity(roster_positions)
    ir_parked = sum(1 for p in roster if p.selected_position in IR_SLOTS)
    occupied = len(roster) - ir_parked
    open_spots = max(0, capacity - occupied)
    return RosterSpace(
        capacity=capacity, occupied=occupied, ir_parked=ir_parked,
        open_spots=open_spots, must_drop=0 if open_spots > 0 else 1,
    )


@dataclass(frozen=True)
class IrMove:
    """One IR-slot move the plan recommends, executed by hand in Sleeper.

    `"to_ir"`: park an IR-eligible player (under this league's
    `IrRulesConfig`) in an open IR slot, freeing a bench spot. `"activate"`:
    move a player whose IR eligibility has lapsed out of IR -- Sleeper
    blocks every add and claim until that is done. `funds` names the add
    the freed spot made room for, when one did; `needs_drop`/`drop_name`
    mark an activation that overfills the roster.
    """

    kind: str  # "to_ir" | "activate"
    name: str
    team: str = ""
    position: str = ""
    status: str = ""
    from_slot: str = ""
    to_slot: str = ""
    funds: str = ""
    needs_drop: bool = False
    drop_name: str = ""


# Park the surest absence first: an IR tag before a suspension, before an
# Out that may be one week, before a Doubtful who may play.
_IR_STATUS_ORDER = {"IR": 0, "IR-R": 0, "IR-L": 0, "SUSP": 1, "NA": 2, "COV": 3, "PUP": 3, "O": 4, "D": 5}


def plan_ir_moves(
    roster: Sequence[Player], roster_positions: dict[str, int], cfg: Config,
) -> tuple[list[IrMove], list[Player]]:
    """The IR moves this roster should make now, and the roster after them.

    First every IR occupant who is no longer eligible (and not game-locked)
    is activated to the bench -- that frees his slot and unblocks Sleeper's
    transactions. Then eligible players outside IR are parked while slots
    remain, surest absence first, ties by name, so the output is
    deterministic. A game-locked player is never moved, and a Doubtful one
    is not parked unless `ir_rules.recommend_doubtful` is on.

    Only `selected_position` differs in the returned roster;
    `lineup.optimize` then holds the parked players in IR by itself.
    """
    ir_slot_names = [s for s, n in roster_positions.items() if s in IR_SLOTS and s != "TAXI" and n > 0]
    if not ir_slot_names:
        return [], list(roster)
    to_slot = ir_slot_names[0]
    capacity = sum(roster_positions[s] for s in ir_slot_names)

    moves: list[IrMove] = []
    out: list[Player] = []
    in_ir = 0
    for p in roster:
        if p.selected_position in ir_slot_names and not p.is_ir_eligible() and not p.game_locked:
            moves.append(IrMove(
                kind="activate", name=p.name, team=p.team, position=_primary_position(p),
                status=p.status, from_slot=p.selected_position, to_slot=BENCH,
            ))
            out.append(replace(p, selected_position=BENCH))
        else:
            if p.selected_position in ir_slot_names:
                in_ir += 1
            out.append(p)

    free = capacity - in_ir
    if free <= 0:
        return moves, out

    candidates = sorted(
        (
            p for p in out
            if p.selected_position not in IR_SLOTS
            and p.is_ir_eligible()
            and not p.game_locked
            and (p.status != "D" or cfg.ir_rules.recommend_doubtful)
        ),
        key=lambda p: (_IR_STATUS_ORDER.get(p.status, 3), p.name),
    )[:free]
    parked = {id(p) for p in candidates}
    for p in candidates:
        moves.append(IrMove(
            kind="to_ir", name=p.name, team=p.team, position=_primary_position(p),
            status=p.status, from_slot=p.selected_position, to_slot=to_slot,
        ))
    out = [replace(p, selected_position=to_slot) if id(p) in parked else p for p in out]
    return moves, out


def streaming_baseline(position: str, roster_keys: Sequence[str], board: Board, cfg: Config) -> float:
    """Marginal season-long lineup value of the best free agent at
    `position` — what a bench spot is worth as a rotating streamer at that
    position. Exactly `draft.need`'s own `marginal_repl` term, reused rather
    than reimplemented, so it automatically reflects this league's shape,
    size, and (once a `league.yml` exists) its scoring.
    """
    from .draft import _replacement_board_player, _season_score

    repl_points = board.replacement.get(position)
    if repl_points is None:
        return 0.0
    base = _season_score(board, roster_keys, None, cfg)
    repl = _replacement_board_player(position, repl_points)
    return _season_score(board, roster_keys, repl, cfg) - base


def best_streaming_baseline(roster_keys: Sequence[str], board: Board, cfg: Config) -> float:
    """The best a bench spot could be worth as *any* position's streamer —
    the number `hold_margin` compares every player's hold value against.
    Computed once per roster, not once per player: it does not depend on
    which player is being evaluated.
    """
    positions = {bp.position for bp in board.players}
    return max(
        (streaming_baseline(pos, roster_keys, board, cfg) for pos in positions),
        default=0.0,
    )


def drop_cost(player_key: str, roster_keys: Sequence[str], board: Board, cfg: Config) -> float:
    """What holding `player_key` is worth: the season-long optimal-lineup
    points he adds, plus bench depth for a backup who won't crack the
    starting lineup at all.

    `optimize(roster) - optimize(roster \\ {player})` alone is exactly 0 for
    every bench player under a single evaluation — nobody not starting can
    ever show a marginal lineup gain — which is why `week.py` historically
    fell back to sorting bench players by raw projected points instead. The
    fix reuses the codebase's own tuned answer to "what is a player who
    won't crack your starters still worth" — `draft._depth_factors`'
    VOR-based, decaying bench-depth term — rather than inventing a new one.
    """
    from .draft import _depth_factors, _depth_value, _season_score

    without_keys = [k for k in roster_keys if k != player_key]
    full_score = _season_score(board, roster_keys, None, cfg)
    without_score = _season_score(board, without_keys, None, cfg)
    optimize_delta = full_score - without_score

    bp = board.by_key.get(player_key)
    if bp is None:
        return optimize_delta
    # Depth factors computed from the roster WITHOUT this player, matching
    # how `draft.recommend`/`draft.need` size the same term for a candidate
    # not yet drafted — including him here would double-count his own slot.
    without_bps = [board.by_key[k] for k in without_keys if k in board.by_key]
    depth_factors = _depth_factors(without_bps, cfg.roster_positions, cfg)
    # Routed through `draft._depth_value` rather than spelling the formula
    # out a third time, so this path automatically follows
    # `cfg.draft.bench_replacement_depth` the same way the draft does --
    # this function's whole premise (above) is that it wants the draft's
    # tuned answer to "what is a non-starter worth", not a parallel one.
    # Exactly today's behaviour whenever that dial is off (the default), in
    # which case `board.bench_replacement` is empty.
    depth_term = _depth_value(bp, board, depth_factors, cfg)
    return optimize_delta + depth_term


def hold_margin(
    player_key: str,
    roster_keys: Sequence[str],
    board: Board,
    cfg: Config,
    is_blocking: bool = False,
) -> float:
    """`drop_cost(p) - max over q of streaming_baseline(q)`: does holding
    this player beat the best thing a waiver claim could put in his spot
    instead? Positive = CORE, non-positive = STREAM — see `classify_roster`.

    `is_blocking` (from `roster.yml`'s `blocking: true` — `Player.blocking`)
    adds `cfg.season.blocking_hold_bonus`, an explicit, honest admission
    that a hold is about denying a rival rather than your own lineup — this
    function has no way to see denial value on its own, since it is a
    function of your roster alone.
    """
    margin = drop_cost(player_key, roster_keys, board, cfg) - best_streaming_baseline(roster_keys, board, cfg)
    if is_blocking:
        margin += cfg.season.blocking_hold_bonus
    return margin


@dataclass(frozen=True)
class RosterPlayerClass:
    name: str
    position: str
    hold_margin: float
    classification: str  # "CORE" | "STREAM"


def classify_roster(
    roster: Sequence[Player], pool: Board, cfg: Config
) -> tuple[list[RosterPlayerClass], list[str]]:
    """CORE vs. STREAM for every rostered player, by `hold_margin` — never a
    hardcoded slot count. A 3rd RB is CORE in a deep league and STREAM in a
    shallow one, automatically, purely because `streaming_baseline` differs.

    `cfg.season.min_stream_spots` (default 0, a no-op) is a floor on how
    many spots stay STREAM-classified regardless — a taste for roster
    optionality, applied by demoting the weakest-margin CORE players, never
    an input to the classification math itself.

    Returns `(classes, missing)` — `missing` lists roster names with no
    season-board match, same contract as `roster_board_keys`.
    """
    keys, missing = roster_board_keys(roster, pool)
    baseline = best_streaming_baseline(keys, pool, cfg)
    by_key_player = {
        f"{normalize_name(p.name)}:{_primary_position(p)}": p for p in roster
    }

    classes: list[RosterPlayerClass] = []
    for key in keys:
        bp = pool.by_key[key]
        p = by_key_player.get(key)
        margin = drop_cost(key, keys, pool, cfg) - baseline
        if p is not None and p.blocking:
            margin += cfg.season.blocking_hold_bonus
        classes.append(
            RosterPlayerClass(
                name=bp.name, position=bp.position, hold_margin=margin,
                classification="CORE" if margin > 0 else "STREAM",
            )
        )

    min_stream = cfg.season.min_stream_spots
    stream_count = sum(1 for c in classes if c.classification == "STREAM")
    if stream_count < min_stream:
        core_idx = sorted(
            (i for i, c in enumerate(classes) if c.classification == "CORE"),
            key=lambda i: classes[i].hold_margin,
        )
        demote = set(core_idx[: min_stream - stream_count])
        classes = [
            replace(c, classification="STREAM") if i in demote else c
            for i, c in enumerate(classes)
        ]

    return classes, missing


@dataclass(frozen=True)
class RosterStatus:
    space: RosterSpace
    core: list[RosterPlayerClass]
    stream: list[RosterPlayerClass]
    missing: list[str]


def build_roster_status(
    roster: Sequence[Player], roster_positions: dict[str, int], pool: Board, cfg: Config
) -> RosterStatus:
    """The ROSTER section: capacity plus the derived CORE/STREAM split."""
    classes, missing = classify_roster(roster, pool, cfg)
    return RosterStatus(
        space=roster_space(roster, roster_positions),
        core=[c for c in classes if c.classification == "CORE"],
        stream=[c for c in classes if c.classification == "STREAM"],
        missing=missing,
    )


def _week_score(
    roster: Sequence[Player], extra: Player | None, roster_positions: dict[str, int], cfg: Config,
    week: int | None = None,
) -> float:
    """Starting-lineup total using each `Player`'s OWN `projected_points` —
    the this-week-scale analog of `draft._season_score`, which always reads
    season-scale points off the board instead. Used only for `ros_blend`,
    where "this week's number" has to come from the roster as the caller
    actually passed it in, not from a re-lookup against the season board.

    `week` makes a ROSTERED player on bye unable to start. Without it a TE on
    bye still scored his full projection in the baseline, so a free-agent TE
    "gained" ~0 against an EMPTY slot and no add was ever recommended
    (2026-11-18, Pitts on bye). It never touches the rest-of-season side.
    """
    players = list(roster) if extra is None else list(roster) + [extra]
    plan = optimize(players, roster_positions, week, cfg)
    return sum(p.projected_points or 0.0 for _, p in plan.assignments)


def candidate_week_points(
    bp: BoardPlayer,
    week: int | None,
    weekly: WeeklyIntel | None,
    weekly_points: dict[str, float] | None,
    weeks_remaining: int,
    cfg: SeasonConfig,
) -> tuple[float, bool]:
    """`(this_week_points, on_bye)` for a free-agent candidate -- bye-zeroed,
    preferring a live `weekly_points` override by board key, falling back to
    the season total prorated over `weeks_remaining`, then carrying the same
    usage/momentum/divergence multiplier `rank_streamers`/`waiver_candidates`
    apply to an already-rostered player's this-week estimate.

    Factored out of `waiver_candidates`'s own inline block so
    `ffbot.gameplan`'s stream-swap valuation (and the per-claim conditional
    loop) can price a hypothetical addition identically without duplicating
    the bye/override/momentum logic.
    """
    on_bye = week is not None and bp.bye_week == week
    real_weekly = weekly_points.get(bp.key) if weekly_points is not None else None
    if on_bye:
        pts = 0.0
    elif real_weekly is not None:
        pts = real_weekly
    else:
        pts = bp.points / max(1, weeks_remaining)
    if weekly is not None and not on_bye:
        entry = weekly.players.get(normalize_name(bp.name))
        pts *= _momentum_multiplier(entry, cfg)
    return pts, on_bye


def ranked_droppable(
    roster: Sequence[Player], roster_keys: Sequence[str], pool: Board, cfg: Config, naive: bool,
    *, ignore_game_locks: bool = False,
) -> list[str]:
    """Roster board-keys the agent may drop, worst-hold-value first (naive
    mode: lowest raw projected points first) -- the same "one shared
    ordering" `waiver_candidates` has always used to pick a drop, factored
    out so `ffbot.gameplan`'s coherent multi-add transaction set can walk
    the SAME ordering to pair distinct drops against distinct adds, rather
    than reimplementing this ranking a second time.

    `ignore_game_locks` asks the VALUE question without the TIMING one: who
    is worst on this roster, as opposed to who may be dropped in the next
    five minutes. Every executable path wants the default -- a locked
    player cannot be dropped, full stop. But a purely descriptive consumer
    (`waiver_candidates`'s speculative rows) must not let the clock choose
    its comparison, because this list is SHORT and a lock can halve it.

    2026-09-20, 16:05 on a Sunday: `drops.protect_pct_owned` (60) already
    held twelve of fourteen rostered players undroppable, leaving exactly
    two -- Tyjae Spears and the Kansas City defense. Spears's game had
    kicked off, so the list was `[Kansas City]`, and its `[0]`, labelled
    "worst hold value on your roster", was the manager's ONLY defense, with
    a `hold_margin` of 107.5 earned precisely BECAUSE dropping him empties
    the DEF slot. Two MONITOR rows then read "would cost Kansas City
    Chiefs": false to the section's own header ("below your worst rostered
    player"), and on a phone, advice to drop your only defense for a backup
    receiver. Locks are still honoured wherever a move is actually made.
    """
    from . import policy  # local import: avoids a cycle at module load time

    key_to_player = {f"{normalize_name(p.name)}:{_primary_position(p)}": p for p in roster}
    # A player parked in IR never funds an add: dropping him frees no active
    # roster spot (`roster_space` already leaves him out of `occupied`). This
    # is also what guarantees a player `plan_ir_moves` just parked is never
    # offered as the drop in the same plan.
    droppable_keys = [
        k for k in roster_keys
        if k in key_to_player and key_to_player[k].selected_position not in IR_SLOTS
        and policy.can_drop(
            replace(key_to_player[k], game_locked=False) if ignore_game_locks
            else key_to_player[k],
            cfg,
        ).allowed
    ]
    if naive:
        droppable_keys.sort(key=lambda k: key_to_player[k].projected_points or 0.0)
    else:
        # Ties are common, not rare: every player who neither cracks the
        # season-long lineup nor earns a depth term has `drop_cost` exactly
        # 0.0. Left to the sort's stability, roster order chose between them
        # -- on 2026-10-11 that named Keon Coleman, starting in the flex at
        # 15.2, over Tyjae Spears, on the bench at 6.7. Among players worth
        # the same rest-of-season, the one worth least THIS week goes first.
        droppable_keys.sort(key=lambda k: (
            hold_margin(k, roster_keys, pool, cfg, key_to_player[k].blocking),
            key_to_player[k].projected_points or 0.0,
            key_to_player[k].name,
        ))
    return droppable_keys


def effective_ros_blend(position: str, cfg: Config) -> float:
    """`ros_blend` for `position`, honouring `stream_ros_blend` for a
    streaming position.

    C1. Rest-of-season value is something you ACQUIRE; at a streamed
    position you never do -- the alternative to holding this DEF all season
    is "whatever DEF is best next week", not "no DEF". Crediting a stream
    swap with half a season of value pays for an asset the tool will
    re-decide in seven days, and that inflation is what made a +0.2-point
    DEF move read as +0.75. `stream_ros_blend=None` falls back to
    `ros_blend`, bit-identical to before this existed.
    """
    stream = cfg.season.stream_ros_blend
    if stream is not None and position.upper() in {
        p.upper() for p in cfg.season.stream_positions
    }:
        return stream
    return cfg.season.ros_blend


def priority_option_cost(priority: int | None, num_teams: int, cfg: Config, scale: float) -> float:
    """What burning one rolling-waiver priority slot is worth, in season
    points. ABSOLUTE -- a function of the slot and this week's decision
    scale, never of the gain you happen to be spending it on. That
    independence is the whole contract; see `claim_verdict`.

    The fade runs `1.0` at priority 1 (most expensive to spend) down to
    `1/num_teams` at the bottom -- never to exactly 0.0. The previous
    `(1 - p/num_teams)` form hit exactly zero at the worst priority, and
    since an UNKNOWN priority is assumed to be the worst (see
    `waiver_candidates`), that made a claim free in the two cases where the
    tool knows least. A last-place priority still buys a guaranteed claim
    this week, so it is not worth nothing.
    """
    num_teams = max(1, num_teams)
    p = priority if priority is not None else num_teams
    p = min(max(1, p), num_teams)
    fade = (num_teams - p + 1) / num_teams
    return cfg.season.priority_value * scale * fade


def claim_verdict(
    gain: float, priority: int | None, num_teams: int, cfg: Config, *, scale: float,
) -> tuple[float, str, bool]:
    """`(claim_cost, claim_note, is_claim)` for spending rolling waiver
    priority on a `gain`-point add -- the shared CLAIM/HOLD-PRIORITY
    economics, so `waiver_candidates` and `ffbot.gameplan`'s stream-swap and
    denial rows price a claim identically instead of duplicating the formula.
    `priority=None` means unknown -- assumed the bottom of the list (see
    `priority_option_cost` for why that is no longer the same as free).

    THE CONTRACT: `claim_cost` does not depend on `gain`. It is
    `priority_option_cost` -- what the slot itself is worth -- and `gain`
    only decides whether that price is worth paying.

    This function used to price the slot as `priority_value * gain *
    (1 - p/num_teams)`, a CONSTANT FRACTION of the candidate's own gain. That
    made `claim_cost < gain` algebraically equivalent to
    `priority_value * (1 - p/num_teams) < 1` -- true for every positive gain
    at any sane `priority_value`, so HOLD PRIORITY was unreachable dead code
    and a +0.6-point DEF sidegrade was typed a CLAIM exactly as readily as a
    +54-point starting RB. That shipped, and on 2026-09-09 it pushed a
    +0.6-point claim to a phone; see docs/dev/INSEASON-FINDINGS.md.
    `SeasonConfig.priority_value`'s own comment described the absolute form
    all along -- the code, and the paragraph in `waiver_candidates` arguing
    that no decision scale existed to price against, were the parts that were
    wrong. `decision_scale` is defined in this module.

    A HOLD verdict is charged NOTHING (`claim_cost == 0.0`). That is
    load-bearing, not a nicety: an absolute cost subtracted unconditionally
    would drive every HOLD row's `net` negative, and `ffbot.gameplan`'s
    `net <= 0` bars would then delete the row entirely instead of demoting it
    to an ordinary add. "Not worth a waiver claim" must not silently become
    "not worth mentioning" -- you can still pick the player up once waivers
    clear.
    """
    cost = priority_option_cost(priority, num_teams, cfg, scale)
    num_teams = max(1, num_teams)
    p = priority if priority is not None else num_teams
    is_claim = gain > cost
    if is_claim:
        return cost, f"CLAIM (priority {p}/{num_teams})", True
    return 0.0, (
        f"HOLD PRIORITY -- +{gain:.1f} is under the {cost:.1f} a "
        f"priority-{p}/{num_teams} slot is worth"
    ), False


def acquisition_verdict(
    avail: "PlayerAvailability | None", gain: float, priority: int | None, num_teams: int,
    cfg: Config, *, scale: float,
) -> tuple[float, str, str]:
    """`(claim_cost, note, kind)` for acquiring a player, given whether he is
    a free agent or on waivers (`ffbot.availability`).

    Only a player ON WAIVERS spends priority, so only he goes through
    `claim_verdict`'s economics. A free agent is an instant add that costs
    nothing but the drop. A player whose game has kicked off is on waivers
    like anyone else who played (a claim can be placed during the game);
    his this-week points are zeroed upstream by `game_started`, never here.
    `avail=None` means status unknown, and every add is priced as a claim --
    the conservative reading, and the engine's behavior before availability
    existed.

    `kind` is "add" (do it now), "claim" (submit a waiver claim), or "wait"
    (not now: on waivers and under the priority bar). Only an "add" is baked
    into the recommended lineup.
    """
    from .availability import FREE_AGENT, local_clock

    if avail is not None and avail.status == FREE_AGENT:
        return 0.0, "FREE AGENT -- add now, no waiver claim", "add"
    cost, note, is_claim = claim_verdict(gain, priority, num_teams, cfg, scale=scale)
    if avail is None:
        return cost, note, "claim" if is_claim else "wait"
    clears = f"clears {local_clock(avail.clears_at)}" if avail.clears_at else "clear time unknown"
    if is_claim:
        return cost, f"{note} -- on waivers, {clears}", "claim"
    return 0.0, f"WAIT FOR FREE AGENCY -- on waivers, {clears}; {note.split('-- ', 1)[-1]}", "wait"


def waiver_candidates(
    roster: Sequence[Player],
    pool: Board,
    roster_positions: dict[str, int],
    cfg: Config,
    my_priority: int | None = None,
    weeks_remaining: int = 17,
    league_rosters: LeagueRosters | None = None,
    limit: int | None = None,
    week: int | None = None,
    weekly: WeeklyIntel | None = None,
    weekly_points: dict[str, float] | None = None,
    alternatives: dict[str, list[BoardPlayer]] | None = None,
    availability: "Availability | None" = None,
    trace: "ScanTrace | None" = None,
    demand: "WaiverDemand | None" = None,
) -> tuple[list[WaiverCandidate], list[str]]:
    """Ranked free-agent adds, each paired with a drop (or none, given an
    open roster spot) and a cost.

    `trace` (default `None`, an exact no-op) is an out-parameter recording
    what the scan saw and what it discarded — see `ScanTrace`. It exists
    because this function had two SILENT exits, the `waiver_pool_size`
    truncation and the `gain <= 0.0` filter, while the noise floor four
    lines below the latter carefully recorded its own refusals. Filling it
    changes no return value; `demand` (`ffbot.demand.WaiverDemand`) is read
    only to attach descriptive evidence to the rows the trace retains, and
    reaches no `gain`, `net` or ranking.

    `availability` (`ffbot.availability`) decides whether a candidate costs
    waiver priority at all -- see `acquisition_verdict` -- and zeroes the
    this-week half for a player whose game has already started. `None`
    prices every add as a claim.

    `alternatives` (default `None`) is `denial.best_available_by_position`'s
    wire snapshot, forwarded unchanged into the claim-urgency
    `denial.denial_value` call below — see that module's fungibility note.
    `None` is an exact no-op, same as before this parameter existed.

    SCALE: `pool`'s points are season totals (the same board the draft
    used); `roster` is whatever scale the caller has it at, typically this
    week's adjusted projections. Comparing a weekly number against a season
    number directly would rank every waiver candidate as a massive upgrade
    over your actual starters, off by roughly a factor of 17 — `gain`'s two
    halves (`ros_gain`/`week_gain` below) exist specifically to keep both
    sides of every comparison on a matching scale; see `roster_board_keys`
    for the lookup this relies on and `weeks_remaining`'s own note further
    down for the matching pitfall on the this-week half.

    Four real changes from the first cut of this function:

    1. **Replacement subtraction.** `gain` is now `marginal_x - marginal_repl`
       — exactly `draft.need`'s contract — not raw marginal lineup value.
       Without it, a candidate at a thin position reads the same as a real
       starter over nothing.
    2. **Per-candidate drop, by `hold_margin` not raw season points.**
       `hold_margin` already weights a starter's own contribution (hundreds
       of points via `drop_cost`'s `optimize_delta` term) far above any
       bench player's, so the worst-`hold_margin` droppable player is never
       a starter unless literally the whole roster is starters — which is
       what fixes the historical bug of `droppable()` degenerating to
       roster-list order and suggesting the starting QB. One shared "best
       available drop" is genuinely correct here, not a simplification:
       this league's bench slots (`BN`) are position-generic
       (`models.slot_accepts`), so there is no per-position bench to search
       separately — the same drop clears a roster spot for any add.
    3. **Open spots need no drop.** `RosterSpace.open_spots > 0` sets
       `drop_cost = 0`, `drop_name = None` — a real add doesn't have to
       manufacture a cut just because the old code always paired one.
    4. **Ranked by `net = gain - drop_cost - claim_cost`, not gross `gain`.**
       An add that costs you a useful rostered player or rolling priority is
       worth less than the identical gain landing in an open bench spot.

    Waivers here are always rolling-priority — no bids, no budget. The cost
    of a claim is spending your current priority position; `my_priority`
    (1 = best/most valuable to keep, `cfg.draft.num_teams` = worst/cheapest
    to spend) sizes `claim_cost` via `claim_verdict`, as an ABSOLUTE number
    of season points — `priority_value * decision_scale(roster) * fade` —
    not as a fraction of the candidate's own gain. This paragraph used to
    assert the opposite, claiming no genuine decision scale existed for a
    waiver claim; `decision_scale` is defined in this module, and the
    proportional form it justified made HOLD PRIORITY unreachable. See
    `claim_verdict` for the full account. `my_priority` unknown (`None`)
    assumes the bottom of the list, which is the cheapest slot but no longer
    a free one, so an unset value neither suppresses every claim nor waves
    every claim through — see `report.LoadedReport.waiver_priority` for the
    live Sleeper fetch that fills this in when a caller doesn't supply one
    explicitly. A successful claim resets your priority to the bottom of the
    list (`cfg.draft.num_teams`) — see `backtest/season.py`'s replay for that
    same bottom-reset rule modeled forward across a whole season.

    `ros_blend` blends `gain` (pure rest-of-season, via the season board)
    with `_week_score`'s this-week-scale equivalent (the roster exactly as
    passed in, and the candidate's season points divided by
    `weeks_remaining` as its weekly-equivalent, mirroring
    `roster_source.season_board_rows`'s own rescaling) — `1.0` is pure ROS,
    `0.0` is pure this-week. `week` (the current NFL week) zeroes a
    candidate's this-week-scale contribution when their `bye_week` matches —
    otherwise a bye-week player's board-derived season points get divided
    into a phantom weekly number as if they were playing, which can rank
    them above a real, available streamer under a low `ros_blend`. The ROS
    side of the blend is untouched: a bye is a one-week absence, not a
    reason to devalue the rest of their season.

    IMPORTANT: `weeks_remaining` must be the FIXED season length (e.g. 17)
    when the roster it's being compared against was built via
    `roster_source.season_board_rows`'s fallback, not a shrinking
    "weeks remaining in the season" — the two must use the identical
    divisor or a candidate's board-fallback price silently drifts out of
    scale with a rostered player's (see `season_board_rows`'s own
    docstring). `webapi.py`/`week_report.py` both pass `weeks_in_season`
    here for exactly this reason, despite the parameter's name.

    `league_rosters` (from `scripts/import_league_rosters.py`) excludes
    every OTHER team's rostered players from the candidate pool — without
    it, this function has no idea the other 11 teams exist and will happily
    recommend adding a player who is already on someone else's roster.
    Missing/`None` is a no-op, same contract as every other optional
    research input in this codebase.

    `weekly`, when given, applies `_momentum_multiplier` (usage/momentum/
    divergence trend) to a candidate's THIS-WEEK point estimate only —
    never to `ros_gain`/`marginal_x`, which stay on the season board
    untouched. This is deliberate, not an oversight: `ros_blend`'s own
    comment exists precisely so "a one-week hot streak doesn't outrank a
    real weekly starter," and folding a trend signal into the ROS half
    would defeat the guard that comment describes. `None` (the default) is
    an exact no-op, same contract as every other optional research input
    here.

    `weekly_points` (`{board key: real this-week points}`, from
    `ffbot.projections` — see `report.load_everything`), when given and
    covering a candidate, REPLACES `bp.points / weeks_remaining` as that
    candidate's this-week estimate — a real live weekly number instead of
    the frozen preseason board rescaled down. A candidate this map doesn't
    cover (a name a live source hasn't picked up yet) falls back to the old
    board-rescaled estimate for that one candidate only, same partial-
    coverage philosophy as `weekly`/`league_rosters`. `None` (the default)
    is an exact no-op. Still applies the bye-zeroing and momentum-multiplier
    logic on top, same as the board-rescaled path. NOTE: `ros_gain` is
    UNTOUCHED by this — it stays fully board-derived via `_season_score`
    regardless (see that function's own docstring); only the this-week half
    of the blend is real here. A real rest-of-season replacement for
    `ros_gain` is a deeper, separate change (`_season_score` rebuilds every
    player from `pool.by_key`, roster included, with no override hook
    today) — deliberately not attempted in this pass.

    `cfg.season.waiver_value_mode` picks between two entirely different
    ranking strategies (B7, see that field's own docstring):

    - `"marginal"` (levels 2-4) — everything described above: replacement
      subtraction, `hold_margin`-based drop pairing, `ros_blend`, the
      `gain <= 0` filter.
    - `"points"` (level 1 only) — the deliberately naive baseline. `gain`
      is just this week's raw projected points for the candidate (live
      `weekly_points` where covered, else `bp.points` prorated over
      `weeks_remaining`, bye-zeroed exactly like the marginal path); no
      replacement subtraction, no `ros_blend`, no `gain <= 0` filter (every
      positive-or-zero candidate is ranked, not just ones that beat a
      VOR-derived bar). The paired drop is the droppable roster player with
      the LOWEST `projected_points`, not the worst `hold_margin` — the
      naive mode has no concept of "what a bench spot is worth as a
      streamer," only "who's scoring the fewest points right now." Its
      cost is always 0.0 — the naive mode doesn't do cost/benefit
      accounting, only ranking. `policy.can_drop`'s safety guardrails still
      apply in both modes; those are facts about the transaction, not
      strategy.

    Returns `(candidates, unmatched_roster_names)` — the second is anyone on
    the roster with no season-board entry, so the caller can warn rather
    than silently value them at zero.
    """
    from .draft import _replacement_board_player, _season_score

    naive = cfg.season.waiver_value_mode == "points"
    limit = limit if limit is not None else cfg.season.recommend_count
    roster_keys, missing = roster_board_keys(roster, pool)
    space = roster_space(roster, roster_positions)

    rostered_names = {normalize_name(p.name) for p in roster}
    if league_rosters is not None:
        rostered_names = rostered_names | league_rosters.rostered_names()
    unrostered = [bp for bp in pool.players if normalize_name(bp.name) not in rostered_names]
    pool_size = max(1, cfg.season.waiver_pool_size)
    available = unrostered[:pool_size]
    if trace is not None:
        # Recorded BEFORE the stream backfill below, so `cutoff_*` describes
        # the VOR cut itself rather than the cut plus its one mitigation.
        trace.pool_size = pool_size
        trace.unrostered_total = len(unrostered)
        trace.truncated = max(0, len(unrostered) - len(available))
        if available and trace.truncated:
            trace.cutoff_name = available[-1].name
            trace.cutoff_vor = available[-1].vor

    # `available` is truncated to the board's top-`waiver_pool_size` by VOR
    # (below), which can starve a whole streaming position (K/DEF routinely
    # sit at the bottom of every VOR ranking) out of the scan entirely even
    # though those are exactly the positions the weekly manager is supposed
    # to actively rotate. Guarantee representation for each configured
    # stream position -- appended after the VOR-ranked slice, so a run where
    # nothing was actually missing stays bit-identical to before this fix.
    stream_positions = {p.upper() for p in cfg.season.stream_positions}
    if stream_positions:
        have_positions = {bp.position for bp in available}
        missing_positions = stream_positions - have_positions
        if missing_positions:
            seen_keys = {bp.key for bp in available}
            extra_limit = max(1, cfg.season.recommend_count)
            for pos in missing_positions:
                added = 0
                for bp in unrostered:
                    if bp.position != pos or bp.key in seen_keys:
                        continue
                    available.append(bp)
                    seen_keys.add(bp.key)
                    added += 1
                    if added >= extra_limit:
                        break

    if trace is not None:
        trace.stream_backfilled = max(0, len(available) - min(len(unrostered), pool_size))
        trace.scanned = len(available)

    base_score = _season_score(pool, roster_keys, None, cfg)
    week_base = _week_score(roster, None, roster_positions, cfg, week)
    # The unit every priority cost below is denominated in. Same number
    # `gameplan.build_gameplan` computes for its own rows, so a claim priced
    # here and one priced there cannot disagree.
    scale = decision_scale(roster)
    from . import policy  # local import: avoids a cycle at module load time

    # Rows refused by `policy.can_claim` for being inside the noise floor.
    # Surfaced as alerts rather than silently dropped -- "nothing worth
    # recommending" and "nothing priced" must not look the same.
    noise_floored: list[str] = []

    # One shared "best available drop" — see point 2 above for why a single
    # ranking is correct here rather than a per-candidate search. Naive
    # mode ranks by raw projected points instead of hold_margin — see the
    # docstring's waiver_value_mode section.
    key_to_player = {
        f"{normalize_name(p.name)}:{_primary_position(p)}": p for p in roster
    }
    droppable_keys = ranked_droppable(roster, roster_keys, pool, cfg, naive)
    best_drop_key = droppable_keys[0] if droppable_keys else None
    best_drop_cost = (
        0.0 if naive
        else (max(0.0, drop_cost(best_drop_key, roster_keys, pool, cfg)) if best_drop_key else 0.0)
    )

    # The drop side of a SPECULATIVE row ignores game locks -- see
    # `ranked_droppable(ignore_game_locks=...)`. A speculative row is not
    # executable anyway, so the question it asks is "who is worst on this
    # roster", not "who may I drop this second"; mid-slate the two answers
    # diverge completely. Identical to `droppable_keys` whenever nothing is
    # locked, which is every run outside a live window.
    spec_droppable_keys = (
        droppable_keys if not any(p.game_locked for p in roster)
        else ranked_droppable(roster, roster_keys, pool, cfg, naive, ignore_game_locks=True)
    )
    spec_best_drop_key = spec_droppable_keys[0] if spec_droppable_keys else None

    num_teams = max(1, cfg.draft.num_teams)
    priority = my_priority if my_priority is not None else num_teams  # unknown -> assume no urgency

    denial_active = (
        league_rosters is not None and league_rosters.teams and cfg.season.denial_weight != 0.0
    )
    if denial_active:
        from . import denial

    # The drop side of every speculative row, computed ONCE. `hold_margin`
    # runs the optimizer, so doing this per discarded candidate would make a
    # pure diagnostic the most expensive thing in the scan -- and it would
    # be the same answer every time, since `best_drop_key` is one shared
    # ordering (see point 2 in the docstring).
    def _drop_context(key):
        """The drop side of a speculative row, as `SpeculativeCandidate`
        fields."""
        if key is None or key not in key_to_player:
            return {}
        _dp = key_to_player[key]
        _dbp = pool.by_key.get(key)
        return {
            "drop_name": _dp.name,
            "drop_team": _dp.team,
            "drop_position": _primary_position(_dp),
            "drop_week_proj": _dp.projected_points or 0.0,
            "drop_ros_proj_per_week": (_dbp.points / max(1, weeks_remaining)) if _dbp else 0.0,
            "drop_hold_margin": (
                # THIS key's margin. It read `best_drop_key` until
                # 2026-09-20, so an incumbent-priced row (`_incumbent_drop`)
                # reported the SHARED drop's margin against the incumbent's
                # name -- a number about a different player.
                0.0 if naive
                else hold_margin(key, roster_keys, pool, cfg, _dp.blocking)
            ),
            "drop_reason": (
                "lowest projected points on your roster" if naive
                else "worst hold value on your roster"
            ),
        }

    _spec_drop = _drop_context(spec_best_drop_key) if trace is not None else {}

    # A STREAMED position is the one place a cross-position pairing goes
    # wrong. In general there is nothing improper about an add at one
    # position costing a player at another -- a bench seat is a bench seat,
    # and dropping a back for a defense can be exactly right. But K and DEF
    # have a single starting slot and no bench value, so acquiring a SECOND
    # one buys nothing: the move you would really make is swapping the
    # kicker you already have. Pricing it against your worst bench player
    # instead produced "K Matt Gay -0.6 vs Tyjae Spears", which reads as
    # "drop a running back with upside for a second kicker" -- a bad trade
    # nobody would make (the manager's framing, 2026-09-16).
    #
    # So: the incumbent, WHEN HE CAN ACTUALLY BE DROPPED. If he is locked,
    # protected or already played, swapping him is not available and the
    # ordinary shared drop is the honest cost -- that is the real case where
    # carrying two kickers for a week makes sense. `droppable_keys` is the
    # same policy-filtered ranking every executable move uses, so this
    # cannot disagree with `policy.can_drop`.
    _stream_positions_spec = {p.upper() for p in cfg.season.stream_positions}
    _droppable_set = set(spec_droppable_keys)
    _incumbent_drop: dict[str, dict] = {}
    if trace is not None:
        for _pos in _stream_positions_spec:
            _inc = next(
                (
                    k for k, p in key_to_player.items()
                    if _primary_position(p) == _pos
                    and p.selected_position not in IR_SLOTS
                    and k in _droppable_set
                ),
                None,
            )
            if _inc is not None:
                _incumbent_drop[_pos] = _drop_context(_inc)

    def _speculative_row(bp, week_pts, on_bye, gain_value, filtered_by, avail):
        """A `SpeculativeCandidate` for a candidate this scan threw away.

        Every points field is per week on a named horizon. `gain` rides
        along only so the row can say WHICH bar it failed; it is the
        ros/week blend and must never be rendered as points.
        """
        ros_total = bp.points or 0.0
        ros_per_week = ros_total / max(1, weeks_remaining)
        drop_ctx = _incumbent_drop.get(bp.position.upper(), _spec_drop)
        drop_week = float(drop_ctx.get("drop_week_proj", 0.0) or 0.0)
        drop_ros = float(drop_ctx.get("drop_ros_proj_per_week", 0.0) or 0.0)
        # A streamed position always costs its incumbent, even with bench
        # room: an open seat does not let you start two kickers.
        streamed = bp.position.upper() in _incumbent_drop
        open_spot = space.open_spots > 0 and not streamed
        return SpeculativeCandidate(
            add_name=bp.name, position=bp.position, team=bp.team, board_key=bp.key,
            week_proj=week_pts, ros_proj_per_week=ros_per_week, ros_proj_total=ros_total,
            on_bye=on_bye,
            open_spot=open_spot,
            week_delta=week_pts - (0.0 if open_spot else drop_week),
            ros_delta_per_week=ros_per_week - (0.0 if open_spot else drop_ros),
            filtered_by=filtered_by, gain=gain_value,
            demand=(demand.signals_for(bp.name, bp.position) if demand is not None else ()),
            availability=avail,
            **({} if open_spot else drop_ctx),
        )

    repl_marginal: dict[str, float] = {}
    scored: list[tuple[float, WaiverCandidate]] = []
    for bp in available:
        candidate_week_pts, on_bye_this_week = candidate_week_points(
            bp, week, weekly, weekly_points, weeks_remaining, cfg.season,
        )
        avail = availability.status_for(bp.name, bp.team) if availability is not None else None
        if avail is not None and avail.game_started:
            candidate_week_pts = 0.0  # his game already kicked off: none of it can be yours

        ros_gain = 0.0
        week_gain = 0.0
        if naive:
            # No replacement subtraction, no ros_blend, no gain<=0 filter —
            # rank purely by this week's raw projected points. See the
            # docstring's waiver_value_mode section.
            gain = candidate_week_pts
        else:
            repl_points = pool.replacement.get(bp.position)
            if bp.position not in repl_marginal:
                if repl_points is None:
                    repl_marginal[bp.position] = 0.0
                else:
                    repl = _replacement_board_player(bp.position, repl_points)
                    repl_marginal[bp.position] = _season_score(pool, roster_keys, repl, cfg) - base_score

            marginal_x = _season_score(pool, roster_keys, bp, cfg) - base_score
            ros_gain = marginal_x - repl_marginal[bp.position]

            candidate_player = Player(
                player_id=-1, name=bp.name, eligible_positions=[bp.position],
                selected_position=BENCH, team=bp.team, bye_week=bp.bye_week,
                projected_points=candidate_week_pts,
            )
            week_gain = _week_score(roster, candidate_player, roster_positions, cfg, week) - week_base

            blend = effective_ros_blend(bp.position, cfg)
            gain = blend * ros_gain + (1.0 - blend) * week_gain
            if gain <= 0.0:
                # He is worse than your roster on the blended horizon, which
                # for a bench-quality add is the normal case, not a defect:
                # `week_gain` is exactly 0.0 for anyone who doesn't crack the
                # starting lineup, and `ros_gain` is strictly negative at any
                # position with a lineup hole. The bar stays; what changes
                # here is that it no longer happens in silence.
                if trace is not None:
                    trace.zero_gain += 1
                    # A player the league wants is ALWAYS retained, whatever
                    # his scan position: the sample cap is there to bound a
                    # diagnostic, and capping by VOR order would throw away
                    # exactly the row this trace exists to surface -- the
                    # rookie nobody's projection likes yet sits deep in the
                    # ordering by construction.
                    wanted = bool(demand is not None and demand.signals_for(bp.name, bp.position))
                    if wanted or len(trace.zero_gain_rows) < _ZERO_GAIN_SAMPLE:
                        trace.zero_gain_rows.append(
                            _speculative_row(
                                bp, candidate_week_pts, on_bye_this_week, gain, "gain<=0", avail,
                            )
                        )
                continue
            # C5: a bare sign test recommends +0.001 as readily as +50.
            # Points per week on either horizon; a no-op only at weight 0.0.
            floor_verdict = policy.can_claim(
                week_gain, ros_gain / max(1, weeks_remaining), bp.position, scale, cfg, pool.predictiveness,
            )
            if not floor_verdict.allowed:
                noise_floored.append(f"{bp.name}: {floor_verdict.reason}")
                if trace is not None:
                    trace.noise_floored.append(f"{bp.name}: {floor_verdict.reason}")
                    if space.open_spots > 0 or best_drop_key is not None:
                        trace.near_misses.append(NearMiss(
                            add_name=bp.name, position=bp.position, team=bp.team,
                            week_gain=week_gain, ros_gain_per_week=ros_gain / max(1, weeks_remaining),
                            floor=policy.noise_floor(bp.position, scale, cfg, pool.predictiveness),
                            drop_name=None if space.open_spots > 0 else key_to_player[best_drop_key].name,
                            availability=avail,
                        ))
                    wanted = bool(demand is not None and demand.signals_for(bp.name, bp.position))
                    if wanted:
                        trace.zero_gain_rows.append(
                            _speculative_row(
                                bp, candidate_week_pts, on_bye_this_week, gain,
                                "noise_floor", avail,
                            )
                        )
                continue

        if space.open_spots > 0:
            drop_name, drop_reason, this_drop_cost = None, "open roster spot — no drop needed", 0.0
        elif best_drop_key is not None:
            drop_name = key_to_player[best_drop_key].name
            drop_reason = "lowest projected points on your roster" if naive else "worst hold value on your roster"
            this_drop_cost = best_drop_cost
        else:
            drop_name, drop_reason, this_drop_cost = (
                None, "no droppable player found — roster is full of protected players", 0.0,
            )

        this_claim_cost, claim_note, kind = acquisition_verdict(
            avail, gain, priority, num_teams, cfg, scale=scale,
        )
        is_claim = kind == "claim"

        # Claim urgency: a rival threatening to grab this first is an
        # ordinary reason to move now, not a speculative one, so it folds
        # into net directly — unlike a pure denial hold (denial.py's
        # `denial_candidates`), which has no lineup value of its own and
        # stays a separately flagged recommendation. Exactly 0.0 whenever
        # `league_rosters`/`denial_weight` aren't set — see `denial_value`.
        urgency = 0.0
        if denial_active:
            urgency = denial.denial_value(bp, league_rosters, pool, roster_positions, cfg, alternatives=alternatives)

        reason = (
            f"+{gain:.1f} projected points this week" if naive
            else f"+{gain:.1f} season pts over your current lineup"
        )
        if on_bye_this_week:
            reason += " (on bye this week)"
        if urgency > 0:
            label = "add-now urgency" if kind == "add" and avail is not None else "claim urgency"
            reason += f" (+{urgency:.1f} {label} — a rival needs him too)"

        net = gain - this_drop_cost - this_claim_cost + urgency
        scored.append((
            net,
            WaiverCandidate(
                add_name=bp.name, position=bp.position, value=gain, net=net,
                drop_name=drop_name, drop_reason=drop_reason,
                claim_note=claim_note, reason=reason,
                ros_gain=ros_gain, week_gain=week_gain, paired_drop_cost=this_drop_cost,
                claim_cost=this_claim_cost, urgency=urgency, on_bye=on_bye_this_week,
                is_claim=is_claim, kind=kind, availability=avail,
            ),
        ))

    if trace is not None:
        trace.priced = len(scored)

    scored.sort(key=lambda t: -t[0])
    return [c for _, c in scored[:limit]], missing + noise_floored


# --- The speculative surface, and the trace that feeds it ------------------


@dataclass(frozen=True)
class SpeculativeCandidate:
    """An unrostered player who is worse than your worst rostered player, and
    is here anyway because the league is moving on him.

    NOT a recommendation, and structurally incapable of becoming one. Note
    what this dataclass does NOT carry: no `net`, no `value`, no
    `claim_cost`, no `urgency`, no `is_claim`. The absence IS the invariant.
    A row here is never appended to `adds`/`claims`, never enters
    `post_roster`, never consumes an open spot or a droppable key, and never
    counts against `recommend_count` -- `tests/test_gameplan.py::
    TestSpeculativeRowsNeverExecute` proves each.

    Why it cannot simply be an `AddDropRec` with a low `net`: `net` means
    "points this move adds to your lineup," and this row's entire premise is
    that that number is NEGATIVE. Seating it among the adds would force
    either its real negative `net` (deleted by three existing bars in
    `gameplan`) or a synthesised positive one manufactured from demand --
    which would fold a descriptive signal into a valuation and make the
    number mean something different from every other row's number. That is
    exactly the failure "No displayed recommendation number is the ros/week
    blend" names. So it gets its own section instead, following `ir_stash`.

    Every points field is POINTS PER WEEK on a named horizon, never the
    ros/week blend. `gain` is the one exception and is labelled as the rank
    key it is; it is carried only so the row can say what bar it failed.

    `week_delta`/`ros_delta_per_week` are precomputed and normally NEGATIVE
    -- he is worse than the man he would cost. Showing that negative number
    plainly is the honesty of the row: the section's claim is "the league
    disagrees with the math," not "the math likes him."
    """

    add_name: str
    position: str
    team: str = ""
    board_key: str = ""

    # His own numbers.
    week_proj: float = 0.0
    ros_proj_per_week: float = 0.0
    ros_proj_total: float = 0.0  # carried AND labelled, for parity with PlayerMetrics.ros_proj
    on_bye: bool = False

    # What he would cost: the worst droppable player, by the same
    # `ranked_droppable` ordering every real add uses. READ, never consumed.
    drop_name: str = ""
    drop_team: str = ""
    drop_position: str = ""
    drop_week_proj: float = 0.0
    drop_ros_proj_per_week: float = 0.0
    drop_hold_margin: float = 0.0
    drop_reason: str = ""
    open_spot: bool = False

    # The gap, precomputed so no consumer has to subtract.
    week_delta: float = 0.0
    ros_delta_per_week: float = 0.0

    # Which bar he failed, and the rank key he failed it with.
    filtered_by: str = ""  # "gain<=0" | "noise_floor" | "pool_truncation"
    gain: float = 0.0      # the ros/week blend -- rendered as "rank key", never as points

    # Why he is on the page at all (ffbot.demand). Empty means he is here
    # only because a caller asked for the trace, not because anyone wants him.
    demand: tuple = ()

    availability: "PlayerAvailability | None" = None


@dataclass(frozen=True)
class NearMiss:
    """A player you could add right now whose gain is real but inside the
    noise floor (`policy.can_claim`). MONITOR material: the manager's call on
    2026-09-25 was that this is exactly what that section should show -- a
    kicker worth +0.7/wk against yours is a near miss, not nothing.

    DESCRIPTIVE ONLY. Recorded at the point the floor refuses him, so it
    cannot change a single executable move. Both gains are points per week.
    `drop_name` is None for an open roster spot.
    """

    add_name: str
    position: str
    team: str = ""
    week_gain: float = 0.0
    ros_gain_per_week: float = 0.0
    floor: float = 0.0
    drop_name: str | None = None
    availability: "PlayerAvailability | None" = None


@dataclass
class ScanTrace:
    """What the waiver scan actually looked at, and what it threw away.

    `waiver_candidates` has always had two silent exits -- the
    `waiver_pool_size` truncation and the `gain <= 0.0` filter -- while the
    noise floor four lines below the latter carefully records its own
    refusals under the rule that "nothing worth recommending" and "nothing
    priced" must not look the same. This closes that gap: after a scan,
    every unrostered player is accounted for, and `scanned` equals
    `priced + zero_gain + len(noise_floored)` exactly.

    Purely a record. `waiver_candidates` takes it as an optional
    out-parameter (the `gameplan._stream_swap_rows(floor_notes=...)` pattern
    already in this repo), `None` is bit-identical to not having it, and
    `tests/test_gameplan.py::TestScanTraceIsDescriptiveOnly` pins that
    filling it changes no recommendation.

    `zero_gain_rows` holds `SpeculativeCandidate`s -- the same shape the
    speculative section renders -- so the trace and the surface are one
    computation with two consumers and can never disagree about a player.
    """

    # Pool geometry: what the scan could see before it looked at anything.
    pool_size: int = 0          # cfg.season.waiver_pool_size
    unrostered_total: int = 0
    scanned: int = 0
    truncated: int = 0
    cutoff_name: str = ""       # last player inside the VOR slice
    cutoff_vor: float | None = None
    stream_backfilled: int = 0

    # Disposition of everyone actually scanned.
    priced: int = 0
    zero_gain: int = 0
    noise_floored: list[str] = field(default_factory=list)
    zero_gain_rows: list[SpeculativeCandidate] = field(default_factory=list)
    # The noise-floored players as typed rows -- see `NearMiss`.
    near_misses: list[NearMiss] = field(default_factory=list)


def speculative_candidates(
    trace: ScanTrace | None,
    demand: WaiverDemand | None,
    cfg: Config,
    exclude_names: set[str] | None = None,
    limit: int | None = None,
) -> list[SpeculativeCandidate]:
    """The rows worth SAYING, out of everything the scan threw away.

    Deliberately not "every filtered candidate": that list is a hundred-odd
    players a week and would be noise, which is why the count alone goes in
    `plan.notes` and only this handful gets a section. The selection rule is
    the whole point of the feature — a row earns its place by EVIDENCE that
    other managers want him, never by being the least-bad thing the math
    rejected. With no demand signal at all, this returns `[]`, and the
    section correctly disappears.

    `exclude_names` is the names already carried by a real recommendation,
    so a player the plan is actually telling you to claim never also appears
    here as a curiosity — the same `existing_names` guard `ffbot.denial`
    applies to its own rows.

    Ordering: demand strength first (see `demand.WaiverDemand.strength` for
    why a league-specific signal outranks a global one), then the least
    negative `week_delta`. Nothing here is in points and nothing here is
    comparable to an `AddDropRec.net` — a speculative row and a real add are
    different kinds of bet, and pretending one number orders both is the
    mistake this section exists to avoid.
    """
    if trace is None or demand is None:
        return []
    cap = cfg.season.speculative_row_limit if limit is None else limit
    if cap <= 0:
        return []
    skip = {normalize_name(n) for n in (exclude_names or set())}
    rows = [
        c for c in trace.zero_gain_rows
        if c.demand and normalize_name(c.add_name) not in skip
        and not _already_played(c) and _is_below_your_worst(c)
    ]
    rows.sort(
        key=lambda c: (
            -demand.strength(c.add_name, c.position),
            -c.ros_delta_per_week,
            c.add_name,
        )
    )
    # ONE ROW PER POSITION, the same rule `gameplan.fold_backups` applies to
    # executable moves. A streamed position always has several near-identical
    # candidates on the wire, so without this the section fills with three
    # defenses every week and crowds out the one genuinely novel player --
    # the 2026-09-15 "four defenses for one drop" pathology wearing a
    # different hat. The runners-up are still in the report's own rows.
    best_per_position: dict[str, SpeculativeCandidate] = {}
    for c in rows:
        best_per_position.setdefault(c.position.upper(), c)
    return list(best_per_position.values())[:cap]


def _already_played(c: SpeculativeCandidate) -> bool:
    """Whether this week's number for him is an artifact of the clock.

    Once his game kicks off, `waiver_candidates` zeroes his this-week
    points -- correctly, since none of them can be yours -- and
    `week_delta` degenerates to `-drop_week_proj`: a number entirely about
    the INCUMBENT. On 2026-09-20 at 16:05 a defense and a backup receiver
    were pushed reading the identical "-9.1", because neither number was
    about either of them.

    It also defeats `_is_below_your_worst`, whose `week_delta < 0.0` clause
    is then true by construction -- so a backup at a filled position, the
    exact case that gate exists to exclude, walks through it at 1:01pm on
    Sunday having been correctly excluded at 12:59.

    MONITOR means "came close to a bar this week and could clear it next
    week". A player you can no longer collect a single point from this week
    did not come close to anything; he is next week's row, and he will be
    one again on Tuesday.
    """
    return c.availability is not None and c.availability.game_started


def _is_below_your_worst(c: SpeculativeCandidate) -> bool:
    """Whether the row means what the section's header says it means.

    `gain <= 0` catches two different things, and only one of them belongs
    here. A genuine hot unknown is worse than the man he would cost on every
    horizon and is wanted anyway -- that is the whole premise. But a BACKUP
    at a position you have already filled also scores `gain <= 0`, because a
    second quarterback adds nothing to a lineup that seats one, and he can
    be far better than your worst bench player in the abstract.

    Both are correctly filtered out of the recommendations. Only the first
    is worth a row. Listing the second under "below your worst rostered
    player" would make the header a lie and bury the case the section exists
    for under whichever backup QB the wire happened to like this week --
    which is exactly what the first live run of this feature did.

    An open roster spot is the one exemption: there is no drop to be below,
    so the comparison the rule is about does not exist.
    """
    return c.open_spot or c.week_delta < 0.0 or c.ros_delta_per_week < 0.0


# --- IR stash --------------------------------------------------------------


@dataclass(frozen=True)
class IrStashCandidate:
    add_name: str
    position: str
    value: float  # season value; no drop pairing -- an open IR slot costs nothing
    reason: str


def ir_stash_candidates(
    roster: Sequence[Player],
    pool: Board,
    roster_positions: dict[str, int],
    weekly: WeeklyIntel,
    cfg: Config,
    league_rosters: LeagueRosters | None = None,
    limit: int | None = None,
) -> list[IrStashCandidate]:
    """Free agents researched as IR-eligible who could be added straight to
    IR at zero bench cost — this league allows adding injured players from
    waivers directly to an IR slot, so a stash costs nothing on the active
    roster as long as one is open.

    Necessarily as complete as `weekly/week-NN.yml`'s own research, not a
    scan of the whole free-agent pool — there is no offline source for
    "every free agent's current injury status," only whichever names
    `/gameday` happened to research that week. A name researched but not
    yet on the board (a mismatch) is simply absent here, same failure mode
    `unmatched_player_warnings` already covers for the roster.
    """
    ir_capacity = ir_slots(roster_positions)
    parked = sum(1 for p in roster if p.selected_position in IR_SLOTS)
    if parked >= ir_capacity:
        return []

    limit = limit if limit is not None else cfg.season.recommend_count
    rostered_names = {normalize_name(p.name) for p in roster}
    if league_rosters is not None:
        rostered_names = rostered_names | league_rosters.rostered_names()
    by_name: dict[str, list[BoardPlayer]] = {}
    for bp in pool.players:
        by_name.setdefault(normalize_name(bp.name), []).append(bp)

    out: list[IrStashCandidate] = []
    for name_key, entry in weekly.players.items():
        if not cfg.ir_rules.allows_code(entry.status) or name_key in rostered_names:
            continue
        matches = by_name.get(name_key)
        if not matches:
            continue
        bp = matches[0]
        out.append(IrStashCandidate(
            add_name=bp.name, position=bp.position, value=bp.points,
            reason=f"IR-eligible ({entry.status}) — zero bench cost, open IR slot available",
        ))

    out.sort(key=lambda c: -c.value)
    return out[:limit]
