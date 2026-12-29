"""Runtime configuration, loaded from config.yml with safe defaults.

Everything the agent uses to make a judgment call lives here rather than in
code, so tuning its behaviour mid-season never means editing logic.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

from .models import BENCH, IR_SLOTS


class ConfigError(ValueError):
    """config.yml (or league.yml) exists but could not be understood."""


def _construct(dataclass_cls, block: str, kwargs: dict[str, Any]):
    """`dataclass_cls(**kwargs)`, turning an unknown-keyword `TypeError` into
    a `ConfigError` that names the valid keys.

    The dataclass constructor's own `TypeError` only ever says "unexpected
    keyword argument 'x'" — it never says what else was available, which is
    the one piece of information actually useful when you mistype a key in
    config.yml.
    """
    try:
        return dataclass_cls(**kwargs)
    except TypeError as exc:
        valid = ", ".join(f.name for f in fields(dataclass_cls))
        raise ConfigError(f"{block}: {exc}. Valid keys: {valid}") from exc


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Merge `overlay` onto `base`, recursing into nested dicts so a partial
    override (e.g. just `draft: {num_teams: 10}`) doesn't blank out
    everything else under that block. Non-dict values (including lists) are
    replaced wholesale, matching ordinary YAML-merge expectations."""
    result = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _coerce_block(raw: dict[str, Any], block: str, renames: dict[str, str]) -> dict[str, Any]:
    """Apply `{old_key: new_key}` renames to one config block's raw dict.

    Every config block goes through this, so a future rename is one table
    entry rather than a bespoke migration. Rules, in order:

    - old key present, new absent: use the old value under the new name and
      warn, naming both the new key and why it changed.
    - both present: `ConfigError` — never silently pick one over the other.
    - a key that is neither a current field name nor a known old name is left
      alone; the dataclass constructor's `TypeError` on an unrecognized
      keyword is the final backstop, this function only exists to make the
      *known* renames painless.
    """
    raw = dict(raw)
    for old, new in renames.items():
        if old in raw and new in raw:
            raise ConfigError(
                f"{block}: both '{old}' and '{new}' are set — "
                f"'{old}' was renamed to '{new}'; remove one"
            )
        if old in raw:
            warnings.warn(
                f"{block}: '{old}' has been renamed '{new}' — "
                f"update config.yml (old key still honored for now)",
                DeprecationWarning,
                stacklevel=3,
            )
            raw[new] = raw.pop(old)
    return raw


@dataclass
class ProjectionConfig:
    """How a player's expected output for the week is estimated.

    Not the league's scoring rules — those live in `LeagueScoring` /
    `league.yml`. This block only covers how a *missing* projection gets
    estimated and how injury status discounts one that exists.
    """

    # Yahoo exposes weekly projections inconsistently. When absent we fall
    # back to a blend of season average and recent form; this is the weight
    # on recent form. Dead on every production path today (`recent_points` /
    # `season_avg_points` are never populated outside tests — see
    # `lineup._fallback_points`), kept for the day a live route genuinely
    # produces no projection.
    recency_weight: float = 0.6

    # How many recent weeks count as "recent form".
    recency_window: int = 3

    # Questionable players start, but at a discount, so a healthy player of
    # near-equal projection is preferred.
    questionable_multiplier: float = 0.85

    # Treat Doubtful as Out. Turning this off makes D a discount rather than a
    # hard bench.
    doubtful_is_out: bool = True


# Old name kept as an alias so `from .config import ScoringConfig` still
# works during the migration window; new code should use ProjectionConfig.
ScoringConfig = ProjectionConfig


@dataclass
class ProjectionSourceConfig:
    """WHERE this week's raw projection numbers come from — a different
    question from `ProjectionConfig` above, which is about estimating a
    projection that's already missing. This block picks the source in the
    first place.

    `"board"` (the default) is today's exact behavior, unchanged: the frozen
    preseason board divided down to a per-week rate
    (`roster_source.season_board_rows`) — an exact no-op until this is
    switched on, same convention as every other optional input in this
    codebase. `"sleeper"` fetches real, current weekly projections (and a
    genuine rest-of-season total — see `ffbot/projections/__init__.py`) from
    api.sleeper.app, free and unauthenticated. `"csv"` is the pre-existing
    `--proj`/hand-fed-FantasyPros-export route (`week_report.py`'s
    `--proj` flag), left as-is.
    """

    source: str = "board"  # "board" | "sleeper" | "csv"

    # How long a fetched week's cache file is trusted before being
    # refetched — projections move as practice reports/injury news land, so
    # unlike `ffbot/history/fetch.py`'s immutable-source cache this must
    # expire. Only read for `source: sleeper`; see `ffbot/projections/cache.py`.
    cache_ttl_minutes: float = 180.0

    # Where fetched projection files are cached. Empty string = the
    # package's own default (`ffbot/projections/cache.py`'s
    # `DEFAULT_CACHE_DIR`).
    cache_dir: str = ""


@dataclass
class RosterSourceConfig:
    """WHERE the in-season roster's NAMES come from — a different question
    from `ProjectionSourceConfig` above, which only covers this WEEK's
    numbers for names already on the roster. This block picks the identity
    list in the first place.

    `"file"` (the default) is today's exact behavior, unchanged: `roster.yml`'s
    `players:` list. `"sleeper"` fetches your live Sleeper roster
    (`sleeper.league_id`/`roster_id`) instead — real names, live team,
    and live injury status, all in one call. `roster.yml` stays relevant
    even under `"sleeper"`: it's read as an optional per-player FLAG overlay
    (`undroppable`/`keeper_round`/`note`/`blocking` — human judgment Sleeper
    cannot supply), matched onto the live roster by name, never as identity.
    A failed live fetch always falls back to `"file"` for that run, with the
    reason surfaced as an alert — never a crash, same contract
    `ProjectionSourceConfig`'s `"sleeper"` already uses.
    """

    source: str = "file"  # "file" | "sleeper"

    # How long a fetched roster is trusted before being refetched.
    cache_ttl_minutes: float = 30.0


@dataclass
class SeasonStatsSourceConfig:
    """WHERE each player's ACTUAL points-so-far come from — the realized
    counterpart to `ProjectionSourceConfig`'s forward-looking numbers.

    `"off"` (the default) fetches nothing. `"sleeper"` sums Sleeper's own
    per-week realized stats for the completed weeks of this season, scored
    under `league.yml`'s rules exactly the way projections are (see
    `ffbot.projections.season_to_date_rows`).

    DESCRIPTIVE ONLY, and deliberately not part of the spice ladder. What
    this fetches is shown on recommendations and written into the weekly
    recommendation log; it never enters a valuation, a ranking, or the
    optimizer. Two reasons, both load-bearing: a realized-outcome number
    feeding the ranking would be a scoring change no backtest in
    docs/dev/BACKTEST.md has graded, and it would double-count, since a live
    rest-of-season board is built from projections that already price in
    what a player has done so far.

    Undocumented endpoint, so a failed fetch degrades to "no data this run"
    with the reason surfaced as an alert — never a crash, the same contract
    every other live source here uses.
    """

    source: str = "off"  # "off" | "sleeper"

    # Applies only to the most recent (possibly still-in-progress) week.
    # Earlier weeks are settled and are trusted from cache indefinitely.
    cache_ttl_minutes: float = 60.0


@dataclass
class StandingsSourceConfig:
    """WHERE `league.yml`'s `teams:`/`my_team`/`my_opponent`/`week` standings
    block comes from — the same "source" pattern as `RosterSourceConfig`,
    applied to `denial.py`'s data requirement instead of roster identity.
    Denial (`season.denial_weight`/`denial_opponent_boost`/`denial_seed_window`)
    and `matchup_variance_weight` are all exact no-ops without a populated
    standings block, regardless of their own weight — this is the switch
    that actually feeds them.

    `"file"` (the default) is today's exact behavior: whatever is hand-typed
    into `league.yml`, unchanged. `"sleeper"` derives standings from
    Sleeper's own rosters/users/matchups endpoints (see
    `ffbot.sleeper_standings`) and merges them UNDER whatever `league.yml`
    already states — a hand-curated `teams:` entry (e.g. a corrected seed)
    always wins, the same precedence `weekly/week-NN.yml` has over live
    projections. A failed fetch degrades to `"file"` behavior with a
    surfaced alert, never a crash — same contract as every other live seam.
    """

    source: str = "file"  # "file" | "sleeper"
    cache_ttl_minutes: float = 30.0


@dataclass
class LeagueRostersSourceConfig:
    """WHERE the OTHER 11 teams' rosters come from — the free-agent-pool
    exclusion set `week.waiver_candidates`/`rank_streamers` need so a
    recommendation never suggests adding a player someone else already
    owns. Same "source" pattern as `RosterSourceConfig`/`StandingsSourceConfig`.

    `"file"` (the default) is today's exact behavior: whatever
    `league_rosters.yml` holds, a snapshot `scripts/import_league_rosters.py`
    writes on demand — it goes stale the moment a waiver claim processes
    unless something re-runs that script. `"sleeper"` fetches every
    roster fresh on every `report.load_everything` call
    (`ffbot.league_rosters.fetch_league_rosters`, an exact `player_id` join
    via `client.rosters()`/`client.league_users()` — no fuzzy matching, no
    staleness possible) — needs only `sleeper.league_id`, same as
    `roster_source: sleeper`. A failed fetch falls back to the YAML file
    with a surfaced alert, never a crash, same contract as every other live
    seam here.
    """

    source: str = "file"  # "file" | "sleeper"
    cache_ttl_minutes: float = 30.0


@dataclass
class WaiverStatusSourceConfig:
    """Whether each unrostered player is a FREE AGENT (add now, no priority
    spent) or ON WAIVERS (needs a claim) -- see `ffbot.availability`.
    `"sleeper"` derives it every run from the league's settings and
    transaction log plus the kickoffs of this week and last: a player is on
    waivers from his kickoff until the league's next weekly run, a dropped
    player until his clear date, everyone else is a free agent.

    `"off"` (the default) knows nothing, so every add is priced as a waiver
    claim -- the engine's behavior before this existed, and wrong on most
    days of the week. A failed fetch degrades to that same state with a
    surfaced alert, never a crash.

    `game_lock_hours`: how long after kickoff a game counts as still in
    progress -- how long a ROSTERED player stays locked (Sleeper won't move
    him) and a game shows as LIVE.

    `weekly_run_time_et`: when the weekly waiver run processes on the
    league's `waiver_day_of_week`, as HH:MM US/Eastern. Sleeper's usual run
    is about 12:05am Pacific; it is learned from the transaction log once a
    claim has processed on that weekday, so this only matters before then.
    """

    source: str = "off"  # "off" | "sleeper"
    game_lock_hours: float = 3.5
    cache_ttl_minutes: float = 15.0
    weekly_run_time_et: str = "03:05"


@dataclass
class WaiverDemandSourceConfig:
    """What OTHER managers are doing about an unrostered player -- see
    `ffbot.demand`. DESCRIPTIVE ONLY: it reaches the speculative section and
    `PlayerMetrics.demand` and nothing else. No `net`, `value`, `gain`,
    `urgency` or `denial_value` reads it, and
    `tests/test_gameplan.py::TestWaiverDemandIsDescriptiveOnly` proves that
    structurally rather than by inspection.

    `"off"` (the default) makes no request at all rather than fetching and
    discarding -- the same "don't even ask" rule the opponent-correlation
    and Kalshi fetches follow. Each of the three sources degrades
    independently with its own alert: a failed `trending` fetch must not
    cost the ownership delta.

    THE TIMING SPLIT matters more here than the dials do. Only trending and
    the ownership delta are available before the weekly waiver run; a
    rival's claim does not exist in Sleeper's log until the run has
    processed it, which makes it a Wednesday retrospective rather than a
    Tuesday input. Consumers read `DemandSignal.is_retrospective` for this,
    never the source name.

    `trending_lookback_hours`: the window for Sleeper's global add feed. 48
    covers "since Sunday's games" for a Tuesday check. There is no evidence
    for 48 over 24 or 72 -- nothing has graded any of them, and nothing can
    grade them backwards, since the endpoint keeps no archive.
    """

    source: str = "off"  # "off" | "sleeper"
    cache_ttl_minutes: float = 60.0
    trending_lookback_hours: int = 48
    trending_limit: int = 200
    ownership_min_delta_pct: float = 1.0


@dataclass
class FormSourceConfig:
    """The live wire for the five FORM dials -- `usage_weight`,
    `momentum_weight`, `divergence_weight`, `volatility_weight` and
    `upside_lean_weight` (see `ffbot/live/form.py`).

    All five are classed **Validated** in docs/dev/SPICE.md as part of the
    level-3 bundle that cleared train and test, and all five were
    structurally INERT in production until this existed: the only thing that
    ever wrote the researched fields they read was a hand-written
    `weekly/week-NN.yml` entry, and the research command never asked for
    them. `"sleeper"` computes them every run from the league's own realized
    weekly stats; `"off"` restores the old behaviour, which is that the five
    weights are set and do nothing.

    Research still WINS where a human wrote a value -- the merge is
    field-level, same rule `_merge_kalshi_scores` follows.

    `min_games`/`recent_games` are the shipped 3/3 the backtest measured.
    Three completed games are required before any signal exists, so these
    dials are silent through week 3 of a season and speak from week 4. That
    is by design, and the coverage alert says so rather than leaving it to
    be rediscovered.
    """

    source: str = "off"  # "off" | "sleeper"
    cache_ttl_minutes: float = 360.0
    min_games: int = 3
    recent_games: int = 3


@dataclass
class GameConditionsConfig:
    """Auto-fetched weather + market game conditions, merged UNDER whatever
    `weekly/week-NN.yml` already states by hand — see `ffbot.live.conditions`.
    Exists so an unattended scheduled run (no human running `/gameday`) still
    gets real wind/precip/team-total numbers instead of silently sitting at
    a no-op 1.0x multiplier on `season.weather_weight`/`vegas_weight`.

    `weather_source`/`odds_source` are independent switches, not one toggle —
    weather (Open-Meteo) and odds (Kalshi game totals/spread) are unrelated
    failure domains with unrelated providers, mirroring how B4/B5 already
    treat weather and Vegas as two separate dials on the information axis.
    A fetch failure on either degrades to "no data this run" with a
    surfaced alert, never a crash. A researched field wins over a fetched
    one EXCEPT weather, where the live forecast wins and research only fills
    a gap (see `ffbot.live.conditions.merge_conditions`).
    """

    weather_source: str = "off"  # "off" | "open_meteo"
    odds_source: str = "off"  # "off" | "kalshi"
    cache_dir: str = ""
    cache_ttl_minutes: float = 180.0

    # Series tickers Kalshi is allowed to be read from for game-level odds
    # (full-game total/spread). An ALLOWLIST, not a hardcoded set inside the
    # client — Kalshi keeps self-certifying new series (see
    # `ffbot/markets/kalshi.py`'s own scoping notes) and today's tickers are
    # not guaranteed to be tomorrow's.
    kalshi_odds_series: list[str] = field(
        default_factory=lambda: ["KXNFLTOTAL", "KXNFLSPREAD"]
    )


@dataclass
class SleeperConfig:
    """Sleeper league identity and cache behavior — the unauthenticated
    replacement for the old top-level `league_id`/`team_key`, which named a
    Yahoo league/team and needed OAuth to resolve at all. Sleeper's
    `league_id` is a public, sufficient key on its own; `username` is only
    needed once, by `scripts/whoami.py`'s discovery flow (or
    `import_league_rosters.py`'s auto-import route), to look it up in the
    first place.
    """

    # The Sleeper league id (a long numeric string). Discover it with
    # `scripts/whoami.py --username <you>`, or copy it from the league's
    # Sleeper URL (`sleeper.com/leagues/<league_id>/...`).
    league_id: str = ""

    # Your Sleeper username. Only needed for discovery (`whoami.py`) and the
    # rival-roster auto-import — day-to-day runs use `league_id`/`roster_id`
    # directly and never look this up.
    username: str = ""

    # Your roster's id within the league — a small int (e.g. 4), what every
    # Sleeper endpoint uses to mean "my team". `scripts/whoami.py` prints
    # this. Leave unset (`None`) to have it resolved from `username` each
    # run instead — one extra lookup, cached like everything else here.
    roster_id: int | None = None

    # Where fetched Sleeper responses are cached. Empty string = the
    # package's own default (`ffbot/sleeper/cache.py`'s `DEFAULT_CACHE_DIR`).
    cache_dir: str = ""

    # How long a fetched roster list is trusted before being refetched — the
    # one Sleeper endpoint most likely to move mid-week (waivers, trades).
    # Other endpoints use fixed, less-volatile defaults baked directly into
    # `ffbot/sleeper/client.py`, since they change on a much slower clock.
    roster_cache_ttl_minutes: float = 30.0


@dataclass
class IrRulesConfig:
    """Who this league lets into an IR slot -- Sleeper's per-league
    `settings.reserve_allow_*` flags. A player tagged IR is always eligible;
    every other status is eligible only when its flag is on. The Sleeper
    defaults are all off, which means IR status alone.

    `"sleeper"` reads the flags live every run (and the IR slot count with
    them); `"config"` (the code default) uses the flags written here. A
    failed fetch falls back to these with a surfaced alert.

    Eligibility is decided from Sleeper's OWN status word, before
    `ffbot.sleeper.models` maps it onto this repo's codes: Doubtful and DNR
    both become `"D"` there, but the league flags them separately. A
    researched status override never changes eligibility either -- Sleeper
    decides who fits in the slot, not our research (`sleeper_roster
    .apply_sleeper_identity` stamps `Player.ir_eligible` once).

    `recommend_doubtful`: even where the league allows it, a Doubtful player
    may still play, and bringing him back costs a bench spot, so parking one
    is not recommended unless this is on.
    """

    source: str = "config"  # "config" | "sleeper"
    allow_out: bool = False
    allow_doubtful: bool = False
    allow_sus: bool = False
    allow_na: bool = False
    allow_dnr: bool = False
    allow_cov: bool = False
    # Sleeper status words (lower case) that are always eligible.
    always: list[str] = field(default_factory=lambda: ["ir"])
    recommend_doubtful: bool = False

    def allows_sleeper_status(self, raw: str | None) -> bool:
        """Sleeper's raw `injury_status` word -> may he go on IR here."""
        word = (raw or "").strip().lower()
        if not word:
            return False
        if word in {w.lower() for w in self.always}:
            return True
        return {
            "out": self.allow_out,
            "doubtful": self.allow_doubtful,
            "sus": self.allow_sus,
            "suspended": self.allow_sus,
            "na": self.allow_na,
            "dnr": self.allow_dnr,
            "cov": self.allow_cov,
        }.get(word, False)

    def allows_code(self, code: str | None) -> bool:
        """The same question from this repo's status code, for a player with
        no raw Sleeper word (the offline roster file, a researched free
        agent). `"D"` counts only through `allow_doubtful`: the code cannot
        say whether it was a DNR."""
        code = (code or "").strip()
        if code in ("IR", "IR-R", "IR-L"):
            return True
        return {
            "O": self.allow_out,
            "D": self.allow_doubtful,
            "SUSP": self.allow_sus,
            "NA": self.allow_na,
            "COV": self.allow_cov,
            "PUP": "pup" in {w.lower() for w in self.always},
        }.get(code, False)


@dataclass
class DropPolicyConfig:
    """Guardrails on the one irreversible action the agent can take."""

    # Players that may never be dropped, by name (case-insensitive).
    never_drop: list[str] = field(default_factory=list)

    # Anyone rostered in at least this share of leagues is protected — high
    # ownership (from Sleeper's ownership% research endpoint, see
    # `ffbot/sleeper/client.py::ownership`) is the best available proxy for
    # "this is a real asset".
    protect_pct_owned: float = 60.0

    # Players taken this early in the draft are protected.
    protect_draft_rounds: int = 4


@dataclass
class DraftConfig:
    """Everything the draft assistant needs to run with no network.

    Yahoo randomizes draft position, so `my_slot` is usually unknown until
    draft day — override it at runtime (`scripts/draft.py --slot N`) rather
    than editing this file mid-draft.
    """

    # League shape.
    num_teams: int = 12
    my_slot: int = 1
    rounds: int = 15

    # "snake" (default, alternating direction each round) or "linear" (same
    # slot order every round — auction-style draft rooms sometimes run this
    # for a straight redraft). Validated in `Config.from_dict`.
    order: str = "snake"

    # Keeper leagues or traded picks break the arithmetic snake progression.
    # When non-empty this list of pick numbers wins over `my_slot`/`rounds`.
    my_picks: list[int] = field(default_factory=list)

    # Pre-draft CSV exports (FantasyPros rankings/ADP/projections). Multiple
    # files are merged by normalized player name.
    board_csv: list[str] = field(default_factory=list)

    # WHERE the frozen board's season-total POINTS come from — "csv" (the
    # default: today's behavior, FantasyPros' points from board_csv,
    # unchanged) or "sleeper" (live Sleeper season projections overlaid on
    # top, winning `points` while board_csv still supplies adp/bye/
    # adp_spread — see CLAUDE.md's "hybrid draft board" design; Sleeper's
    # season endpoint carries points and ADP but no bye weeks and no
    # cross-site ADP spread). A failed live fetch always falls back to
    # "csv"-only behavior with a warning, never a crash mid-draft-prep.
    board_points_source: str = "csv"
    board_points_cache_ttl_minutes: float = 360.0

    # Valuation. `replacement_depth` is a multiplier on the optimizer-derived
    # starter counts (1.0 = pure derivation, no manual tuning). `depth_weight`
    # is what a player who won't crack your starters is still worth — bench
    # depth, bye cover, injury insurance.
    replacement_depth: float = 1.0
    depth_weight: float = 0.35

    # Multiplier on the same optimizer-derived starter counts
    # `replacement_depth` scales, but for a SECOND, deeper cut used only to
    # price BENCH value -- see `board.derive_replacement`'s
    # `bench_replacement` return and `draft._depth_value`.
    #
    # The bug this exists to fix. `depth_weight`'s term was
    # `depth_weight * max(0.0, vor)`, i.e. bench value measured against the
    # STARTER replacement level. That is the wrong baseline for a bench
    # player -- what a backup is worth is what he gives you over the man you
    # could add off waivers, not over a startable starter -- and the clamp
    # at 0 makes it actively destructive: every below-replacement player at
    # a position whose starting slots are already covered scores an
    # identical 0.00, since `need` is also exactly 0 there. Measured on a
    # real board mid-draft (2026-08-15), at pick 124 of a 14-round draft
    # ALL 505 remaining candidates tied at exactly 0.00 -- a 132-point RB
    # and a 90-point WR indistinguishable. `edge.decision_scale` then
    # collapses to its own `_MIN_DECISION_SCALE` floor of 1.0, which shrinks
    # every fraction-of-scale weight in the whole edge layer
    # (`balance_weight`, `upside_weight`, `scarcity_weight`...) to at most a
    # few tenths of a point. The last third of the draft was ordered by edge
    # noise, and `position_targets` could not steer it: `balance_weight`'s
    # deficit bonus for a short position was 0.15 pts against that noise.
    #
    # A positive value restores real, ordered bench values below replacement
    # and with them the decision scale (1.00 -> 16.75 at that same pick,
    # taking `balance_weight`'s bonus 0.15 -> 2.51 with it), which is why
    # this needs no companion change to `balance_weight` itself.
    #
    # 0.0 (the default) keeps the exact historical `max(0.0, vor)` formula
    # and derives no second baseline at all -- bit-identical to every board
    # and every recommendation produced before this field existed. Not part
    # of `DRAFT_SPICE_PRESETS`: structural valuation like `depth_weight` and
    # `scarcity_weight`, not a contrarian dial for `spice_level` to move.
    bench_replacement_depth: float = 0.0

    # Path to a fitted rank->points curve (see `scripts/fit_rank_curves.py`
    # and `ffbot.history.calibration`), and how far to move projections onto
    # it. Empty path or 0.0 blend is an exact no-op.
    #
    # What this corrects: preseason projections are not wrong about WHO is
    # good so much as about HOW FAR APART the good ones are, and the error
    # is not uniform. Measured 2021-2024 (league-scored, weeks 1-15),
    # projected vs realized points at each within-position rank, the QB
    # curve is far too FLAT -- elite quarterbacks under-projected (rank 1
    # +11, rank 2 +34, rank 4 +16) while QB6-20 are badly over-projected
    # (rank 8 -23, rank 12 -41, rank 20 -69), crossing over near QB5.
    #
    # VOR reads nothing but the gaps between players, so that flatness is
    # exactly why the draft engine punts quarterbacks: the tail looks safe
    # to wait for and the top never looks special. Left uncorrected it
    # drafted a QB in round 10-12 with every weight setting tried.
    #
    # Deliberately a rank->points REMAP, not a per-position multiplier. One
    # constant per position lifts QB10 as much as QB1, which encodes a
    # blanket "draft a QB early" rule -- tested, and it moved the engine
    # from round 10 to round 2, trading one wrong answer for another. The
    # remap raises the genuinely elite and lowers the replaceable tail,
    # leaving the position's overall level alone.
    #
    # Never reorders players (the curve is monotone and rows are re-priced
    # in their existing order) -- it only changes spacing. Not part of
    # `DRAFT_SPICE_PRESETS`: a projection-accuracy correction, not a
    # contrarian dial.
    rank_calibration: str = ""
    rank_calibration_blend: float = 0.0

    # How far to shrink each position's projected SPREAD toward the share
    # of it that historically survives (see
    # `ffbot.history.calibration.predictiveness`, whose factors live in the
    # same file `rank_calibration` names). 0.0 (the default) is an exact
    # no-op.
    #
    # This is what should make `export_defer_positions`' round gate
    # unnecessary. `draft.recommend` suppresses K/DEF outright until the
    # last two rounds, and the comment on that gate concedes the model
    # disagreed -- "VOR genuinely rates the best kicker above a marginal
    # receiver... Without this the optimizer spends a 5th-round pick on a
    # kicker." A hard round rule hides whatever the valuation would say
    # rather than fixing it.
    #
    # The valuation is wrong for a measurable reason: correlation between
    # preseason projected and realized season points, 2021-2024, is ~0.50
    # for TE and ~0.38-0.42 for QB/RB/WR, but only ~0.20 for K and ~0.23
    # for DEF. The player projected the best kicker beat the one projected
    # 12th by about 17 realized points across a season -- one point a week
    # -- while the board projects several times that. Shrinking each
    # position by its own factor lets K/DEF sink on their own arithmetic.
    predictiveness_shrinkage_blend: float = 0.0

    # How much to DAMP `scarcity_weight`'s discount once a position's
    # starting slots are already covered. 0.0 (the default) is an exact
    # no-op -- the full discount applies regardless, today's behaviour.
    # 1.0 removes the discount entirely at full coverage.
    #
    # The failure this fixes, from a real pick (draft 1394476568411131904,
    # round 4, pick 38, roster 2 RB / 1 WR, 21 picks to the next turn):
    #
    #   RB Cam Skattebo   proj 203  need 33.7  later 24.0  -> value 33.8  TAKEN
    #   WR DeVonta Smith  proj 223  need 53.3  later 56.0  -> value 21.9
    #
    # Smith was worth ~20 more `need` and 19 more projected points, and
    # scarcity flipped it on the claim that the WR pool at pick 59 would
    # still be worth 56 -- more than Smith was worth right then. It was
    # not: the best WR actually available at 59 was worth 45.9.
    #
    # Better-calibrating `later` does NOT fix this. Measured against what
    # was really available, `later` is over-optimistic at long gaps for
    # BOTH positions (RB -24.0, WR -10.2 at that pick), so correcting it
    # pushes FURTHER toward the RB. The real asymmetry is elsewhere:
    # Skattebo was a flex/bench upgrade (RB1 and RB2 already rostered)
    # while Smith filled an EMPTY starting slot. An unfilled starter is a
    # guaranteed weekly hole; a bench upgrade is a marginal gain. One-step
    # lookahead prices them identically, which is what let a 32-point
    # `later` gap override a 20-point `need` advantage.
    #
    # Damping only where starters are covered is also what separates this
    # case from the 7WR/1RB roster `scarcity_weight` was added to fix --
    # there the RB starters were still EMPTY, so the discount stays at full
    # force and that fix is preserved. See `draft._scarcity_damping`.
    #
    # MEASURED HARMFUL -- do not raise above 0.0 without fresh evidence.
    # `scripts/backtest_draft.py`, this dial alone against an
    # otherwise-identical control (2021-2023, 60 seeds, 180 paired drafts):
    #   0.50: -33.59 season pts, 95% CI [-75.67, +13.97]
    #   0.75: -26.46 season pts, 95% CI [-38.48,  -5.06]   <-- excludes zero
    #   1.00: -33.21 season pts, 95% CI [-85.56, +21.66]
    # All three negative, one excluding zero -- the same standard that
    # retired `arbitrage_weight`. Unlike `rank_calibration`, this dial IS
    # gradeable by that harness (it reorders an already-built board rather
    # than reshaping board points), so the B9 board-bias caveat does not
    # excuse the result.
    #
    # Kept in the codebase rather than deleted because it does what it was
    # designed to do -- it demonstrably fixes the pick it was built for --
    # and because the finding worth preserving is the CONFLICT: a human's
    # read of one pick and the measured outcome over 180 drafts point
    # opposite ways here. Ship it on only with evidence that beats that.
    scarcity_covered_damping: float = 0.0

    # How many picks EARLY `draft.recommend`'s forced-fill guard may fire.
    #
    # That guard already exists and is exact: once you have only as many
    # picks left as you have empty dedicated starting slots, every remaining
    # pick must fill one, because an empty slot scores a literal zero every
    # week. What it cannot do is act one pick sooner than arithmetic
    # necessity, and the failure that exposes is not hypothetical.
    #
    # Measured on a real 12-team mock (2026-08-31, draft
    # 1401320250372317184, following the engine's own top row): at pick 115,
    # round 10 of 14, the roster held RB5/WR3/TE1 and **no quarterback**,
    # with five picks left against three empty mandatory slots (QB/K/DEF).
    # 5 > 3, so the guard stayed silent and the engine ranked a WR first,
    # with the only rostered-able QB second. The human overrode it. Two
    # rounds of that and the roster reaches week 8 with four starters on bye
    # and no QB at all.
    #
    # The deeper cause is that `need` measures against `board.replacement`,
    # frozen at board-build time: by round 10 every remaining QB is below a
    # preseason QB12 who was drafted five rounds ago, so filling an empty QB
    # slot scores NEGATIVE need. Repricing replacement level dynamically is
    # the principled fix and changes `need` on every path including the
    # weekly ros_board -- far too much surface to move days before a draft.
    # Widening a guard that already exists is the small, reversible version.
    #
    # 0 (the default) is an exact no-op: `my_remaining <= len(missing)`,
    # today's behaviour, bit-identical. A value of N lets it fire when N
    # picks of slack remain. Note this composes with
    # `recommend_defer_positions`: K/DEF are already filtered out of the
    # candidate pool until the last two rounds, so slack applied in round 10
    # forces the QB and cannot drag a kicker forward with it.
    forced_fill_slack: int = 0

    # How fast bench depth loses value once a position is already covered.
    # Each backup beyond your starters is worth this fraction of the previous
    # one, so 0.5 means the second backup TE is worth half the first and the
    # fifth is worth almost nothing.
    #
    # 1.0 (the default) disables the decay and is the original behaviour:
    # every backup priced the same as the first. That is what makes the
    # optimizer draft seven tight ends, because once your starters are full
    # `need` is zero for everyone and the ranking collapses onto raw VOR —
    # which favours whichever position the market happens to undervalue.
    depth_decay: float = 1.0

    # Opportunity cost of NOT taking this position now, in season points
    # (an absolute number, unlike the edge weights below -- see
    # `draft.expected_best_later`'s docstring for why a fraction of decision
    # scale is the wrong unit here). `need`/`depth_weight` price the pick
    # sitting in front of you; neither has any notion of *time* -- a
    # replacement-level RB and a replacement-level WR both look worthless to
    # `need` once your starters are full, even when one position's pool is
    # about to evaporate before your next turn and the other's is not. Every
    # ingredient already exists (`survival`, `sigma_for`,
    # `next_my_pick_after`) -- this term is just the first thing to weigh
    # them against the current pick instead of only printing them in the
    # WAIT alert / recommendation reason string.
    #
    # Root-caused from two real live-synced mock drafts (2026-08-15) that
    # both produced a 7 WR / 1 RB roster while following the #1
    # recommendation at every turn: this league's full-PPR flex math gives
    # WR a replacement level within ~3 points of RB's (`derive_replacement`
    # awards the flex slot to whichever position is deepest, which in PPR is
    # WR), so pure `need` treats "take a WR now" and "take a WR next round
    # too" as the same decision even while every startable RB was 0-30% to
    # survive to the next pick and equivalent WRs were 40-80%. At the
    # decision point measured, expected-best-still-available at the next
    # pick was RB 32.3 vs WR 49.7 pts -- passing on the WR cost ~2 points,
    # passing on the RB cost ~8, compounding every round until no RB above
    # replacement was left at all.
    #
    # 1.0 (true one-step lookahead: this pick's value minus what waiting one
    # turn is expected to still leave on the board) is the shipped value,
    # and unlike most of the ladder's dials it is BACKTEST-CONFIRMED
    # POSITIVE. `scripts/backtest_draft.py`, this weight alone against an
    # otherwise-identical control (train 2021-2023, 90 seeds/season = 270
    # paired drafts, every one of which drafted a different roster):
    #   spice 3 vs spice 3: +73.26 season pts, 95% CI [+7.73, +155.88]
    #   spice 1 vs spice 1: +55.46 season pts, 95% CI [+0.20, +112.44]
    # Both exclude zero -- only `DRAFT_SPICE_PRESETS`' level-1-over-blind-ADP
    # result is a stronger signal in this whole repo. A 30-seed sweep of
    # 0.5/0.75/1.0 was positive at every value (+39.3/+28.3/+49.2) with
    # zero-crossing CIs at that sample size; 1.0 is both the largest measured
    # effect and the only value with a principled derivation, so it ships.
    # See docs/dev/BACKTEST.md's B8 section.
    #
    # 0.0 (the code default) is an exact no-op and
    # skips the extra survival computation entirely, same "don't even ask"
    # pattern as `bye_collision_weight`/`block_weight`. Not part of
    # DRAFT_SPICE_PRESETS -- this is structural roster-construction economics
    # like `depth_weight`/`depth_decay` above, not a contrarian/variance
    # dial, so it stays a plain field set once in config.yml rather than
    # something spice_level should ever silently override.
    scarcity_weight: float = 0.0

    # Tiering. A new tier starts when the point gap to the next player
    # exceeds max(tier_min_gap, tier_gap_multiplier * that position's median
    # gap). Frozen at board load — never recomputed mid-draft.
    tier_gap_multiplier: float = 2.0
    tier_min_gap: float = 5.0

    # ADP survival. sigma = stdev from the CSV if present, else
    # max(adp_sigma_floor, adp_sigma_scale * adp) — uncertainty grows with
    # how late a player typically goes.
    adp_sigma_floor: float = 6.0
    adp_sigma_scale: float = 0.22

    # Positional-run alert: flag when at least `run_threshold` of the last
    # `run_window` OPPONENT picks share a position (my own picks are not a
    # signal about what the room is doing -- see `draft.alerts`).
    run_window: int = 10
    run_threshold: int = 5

    # Alerts (`draft.alerts`). A hard ceiling on how many lines one render
    # can show: the panel is only useful while it is usually empty, so when
    # everything fires at once the least actionable ones are dropped rather
    # than shown. Ordered RUN, then WAIT, then BYE.
    alert_limit: int = 6

    # The `WAIT` alert -- "what does passing on this position until my next
    # turn cost?" -- fires when the best player available at a position now
    # projects at least this many season points above the best one likely to
    # still be there at my next turn. A season-points floor rather than a
    # relative one on purpose: the board genuinely drops 20+ points at a
    # position in round 2 and 2 points in round 12, and only the first of
    # those is worth interrupting a pick for. `alert_survival_floor` is what
    # "likely to still be there" means (see `draft.survival`).
    alert_gap_points: float = 12.0
    alert_survival_floor: float = 0.5

    # Name matching. Fuzzy matches below `fuzzy_threshold`, or that don't
    # beat the runner-up by `fuzzy_margin`, are left unmatched rather than
    # silently guessed. `aliases` maps a board display name straight to a
    # Yahoo display name for cases the cascade can't resolve (e.g.
    # nicknames like "Hollywood Brown" -> "Marquise Brown").
    fuzzy_threshold: float = 0.88
    fuzzy_margin: float = 0.04
    aliases: dict[str, str] = field(default_factory=dict)

    # Export. These positions are pushed to the end of the exported board so
    # Yahoo's autopick can't burn a mid-round pick on a kicker.
    export_defer_positions: list[str] = field(default_factory=lambda: ["K", "DEF"])

    # Which positions `draft.recommend()` SUPPRESSES until the last two
    # rounds. `None` (the default) inherits `export_defer_positions`, which
    # is the historical behaviour; `[]` removes the gate entirely and lets
    # the valuation decide when a kicker is worth taking.
    #
    # Deliberately separate from `export_defer_positions` rather than
    # reusing it: the pre-draft export feeds Sleeper's autopick, which has
    # no valuation of its own at all, so that list still needs the crude
    # rule even if the live engine no longer does.
    #
    # The gate is a hard round rule standing in for a valuation nobody
    # trusted -- its own comment in `recommend()` says so: "VOR genuinely
    # rates the best kicker above a marginal receiver... Without this the
    # optimizer spends a 5th-round pick on a kicker." The honest fix is
    # `predictiveness_shrinkage_blend`, which prices K/DEF by how much of
    # their projected spread is real (~0.20/0.23 correlation, against ~0.50
    # for TE). Empty this list only once that shrinkage demonstrably keeps
    # K/DEF out of the early rounds on their own arithmetic.
    recommend_defer_positions: list[str] | None = None

    # Hard ceiling on how many of a position to roster. Once you are at the
    # cap, that position stops being recommended entirely.
    #
    # This encodes a judgement the value model cannot reach on its own: `need`
    # correctly falls to zero once your starters are covered, but so does
    # everyone else's, and the ranking then falls back to raw VOR — which piles
    # into whichever position the market undervalues. A seventh tight end can
    # never be started under any circumstance, and no amount of value-over-
    # replacement makes him useful.
    #
    # Empty (the default) means no caps.
    position_caps: dict[str, int] = field(default_factory=dict)

    # Desired roster shape, softer than a cap: how many of each position the
    # final roster should ideally hold. Two effects. (1) The bench-depth term
    # decays past the target rather than past the starter count — which is
    # what lets a flex league prefer exactly 1 TE even though the flex slot
    # technically makes a 2nd TE "startable". (2) Positions still short of
    # target get a growing boost as remaining picks run out (`balance_weight`).
    # Empty (the default) disables both.
    position_targets: dict[str, int] = field(default_factory=dict)

    # Weight on the deficit-urgency boost, as a fraction of the pick's
    # decision scale (like every edge weight). Set by `DRAFT_SPICE_PRESETS`
    # (nonzero from level 2 up -- the "VOR/value" feature that level names).
    # B7's isolation sweep (`scripts/backtest_draft.py`, level-1-vs-level-1
    # + this override alone, train 2021-2023, 30 seeds) found a directionally
    # POSITIVE but not-yet-significant signal at 2x this value (+19.32 season
    # pts, 95% CI [-3.80, +46.97] -- barely includes zero); this shipped
    # value showed an exact no-op in isolation (0 of 90 paired drafts
    # differed) -- neutral-inconclusive, not confirmed either way. 0.0 (the
    # default, and level 1) disables.
    balance_weight: float = 0.0

    # --- Edge / contrarian terms (see ffbot/edge.py) ------------------------
    #
    # All default to 0.0, which makes the edge layer an exact no-op and keeps
    # the optimizer's behaviour identical to a pure value-over-replacement
    # board. The aggressive values live in config.yml, so "how contrarian is
    # it" is one number to turn mid-draft rather than a code change.
    #
    # These are fractions of `edge.decision_scale` — the value at stake in the
    # current pick — not absolute points. A fixed point bonus cannot work for
    # both ends of a draft: round-1 gaps between the best options are over a
    # hundred points and round-12 gaps are two or three, so any constant is
    # either invisible early or the whole ranking late.

    # Weight on researched breakout potential from draft/intel.yml. B5 found
    # this dial STRUCTURALLY DEAD in `scripts/backtest_draft.py` for the
    # same reason `volatility_weight`/`upside_lean_weight` were dead
    # weekly before B4's signal-provider seam: `ffbot.history.board.
    # historical_board` (the historical draft board, no `intel.yml`
    # equivalent) never populates `BoardPlayer.upside` -- verified directly
    # (every sampled player's `.upside` is `None`). A LIVE draft board
    # loaded via `ffbot.board.load_board` with a real `draft/intel.yml`
    # DOES populate it, so this is not necessarily dead in production --
    # only unmeasurable by the historical replayer as it stands today. A
    # historical intel-equivalent provider (same seam signals.py filled on
    # the weekly side) is the natural follow-up, not built this session.
    upside_weight: float = 0.0

    # Weight on researched *availability* risk (suspension, PUP, holdout,
    # no-timetable injury) — the one intel signal that subtracts. Unramped:
    # a suspension is as real in round 1 as round 10. Same B5 dead-dial
    # finding as `upside_weight` above -- `historical_board` never
    # populates `BoardPlayer.availability_risk`.
    risk_weight: float = 0.0

    # How strongly the static pre-draft export (board.txt etc.) bakes in
    # upside and risk, in season points at a full 100 score. The live layer
    # scales per pick; a static list can't, so this is a fixed, modest unit.
    # 0.0 = the export stays pure VOR.
    export_intel_scale: float = 0.0

    # Weight on cross-site ADP disagreement as a boom/bust proxy. Same B5
    # dead-dial finding as `upside_weight`/`risk_weight` above --
    # `historical_board` sources ADP from a single provider (FFC), so
    # `BoardPlayer.adp_spread` (which needs multiple merged CSV exports,
    # see `board._merge_csv_rows`) is never populated either.
    volatility_weight: float = 0.0

    # Bonus for completing a QB / pass-catcher stack.
    stack_bonus: float = 0.0

    # Blends `stack_bonus` from a flat constant (0.0, the default -- EXACT
    # current behavior, bit-identical for every existing config including
    # config.yml's stack_bonus: 0.20) toward scaling by the stacked
    # partner's own VOR (1.0 -- a stack with a QB1 correlates real
    # touchdowns far more than a stack with a backup). See
    # `edge.stack_magnitude`.
    stack_magnitude_weight: float = 0.0

    # Penalty for how many of the candidate's own NFL teammates are already
    # rostered, as a fraction of decision scale per teammate -- a portfolio
    # risk (one QB injury/OL collapse/coordinator change hits every
    # same-team player at once) no per-player projection can see. Separate
    # from `stack_bonus` rather than unified with it, so an existing
    # `stack_bonus` config is never silently reinterpreted. Unramped, like
    # `risk_weight`: concentration risk doesn't care what round it is. Blank
    # team (DEF) never concentrates -- same guard `stack_match` uses. Set by
    # `DRAFT_SPICE_PRESETS` (nonzero from level 2 up -- the "anti-over-
    # stacking" feature that level names). B7's isolation sweep at this
    # shipped value found an exact no-op (0/90 paired drafts differed); at
    # 2x this value, +3.48 season pts, 95% CI [-34.91, +37.81] -- both
    # neutral-inconclusive, not confirmed either way. 0.0 (the default, and
    # level 1) is an exact no-op.
    team_concentration_weight: float = 0.0

    # Same idea as `team_concentration_weight`, but counts only teammates at
    # the candidate's OWN position -- a second same-team WR cannibalizes the
    # first one's targets, a narrower and often larger risk than "the whole
    # offense" that a generic team count under-weights. Additive with
    # `team_concentration_weight`, not a replacement for it. Set by
    # `DRAFT_SPICE_PRESETS`, same level-2-up basis as `team_concentration_
    # weight`; B7's isolation sweep found an exact no-op at both this value
    # and 2x it (0/90 paired drafts differed either way) -- neutral-
    # inconclusive. 0.0 (the default, and level 1) is an exact no-op. See
    # `edge.team_concentration_penalty`.
    same_team_position_weight: float = 0.0

    # Penalty for how much a candidate's bye week compounds an EXISTING
    # bye-week hole at their position on my roster -- e.g. a 3rd RB whose
    # bye matches two others already rostered, on a league with only one
    # flex slot to absorb it. Computed via the same optimizer the exact
    # `BYE:` alert in `draft.alerts()` uses (flex-aware, unlike a naive
    # per-position count), memoized once per (position, bye week) pair per
    # `recommend()` call rather than per candidate. Fraction of decision
    # scale, unramped -- a bye collision is roster construction, not a
    # variance bet. Set by `DRAFT_SPICE_PRESETS` (nonzero from level 2 up --
    # the "bye-week awareness" feature that level names). B7's isolation
    # sweep found an exact no-op at both this value and 2x it (0/90 paired
    # drafts differed either way) -- neutral-inconclusive, not confirmed
    # harmful. 0.0 (the default, and level 1) is an exact no-op and skips
    # the extra optimizer calls entirely. See `draft._bye_pressure`.
    bye_collision_weight: float = 0.0

    # RETIRED -- do not raise this above 0.0 without a fresh backtest. B5's
    # `scripts/backtest_draft.py` (train: 2021-2023, 20 seeds/season, 60
    # paired full drafts) isolated this weight alone at its LIVE config.yml
    # value (0.20) against a zero-edge control and found a confirmed loss:
    # -27.0 season pts, 95% CI [-36.4, -22.2] -- excludes zero. Every
    # nonzero value tested trended the same direction (0.05/0.10: -4.1 CI
    # touching zero; 0.20: clearly excludes zero) -- monotonic harm, same
    # shape as `SeasonConfig.game_script_weight`'s retirement. See
    # docs/dev/BACKTEST.md's B5 section.
    arbitrage_weight: float = 0.0

    # Weight on the gap between league-scored points and consensus PPR points
    # (`BoardPlayer.points - points_fp`, computed once the board is scored
    # under `league.yml`'s rules — see `ffbot/scoring.py`). ADP is set by the
    # consensus PPR market, so this is the one edge signal that market
    # disagreement can never correct: the market isn't playing your league.
    # 0.0 (the default) is an exact no-op, same as every other edge weight.
    # B5's isolated sweep (scoring_arbitrage_weight=0.10 alone, 60 paired
    # drafts) never once flipped a recommendation -- an exact-zero measured
    # effect in THIS league's scoring rules, not confirmed harm the way
    # `arbitrage_weight` above got. Left at a modest nonzero value in
    # `DRAFT_SPICE_PRESETS` on the theory that a league with rules further
    # from standard PPR would see this gap matter more; not itself
    # validated positive.
    scoring_arbitrage_weight: float = 0.0

    # Variance tolerance ramps from 0 at `risk_ramp_start` to 1 at
    # `risk_ramp_full`, and scales the upside and volatility terms. Floor
    # early, ceiling late — early picks are most of your roster's points,
    # while a late-round replacement body is worth roughly nothing, so a
    # small chance at a league-winner is the better bet there.
    risk_ramp_start: int = 2
    risk_ramp_full: int = 5

    # Weight on positional demand from teams picking before my next turn --
    # "deny the position an opponent needs" as a tie-break. Fraction of
    # decision scale, unramped (who picks next doesn't depend on variance
    # tolerance), gated by the same contender pool as every other edge term
    # -- it can reorder players already near the top of my list, never
    # promote one I don't otherwise want purely to deny a rival. Set by
    # `DRAFT_SPICE_PRESETS` (nonzero from level 2 up -- the "tactical
    # blocking" feature that level names). B7's isolation sweep found an
    # exact no-op at both this value and 2x it (0/90 paired drafts differed
    # either way) -- neutral-inconclusive; `demand_ahead` needs real rival-
    # roster fidelity this synthetic historical-board sim may not fully
    # replicate. 0.0 (the default, and level 1) is an exact no-op. See
    # `draft.demand_ahead`.
    block_weight: float = 0.0

    # Weight on Kalshi's public season-long NFL markets (default series:
    # "Top Fantasy Rank" -- see `ffbot.markets.kalshi_nfl.draft_signal`),
    # percentile-ranked within position. Fraction of decision scale,
    # unramped -- a market-implied signal is a fact to weigh, not a
    # variance bet to lean into only late, same reasoning as
    # `scoring_arbitrage_weight`. SPICE LEVEL 4 ONLY (see
    # DRAFT_SPICE_PRESETS): Kalshi's NFL markets have zero overlap with
    # this repo's 2021-2024 backtest window (they launched September 2025),
    # so unlike every other edge weight this one ships on zero evidence,
    # the same honest caution `SeasonConfig.kalshi_weight` is held to. 0.0
    # (the default, and every level below 4) is an exact no-op AND skips
    # the fetch entirely -- see `scripts/draft.py`'s `build_state`, the
    # same "don't even ask" pattern `block_weight == 0.0` already uses for
    # `demand_ahead`.
    kalshi_weight: float = 0.0

    # Where researched player intel lives. Missing file = no intel, and every
    # value stays bit-identical to a run without it.
    intel_file: str = "draft/intel.yml"

    # UI / sync.
    recommend_count: int = 12
    # How many rows the web GUI's recommendation panel loads (scrollable,
    # only the first ~10 shown by default) -- distinct from `recommend_count`
    # so the terminal UI's fixed-height table is unaffected.
    gui_recommend_count: int = 20

    # How many season points of value gap it takes to meaningfully separate
    # two picks, for the recommendation table's confidence column (see
    # `edge.best_pick_probabilities`). At a gap of exactly this many points a
    # player carries about 37% of the leader's probability weight; at twice
    # it, ~14%. 0.0 turns the column off.
    #
    # This is a DISPLAY CALIBRATION for model uncertainty -- "would a second
    # reasonable valuation of this same board reorder these two?" -- and
    # deliberately NOT an estimate of real outcome variance. Those are very
    # different numbers: measured projection-to-reality correlation runs
    # ~0.2-0.5 (see `board.apply_predictiveness_shrinkage`), which would make
    # residual noise on a round-1 pick roughly 90 season points and render
    # every pick in the draft an indistinguishable coin flip. True, and a
    # useless column. Tune this by whether the bars separate picks the way
    # your own judgment does, not toward that number.
    #
    # It must also stay an ABSOLUTE scale, never one derived from the spread
    # of the displayed rows -- see `edge.best_pick_probabilities`' own note
    # for why that would silently destroy the whole feature.
    pick_confidence_scale: float = 8.0

    sync_poll_seconds: int = 5
    # How often the web GUI's own page polls the server for fresh state
    # while a draft is open. Distinct from `sync_poll_seconds` (how often
    # DraftSync's background thread polls Sleeper): a synced pick sits
    # queued in memory until some browser request drains it (see
    # `scripts/gui.py`'s `_drain_sync`), so this is what actually gets a
    # synced pick onto the screen without the user clicking anything. Costs
    # nothing extra against Sleeper -- this poll only ever hits local state.
    gui_poll_seconds: int = 10

    # B5/B7, DEPRECATED as a user-facing dial (B10). `None` (the default)
    # means "every edge weight above is whatever this dataclass already
    # resolved to" -- an EXACT no-op, so the bare `DraftConfig()` constructor
    # is still all-zero edge weights and every test that relies on that keeps
    # passing. A `draft.spice_level: N` key in config.yml still WORKS -- it
    # selects `DRAFT_SPICE_PRESETS[N]` as the baseline instead of
    # `DRAFT_BASELINE` -- but `_draft_from_dict` warns, and the GUI strips the
    # key on the next save. It survives because `scripts/backtest_draft.py`
    # (`--agent-spice-level`/`--control-spice-level`), `mock_draft.py`, and
    # `make_training_pack.py` all still address the presets by level, and
    # docs/dev/SPICE.md's entire evidence record is written in levels.
    spice_level: int | None = None

    # B10 -- the one remaining user-facing switch, replacing the old 1-4
    # ladder. False (the default) forces every dial in `DRAFT_UNTESTED_DIALS`
    # to exactly 0.0; True lets each take its value. FEATURES, not intensity:
    # it never touches an evidence-backed weight (`upside_weight` stays at
    # the baseline 0.30, not the old level-4 0.65; `risk_ramp_*` stays 2/5).
    # Turning a dial UP is what the Settings page's sliders are for.
    #
    # Nothing in the engine reads this field -- `_draft_from_dict` resolves it
    # into concrete weights at load time, so `ffbot/edge.py` and
    # `ffbot/draft.py` keep reading `cfg.draft.kalshi_weight` exactly as
    # before. It lives on the dataclass so `_construct` accepts the key and
    # `ffbot/draft_report.py` can stamp it into the tuning record.
    use_untested_features: bool = False

    def __post_init__(self) -> None:
        if self.order not in ("snake", "linear"):
            raise ConfigError(
                f"config.yml [draft]: order must be 'snake' or 'linear', got {self.order!r}"
            )

    @classmethod
    def from_spice_level(cls, level: int, **overrides) -> "DraftConfig":
        """Build a DraftConfig from the 1-4 dial, with any explicit field in
        `overrides` winning over the preset -- mirrors
        `SeasonConfig.from_spice_level` exactly."""
        if level not in DRAFT_SPICE_PRESETS:
            raise ValueError(
                f"spice_level must be 1-4, got {level} (the scale changed from 1-5 in B7 -- "
                "old 3/4 map to new 3, old 5 maps to new 4; see docs/dev/SPICE.md)"
            )
        fields = dict(DRAFT_SPICE_PRESETS[level])
        fields["spice_level"] = level
        fields.update(overrides)
        return cls(**fields)


# B7 -- the draft-side ladder, rescaled to 4 levels and now also carrying the
# five structural terms (`team_concentration_weight`/`same_team_position_
# weight`/`bye_collision_weight`/`block_weight`/`balance_weight`) that B5
# left permanently out of the ladder. See docs/dev/SPICE.md for the full audit;
# concretely, by level:
#
#   1 Baseline  -- VOR-chalk: `draft.recommend()` with every edge weight at
#     zero (pure value-over-replacement need + bench depth). B7 measured
#     what this buys over blind ADP directly (`--agent-policy adp` vs. a
#     zeroed `recommend()` control, train 2021-2023, 30 seeds): +123.15
#     season pts, 95% CI [+16.10, +309.86] -- excludes zero, the strongest
#     signal this whole audit found. This is why level 1 is VOR-chalk, not
#     literal blind-ADP-following: the assistant is worth using even at its
#     most conservative setting.
#   2 Tactician -- the five structural terms turn on (anti-over-stacking,
#     tactical block/denial, bye-collision awareness, roster-balance
#     urgency) plus `scoring_arbitrage_weight`. B7's isolation sweep
#     (`scripts/backtest_draft.py`, each dial alone vs. a level-1 control,
#     train 2021-2023, 30 seeds) found every one of these an exact no-op or
#     a wide, zero-crossing CI at its shipped value -- see each field's own
#     docstring for the specific numbers. None is confirmed harmful; all
#     are shipped on judgment, matching config.yml's own pre-existing
#     hand-set values for continuity. `upside_weight`/`risk_weight`/
#     `volatility_weight`/`kalshi_weight` stay at 0 -- no outside/variance
#     features yet, matching this level's own "no outside data" definition.
#   3 Sharp     -- `upside_weight`/`risk_weight`/`volatility_weight` turn on
#     at their B5-era judgment values (still structurally UNMEASURABLE by
#     this backtest: `ffbot.history.board.historical_board` never populates
#     `BoardPlayer.upside`/`.availability_risk`/`.adp_spread` -- no
#     `intel.yml` equivalent, single-source ADP). `stack_bonus` also turns
#     on here -- pro-stacking is a deliberate variance play, matching this
#     level's "probabilistic-upside risk taking" definition, not a level-2
#     structural feature. `scoring_arbitrage_weight` reaches its final
#     value (B5 measured an exact zero effect at 0.10 -- kept on theory,
#     not confirmed positive).
#   4 Use at your own risk -- `upside_weight` climbs, `risk_weight` DROPS
#     (non-monotonic by design: higher spice tolerates more availability
#     risk), `volatility_weight`/`stack_bonus` climb further, `risk_ramp_*`
#     moves earlier/faster (1->3 instead of 2->5). `kalshi_weight` turns on
#     here ONLY -- Kalshi's NFL markets postdate this repo's entire
#     backtest window (launched September 2025), so like its weekly
#     counterpart this ships on zero evidence, the defining trait of this
#     level ("every feature, even untested ones").
#
# `arbitrage_weight` stays RETIRED (its own docstring above has the
# numbers) -- excluded at every level, not just left at 0.0 by coincidence.
DRAFT_SPICE_PRESETS: dict[int, dict[str, Any]] = {
    1: dict(  # Baseline -- VOR-chalk, no edge terms, no structural tactics at all.
        scoring_arbitrage_weight=0.0,
        upside_weight=0.0, risk_weight=0.0, volatility_weight=0.0, stack_bonus=0.0, kalshi_weight=0.0,
        team_concentration_weight=0.0, same_team_position_weight=0.0, bye_collision_weight=0.0,
        block_weight=0.0, balance_weight=0.0,
        risk_ramp_start=2, risk_ramp_full=5,
    ),
    2: dict(  # Tactician -- anti-stacking/block/bye/balance turn on. No outside data yet.
        scoring_arbitrage_weight=0.05,
        upside_weight=0.0, risk_weight=0.0, volatility_weight=0.0, stack_bonus=0.0, kalshi_weight=0.0,
        team_concentration_weight=0.06, same_team_position_weight=0.10, bye_collision_weight=0.15,
        block_weight=0.20, balance_weight=0.30,
        risk_ramp_start=2, risk_ramp_full=5,
    ),
    3: dict(  # Sharp -- upside/risk/volatility/stack turn on; probabilistic-upside risk-taking begins.
        scoring_arbitrage_weight=0.10,
        upside_weight=0.30, risk_weight=0.40, volatility_weight=0.20, stack_bonus=0.15, kalshi_weight=0.0,
        team_concentration_weight=0.06, same_team_position_weight=0.10, bye_collision_weight=0.15,
        block_weight=0.20, balance_weight=0.30,
        risk_ramp_start=2, risk_ramp_full=5,
    ),
    4: dict(  # Use at your own risk -- deeper tilt, Kalshi turns on, risk ramp earlier/faster.
        scoring_arbitrage_weight=0.10,
        upside_weight=0.65, risk_weight=0.20, volatility_weight=0.50, stack_bonus=0.30, kalshi_weight=0.15,
        team_concentration_weight=0.06, same_team_position_weight=0.10, bye_collision_weight=0.15,
        block_weight=0.20, balance_weight=0.30,
        risk_ramp_start=1, risk_ramp_full=3,
    ),
}


# B10 -- the shipped defaults, and the one switch left on top of them.
#
# `DRAFT_BASELINE` is level 3 by another name: the assembled shape this repo
# actually ships, now the fixed starting point rather than one rung of a
# ladder. Every key in it gets a slider on the GUI Settings page.
#
# `DRAFT_UNTESTED_DIALS` is exactly `{k : L3 == 0 and L4 != 0}` -- the dials
# that are OFF at the baseline and only exist at all because level 4 turned
# them on. On the draft side that is `kalshi_weight` alone: Kalshi's NFL
# markets launched September 2025, postdating this repo's entire backtest
# window, so it ships on zero evidence either way. It is NOT the full level-4
# preset: `upside_weight`'s 0.30 -> 0.65 climb is a matter of INTENSITY, which
# belongs to a slider, not to a feature switch. `tests/test_config.py`
# derives this set from the two presets and asserts the match, so the pair
# cannot silently drift apart.
DRAFT_BASELINE: dict[str, Any] = dict(DRAFT_SPICE_PRESETS[3])
DRAFT_UNTESTED_DIALS: dict[str, Any] = {"kalshi_weight": 0.15}


def _resolve_block(
    raw: dict[str, Any],
    *,
    block: str,
    presets: dict[int, dict[str, Any]],
    baseline: dict[str, Any],
    untested: dict[str, Any],
    dataclass_cls,
):
    """Compose one tuning block: baseline -> explicit overrides -> gate.

    The order matters, and the gate running LAST is the whole point. Turning
    `use_untested_features` off forces every gated dial to exactly 0.0 even
    when the overlay carries a slider value for it -- so the checkbox, not
    the UI's disabled-input styling, is what actually guarantees the feature
    is off. Turning it on lets an explicit slider win, falling back to the
    dial's own level-4 value when the user has never moved it.

    A legacy `spice_level` still selects the baseline (see that field's
    docstring): it and the toggle compose rather than conflict, so
    `{spice_level: 4, use_untested_features: false}` coherently means "level
    4 intensity, untested features off". Erroring on the pair instead would
    brick the GUI, since `_deep_merge` cannot delete a key and every existing
    config.local.yml still carries one.
    """
    untested_on = bool(raw.get("use_untested_features", False))
    level = raw.get("spice_level")
    if level is None:
        base = dict(baseline)
    else:
        warnings.warn(
            f"{block}: spice_level is deprecated as a user-facing dial -- it now only "
            "selects a named baseline. Set individual dials plus use_untested_features "
            "instead (the GUI Settings page writes them, and strips this key on save). "
            "See docs/REFERENCE.md.",
            DeprecationWarning,
            stacklevel=3,
        )
        try:
            base = dict(presets[int(level)])
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(
                f"{block}: spice_level must be 1-{max(presets)}, got {level!r} "
                "(the scale changed from 1-5 in B7; see docs/dev/SPICE.md)"
            ) from exc

    explicit = {k: v for k, v in raw.items() if k not in ("spice_level", "use_untested_features")}
    merged = {**base, **explicit}
    for key, on_value in untested.items():
        merged[key] = explicit.get(key, on_value) if untested_on else type(on_value)(0)

    merged["spice_level"] = int(level) if level is not None else None
    merged["use_untested_features"] = untested_on
    return _construct(dataclass_cls, block, merged)


def _draft_from_dict(raw: dict[str, Any]) -> DraftConfig:
    """Build the draft block: `DRAFT_BASELINE`, then any explicit key in
    `raw` pinning that one dial, then the `use_untested_features` gate.

    B10 made this symmetric with `_season_from_dict`. It used to fall
    straight through to `_construct` (bare 0.0 edge weights) whenever no
    `spice_level` key was present, which meant deleting one key silently
    turned the entire edge layer off on the draft side while the season side
    kept defaulting to a real preset. The bare `DraftConfig()` CONSTRUCTOR is
    still all-zero -- only this loader path applies the baseline.
    """
    return _resolve_block(
        raw,
        block="config.yml [draft]",
        presets=DRAFT_SPICE_PRESETS,
        baseline=DRAFT_BASELINE,
        untested=DRAFT_UNTESTED_DIALS,
        dataclass_cls=DraftConfig,
    )


@dataclass
class SeasonConfig:
    """The in-season weekly manager — start/sit, waivers, streaming.

    Mirrors `DraftConfig`'s shape: every weight is a fraction of the decision
    at hand (the projection gap between the real options that week) rather
    than an absolute point total — the same lesson `edge.py` learned the hard
    way, that a fixed bonus is invisible in a blowout-margin week and
    dominant in a coin-flip week unless it scales with the decision itself.

    Unlike the draft, the primary dial is `spice_level` (1-4, see B7's
    docs/dev/SPICE.md), not the dozen-plus raw weights it resolves to. The
    reason is explicit: weather and Vegas signals alone mostly agree with
    consensus on a calm week with no bad forecast and no lopsided game —
    which would make the system read as "just follow the platform" more
    often than not. `volatility_weight` and `upside_lean_weight` exist
    specifically so a genuinely close start/sit call can still go to the
    higher-ceiling player on a placid week, which is what keeps the system
    from collapsing to the safe, boring answer.
    """

    # Where this week's researched intel lives. A missing file degrades to
    # "no status overrides, no weather/vegas adjustment, no notes" — the
    # optimizer still runs on projections alone.
    weekly_intel_file: str = ""  # e.g. "weekly/week-03.yml"; set per run

    # DEPRECATED as a user-facing dial (B10). The old 1-4 ladder bundled two
    # unrelated ideas — WHICH features are on, and HOW HARD each is turned up
    # — so "I want Kalshi odds" also cost you the validated weather and
    # volatility values. Level 3 (the only cell ever validated out of sample)
    # is now the fixed baseline; `use_untested_features` below is the feature
    # switch, and the Settings page's sliders are the intensity control.
    #
    # A `season.spice_level: N` key still WORKS — it selects
    # `SPICE_PRESETS[N]` as the baseline instead of `SEASON_BASELINE` — but
    # `_season_from_dict` warns, and the GUI strips the key on the next save.
    # It survives because `scripts/backtest_{lineup,season,tune}.py` still
    # address the presets by level and docs/dev/SPICE.md's evidence record is
    # written in levels.
    spice_level: int | None = None

    # B10 -- the one remaining user-facing switch. False (the default) forces
    # every dial in `SEASON_UNTESTED_DIALS` to exactly 0.0; True lets each
    # take its value. FEATURES, not intensity: it never touches an
    # evidence-backed weight (`weather_weight` stays at the baseline 0.25,
    # not the old level-4 0.38). Turning a dial UP is what the sliders are for.
    #
    # Nothing in the engine reads this field -- `_season_from_dict` resolves
    # it into concrete weights at load time, so `ffbot/week.py` and
    # `ffbot/report.py` keep reading `cfg.season.kalshi_weight` exactly as
    # before. It lives on the dataclass so `_construct` accepts the key and
    # `ffbot/week_log.py` can stamp it into the tuning record.
    use_untested_features: bool = False

    # --- Derived weights ------------------------------------------------
    # Each defaults to `SEASON_BASELINE` (the old level-3 preset) at load
    # time; a key in config.yml or config.local.yml pins that one signal
    # without touching the rest. The Settings page writes exactly these keys.

    # Weather: how much a bad-weather multiplier can discount a player's
    # weekly score, as a fraction of that week's decision gap.
    # `wind_threshold_mph` / `precip_threshold_pct` are where the discount
    # starts applying at all — below threshold is a genuine no-op, not a
    # small effect, because a 6mph breeze is not weather. Kickers and
    # pass-heavy positions (QB/WR/TE) take the full discount; RBs take
    # `rb_weather_relief` of it, since bad weather typically shifts game
    # plans toward the run rather than killing offense outright.
    weather_weight: float = 0.0
    wind_threshold_mph: float = 15.0
    precip_threshold_pct: float = 50.0
    rb_weather_relief: float = 0.5

    # Vegas implied-total tilt: teams projected to score heavily get a
    # ceiling lift for their offensive skill positions; teams projected to
    # allow few points get the same lift for DEF. Note the inversion — a
    # defense's own team's implied total is irrelevant to it; the
    # OPPONENT's is what matters.
    vegas_weight: float = 0.0

    # Game-script tilt from the SPREAD (team_total - opp_total), orthogonal
    # to the implied-total tilt above: two players with an identical team
    # total have opposite outlooks as a 10-point favorite vs. a 10-point
    # underdog -- the favorite runs clock (RB volume up, pass volume down),
    # the underdog throws from behind (QB/WR volume up, RB down).
    # `game_script_scale` is the point margin at which the multiplier
    # reaches its full swing; `game_script_weight` is that swing's size, as
    # a fraction of a player's own points. Needs no new data -- team_total
    # and opp_total are already computed everywhere GameInfo is.
    #
    # RETIRED, not just disabled -- do not raise this above 0.0 without a
    # fresh backtest. B6 found every positive weight a confirmed loss
    # (weight 0.30: test delta -1.570, 95% CI [-2.40, -0.74]) and negative
    # weights degrading just as monotonically -- symmetric degradation in
    # both directions, ruling out a sign error. B5 tested the leading
    # hypothesis directly (garbage-time volume keeping a blown-out
    # favorite's WR productive despite the "run more, pass less" theory
    # this term encodes) by zeroing the QB/WR/TE discount via
    # `game_script_underdog_scale` below and sweeping weight x scale on
    # train (2021-2023, 300 rosters/week): holding weight and
    # `favorite_scale` fixed, harm rises monotonically as `underdog_scale`
    # climbs 0 -> 0.5 -> 1 (weight 0.30, favorite_scale=1: train delta
    # +0.126 -> -0.135 -> -1.741) -- confirms the pass-catcher discount is
    # the harmful component, exactly as hypothesized. But dropping it only
    # moves the term from confirmed loss to statistically indistinguishable
    # from zero (favorite_scale=1, underdog_scale=0, weight=0.15: train
    # delta +0.034, 95% CI [-0.43, +0.46] -- crosses zero); no cell in the
    # sweep cleared zero on the positive side. Diagnosis confirmed, fix
    # applied, but "does no harm" is not "worth turning on" -- retiring at
    # 0.0 rather than shipping a noise-floor result. See docs/dev/BACKTEST.md's
    # B5 section for the full sweep.
    game_script_weight: float = 0.0
    game_script_scale: float = 10.0

    # Independent multipliers on the two HALVES of `GAME_SCRIPT_LEAN`
    # (`week.py`) -- `favorite_scale` scales the positive leans (RB, DEF),
    # `underdog_scale` scales the negative ones (QB, WR, TE). Both default
    # to 1.0, reproducing the original single-lean-table behavior exactly
    # (a bit-identical no-op at those defaults, same as `game_script_weight
    # == 0.0` already is regardless of these). Kept, even though
    # `game_script_weight` above is retired, because they're what made the
    # retirement sweep possible at all (`--grid game_script_underdog_scale=0`
    # instead of a source edit) and cost nothing to leave in place -- a
    # future session revisiting this needs them again either way.
    game_script_favorite_scale: float = 1.0
    game_script_underdog_scale: float = 1.0

    # Boom/bust lean: on a close start/sit call, prefer the researched
    # higher-variance player. Drawn from the same `adp_spread`-style
    # cross-source disagreement idea as the draft's volatility term, applied
    # weekly (projection disagreement across sources, when available, else
    # researched boom/bust notes).
    volatility_weight: float = 0.0

    # How much researched `upside` (breakout/spike-week potential, distinct
    # from availability risk) can tip a close call toward the flagged player.
    upside_lean_weight: float = 0.0

    # How much recent usage/opportunity TREND (target share / air-yards
    # share, via WOPR) can tip a close call, same additive-fraction-of-scale
    # shape as volatility/upside_lean -- see `week.usage_score` and
    # `ffbot.history.signals.usage_form`, the historical provider that
    # populates it. Reachable live too: a `usage_trend: 0-100` key under a
    # player's `weekly/week-NN.yml` entry (see `week._parse_player_entry`).
    # 0.0 is a no-op.
    usage_weight: float = 0.0

    # How much recent SCORING momentum (points, not opportunity) vs. season
    # average can tip a close call -- the direct "hot player stays hot"
    # question, tested against `usage_weight` above as its role-based
    # counterpart. See `week.momentum_score` and
    # `ffbot.history.signals.scoring_form`; reachable live via a `momentum:
    # 0-100` key in `weekly/week-NN.yml`. 0.0 is a no-op. B5's finding on
    # whether this or `usage_weight` carries more signal is in
    # docs/dev/BACKTEST.md.
    momentum_weight: float = 0.0

    # How much a player's ROLE trending up faster than their PRODUCTION (or
    # vice versa) can tip a close call -- see `week.divergence_score` and
    # `ffbot.history.signals.usage_divergence`; reachable live via a
    # `divergence: 0-100` key in `weekly/week-NN.yml`. 0.0 is a no-op.
    divergence_weight: float = 0.0

    # How much Kalshi's public NFL prop markets disagreeing with the
    # shipped projection (see `week.kalshi_score` and
    # `ffbot.markets.kalshi_nfl`) can tip a close call -- SPICE LEVEL 4
    # ONLY (see SPICE_PRESETS), never turned on by any lower level, on the
    # same "untested, not confirmed-harmful" basis `venue_disruption_weight`
    # is held to: Kalshi's NFL player-prop markets launched September 2025,
    # zero overlap with this repo's 2021-2024 backtest window, so there is
    # no train/test evidence at any level, positive or negative. Reachable
    # live via a `kalshi: 0-100` key in `weekly/week-NN.yml` too. 0.0 (the
    # default, and every level below 4) is an exact no-op AND skips the
    # fetch entirely -- see `ffbot.report.load_everything`'s guard, the same
    # "don't even ask" pattern `draft.demand_ahead`'s `block_weight == 0.0`
    # check uses.
    kalshi_weight: float = 0.0

    # Fetch and forward-log the weekly Kalshi prop signal to
    # `data/kalshi_log/` even while `kalshi_weight` is 0.0 -- data collection
    # only, never merged into a valuation. Without it the signal can never
    # accumulate the evidence that would justify weighting it (see
    # docs/dev/INSEASON-FINDINGS.md, W4). Off here (offline default);
    # config.yml ships it on.
    kalshi_forward_log: bool = False

    # Conditions volatility_weight/upside_lean_weight on how big an
    # underdog (favors variance) or favorite (favors floor) this week's
    # matchup makes you -- see `week.matchup_lean`/`_variance_multiplier`.
    # 0.0 (the default) is an exact no-op: the multiplier stays 1.0
    # regardless of the computed lean. Needs `league.yml`'s `my_opponent`
    # plus `league_rosters.yml` to produce a nonzero lean in the first
    # place; absent either, this stays a no-op even when nonzero.
    matchup_variance_weight: float = 0.0

    # Discount for a game flagged `international: true` in `weekly/week-NN.yml`
    # (see `GameInfo.international`) — unfamiliar time zone, travel, a smaller
    # crowd, whatever "not a typical NFL setting" turns out to mean for a given
    # game. Applies to BOTH teams' offensive skill positions (K/QB/WR/TE/RB;
    # DEF exempt, same reasoning as `weather_multiplier`), as a fraction of
    # that week's decision scale. Unlike weather/Vegas, there is still no real
    # evidence base for how much an international game actually moves output
    # — INCONCLUSIVE, not confirmed-harmful or confirmed-helpful, no train/
    # test season has ever isolated it. B7 (see docs/dev/SPICE.md) ships it at
    # level 4 ONLY on that basis: "use at your own risk" is explicitly defined
    # as "every feature, even untested ones, excluding only confirmed-harmful
    # weights" — the same reasoning `kalshi_weight` below is held to. 0.0 (the
    # default, and every level below 4) is an exact no-op.
    venue_disruption_weight: float = 0.0

    # How much a player's correlation with your LIVE head-to-head opponent's
    # actual started lineup this week can nudge a valuation, as a fraction
    # of decision scale — see `week.opponent_overlap`. Positive correlation
    # (a same-team QB/pass-catcher stack with one of their starters) is
    # discounted; negative correlation (your DEF facing their started skill
    # players) is rewarded. Needs a live opponent-starters fetch to be
    # anything but zero regardless of this weight (see
    # `ffbot.sleeper_standings.fetch_opponent_starters`,
    # `ffbot.report.load_everything`'s gated seam) — the fetch itself is
    # skipped entirely whenever this is 0.0 (the default), the same
    # "don't even ask" pattern `kalshi_weight` uses. Judgment-set, not
    # backtested: opponent starters are a live-league concept with no
    # historical-replay equivalent, same basis as `denial_weight`. Not in
    # any `SPICE_PRESETS` cell — a plain field left at its dataclass default
    # by `from_spice_level` at every level, so it never disturbs level 1's
    # bit-identical-control guarantee.
    opponent_correlation_weight: float = 0.0

    # How far to move THIS WEEK's projections onto the historically-fit
    # weekly rank->points curve (`weekly_curve` in the file named by
    # `draft.rank_calibration`). 0.0 (the default) is an exact no-op.
    #
    # The weekly half of the same defect `DraftConfig.rank_calibration`
    # documents: projections are better at ordering players than at spacing
    # them, and the spacing is what every ranking here actually reads. The
    # season board used for waiver/hold/drop valuation already inherits the
    # season curve automatically (`board.rescale_board_points` routes
    # through `_finalize_board`), so this field covers the one weekly
    # surface that board does NOT touch — the per-week numbers behind
    # start/sit and streaming.
    #
    # A separate curve from the season one on purpose, not the season curve
    # divided by 17: a season total averages away the weeks a player missed
    # or blew up, so the single-week distribution is far more top-heavy, and
    # boom weeks are exactly what a start/sit call turns on. Order-preserving
    # like its season sibling — it can only change spacing, never who
    # outranks whom within a position.
    rank_calibration_blend: float = 0.0

    # Which positions the weekly manager scans for a streaming upgrade —
    # K/DEF (the classic streamable spots) by default. Not spice-laddered
    # (a plain field, present at every level unchanged) — this is a roster-
    # shape fact, not a strategy dial. The GUI folds these results straight
    # into its "add/drop" recommendations rather than asking for positions
    # up front; `scripts/week_report.py --stream` still lets the CLI
    # override this per run.
    stream_positions: list[str] = field(default_factory=lambda: ["K", "DEF"])

    # Streaming K/DEF: blend fraction between season-long floor value (0.0)
    # and this week's pure matchup value (1.0) when ranking streaming
    # candidates — a streamer's whole point is that this week's matchup
    # dominates their season-long track record.
    streaming_weight: float = 0.5

    # Rest-of-season value blended into this week's number for waiver
    # ranking, so a one-week hot streak doesn't outrank a real weekly starter.
    # 0.0 = pure this-week value; 1.0 = pure ROS value.
    ros_blend: float = 0.5

    # `ros_blend` for a STREAMING position (`stream_positions`) only. `None`
    # falls back to `ros_blend`, reproducing the pre-existing behaviour
    # exactly.
    #
    # Why these positions are different, not just noisier: rest-of-season
    # value is something you ACQUIRE, and for a streamed position you never
    # acquire it. The counterfactual to holding this DEF all year is not "no
    # DEF all year" -- it is "whatever DEF is best next week," which costs
    # nothing to obtain. Crediting a DEF swap with half a season of value is
    # paying for an asset you will re-decide in seven days.
    #
    # That inflation is measurable and it is what surfaced the 2026-09-09
    # bad recommendation: the KC-over-Detroit row's rest-of-season half
    # (+1.3 season points, i.e. +0.08/wk) was the LARGER contributor, and at
    # ros_blend 0.5 the blended gain came out 3.75x the move's actual
    # this-week value of +0.2.
    #
    # 0.25 -- HALF the weighting a held position gets, not zero. Pure
    # this-week value (0.0) was tried first and INVERTS the board: on the
    # same live week-1 data it ranked Las Vegas (rest-of-season -2.0/wk,
    # VOR -29.2) above Kansas City on a +1.2-point weekly matchup edge,
    # i.e. cut a tier-3 defense for a tier-4 one to rent a single good
    # matchup. Reduce the dependence, don't remove it: you still have to HOLD
    # whoever you pick up, and the tool recommends one move, not a season of
    # churn. Ordering flips back at any value above ~0.03, so 0.25 sits with
    # a wide margin on the right side of both failure modes; and with
    # `claim_verdict`'s absolute slot cost in place the KC row is a HOLD at
    # every blend in [0, 0.5], so this dial is about which candidate ranks
    # first, not about suppressing that row. Same class of field as
    # `ros_blend` itself: a taste, hand-set once, no slider (see config.yml).
    stream_ros_blend: float | None = 0.25

    # An OPEN bench spot costs nothing to fill, so the plan fills it with the
    # best free-agent RB/WR (or TE when TE is not streamed) by rest-of-season
    # value even though he cannot crack this week's lineup -- the `gain <= 0`
    # bar exists to price a drop, and there is no drop. Off = the old
    # behaviour (an open spot stays open unless someone clears every bar).
    stash_open_spot: bool = True

    # Minimum blended gain a waiver/stream recommendation must clear to be
    # recommended AT ALL, as a fraction of this week's decision scale
    # (`week.decision_scale`), divided by how much of the position's
    # projected spread historically survives contact with reality (the
    # `predictiveness` block of `draft.rank_calibration`'s curve file --
    # absent or empty makes this a position-blind global floor). Consumed by
    # `policy.can_claim`, which owns the guardrail half of the waiver
    # decision the way `week.claim_verdict` owns the economics.
    #
    # The defect it exists for: every recommendation bar on the weekly path
    # was a bare `> 0.0` sign test, which recommends a +0.001 difference as
    # readily as a +50 one. Felt hardest at DEF/K, where B10 measured
    # projection-to-outcome correlation of 0.13-0.30 against 0.35-0.52 for
    # QB/RB/WR/TE, and where the 2026 week-1 live board's top 8 defenses
    # spanned under 1 point per week with four exact ties. A genuine need
    # (incumbent on bye/OUT/missing) is EXEMPT -- there is no "keep the
    # zero-point starter" alternative to compare against.
    #
    # 0.0 (the default) is an exact no-op, and that is where it ships. No
    # backtest evidence in either direction, and the code path that surfaced
    # the problem (`gameplan._stream_swap_rows`) is unreachable from every
    # harness that exists -- `backtest/season.py` never calls
    # `build_gameplan`. See docs/dev/BACKTEST.md's B15 for what would have to
    # be built to grade it. The structural fixes that shipped ON (the
    # absolute priority cost, `stream_ros_blend`, stream-row claim urgency)
    # are what actually addressed the reported row; this is a backstop for
    # the residual case of two genuinely scarce players separated by noise.
    noise_floor_weight: float = 0.0

    # How `week.waiver_candidates` ranks and pairs drops. "marginal" (the
    # default, and every level >= 2) is the VOR-aware machinery this module
    # has always used: `hold_margin`/`drop_cost` (replacement-subtracted
    # season-long lineup value, via `draft._depth_factors`) rank candidates
    # and choose a paired drop. "points" is the deliberately naive B7 level-1
    # mode -- rank purely by this week's raw projected points (live points
    # where covered, else `bp.points` prorated over the weeks remaining,
    # bye-zeroed), pair the drop by lowest projected points among droppable
    # players. `policy.can_drop`'s safety guardrails apply either way -- see
    # `week.waiver_candidates`'s own docstring for exactly what "points" mode
    # skips (replacement subtraction, `hold_margin`, `ros_blend`, the
    # `gain <= 0` filter). Set by `SPICE_PRESETS`, not hand-tuned.
    waiver_value_mode: str = "marginal"

    # How many top waiver/streaming candidates to show per position.
    recommend_count: int = 5

    # How many of the board's best-available free agents to scan per waiver
    # run. 150 comfortably covers every plausible claim; raise it only for an
    # unusually deep league.
    waiver_pool_size: int = 150

    # Floor on how many bench spots must stay classified STREAM regardless of
    # what `hold_margin` says — a taste for roster optionality, not a slot
    # count. 0 (the default) is a no-op; core/stream is otherwise entirely
    # derived, never hardcoded — see `week.classify_roster`.
    min_stream_spots: int = 0

    # Flat season-point bonus added to `hold_margin` for any roster entry
    # flagged `blocking: true` in roster.yml — an explicit, honest admission
    # that this hold is about denying a rival, not about your own lineup. Set
    # by `SPICE_PRESETS` (nonzero from level 2 up, the "tactical blocking"
    # feature B7's level-2 semantics call for) — unmeasured by any backtest
    # (`ffbot.backtest.season` never sets `blocking: true` on a synthetic
    # roster), so this is a judgment-set flat value, not a validated one. 0.0
    # (the default, and level 1) is a no-op; `hold_margin` cannot see denial
    # value on its own, since it is a function of your roster alone.
    blocking_hold_bonus: float = 0.0

    # Weight on denying a contested player to a rival, as a fraction of
    # decision scale — see `week.denial_value`. Set by `SPICE_PRESETS`
    # (nonzero from level 2 up, same "tactical...denial" feature as
    # `blocking_hold_bonus` above) — this needs `league_rosters.yml`
    # (imported rival rosters) to be anything but zero regardless of this
    # weight, and is unmeasured by any backtest (judgment-set). 0.0 (the
    # default, and level 1) is an exact no-op.
    denial_weight: float = 0.0

    # Flat boost added to a rival's `threat` (see `denial.threat`) when that
    # rival is `league.yml`'s `my_opponent` this week — a head-to-head
    # opponent's need is worth more than "some rival's" bubble-distance
    # alone captures, since denying them has a direct effect on your own
    # matchup. Set by `SPICE_PRESETS`, same level-2-up/judgment-set basis as
    # `denial_weight`. 0.0 (the default, and level 1) is an exact no-op;
    # also needs `my_opponent` set to be anything but zero.
    denial_opponent_boost: float = 0.0

    # How many playoff seeds away from your own a rival can be and still get
    # a proximity boost toward maximum `threat`, once the season has reached
    # its playoff push (the final few weeks of `regular_season_weeks`) — a
    # team fighting you directly for a seed is dangerous regardless of its
    # distance from the bubble itself. Set by `SPICE_PRESETS`, same
    # level-2-up/judgment-set basis as `denial_weight`. 0 (the default, and
    # level 1) disables this; also needs your own seed known (a `teams:`
    # entry matching `my_team`) to be anything but zero.
    denial_seed_window: int = 0

    # Waivers are always rolling-priority (no FAAB path exists). How
    # expensive spending your current priority is, as a fraction of
    # decision scale at priority 1 (most expensive) fading to `1/num_teams`
    # at the bottom of the list -- never to zero, since a last-place
    # priority still buys a guaranteed claim this week. See
    # `week.priority_option_cost` and `week.claim_verdict` (through week 1
    # of 2026 the code scaled this against the candidate's own gain instead,
    # contradicting this comment and making HOLD PRIORITY unreachable). Set by
    # `SPICE_PRESETS`, same level-2-up/judgment-set basis as `denial_weight`
    # above — level 1's naive "points" waiver mode skips this economic
    # reasoning entirely, same as it skips VOR. 0.0 (the default, and level
    # 1) means every claim costs nothing regardless of priority.
    priority_value: float = 0.3

    # Refuse a pure-denial claim (rostering someone you'd never start,
    # solely to keep a rival from getting him — see `denial.py`) when your
    # own rolling priority is this good or better. A denial hold has no
    # lineup value of its own to justify spending a genuinely valuable
    # priority position the way a real add does. Set by `SPICE_PRESETS`,
    # same level-2-up/judgment-set basis as `denial_weight`. 0 (the default,
    # and level 1) = no restriction; 3 refuses spending your top-3 priority
    # on denial alone.
    denial_priority_floor: int = 0

    # How many PURE-denial rows (a claim with no lineup value of its own —
    # see `denial.denial_candidates`) may survive into a single weekly
    # `ffbot.gameplan` run, after `denial_candidates`' own fungibility
    # discount and `dv > streaming_floor` bar have already run. Denial is
    # meant to be a rare, high-conviction call — "spend a claim purely to
    # keep this scarce player away from a contender" — not a routine
    # category with its own row budget the way ordinary adds get
    # `recommend_count`. 1 (the default) means at most the single best
    # denial candidate is ever shown. A plain field, not spice-laddered.
    denial_row_limit: int = 1

    # How many SPECULATIVE rows the weekly brief shows -- unrostered players
    # who lose to your worst rostered player on every horizon, listed anyway
    # because other managers are moving on them (`week.speculative_candidates`).
    # A row here carries no `net` and is never executable, so this budget is
    # entirely separate from `recommend_count`: a flier must never displace a
    # real upgrade. Above ~3 the section stops being "the league disagrees
    # with the math" and becomes a list of everyone who didn't qualify.
    # A plain field, not spice-laddered -- there is nothing to tune about a
    # row that changes no number, and a slider would imply otherwise.
    speculative_row_limit: int = 0

    @classmethod
    def from_spice_level(cls, level: int, **overrides) -> "SeasonConfig":
        """Build a SeasonConfig from the 1-4 dial, with any explicit field
        in `overrides` winning over the preset — the power-user escape hatch
        for tuning one signal without losing the rest of the level's shape.
        """
        if level not in SPICE_PRESETS:
            raise ValueError(
                f"spice_level must be 1-4, got {level} (the scale changed from 1-5 in B7 -- "
                "old 3/4 map to new 3, old 5 maps to new 4; see docs/dev/SPICE.md)"
            )
        fields = dict(SPICE_PRESETS[level])
        fields["spice_level"] = level
        fields.update(overrides)
        return cls(**fields)


# B7 re-derivation: rescaled from 5 levels to 4, with the ladder now
# organized around what a level FEELS like to a user rather than a pure
# information/variance split (see docs/dev/SPICE.md for the full audit, the
# feature-by-level matrix, and every backtest number this ladder rests on):
#
#   1 Baseline  -- blind highest-projected-points. No VOR-aware waivers (see
#     `waiver_value_mode`), no blocking/denial, no bye-collision awareness,
#     no over-stacking awareness, no outside data at all. What picking the
#     platform's own top players, with no strategy, looks like.
#   2 Tactician -- VOR/value-aware waivers, tactical blocking/denial, bye
#     awareness turn on. Deliberately NO outside data yet (weather/Vegas/
#     trend/Kalshi all stay at 0) -- matches this level's own definition.
#     These structural dials (`denial_weight` and its siblings,
#     `blocking_hold_bonus`, `priority_value`) have no backtest evidence
#     either way -- `ffbot.backtest.season` never exercises `blocking: true`
#     or denial, and there's no synthetic-roster equivalent -- so they're
#     judgment-set flat values from levels 2-4, not tuned per level.
#   3 Sharp     -- every EVIDENCE-BACKED outside feature turns on: this is
#     the old validated level 3 unchanged (weather/vegas/usage/momentum/
#     divergence at the exact values that cleared statistical significance
#     on both train (2021-2023, +0.392 pts, 95% CI [+0.11,+0.68]) and the
#     one held-out look at 2024 (+0.487, CI [+0.11,+0.88]) -- still the only
#     spice-ladder cell in this project's history to hold up out of sample.
#     A small, matched variance lean (volatility_weight = upside_lean_weight
#     = 0.05) rides along, also unchanged from the old validated cell.
#   4 Use at your own risk -- every feature this repo has, including
#     untested ones (Kalshi player props, venue_disruption_weight),
#     deliberately contrarian/high-variance, EXCLUDES ONLY CONFIRMED-HARMFUL
#     weights (never merely unproven ones). The info axis holds at its old
#     level-4 values (weather=0.38, vegas=0.32, usage=0.20, momentum=0.20,
#     divergence=0.10). volatility_weight/upside_lean_weight are B7's one
#     genuinely re-tuned pair: a 3x3 grid sweep (train 2021-2023, 400
#     rosters/week, all four signals) found the matched (0.60, 0.60) point
#     CONFIRMED negative (train delta -0.794, 95% CI [-1.39,-0.19], excludes
#     zero) -- so level 4 stops one notch short, at the LARGEST matched pair
#     whose train CI still includes zero: (0.45, 0.45), delta -0.311, CI
#     [-0.84, +0.21]. Negative point estimate, not confirmed harmful -- the
#     "use at your own risk" line this level is named for.
#     `matchup_variance_weight`/`kalshi_weight`/`venue_disruption_weight` are
#     all judgment-set at level 4: none is measurable by the lineup-only
#     replayer (`scripts/backtest_tune.py`'s own `LINEUP_INERT_FIELDS`
#     documents why for the first), and Kalshi has zero backtest-window
#     overlap by construction (launched Sept 2025).
#
# Level 1 is EXACTLY the control: every weight here is 0.0, which makes
# `week.adjusted_players` a bit-identical no-op (every multiplier collapses
# to 1.0, `spice_bonus` to 0.0) -- see
# `tests/test_config.py::TestSpiceLevelOne::test_is_bit_identical_to_control`.
# `waiver_value_mode` is the one non-float field: "points" (naive, level 1
# only) vs "marginal" (VOR-aware, levels 2-4) -- see that field's own
# docstring.
SPICE_PRESETS: dict[int, dict[str, Any]] = {
    1: dict(  # Baseline -- blind highest-projected-points, no tactics, no outside data at all.
        weather_weight=0.0, vegas_weight=0.0,
        volatility_weight=0.0, upside_lean_weight=0.0, matchup_variance_weight=0.0,
        usage_weight=0.0, momentum_weight=0.0, divergence_weight=0.0, kalshi_weight=0.0,
        venue_disruption_weight=0.0,
        streaming_weight=0.0, waiver_value_mode="points",
        blocking_hold_bonus=0.0, denial_weight=0.0, denial_opponent_boost=0.0,
        denial_seed_window=0, denial_priority_floor=0, priority_value=0.0,
    ),
    2: dict(  # Tactician -- VOR-aware waivers, blocking/denial/bye awareness. No outside data yet.
        weather_weight=0.0, vegas_weight=0.0,
        volatility_weight=0.0, upside_lean_weight=0.0, matchup_variance_weight=0.0,
        usage_weight=0.0, momentum_weight=0.0, divergence_weight=0.0, kalshi_weight=0.0,
        venue_disruption_weight=0.0,
        streaming_weight=0.65, waiver_value_mode="marginal",
        blocking_hold_bonus=1.5, denial_weight=0.15, denial_opponent_boost=0.15,
        denial_seed_window=2, denial_priority_floor=3, priority_value=0.3,
    ),
    3: dict(  # Sharp -- every evidence-backed outside feature; the one cell ever validated out-of-sample.
        weather_weight=0.25, vegas_weight=0.20,
        volatility_weight=0.05, upside_lean_weight=0.05, matchup_variance_weight=0.0,
        usage_weight=0.15, momentum_weight=0.15, divergence_weight=0.05, kalshi_weight=0.0,
        venue_disruption_weight=0.0,
        streaming_weight=0.80, waiver_value_mode="marginal",
        blocking_hold_bonus=1.5, denial_weight=0.15, denial_opponent_boost=0.15,
        denial_seed_window=2, denial_priority_floor=3, priority_value=0.3,
    ),
    4: dict(  # Use at your own risk -- every feature, including untested; excludes only confirmed-harmful.
        weather_weight=0.38, vegas_weight=0.32,
        volatility_weight=0.45, upside_lean_weight=0.45, matchup_variance_weight=0.60,
        usage_weight=0.20, momentum_weight=0.20, divergence_weight=0.10, kalshi_weight=0.15,
        venue_disruption_weight=0.10,
        streaming_weight=0.95, waiver_value_mode="marginal",
        blocking_hold_bonus=1.5, denial_weight=0.15, denial_opponent_boost=0.15,
        denial_seed_window=2, denial_priority_floor=3, priority_value=0.3,
    ),
}


# B10 -- the shipped weekly defaults, and the one switch left on top of them.
# See `DRAFT_BASELINE` above for the full rationale; this is its weekly twin.
#
# `SEASON_BASELINE` is the old level 3: the only cell in this project's
# history to hold up out of sample (train 2021-2023 +0.392 pts, 95% CI
# [+0.11,+0.68]; held-out 2024 +0.487, CI [+0.11,+0.88]).
#
# `SEASON_UNTESTED_DIALS` is exactly `{k : L3 == 0 and L4 != 0}` -- three
# dials with no evidence in either direction: `kalshi_weight` (markets
# launched Sept 2025, zero backtest-window overlap), `venue_disruption_weight`
# (inconclusive -- no train/test season has ever isolated it), and
# `matchup_variance_weight` (structurally unmeasurable by the lineup-only
# replayer). It deliberately EXCLUDES level 4's other moves -- weather
# 0.25->0.38, the volatility/upside_lean climb to 0.45 whose own grid sweep
# found the next notch up confirmed-negative -- because those are intensity,
# and intensity is now a slider.
SEASON_BASELINE: dict[str, Any] = dict(SPICE_PRESETS[3])
SEASON_UNTESTED_DIALS: dict[str, Any] = {
    "kalshi_weight": 0.15,
    "venue_disruption_weight": 0.10,
    "matchup_variance_weight": 0.60,
}


def _season_from_dict(raw: dict[str, Any]) -> SeasonConfig:
    """Build the season block: `SEASON_BASELINE`, then any explicit key in
    `raw` pinning that one signal, then the `use_untested_features` gate --
    see `_resolve_block` for why the gate runs last.

    This is what lets `weather_weight: 0.0` alone mean "the shipped defaults,
    but don't touch me about the weather" without hand-copying the other
    seventeen numbers.
    """
    return _resolve_block(
        raw,
        block="config.yml [season]",
        presets=SPICE_PRESETS,
        baseline=SEASON_BASELINE,
        untested=SEASON_UNTESTED_DIALS,
        dataclass_cls=SeasonConfig,
    )


# --- League scoring (league.yml) --------------------------------------------
#
# What the league actually pays for a stat, as distinct from everything
# above — none of which is about scoring rules at all. Lives in its own file
# (see `LeagueScoring.load`) rather than a config.yml block: it's a fact
# about the league set once, not something to "tune freely mid-season," and
# it wants to be machine-regenerated wholesale from Yahoo's settings once the
# API lands, which isn't safe to do to a block inside a hand-narrated file.
#
# A missing/unset league (`Config.league is None`) is an exact no-op — the
# board keeps FantasyPros' own consensus points untouched. See
# `ffbot/scoring.py` for the math and `ffbot/board.py`'s `apply_league_scoring`
# for where it hooks in.


@dataclass(frozen=True)
class Tier:
    """One step of a step-function scoring ladder (e.g. points allowed):
    `points` applies to any value <= `max`."""

    max: float
    points: float


@dataclass(frozen=True)
class DistanceBand:
    """One band of a distance-scored ladder (e.g. field goals)."""

    min: float
    max: float
    points: float


@dataclass
class PassingScoring:
    yards_per_point: float = 25.0
    td: float = 4.0
    int: float = -2.0
    two_pt: float = 2.0


@dataclass
class RushingScoring:
    yards_per_point: float = 10.0
    td: float = 6.0
    two_pt: float = 2.0


@dataclass
class ReceivingScoring:
    yards_per_point: float = 10.0
    td: float = 6.0
    reception: float = 1.0  # PPR value; 0.5 = half-PPR, 0.0 = standard
    two_pt: float = 2.0
    # Position-specific reception value (e.g. {"TE": 1.5} for TE-premium)
    # overrides `reception` for that position only.
    reception_by_position: dict[str, float] = field(default_factory=dict)


@dataclass
class MiscScoring:
    fumble_lost: float = -2.0
    off_fumble_return_td: float = 0.0


@dataclass
class BonusScoring:
    """Big-play bonuses. Two different shapes live here, not one:

    `pass_completion_40plus`/`rush_40plus`/`rec_40plus` are per-PLAY bonuses
    (a 40+ yard completion/rush/reception, TD or not) — Sleeper's live
    projection feed carries a direct count for each (`pass_cmp_40p`/
    `rush_40p`/`rec_40p`), so these ARE modeled: see `StatLine` and
    `score_statline` in `ffbot/scoring.py`.

    `rush_td_40plus`/`rec_td_40plus`/`pass_td_40plus`/`rush_td_50plus`/
    `rec_td_50plus`/`pass_td_50plus` are TD-DISTANCE bonuses ("+N over the
    base TD value for a 40+/50+ yard score") — no export column, live or
    historical, carries which specific TDs were long ones, so these stay
    declared-only, purely so `unmodeled_rules` can warn about them by name.
    """

    pass_completion_40plus: float = 0.0
    rush_40plus: float = 0.0
    rec_40plus: float = 0.0
    rush_td_40plus: float = 0.0
    rec_td_40plus: float = 0.0
    pass_td_40plus: float = 0.0
    rush_td_50plus: float = 0.0
    rec_td_50plus: float = 0.0
    pass_td_50plus: float = 0.0


@dataclass
class KickingScoring:
    pat_made: float = 1.0
    pat_missed: float = 0.0
    fg_made: float = 3.0  # flat fallback when fg_by_distance is empty
    fg_missed: float = 0.0

    # Distance-tiered FG scoring. Empty = flat `fg_made` for every make.
    fg_by_distance: list[DistanceBand] = field(default_factory=list)

    # League-wide historical share of attempts per band, keyed "min-max"
    # (e.g. "40-49") matching `fg_by_distance`'s own bands. Used to estimate
    # a per-FG expected value when the export carries no distance split —
    # see `scoring._fg_value_per_kick`.
    fg_distance_mix: dict[str, float] = field(default_factory=dict)

    # Distance-tiered miss penalty. No export column carries a distance
    # split on misses at all, so this is declared for `unmodeled_rules` only.
    fg_missed_by_distance: list[DistanceBand] = field(default_factory=list)


@dataclass
class DefenseScoring:
    sack: float = 1.0
    interception: float = 2.0
    fumble_recovery: float = 2.0
    forced_fumble: float = 0.0
    touchdown: float = 6.0
    safety: float = 2.0
    block_kick: float = 0.0
    extra_point_returned: float = 0.0
    three_and_outs: float = 0.0

    # A kick/punt-return TD, distinct from `touchdown` above -- some leagues
    # (via Sleeper's `st_td` key) score these separately from the combined
    # `def_st_td`/`def_td` figure `touchdown` already covers. Additive, not
    # a replacement: `score_statline` sums both fields, since a league that
    # only sets one of the two keys should get exactly that one rule.
    special_teams_td: float = 0.0

    # Step-function points-allowed ladder. Empty = not scored at all, which
    # is what every FantasyPros DEF projection assumes by default.
    points_allowed: list[Tier] = field(default_factory=list)

    # Per-game standard deviation of points allowed, for integrating
    # `points_allowed` over a distribution rather than a flat per-game
    # average — see `scoring._points_allowed_per_game`. 0.0 collapses to the
    # simpler point-estimate version.
    points_allowed_stdev: float = 0.0

    yards_allowed: list[Tier] = field(default_factory=list)  # not scored unless set


@dataclass(frozen=True)
class TeamStanding:
    """One rival's curated standings row — small and hand-edited, unlike
    `league_rosters.yml`'s generated roster import. Update it weekly (or
    whenever it drifts); `denial.py` degrades gracefully when a team
    referenced in `league_rosters.yml` has no matching entry here.
    """

    name: str  # must match a team key in league_rosters.yml's teams:
    record: str = ""
    seed: int | None = None
    waiver_priority: int | None = None  # rolling leagues; lower = earlier in line
    eliminated: bool = False  # locked out of waivers in leagues with lock_eliminated_teams


@dataclass
class LeagueScoring:
    """The league's real scoring rules and a few structural facts about it
    that valuation code needs (playoff shape, standings). Waivers are always
    rolling-priority — see `SeasonConfig.priority_value` — there is no
    FAAB path (removed; this repo's own league never used it).

    Every numeric default here matches a conventional Yahoo redraft league,
    so a `league.yml` only needs to state where it *differs*. Compare
    `LeagueScoring.fantasypros_default()`, which is not this — it is the
    fixed, reverse-engineered set of rules FantasyPros' own exports are
    built under, used only to compute the coverage residual self-check in
    `board.py`.
    """

    name: str = ""
    source: str = ""  # provenance note, e.g. "Yahoo settings page, 2026-08-09"
    games_per_season: int = 17
    regular_season_weeks: int = 14
    playoff_teams: int = 0
    lock_eliminated_teams: bool = False

    # Standings — curated, not generated (compare league_rosters.yml, which
    # is). Empty by default; `denial.py`'s functions are all exact no-ops
    # with no teams here, same as every other optional research input.
    week: int | None = None
    my_team: str = ""

    # Your head-to-head opponent THIS week — curated weekly, like `week:`
    # itself. Feeds `season.denial_opponent_boost`: a rival named here is a
    # known, specific threat to you this week, not just "some rival" at
    # whatever bubble-distance their seed implies. "" (the default) is a
    # no-op — `denial.threat` never fires the opponent boost with nothing to
    # match against.
    my_opponent: str = ""

    teams: list[TeamStanding] = field(default_factory=list)

    passing: PassingScoring = field(default_factory=PassingScoring)
    rushing: RushingScoring = field(default_factory=RushingScoring)
    receiving: ReceivingScoring = field(default_factory=ReceivingScoring)
    misc: MiscScoring = field(default_factory=MiscScoring)
    bonuses: BonusScoring = field(default_factory=BonusScoring)
    kicking: KickingScoring = field(default_factory=KickingScoring)
    defense: DefenseScoring = field(default_factory=DefenseScoring)

    # Sleeper's raw `scoring_settings` for this league (`{stat_key: points}`).
    # When set, any row carrying Sleeper's raw stats is scored by
    # `scoring.score_sleeper_stats` -- exactly the number the Sleeper app
    # shows -- instead of through a `StatLine`. `report.load_everything`
    # replaces it with the live settings every run; the copy
    # `scripts/init_league.py` writes into league.yml is the offline fallback.
    sleeper_scoring_settings: dict[str, float] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | Path) -> "LeagueScoring | None":
        """Missing file -> None, same contract as `intel.yml`: a league that
        hasn't been transcribed yet leaves the board bit-identical rather
        than failing. An empty/falsy `path` is the same no-op, checked
        before `Path(path)` since `Path("")` resolves to the cwd (`.`),
        which `.exists()` reports True for -- see `intel.load_intel`'s
        identical guard for the bug this avoids."""
        if not path:
            return None
        p = Path(path)
        if not p.exists():
            return None
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ConfigError(f"{p}: expected a mapping at the top level")
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "LeagueScoring":
        kicking_raw = raw.get("kicking") or {}
        defense_raw = raw.get("defense") or {}
        waiver_type = raw.get("waiver_type")
        if waiver_type is not None and str(waiver_type) != "rolling":
            warnings.warn(
                f"league.yml: 'waiver_type: {waiver_type}' is no longer read — "
                "FAAB support has been removed and every league is treated as "
                "rolling-priority (see SeasonConfig.priority_value). Remove "
                "this key.",
                DeprecationWarning,
                stacklevel=3,
            )
        return cls(
            name=str(raw.get("name", "")),
            source=str(raw.get("source", "")),
            games_per_season=int(raw.get("games_per_season", 17)),
            regular_season_weeks=int(raw.get("regular_season_weeks", 14)),
            playoff_teams=int(raw.get("playoff_teams", 0)),
            lock_eliminated_teams=bool(raw.get("lock_eliminated_teams", False)),
            week=raw.get("week"),
            my_opponent=str(raw.get("my_opponent", "")),
            my_team=str(raw.get("my_team", "")),
            teams=[
                _construct(TeamStanding, "league.yml [teams]", t)
                for t in raw.get("teams") or []
            ],
            passing=_construct(PassingScoring, "league.yml [passing]", raw.get("passing") or {}),
            rushing=_construct(RushingScoring, "league.yml [rushing]", raw.get("rushing") or {}),
            receiving=_construct(ReceivingScoring, "league.yml [receiving]", raw.get("receiving") or {}),
            misc=_construct(MiscScoring, "league.yml [misc]", raw.get("misc") or {}),
            bonuses=_construct(BonusScoring, "league.yml [bonuses]", raw.get("bonuses") or {}),
            kicking=_construct(
                KickingScoring,
                "league.yml [kicking]",
                {
                    **kicking_raw,
                    "fg_by_distance": [
                        _construct(DistanceBand, "league.yml [kicking.fg_by_distance]", b)
                        for b in kicking_raw.get("fg_by_distance") or []
                    ],
                    "fg_missed_by_distance": [
                        _construct(DistanceBand, "league.yml [kicking.fg_missed_by_distance]", b)
                        for b in kicking_raw.get("fg_missed_by_distance") or []
                    ],
                },
            ),
            defense=_construct(
                DefenseScoring,
                "league.yml [defense]",
                {
                    **defense_raw,
                    "points_allowed": [
                        _construct(Tier, "league.yml [defense.points_allowed]", t)
                        for t in defense_raw.get("points_allowed") or []
                    ],
                    "yards_allowed": [
                        _construct(Tier, "league.yml [defense.yards_allowed]", t)
                        for t in defense_raw.get("yards_allowed") or []
                    ],
                },
            ),
            sleeper_scoring_settings={
                str(k): float(v)
                for k, v in (raw.get("sleeper_scoring_settings") or {}).items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            },
        )

    @classmethod
    def fantasypros_default(cls) -> "LeagueScoring":
        """The scoring FantasyPros' own projection exports are built under,
        reverse-engineered from their published point totals: full PPR,
        4-point passing TDs, -1 INT, flat 3-point FGs, and DEF scored on
        sack/INT/FR/TD/safety only — points allowed contributes nothing.

        Used only as the baseline for the coverage-residual self-check
        (`points_fp - score_statline(stats, fantasypros_default())`, which
        should be ~0 for a correctly-parsed row) — never as a fallback for
        an unset `league.yml`, which stays `None` and leaves the board
        untouched instead.
        """
        return cls(
            passing=PassingScoring(yards_per_point=25, td=4, int=-1, two_pt=0),
            rushing=RushingScoring(yards_per_point=10, td=6, two_pt=0),
            receiving=ReceivingScoring(yards_per_point=10, td=6, reception=1.0, two_pt=0),
            misc=MiscScoring(fumble_lost=-2, off_fumble_return_td=0),
            bonuses=BonusScoring(),
            kicking=KickingScoring(pat_made=1.0, pat_missed=0.0, fg_made=3.0, fg_missed=0.0),
            defense=DefenseScoring(
                sack=1.0, interception=2.0, fumble_recovery=2.0, forced_fumble=0.0,
                touchdown=6.0, safety=2.0, block_kick=0.0, extra_point_returned=0.0,
                three_and_outs=0.0, points_allowed=[], points_allowed_stdev=0.0, yards_allowed=[],
            ),
        )


def _warn_if_capacity_mismatch(roster_positions: dict[str, int], draft_raw: dict[str, Any]) -> None:
    """Warn (never raise) when `draft.rounds` doesn't match the roster's own
    starter+bench capacity (IR excluded — see `models.roster_capacity`).
    Keeper leagues and deliberate IR-stash strategies legitimately break this
    identity, so it is a nudge, never a validation gate.
    """
    rounds = draft_raw.get("rounds")
    if rounds is None:
        return
    starters = sum(c for slot, c in roster_positions.items() if slot != BENCH and slot not in IR_SLOTS)
    bench = roster_positions.get(BENCH, 0)
    capacity = starters + bench
    if int(rounds) != capacity:
        warnings.warn(
            f"config.yml: draft.rounds ({rounds}) does not match roster_positions' "
            f"starters+bench ({capacity} = {starters} starters + {bench} bench, IR excluded) — "
            "fine for a keeper league or a deliberate IR-stash strategy, otherwise probably a typo",
            stacklevel=3,
        )


# Official NFL injury-report and transaction sources: the league and all 32
# team sites. Unattended research may only set a `status` backed by one of
# these (see ffbot/research.py); anything else stays a note.
OFFICIAL_SOURCE_DOMAINS: tuple[str, ...] = (
    "nfl.com",
    "azcardinals.com", "atlantafalcons.com", "baltimoreravens.com", "buffalobills.com",
    "panthers.com", "chicagobears.com", "bengals.com", "clevelandbrowns.com",
    "dallascowboys.com", "denverbroncos.com", "detroitlions.com", "packers.com",
    "houstontexans.com", "colts.com", "jaguars.com", "chiefs.com",
    "raiders.com", "chargers.com", "therams.com", "miamidolphins.com",
    "vikings.com", "patriots.com", "neworleanssaints.com", "giants.com",
    "newyorkjets.com", "philadelphiaeagles.com", "steelers.com", "49ers.com",
    "seahawks.com", "buccaneers.com", "tennesseetitans.com", "commanders.com",
)


@dataclass
class ResearchConfig:
    """Unattended weekly research for `scripts/autorun.py` -- a headless
    Claude Code run that writes weekly/week-NN.yml before a check reads it.
    See `ffbot/research.py` for the guardrails. Off by default: it needs a
    logged-in Claude Code CLI and spends Claude usage on every run."""

    enabled: bool = False
    claude_path: str = ""  # blank = `claude` on PATH, then ~/.local/bin
    full_timeout_minutes: float = 30.0
    slot_timeout_minutes: float = 15.0
    # LEGACY, and read only when `autorun.looks` is empty: the single
    # research pass this grew out of. It was research-ONLY -- its push
    # carried the research status line and nothing else, no lineup and no
    # adds -- and the manager's call (2026-09-19) is that every slot before
    # the slate is a look at the ROSTER that happens to research first. The
    # slots moved to `autorun.looks`, which owns both the schedule and the
    # message; these two keys stay so an older config still gets its Friday
    # pass instead of silently losing it.
    injury_report_weekday: str = "fri"
    injury_report_hour: int = 17
    official_source_domains: list[str] = field(default_factory=lambda: list(OFFICIAL_SOURCE_DOMAINS))
    # The CLI login expires silently; `autorun` probes it this often while it
    # works, and every poll while it is broken (pushing at most every
    # `auth_nag_hours`). 0 turns the probe off.
    auth_check_hours: float = 6.0
    auth_nag_hours: float = 3.0


@dataclass
class GradeConfig:
    """The Tuesday-morning projection grade for `scripts/autorun.py` -- see
    `ffbot/week_grade.py` and `scripts/grade_week.py`.

    It grades the week just finished and PROPOSES a dial change, never makes
    one: a family (weather, Vegas, ...) earns a proposal only with at least
    `min_weeks` weeks and `min_games` games of evidence whose interval
    (mean per-game error removed, +/- `z` standard errors) excludes zero.
    Counted per GAME, because every player in a game shares its weather and
    its line -- week 1 of 2026's four bad wind rows were one bad input. Off
    in code; config.yml ships it on (it is read-only against Sleeper)."""

    enabled: bool = False
    weekday: str = "tue"
    hour: int = 8  # local; Monday night's game is long over, the waiver check is tonight
    min_weeks: int = 4
    min_games: int = 8
    z: float = 1.96


@dataclass
class AutorunConfig:
    """When `scripts/autorun.py`'s calendar checks fire, local time. The
    pre-kickoff checks come from the live NFL schedule and need no
    configuring; the Friday research pass and the Tuesday grade have their
    own blocks (`research:`, `grade:`).

    `waiver_weekday`/`waiver_hour`: the WAIVER CLAIMS check -- the evening
    before the league's weekly waiver run, when every player who played is
    on waivers and the question is what to spend rolling priority on. Its
    message carries claims (each with an ordered fallback) and what to wait
    for; no lineup advice, since no game is near. `--waiver-weekday` and
    `--waiver-hour` on the command line override these.

    `post_waiver_*`: the FREE-AGENT check the morning after the run -- what
    happened to your claims, and which players not worth a claim are worth
    a free pickup now. Off in code; config.yml ships it on. Keep the hour
    after the run (`waiver_status_source.weekly_run_time_et`, about 3am ET).

    `looks`: the DUE-DILIGENCE looks -- `{weekday: local hour}`, one entry
    per slot (config.yml ships `{fri: 19, sat: 18}`). Each one researches
    the week and then pushes the same lineup-and-adds body a pre-kickoff
    check sends, because the action is the same action: what changed in the
    last day, and what to do about it before the slate.

    Both shipped hours are set by when the information actually exists.
    Friday 19:00 is after the last final game-status report files -- a
    west-coast team practising to 4pm PT files at 18:00 local time here, so
    the 17:00 this used to run at systematically missed six teams. Saturday
    18:00 is after the 4pm ET practice-squad elevation deadline and, more
    importantly, ~18 hours from a noon kickoff rather than Friday's ~43:
    inside the range where a weather forecast is worth acting on at all
    (week 1's JAX-CLE wind cut, off a researched gust, benched a QB who
    scored 26). A free agent is still an instant add either evening, so
    both are real chances to act.

    Empty in code, and an empty `looks` falls back to the one legacy slot in
    `research.injury_report_weekday`/`_hour`. `--look fri=19` (repeatable)
    overrides the whole mapping.
    """

    waiver_weekday: str = "tue"
    waiver_hour: int = 20
    post_waiver_enabled: bool = False
    post_waiver_weekday: str = "wed"
    post_waiver_hour: int = 7
    looks: dict = field(default_factory=dict)


@dataclass
class NotifyConfig:
    """Outbound push for `scripts/autorun.py`'s unattended runs — a fired
    trigger (Tuesday waiver claims, Wednesday free agents, ~1h pre-kickoff)
    that produces an actionable recommendation (a real lineup move, a waiver
    candidate worth an actual `CLAIM`, a free agent worth adding) sends a
    push notification, since the whole point of an unattended run is that
    nobody is watching the terminal when it fires.

    `"off"` (the default) is an exact no-op — `ffbot.notify.send` never even
    builds a request. `"ntfy"` posts to a free, no-signup push topic
    (https://ntfy.sh — install the app, pick a private random topic name,
    subscribe to it there, then set `ntfy_topic` in config.local.yml; a
    public server means the topic name IS the secret, so never commit a
    real one to config.yml). `"toast"` fires a local Windows notification
    (PowerShell) instead — no phone, no external service, but only seen if
    you're at the machine when it fires. `"both"` fans out to each.

    A delivery failure on either channel degrades to a printed stderr
    warning, never a crash — same contract as every other live seam in this
    repo, just outbound instead of inbound (see `ffbot/notify.py`).
    """

    channel: str = "off"  # "off" | "ntfy" | "toast" | "both"
    ntfy_server: str = "https://ntfy.sh"
    ntfy_topic: str = ""

    # A CLAIM-worthy waiver candidate only triggers a notification when its
    # `net` (season points, same number `waivers.candidates[].net` already
    # ranks by) is at least this — a HOLD-priority-only week (every
    # candidate's claim cost exceeds its value) should stay quiet, not buzz
    # your phone for something not worth spending priority on.
    # See config.yml's narration. 2.0 season points, judgment-set: a
    # notification gate is not a valuation and no harness here models one.
    min_waiver_net: float = 2.0

    # Also notify on a pre-kickoff check that found NOTHING to do -- an "all
    # clear" naming the starters about to lock, the lineup's projected
    # total, the closest call the plan declined, and whether every live data
    # source actually answered. Without it a quiet phone is ambiguous
    # between "the model ran and there was nothing to change" and "the model
    # never ran" -- which is exactly what prompted it: on 2026-09-10 the
    # 18:47 check ran correctly, found nothing, and was indistinguishable
    # from a dead task. With it, the ABSENCE of the message is the failure
    # signal. Every scheduled check: a pre-kickoff check's all-clear names
    # the starters locking, the waiver-claims check says no claim is worth
    # your priority (the manager's call, 2026-09-15 -- the one night that
    # check exists for, silence read as a dead task), and the free-agent
    # check says nothing is worth adding. Inert while `channel` is "off".
    heartbeat: bool = True

    # Whether an IR move on its own (park an IR-eligible player to free a
    # bench spot, with no add riding on it) wakes the phone. It is free and
    # executable, like a lineup move. Activating a player whose IR tag has
    # lapsed always notifies: Sleeper blocks every transaction until he is
    # moved out.
    ir_moves_wake: bool = True


@dataclass
class Config:
    # Sleeper league identity/cache behavior — see `SleeperConfig`. Replaces
    # the old top-level `league_id`/`team_key` (Yahoo concepts requiring
    # OAuth to resolve); `Config.from_dict` still honors those two keys as a
    # deprecated fallback into `sleeper.league_id` for one migration window.
    sleeper: SleeperConfig = field(default_factory=SleeperConfig)

    # When true, every action is computed and logged but never sent live.
    # Sleeper's public API has no write capability at all (see
    # docs/REFERENCE.md) — this stays meaningful only for a hypothetical
    # future write path, and defaults on since none exists today.
    dry_run: bool = True

    # Act on a player only once their game is within this many minutes. Keeps
    # the frequent Actions ticks idempotent and cheap.
    lock_window_minutes: int = 45

    # League's starting-slot layout, e.g. {"QB": 1, "WR": 2, ..., "BN": 6}.
    # scripts/whoami.py prints this shape directly from Yahoo; the draft
    # assistant needs it before that call is available, so it also lives
    # here as a config default.
    roster_positions: dict[str, int] = field(
        default_factory=lambda: {
            "QB": 1,
            "WR": 2,
            "RB": 2,
            "TE": 1,
            "W/R/T": 1,
            "K": 1,
            "DEF": 1,
            "BN": 6,
            "IR": 1,
        }
    )

    # How a missing weekly projection gets estimated — see `ProjectionConfig`.
    # Field renamed from `scoring` (see `ScoringConfig` alias above): this
    # block was never the league's scoring rules, which now live in
    # `LeagueScoring` / `league.yml`. The YAML key `scoring:` still loads
    # here via `_coerce_block`, with a deprecation warning.
    projection: ProjectionConfig = field(default_factory=ProjectionConfig)

    # WHERE weekly projection numbers come from — see `ProjectionSourceConfig`.
    # Named distinctly from `projection` above (not `projections`, its
    # obvious-but-dangerous plural) precisely because the two are easy to
    # confuse: one is HOW a missing projection gets estimated, the other is
    # WHERE the real numbers come from in the first place.
    projection_source: ProjectionSourceConfig = field(default_factory=ProjectionSourceConfig)

    # WHERE the roster's NAMES come from — see `RosterSourceConfig`.
    roster_source: RosterSourceConfig = field(default_factory=RosterSourceConfig)

    # WHERE each player's ACTUAL points-so-far come from — see
    # `SeasonStatsSourceConfig`. Descriptive only; never enters a valuation.
    season_stats_source: SeasonStatsSourceConfig = field(default_factory=SeasonStatsSourceConfig)

    # WHERE league.yml's standings block comes from — see `StandingsSourceConfig`.
    standings_source: StandingsSourceConfig = field(default_factory=StandingsSourceConfig)

    # WHERE the other 11 teams' rosters come from — see `LeagueRostersSourceConfig`.
    league_rosters_source: LeagueRostersSourceConfig = field(default_factory=LeagueRostersSourceConfig)

    # Free agent vs. waivers vs. game-locked -- see `WaiverStatusSourceConfig`.
    waiver_status_source: WaiverStatusSourceConfig = field(default_factory=WaiverStatusSourceConfig)
    waiver_demand_source: WaiverDemandSourceConfig = field(default_factory=WaiverDemandSourceConfig)
    form_source: FormSourceConfig = field(default_factory=FormSourceConfig)

    # Auto-fetched weather/odds, merged under weekly/week-NN.yml — see
    # `GameConditionsConfig`.
    game_conditions: GameConditionsConfig = field(default_factory=GameConditionsConfig)

    # Who may go on IR in this league -- see `IrRulesConfig`.
    ir_rules: IrRulesConfig = field(default_factory=IrRulesConfig)

    drops: DropPolicyConfig = field(default_factory=DropPolicyConfig)
    draft: DraftConfig = field(default_factory=DraftConfig)
    season: SeasonConfig = field(default_factory=SeasonConfig)

    # Outbound notifications for scripts/autorun.py's unattended runs — see
    # `NotifyConfig`.
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    research: ResearchConfig = field(default_factory=ResearchConfig)
    grade: GradeConfig = field(default_factory=GradeConfig)
    autorun: AutorunConfig = field(default_factory=AutorunConfig)

    # Where the league's real scoring rules live — see the "League scoring"
    # section above. Empty path or missing file = `league` stays None = every
    # board recomputation in `ffbot/board.py` is an exact no-op.
    league_file: str = ""
    league: "LeagueScoring | None" = None

    @classmethod
    def load(cls, path: str | Path = "config.yml") -> "Config":
        """Load `path`, then merge an optional sibling `config.local.yml` on
        top (deep-merged, not replaced wholesale — a local override of just
        `draft: {num_teams: 10}` must not blank out the rest of `draft:`).

        `config.local.yml` is the GUI's write target (see `ffbot/webapi.py`):
        `config.yml` itself is hand-narrated with comments that a YAML
        round-trip would strip, so the GUI never writes there. Gitignored;
        missing entirely is the common case and changes nothing.
        """
        p = Path(path)
        raw: dict[str, Any] = {}
        if p.exists():
            raw = yaml.safe_load(p.read_text()) or {}
        if p.name != "config.local.yml":
            local_p = p.with_name("config.local.yml")
            if local_p.exists():
                local_raw = yaml.safe_load(local_p.read_text()) or {}
                raw = _deep_merge(raw, local_raw)
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Config":
        raw = _coerce_block(raw, "config.yml", {"scoring": "projection"})

        roster_positions = dict(raw.get("roster_positions") or cls().roster_positions)
        _warn_if_capacity_mismatch(roster_positions, raw.get("draft") or {})

        league_file = str(raw.get("league_file", "") or "")
        league = LeagueScoring.load(league_file) if league_file else None

        sleeper_raw = dict(raw.get("sleeper") or {})
        if "league_id" not in sleeper_raw and raw.get("league_id"):
            warnings.warn(
                "config.yml: top-level 'league_id' has moved under "
                "'sleeper: {league_id: ...}' as part of the Yahoo->Sleeper "
                "migration — update config.yml (old key still honored for now)",
                DeprecationWarning,
                stacklevel=3,
            )
            sleeper_raw["league_id"] = raw["league_id"]
        if raw.get("team_key"):
            warnings.warn(
                "config.yml: top-level 'team_key' is a Yahoo concept and no "
                "longer used — Sleeper identifies your team by 'sleeper: "
                "{roster_id: ...}' (auto-resolved from 'username' if unset)",
                DeprecationWarning,
                stacklevel=3,
            )

        return cls(
            sleeper=_construct(SleeperConfig, "config.yml [sleeper]", sleeper_raw),
            dry_run=bool(raw.get("dry_run", True)),
            lock_window_minutes=int(raw.get("lock_window_minutes", 45)),
            roster_positions=roster_positions,
            projection=_construct(ProjectionConfig, "config.yml [projection]", raw.get("projection") or {}),
            projection_source=_construct(ProjectionSourceConfig, "config.yml [projection_source]", raw.get("projection_source") or {}),
            roster_source=_construct(RosterSourceConfig, "config.yml [roster_source]", raw.get("roster_source") or {}),
            season_stats_source=_construct(SeasonStatsSourceConfig, "config.yml [season_stats_source]", raw.get("season_stats_source") or {}),
            standings_source=_construct(StandingsSourceConfig, "config.yml [standings_source]", raw.get("standings_source") or {}),
            league_rosters_source=_construct(LeagueRostersSourceConfig, "config.yml [league_rosters_source]", raw.get("league_rosters_source") or {}),
            waiver_status_source=_construct(WaiverStatusSourceConfig, "config.yml [waiver_status_source]", raw.get("waiver_status_source") or {}),
            waiver_demand_source=_construct(WaiverDemandSourceConfig, "config.yml [waiver_demand_source]", raw.get("waiver_demand_source") or {}),
            form_source=_construct(FormSourceConfig, "config.yml [form_source]", raw.get("form_source") or {}),
            game_conditions=_construct(GameConditionsConfig, "config.yml [game_conditions]", raw.get("game_conditions") or {}),
            ir_rules=_construct(IrRulesConfig, "config.yml [ir_rules]", raw.get("ir_rules") or {}),
            drops=_construct(DropPolicyConfig, "config.yml [drops]", raw.get("drops") or {}),
            draft=_draft_from_dict(raw.get("draft") or {}),
            season=_season_from_dict(raw.get("season") or {}),
            league_file=league_file,
            league=league,
            notify=_construct(NotifyConfig, "config.yml [notify]", raw.get("notify") or {}),
            research=_construct(ResearchConfig, "config.yml [research]", raw.get("research") or {}),
            grade=_construct(GradeConfig, "config.yml [grade]", raw.get("grade") or {}),
            autorun=_construct(AutorunConfig, "config.yml [autorun]", raw.get("autorun") or {}),
        )
