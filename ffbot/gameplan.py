"""The unified weekly recommendations engine behind the web GUI's
Recommendations panel (and, via the same call, `scripts/week_report.py`'s
CLI sections) -- one coherent plan instead of four independently-rendered
categories (start/sit moves, waiver claims, streamers, denial holds).

Three things this module fixes by construction, not by convention:

- **One valuation pool for everything.** `webapi.py`/`week_report.py` used
  to value denial off the raw `board` while waivers/streamers valued off
  `loaded.ros_board or board` -- a real, silent inconsistency when a live
  ROS provider is configured. `build_gameplan` resolves the pool exactly
  once and every candidate scan reads it.
- **Streaming and denial are REASONS on an ordinary add/drop row, not
  separate categories.** A K/DEF need is detected (bye/OUT/outscored
  incumbent) and produces a normal, same-shape row with `forced_need` set;
  a denial-motivated add is a normal row whose `reasons` mention
  "blocks <team> (+N to their lineup)". Nothing renders a flat N-per-
  position dump regardless of whether a pickup is actually worth it.
- **The lineup shown is the one you'd field AFTER the recommended adds.**
  Recommended free-agent adds are treated as certain and baked into
  `base_plan`; each waiver CLAIM (not guaranteed to clear) instead carries
  its own conditional `ClaimConsequence`, computed by re-optimizing the
  post-add roster with that one claim substituted in.

Pure composition over existing machinery -- no network, no I/O, importable
offline like every other module in this package. `lineup.optimize()` is
never modified; swap pairing (`pair_moves`) is a presentation-layer read of
its existing `LineupPlan.moves` diff.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Sequence

from . import availability as availability_mod
from . import denial, policy
from . import week as weekmod
from .board import Board, BoardPlayer, to_player
from .config import Config
from .league_rosters import LeagueRosters
from .lineup import LineupPlan, Move, optimize
from .models import BENCH, IR_SLOTS, Player, SLOT_ELIGIBILITY, starting_slots
from .names import normalize_name

if TYPE_CHECKING:
    from .report import LoadedReport

# Sleeper's own standalone flex spellings, preferred over a Yahoo-style
# "/"-joined layout slot when displaying a slot name to a human -- these are
# the names actually shown in the Sleeper app itself.
_PREFERRED_FLEX_DISPLAY: dict[frozenset, str] = {
    frozenset({"WR", "RB", "TE"}): "FLEX",
    frozenset({"QB", "WR", "RB", "TE"}): "SUPER_FLEX",
    frozenset({"WR", "RB"}): "WRRB_FLEX",
    frozenset({"WR", "TE"}): "REC_FLEX",
}

# A synthetic Player id range that can never collide with a real roster id
# (Sleeper ids are positive) or `waiver_candidates`' own single synthetic
# `-1` -- each hypothetical addition in this module gets its own id from
# this descending counter.
_SYNTHETIC_ID_START = -100


def display_slot(slot: str) -> str:
    """The friendly, Sleeper-app-matching name for a layout slot ("W/R/T"
    -> "FLEX"); anything with no flex equivalent (QB, RB, WR, TE, K, DEF,
    BENCH, an IR slot, or a genuinely unknown name) passes through
    unchanged."""
    wanted = SLOT_ELIGIBILITY.get(slot)
    if wanted is None:
        return slot
    return _PREFERRED_FLEX_DISPLAY.get(wanted, slot)


def _fmt_player(name: str, team: str) -> str:
    return f"{name} ({team})" if team else name


def _primary_position(player: Player) -> str:
    return player.eligible_positions[0] if player.eligible_positions else ""


# --- Metrics: the numbers behind a recommendation --------------------------
#
# Every recommendation here used to survive only as a sentence. The engine
# computed a rich set of floats per row, formatted one or two of them into
# `reason`/`text`, and dropped the rest -- which made a plan impossible to
# review after the fact, since "why was he benched" could then only be
# re-derived by rerunning the whole pipeline against live data that had
# since moved on.
#
# These two dataclasses carry those numbers out instead. Nearly every field
# was ALREADY a live local at the row's construction site: `WaiverCandidate`'s
# typed `net` components (which `ffbot/week.py` added for exactly this
# purpose and which nothing ever read), the `BoardPlayer` already looked up
# in `bp_by_name`, the drop cost already computed to price the row. This is
# bookkeeping, not new computation.
#
# Everything is defaulted, so no existing constructor call breaks -- the same
# additive discipline `WaiverCandidate`'s own typed fields used.


@dataclass
class PlayerMetrics:
    """Every number the engine already knew about one player at the moment a
    recommendation named him.

    The three point horizons are deliberately kept separate rather than
    collapsed into one "points" field: `week_proj` is this week AFTER
    `week.adjusted_players`' weather/Vegas/status multipliers, `ros_proj` is
    the rest-of-season total off `LoadedReport.ros_board`, and `season_proj`
    is the full-season board number. They are on different scales on purpose
    (see `week.waiver_candidates`' SCALE note), and a reader comparing a
    recommendation against a roster needs to know which one they are looking
    at.

    `season_ptd`/`games_played` are ACTUAL points scored so far, and are
    DESCRIPTIVE ONLY -- nothing in this module, `ffbot/week.py`, or
    `ffbot/lineup.py` ever reads them back. They exist so a human reviewing a
    stored plan can see how a player had really been performing, without that
    fact quietly entering a valuation no backtest has graded.
    """

    name: str = ""
    position: str = ""
    team: str = ""
    board_key: str = ""

    # Availability
    status: str = ""
    bye_week: int | None = None
    on_bye: bool = False

    # Points, three horizons plus realized
    week_proj: float | None = None
    # The number the Sleeper app shows (league-scored, before any of our
    # adjustments), and each adjustment that turned it into `week_proj`, in
    # points. `sleeper_proj + sum(adjustments) == week_proj` for a rostered
    # player; a candidate's adjustments collapse to one line.
    sleeper_proj: float | None = None
    adjustments: tuple[tuple[str, float], ...] = ()
    # Real points this week once his game has kicked off, from Sleeper's
    # matchups ("LIVE" / "FINAL"). DESCRIPTIVE ONLY, like `season_ptd`.
    live_pts: float | None = None
    game_state: str = ""
    ros_proj: float | None = None
    season_proj: float | None = None
    season_ptd: float | None = None
    games_played: int | None = None

    # Which board `ros_proj` actually came from: "ros_board" when a live
    # rest-of-season pool was configured, else "board". This is NOT
    # decoration -- `build_gameplan` prices everything off
    # `ros_board or board`, so the same field is a genuine ROS total on a
    # live run and a full-season total offline. Labelling it "rest of
    # season" unconditionally would silently mislead on every offline run,
    # so the label travels with the number.
    pool_source: str = "board"

    # Board valuation
    vor: float | None = None
    tier: int | None = None
    board_rank: int | None = None
    adp: float | None = None
    adp_stdev: float | None = None
    adp_spread: float | None = None
    points_fp: float | None = None
    points_source: str = ""

    # Live market signals (roster_source: sleeper only)
    percent_owned: float | None = None
    started_pct: float | None = None

    # Researched intel (draft/intel.yml, weekly/week-NN.yml)
    upside: float | None = None
    availability_risk: float | None = None
    intel_note: str = ""
    intel_flags: tuple[str, ...] = ()
    # What other managers are doing about this player (`ffbot.demand`).
    # DESCRIPTIVE ONLY, exactly like `season_ptd` above: attached to a row
    # so a human can see the evidence, never read into a valuation. Empty
    # unless `waiver_demand_source` is live and someone wants him.
    demand: tuple = ()


@dataclass
class DecisionMetrics:
    """The arithmetic behind one recommendation row -- every typed component
    of the number it was ranked on.

    `net` is the ranking key and the components below are what produced it,
    so a reader can see WHICH half of a call carried it: a claim that is all
    `week_gain` is a one-week rental, one that is all `ros_gain` is a real
    roster upgrade, and the two deserve different decisions on waiver
    priority. Before this existed those two cases rendered identically.

    `decision_scale` is the per-run unit the spice/edge terms are expressed
    in (`week.decision_scale`), included so a `stack_delta` of -2.1 can be
    read as large or small rather than just as a number.
    """

    net: float = 0.0
    value: float = 0.0
    ros_gain: float = 0.0
    week_gain: float = 0.0
    drop_cost: float = 0.0
    claim_cost: float = 0.0
    urgency: float = 0.0
    stack_delta: float = 0.0
    handoff_value: float = 0.0
    handoff_team: str = ""
    hold_margin: float | None = None
    denial_gain: float = 0.0
    denial_team: str = ""
    decision_scale: float = 0.0
    week_delta: float | None = None

    # What one rolling-waiver priority slot was worth this run, in season
    # points (`week.priority_option_cost`). Charged into `claim_cost` only on
    # a CLAIM -- carried separately so a HOLD row stays auditable after the
    # fact ("+0.7 against a 1.4-point slot") instead of the number living
    # only inside a sentence.
    priority_option_cost: float = 0.0

    # A6: the per-week denomination of `ros_gain`, so the rest-of-season and
    # this-week halves of a recommendation can be compared in ONE unit. The
    # blend of the two (`value`) is the internal ranking key but is
    # dimensionless -- an average of a season total and a single week -- and
    # must never be the number shown to a human. `weeks_remaining` is carried
    # so the division is auditable rather than implied.
    ros_gain_per_week: float = 0.0
    weeks_remaining: int = 0


class MetricsIndex:
    """Bound lookups for building a `PlayerMetrics`, so every construction
    site downstream is a one-liner instead of six dictionary probes.

    Deliberately holds BOTH boards. `pool` (`ros_board or board`) is the one
    valuation pool everything in this module prices against, but `board` is
    still the only true full-season total -- `LoadedReport.ros_board`'s own
    note explains why the two must not be conflated. A reader of a stored
    plan wants both: "worth 140 the rest of the way, on a 210-point season
    pace" says something neither number says alone.

    Every lookup degrades to `None` rather than raising. A name that isn't
    on the board at all (the `missing` list `roster_board_keys` returns) is
    an ordinary, expected state, not an error.
    """

    def __init__(
        self,
        board: Board | None = None,
        pool: Board | None = None,
        season_ptd: dict[str, float] | None = None,
        season_ptd_games: dict[str, int] | None = None,
        weekly_points: dict[str, float] | None = None,
        raw_week_points: dict[str, float] | None = None,
        adjustments: dict[str, list[tuple[str, float]]] | None = None,
        live_points: dict[str, float] | None = None,
        game_states: dict[str, str] | None = None,
        demand: object | None = None,
    ) -> None:
        self._season_ptd = season_ptd or {}
        self._season_ptd_games = season_ptd_games or {}
        self._weekly_points = weekly_points or {}
        # Rostered players' projections before `week.adjusted_players`, and
        # what it did to each (normalized name keys).
        self._raw_week_points = raw_week_points or {}
        self._adjustments = adjustments or {}
        self._live_points = live_points or {}
        self._game_states = game_states or {}  # team -> "LIVE" / "FINAL"
        self._demand = demand
        self._pool_by_name = {normalize_name(bp.name): bp for bp in pool.players} if pool else {}
        self._board_by_name = {normalize_name(bp.name): bp for bp in board.players} if board else {}
        # `pool is board` exactly when no live ROS board was configured --
        # see PlayerMetrics.pool_source for why the distinction has to
        # travel with the number rather than be assumed by the reader.
        self._pool_source = "ros_board" if (pool is not None and pool is not board) else "board"

    def _keyed(self, table: dict, name: str, position: str):
        """`name:POS` first (the key convention `weekly_points` and
        `season_to_date_rows` both use), then a bare-name fallback so a
        position mismatch between sources degrades to a hit rather than a
        silent blank."""
        norm = normalize_name(name)
        if position:
            hit = table.get(f"{norm}:{position.upper()}")
            if hit is not None:
                return hit
        return table.get(norm)

    def for_name(
        self,
        name: str,
        position: str = "",
        team: str = "",
        *,
        week_proj: float | None = None,
        on_bye: bool = False,
        player: Player | None = None,
    ) -> PlayerMetrics:
        bp = self._pool_by_name.get(normalize_name(name))
        season_bp = self._board_by_name.get(normalize_name(name))
        position = position or (bp.position if bp else "")
        norm = normalize_name(name)
        weekly_hit = self._keyed(self._weekly_points, name, position)
        if week_proj is None:
            week_proj = weekly_hit
        sleeper_proj = self._raw_week_points.get(norm) if player is not None else None
        if sleeper_proj is None:
            sleeper_proj = weekly_hit
        if player is not None:
            adjustments = tuple(self._adjustments.get(norm, ()))
        elif sleeper_proj is not None and week_proj is not None and abs(week_proj - sleeper_proj) >= 0.05:
            adjustments = (("matchup/trend adjustments", week_proj - sleeper_proj),)
        else:
            adjustments = ()
        resolved_team = team or (bp.team if bp else "")
        game_state = self._game_states.get(resolved_team.upper(), "") if resolved_team else ""
        live_pts = self._live_points.get(norm) if game_state else None
        return PlayerMetrics(
            name=name,
            position=position,
            team=resolved_team,
            board_key=bp.key if bp else "",
            status=player.status if player is not None else "",
            bye_week=bp.bye_week if bp else (player.bye_week if player is not None else None),
            on_bye=on_bye,
            week_proj=week_proj,
            sleeper_proj=sleeper_proj,
            adjustments=adjustments,
            live_pts=live_pts,
            game_state=game_state,
            ros_proj=bp.points if bp else None,
            season_proj=season_bp.points if season_bp else None,
            pool_source=self._pool_source,
            season_ptd=self._keyed(self._season_ptd, name, position),
            games_played=self._keyed(self._season_ptd_games, name, position),
            vor=bp.vor if bp else None,
            tier=bp.tier if bp else None,
            board_rank=bp.rank if bp else None,
            adp=bp.adp if bp else None,
            adp_stdev=bp.adp_stdev if bp else None,
            adp_spread=bp.adp_spread if bp else None,
            points_fp=season_bp.points_fp if season_bp else None,
            points_source=season_bp.points_source if season_bp else "",
            percent_owned=player.percent_owned if player is not None else None,
            started_pct=player.started_pct if player is not None else None,
            upside=bp.upside if bp else None,
            availability_risk=bp.availability_risk if bp else None,
            intel_note=bp.intel_note if bp else "",
            intel_flags=bp.intel_flags if bp else (),
            demand=(
                self._demand.signals_for(name, position) if self._demand is not None else ()
            ),
        )

    def for_player(self, p: Player, *, week: int | None = None) -> PlayerMetrics:
        """A rostered player. `week_proj` comes off the `Player` itself --
        by the time this module sees a roster it has already been through
        `week.adjusted_players`, so `projected_points` IS the adjusted
        this-week number, not the raw projection."""
        return self.for_name(
            p.name,
            _primary_position(p),
            p.team,
            week_proj=p.projected_points,
            on_bye=week is not None and p.bye_week == week,
            player=p,
        )


# --- Start/sit: pairing the optimizer's raw move diff into human lines -----


@dataclass
class SwapLine:
    kind: str  # "swap" | "slot_shift" | "add_start" | "start_only" | "bench_only"
    slot: str = ""
    slot_display: str = ""
    from_slot: str = ""  # slot_shift only
    from_slot_display: str = ""
    start_name: str = ""
    start_team: str = ""
    start_pos: str = ""
    start_proj: float | None = None
    bench_name: str = ""  # who left the slot -- a benched player, OR a dropped one
    bench_team: str = ""
    bench_proj: float | None = None
    bench_is_drop: bool = False  # bench_name is who was DROPPED, not benched
    # add_start only: who leaves the ROSTER to make room for the add, when
    # that is not already `bench_name`. A full roster cannot take an add
    # without a drop, and the line must say so -- "Add & start Malik Willis
    # -- Bench Trevor Lawrence" on a 14/14 roster read as impossible advice.
    roster_drop_name: str = ""
    roster_drop_team: str = ""
    # Set on a start/sit swap between two rostered players whose this-week
    # difference is inside the noise floor: the optimizer's order stands (it
    # is exact), but the line must not read like a real call.
    toss_up_note: str = ""
    reason: str = ""
    # Why this starter is correlated with your head-to-head opponent's own
    # lineup, and what that correlation cost (or, for leverage, paid) in
    # points -- `week.adjusted_players` really does apply that nudge and then
    # discards the explanation, so without this the penalty moves start/sit
    # calls invisibly. Empty whenever opponent correlation is off, no
    # opponent starters loaded, or this player is uncorrelated.
    #
    # NOTE: this used to be documented as "non-empty only when the penalty
    # FLIPPED this call". Nothing ever assigned it, so that promise was
    # never kept by any code. Proving a flip needs a second optimize() of
    # the un-nudged roster; until something needs that, the honest reading
    # is the one above -- correlation present, not causation proven.
    opp_stack_note: str = ""
    text: str = ""

    # See PlayerMetrics/DecisionMetrics above. `None` whenever `pair_moves`
    # was called without a metrics index (the board-less early return in
    # `build_gameplan`, and every direct caller in the tests).
    start_metrics: PlayerMetrics | None = None
    bench_metrics: PlayerMetrics | None = None
    decision: DecisionMetrics | None = None


def _swap_text(line: SwapLine) -> str:
    if line.kind in ("swap", "add_start", "start_only"):
        verb = "Add & start" if line.kind == "add_start" else "Start"
        starter = f"{line.slot_display}: {verb} {_fmt_player(line.start_name, line.start_team)}"
        if line.roster_drop_name:
            starter += f" (drop {_fmt_player(line.roster_drop_name, line.roster_drop_team)} to make room)"
        if line.bench_name and line.bench_is_drop:
            # The vacated slot's occupant was DROPPED (see `dropped_by_slot`
            # in `pair_moves`) -- "reason" here is just "replaces dropped X",
            # already fully said by "— Drop X"; no separate parenthetical.
            base = f"{starter} — Drop {_fmt_player(line.bench_name, line.bench_team)}"
        elif line.bench_name:
            # A genuine benching paired to this start -- a plain "he simply
            # scored more" swap needs no explanation; a bye/status-forced
            # one does. `reason` is the BENCH move's own reason.
            base = f"{starter} — Bench {_fmt_player(line.bench_name, line.bench_team)}"
            if line.reason and not line.reason.startswith("outscored") and line.reason != "not startable":
                base += f" ({line.reason})"
        elif line.reason:
            # No paired departure at all -- an open spot, or a slot vacated
            # by a lateral shift (see the `slot_shift` line rendered
            # separately for that departure) -- `reason` explains why.
            base = f"{starter} ({line.reason})"
        else:
            base = starter
    elif line.kind == "slot_shift":
        base = f"{line.from_slot_display} → {line.slot_display}: {_fmt_player(line.start_name, line.start_team)}"
    elif line.kind == "bench_only":
        base = (
            f"{line.slot_display}: Bench {_fmt_player(line.bench_name, line.bench_team)} "
            f"({line.reason}) — slot unfilled"
        )
    else:  # pragma: no cover -- exhaustive over the kinds this module produces
        base = ""
    if line.opp_stack_note:
        base += f" — opp-stack: {line.opp_stack_note}"
    if line.toss_up_note:
        base += f" — toss-up ({line.toss_up_note})"
    return base


def pair_moves(
    plan: LineupPlan,
    roster_positions: dict[str, int],
    *,
    added_ids: frozenset = frozenset(),
    dropped: Sequence[Player] = (),
    add_drops: dict | None = None,
    metrics: MetricsIndex | None = None,
    week: int | None = None,
    decision_scale: float = 0.0,
    opp_index: dict | None = None,
    opp_weight: float = 0.0,
    noise_floor_for=None,
    parked: Sequence[Player] = (),
) -> list[SwapLine]:
    """Turn `LineupPlan.moves`' raw, unpaired diff into human-shaped lines.

    `noise_floor_for` (`position -> points per week`, e.g. a bound
    `policy.noise_floor`) labels a plain swap whose this-week gain is under
    that floor as a toss-up. The line itself is unchanged.

    `lineup.optimize()` records every changed slot as an independent `Move`
    (a start into a slot, a benching out of one, or a lateral shift between
    two starting slots) -- correct for the optimizer's own purposes but not
    how a person reads a lineup change. This resolves each entrant's
    vacancy locally: who left the slot they're entering, and how.

    - An entrant paired with someone BENCHED directly out of that slot is
      one `"swap"` line.
    - An entrant filling a slot someone SHIFTED out of (into another
      starting slot) is a `"start_only"` line naming the shift; the shift
      itself always renders as its own first-class `"slot_shift"` line
      (e.g. "WR -> FLEX: Jim Bojimbo (DAL)") -- multi-hop chains read as
      two clear lines rather than one nested one.
    - An entrant filling a slot nobody left (an open spot, or one a
      recommended DROP vacated -- see `dropped`) is `"start_only"`.
    - Any benching left unpaired (the roster came up short a body) is
      `"bench_only"`.

    `added_ids` (player ids from `build_gameplan`'s recommended free-agent
    adds) tags the matching entrant lines `"add_start"` instead of
    `"swap"`/`"start_only"`. `dropped` (the `Player`s removed before
    `plan` was optimized, at their PRE-drop `selected_position`) is what
    lets a start into a now-empty starting slot read as "replaces dropped
    X" instead of the less useful "slot was empty."

    `add_drops` (`{added player id: the Player dropped to make room, or
    None for an open spot}`) names the roster drop on an `add_start` line
    whenever that drop is not already the line's own departure.

    Deterministic: entrants and shifts are ordered by `roster_positions`'
    own slot order, then player name; benchings the same way by their
    vacated slot. `text` is rendered once here -- every caller (GUI, CLI)
    prints it verbatim.

    `parked` (players `week.plan_ir_moves` moved to IR, at their PRE-move
    `selected_position`) lets a start into the slot one of them left read
    "(X moves to IR)" rather than "slot was empty".

    `metrics` (a `MetricsIndex`) attaches the full per-player numbers to both
    sides of each line and the this-week delta between them; `opp_index`/
    `opp_weight`/`decision_scale` fill `opp_stack_note` on the START side,
    the same opponent-correlation read `build_gameplan` already applies to
    add/claim rows. All four default to inert, so a caller that passes none
    of them gets exactly the lines this function produced before they
    existed.
    """
    starts: list[Move] = []
    benches: list[Move] = []
    shifts: list[Move] = []
    for m in plan.moves:
        if m.to_slot == BENCH:
            benches.append(m)
        elif m.from_slot == BENCH:
            starts.append(m)
        else:
            shifts.append(m)

    bench_by_from_slot: dict[str, Move] = {}
    for m in benches:
        bench_by_from_slot.setdefault(m.from_slot, m)
    shift_by_from_slot: dict[str, Move] = {m.from_slot: m for m in shifts}
    dropped_by_slot: dict[str, Player] = {
        p.selected_position: p for p in dropped
        if p.selected_position != BENCH and p.selected_position not in IR_SLOTS
    }

    parked_by_slot: dict[str, Player] = {
        p.selected_position: p for p in parked
        if p.selected_position != BENCH and p.selected_position not in IR_SLOTS
    }

    layout_order = starting_slots(roster_positions)
    slot_rank: dict[str, int] = {}
    for i, s in enumerate(layout_order):
        slot_rank.setdefault(s, i)

    consumed_bench_ids: set = set()
    lines: list[SwapLine] = []

    def _bench_at_end_of_shift_chain(slot: str) -> Move | None:
        """Follow the shift(s) out of `slot` to the benching they end at, if
        any: A enters FLEX, B shifts FLEX -> RB, C is benched out of RB."""
        seen = {slot}
        shift = shift_by_from_slot.get(slot)
        while shift is not None:
            end = shift.to_slot
            if end in seen:
                return None
            seen.add(end)
            bench = bench_by_from_slot.get(end)
            if bench is not None:
                return None if bench.player.player_id in consumed_bench_ids else bench
            shift = shift_by_from_slot.get(end)
        return None

    def _finish(line: SwapLine, start: Player | None, bench: Player | None) -> SwapLine:
        """Attach metrics and the opponent-stack note, THEN render `text` --
        `_swap_text` folds `opp_stack_note` into the sentence, so the order
        matters."""
        if metrics is not None:
            if start is not None:
                line.start_metrics = metrics.for_player(start, week=week)
            if bench is not None:
                line.bench_metrics = metrics.for_player(bench, week=week)
            line.decision = DecisionMetrics(
                decision_scale=decision_scale,
                week_delta=(
                    (line.start_proj or 0.0) - (line.bench_proj or 0.0)
                    if line.start_proj is not None and line.bench_proj is not None
                    else None
                ),
            )
        if start is not None and opp_index and opp_weight != 0.0:
            _, note = _opponent_stack_note(
                _primary_position(start), start.team, opp_index, opp_weight, decision_scale,
            )
            line.opp_stack_note = note
        if (
            noise_floor_for is not None and line.kind == "swap" and start is not None
            and line.start_proj is not None and line.bench_proj is not None
        ):
            delta = line.start_proj - line.bench_proj
            floor = noise_floor_for(_primary_position(start))
            if 0.0 <= delta < floor:
                line.toss_up_note = f"{delta:+.1f} this week, inside the {floor:.1f}-point noise floor"
        line.text = _swap_text(line)
        lines.append(line)
        return line

    for m in sorted(starts, key=lambda m: (slot_rank.get(m.to_slot, 999), m.player.name)):
        slot = m.to_slot
        is_add = m.player.player_id in added_ids
        roster_drop = (add_drops or {}).get(m.player.player_id) if is_add else None
        vacating_bench = bench_by_from_slot.get(slot)
        if vacating_bench is not None and vacating_bench.player.player_id not in consumed_bench_ids:
            consumed_bench_ids.add(vacating_bench.player.player_id)
            _finish(SwapLine(
                kind="add_start" if is_add else "swap",
                slot=slot, slot_display=display_slot(slot),
                start_name=m.player.name, start_team=m.player.team, start_pos=_primary_position(m.player),
                start_proj=m.player.projected_points,
                bench_name=vacating_bench.player.name, bench_team=vacating_bench.player.team,
                bench_proj=vacating_bench.player.projected_points,
                roster_drop_name=roster_drop.name if roster_drop is not None else "",
                roster_drop_team=roster_drop.team if roster_drop is not None else "",
                reason=vacating_bench.reason,
            ), m.player, vacating_bench.player)
        elif (chain_bench := _bench_at_end_of_shift_chain(slot)) is not None:
            # The entrant's slot was vacated by a shift, and the shift chain
            # ends at someone benched: entrant-for-benched IS the decision,
            # the shift(s) between them only the seating. Left unpaired this
            # was a `start_only` + a `bench_only` reading "slot unfilled"
            # (false -- the shifter fills it), and the toss-up label below,
            # which needs both sides, never fired: on 2026-10-09 a +0.4
            # Coleman-over-Judkins call went out as a plain "Start Coleman".
            consumed_bench_ids.add(chain_bench.player.player_id)
            _finish(SwapLine(
                kind="add_start" if is_add else "swap",
                slot=slot, slot_display=display_slot(slot),
                start_name=m.player.name, start_team=m.player.team, start_pos=_primary_position(m.player),
                start_proj=m.player.projected_points,
                bench_name=chain_bench.player.name, bench_team=chain_bench.player.team,
                bench_proj=chain_bench.player.projected_points,
                roster_drop_name=roster_drop.name if roster_drop is not None else "",
                roster_drop_team=roster_drop.team if roster_drop is not None else "",
                reason=chain_bench.reason,
            ), m.player, chain_bench.player)
        else:
            vacating_shift = shift_by_from_slot.get(slot)
            dropped_player = dropped_by_slot.get(slot)
            if vacating_shift is not None:
                reason = f"slot opened by {vacating_shift.player.name}'s move to {display_slot(vacating_shift.to_slot)}"
            elif dropped_player is not None:
                reason = f"replaces dropped {dropped_player.name}"
            elif slot in parked_by_slot:
                reason = f"{parked_by_slot.pop(slot).name} moves to IR"
            else:
                reason = "slot was empty"
            other_drop = (
                roster_drop if roster_drop is not None
                and (dropped_player is None or roster_drop.name != dropped_player.name) else None
            )
            _finish(SwapLine(
                kind="add_start" if is_add else "start_only",
                slot=slot, slot_display=display_slot(slot),
                start_name=m.player.name, start_team=m.player.team, start_pos=_primary_position(m.player),
                start_proj=m.player.projected_points,
                bench_name=dropped_player.name if dropped_player else "",
                bench_team=dropped_player.team if dropped_player else "",
                bench_is_drop=dropped_player is not None,
                roster_drop_name=other_drop.name if other_drop is not None else "",
                roster_drop_team=other_drop.team if other_drop is not None else "",
                reason=reason,
            ), m.player, dropped_player)

    for m in sorted(shifts, key=lambda m: (slot_rank.get(m.to_slot, 999), m.player.name)):
        _finish(SwapLine(
            kind="slot_shift",
            slot=m.to_slot, slot_display=display_slot(m.to_slot),
            from_slot=m.from_slot, from_slot_display=display_slot(m.from_slot),
            start_name=m.player.name, start_team=m.player.team, start_pos=_primary_position(m.player),
            start_proj=m.player.projected_points, reason=m.reason,
        ), m.player, None)

    for m in sorted(benches, key=lambda m: (slot_rank.get(m.from_slot, 999), m.player.name)):
        if m.player.player_id in consumed_bench_ids:
            continue
        _finish(SwapLine(
            kind="bench_only",
            slot=m.from_slot, slot_display=display_slot(m.from_slot),
            bench_name=m.player.name, bench_team=m.player.team, bench_proj=m.player.projected_points,
            reason=m.reason,
        ), None, m.player)

    return lines


# --- Add/drop and waiver claims ---------------------------------------


@dataclass
class ClaimConsequence:
    starts: bool
    slot_display: str = ""
    over_name: str = ""
    week_delta: float = 0.0
    text: str = ""

    # The two lineup totals `week_delta` is the difference of. Carried so a
    # "+2.1 this week" reads against the size of the lineup it moves (2.1 on
    # a 96-point week is noise; on a 9-point kicker slot it is not).
    base_total: float = 0.0
    hyp_total: float = 0.0


@dataclass
class AddDropRec:
    # "add" (a free agent: do it now) | "claim" (on waivers, worth priority) |
    # "wait" (on waivers but not worth priority).
    # Only an "add" is baked into the recommended lineup.
    kind: str
    position: str
    add_name: str
    add_team: str = ""
    drop_name: str | None = None
    drop_team: str = ""
    drop_reason: str = ""
    net: float = 0.0
    value: float = 0.0
    claim_note: str = ""
    reasons: tuple[str, ...] = ()
    forced_need: str = ""
    denial_team: str = ""
    denial_gain: float = 0.0
    on_bye: bool = False
    if_clears: ClaimConsequence | None = None
    text: str = ""

    # See PlayerMetrics/DecisionMetrics above. `drop_metrics` is None on a
    # row with no paired drop (an open roster spot).
    add_metrics: PlayerMetrics | None = None
    drop_metrics: PlayerMetrics | None = None
    decision: DecisionMetrics | None = None

    # Free agent / waivers (`ffbot.availability`); None = unknown.
    availability: "PlayerAvailability | None" = None

    # The moves this one displaced, best first: every other candidate for
    # the same streaming slot, or every other claim spending the same drop.
    # Only ONE of a group can be executed, so the rest ride here as an
    # ordered fallback ("if KC is gone: GB, SF, TB") rather than as rows of
    # their own -- see `fold_backups`. A backup's own `backups` is empty.
    backups: tuple["AddDropRec", ...] = ()

    # The IR move whose freed bench spot this row uses instead of a drop
    # ("" when it needs none): "IR Reed, add X" is one executable move.
    via_ir: str = ""


def _adddrop_text(row: AddDropRec) -> str:
    if row.drop_name:
        base = (
            f"{row.position}: Add {_fmt_player(row.add_name, row.add_team)} — "
            f"Drop {_fmt_player(row.drop_name, row.drop_team)}"
        )
    elif row.via_ir:
        base = (
            f"{row.position}: Add {_fmt_player(row.add_name, row.add_team)} — "
            f"no drop needed (open spot once {row.via_ir} moves to IR)"
        )
    else:
        base = f"{row.position}: Add {_fmt_player(row.add_name, row.add_team)} — no drop needed (open spot)"
    if row.reasons:
        base += f" ({'; '.join(row.reasons)})"
    # A4. A row that is worth making but NOT worth spending rolling waiver
    # priority on lands here rather than under WAIVER CLAIMS, and the reason
    # has to travel with it -- otherwise "we decided this isn't worth a claim"
    # is indistinguishable from "nobody priced it". The ADD/DROP renderers
    # show `text` and the metric strips, not `claim_note`, so it goes in here.
    if row.backups:
        base += " — backups if gone: " + ", ".join(_fmt_player(b.add_name, b.add_team) for b in row.backups)
    if row.kind != "claim" and row.claim_note:
        base += f" [{row.claim_note}]"
    return base


def fold_backups(rows: Sequence[AddDropRec], key, limit: int) -> list[AddDropRec]:
    """One row per `key`, the best `net` of each group; the rest of the group
    ride on it as `backups` (best first, at most `limit - 1`), never as rows
    of their own.

    A group is a set of moves of which only ONE can be executed: every
    candidate for the same streaming slot, or every claim that spends the
    same drop. Sleeper processes one manager's claims in the order they are
    queued and a later claim naming an already-used drop fails, so "claim
    KC; then GB, SF, TB" is one decision with an ordered fallback, not four.
    On 2026-09-15 four defenses against one incumbent were accepted as four
    independent adds: `post_roster` grew to seventeen on a fourteen-man
    roster and the optimizer seated the fourth-ranked one while the list
    led with the first. Output order is by the primary's `net`, best first.
    """
    groups: dict = {}
    order: list = []
    for r in sorted(rows, key=lambda r: -r.net):
        k = key(r)
        if k not in groups:
            groups[k] = [r]
            order.append(k)
        else:
            groups[k].append(r)
    out: list[AddDropRec] = []
    for k in order:
        primary, *rest = groups[k]
        rest = rest[: max(0, limit - 1)]
        out.append(replace(primary, backups=tuple(replace(b, backups=()) for b in rest)))
    return out


@dataclass
class GamePlan:
    week: int
    current_plan: LineupPlan
    base_plan: LineupPlan
    start_sit: list[SwapLine] = field(default_factory=list)
    adds: list[AddDropRec] = field(default_factory=list)
    claims: list[AddDropRec] = field(default_factory=list)
    ir_stash: list = field(default_factory=list)
    # IR-slot moves for players you already roster (`week.IrMove`): park an
    # IR-eligible player to free a bench spot, or activate one whose IR
    # eligibility has lapsed. `ir_freed` is how many bench spots they open.
    ir_moves: list = field(default_factory=list)
    ir_freed: int = 0
    # Players you could add right now whose gain is inside the noise floor
    # (`week.NearMiss`), best first. DESCRIPTIVE ONLY, like `speculative`:
    # recorded where the floor refuses them, never executable, never in
    # `post_roster`. What MONITOR shows after any sub-bar real move.
    near_misses: list = field(default_factory=list)
    # Unrostered players who lose to your worst rostered player on every
    # horizon and are listed anyway because other managers are moving on
    # them (`week.SpeculativeCandidate`). A PARALLEL list, exactly like
    # `ir_stash` and for the same reason: these rows carry no `net`, are
    # never executable, never enter `post_roster`, and never compete for
    # `recommend_count`. A flier must not displace a real upgrade.
    speculative: list = field(default_factory=list)
    unfilled_slots: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    opponent: str = ""

    # Run-level context for the metrics above: the unit every spice/edge
    # term is a fraction of, the roster capacity the add set was fitted
    # into, and the projected weekly totals of the CURRENT lineup versus the
    # recommended post-pickup one. `base_total - current_total` is the whole
    # plan's this-week value in one number, which nothing surfaced before.
    decision_scale: float = 0.0
    open_spots: int = 0
    roster_capacity: int = 0
    current_total: float = 0.0
    base_total: float = 0.0

    # The bound lookups this run's metrics were built from, kept so a
    # consumer can price a player the recommendations never named --
    # `ffbot/week_log.py` uses it to attach the same metric block to every
    # bench and starter, not just the ones a row mentions. Not serialized by
    # anything; `webapi` emits the per-row blocks, never the index itself.
    metrics: "MetricsIndex | None" = None


def _hypothetical_player(bp: BoardPlayer, uid: int, week_pts: float) -> Player:
    """A hypothetical addition's `Player`, for feeding `lineup.optimize()` --
    `board.to_player` plus a THIS-WEEK point estimate (season-scale by
    default), and a negative synthetic id that can't collide with a real
    roster id or `waiver_candidates`' own `-1`.
    """
    return replace(to_player(bp, uid), projected_points=week_pts)


def _opponent_stack_note(
    position: str, team: str, opp_index: dict, weight: float, scale: float,
) -> tuple[float, str]:
    """The opponent-correlation penalty (or leverage bonus) for one
    position/team, and its rendered note.

    Split out of `_opponent_stack_adjustment` so `pair_moves` can reach it
    for a START/SIT line, where only a `Player` is in hand and never a
    `BoardPlayer`. That gap is why `SwapLine.opp_stack_note` was declared,
    serialized, and rendered but never once assigned.
    """
    if not opp_index or weight == 0.0:
        return 0.0, ""
    corr, why = weekmod.opponent_overlap(position, team, opp_index)
    if corr == 0.0:
        return 0.0, ""
    delta = -weight * scale * corr
    label = "opp-stack" if corr > 0 else "leverage"
    sign = "-" if delta < 0 else "+"
    return delta, f"{label}: {why} ({sign}{abs(delta):.1f})"


def _opponent_stack_adjustment(
    bp: BoardPlayer, opp_index: dict, weight: float, scale: float,
) -> tuple[float, str]:
    return _opponent_stack_note(bp.position, bp.team, opp_index, weight, scale)


def _drop_metrics_for(
    metrics: MetricsIndex, roster: Sequence[Player], drop_name: str | None, week: int,
) -> PlayerMetrics | None:
    """The dropped player's metrics, by name off the adjusted roster. `None`
    for a row with no paired drop (an open roster spot) or a name that no
    longer resolves -- both ordinary states, never an error."""
    if not drop_name:
        return None
    p = next((p for p in roster if p.name == drop_name), None)
    return metrics.for_player(p, week=week) if p is not None else None


def lock_started_players(players: Sequence[Player], loaded: "LoadedReport") -> list[Player]:
    """Stamp `Player.game_locked` on everyone whose game has kicked off:
    Sleeper won't move him, so no drop, no bench, no start (see
    `policy.can_drop`, `lineup.optimize`).

    One function because EVERY optimizer pass over a live roster needs it,
    not just this module's. `week.build_week_brief` -- the report's LINEUP
    section, the GUI's "My team" panel -- used to run on unlocked players,
    and on 2026-10-11 it benched Trevor Lawrence, final at 25.7, for a
    Jacoby Brissett projected 20.4, all afternoon.
    """
    availability = getattr(loaded, "availability", None)
    game_states = availability.game_states() if availability is not None else {}
    if not game_states:
        return list(players)
    return [
        replace(p, game_locked=True) if (p.team or "").upper() in game_states else p
        for p in players
    ]


def build_gameplan(
    loaded: "LoadedReport",
    week_num: int,
    players: Sequence[Player],
    *,
    my_priority: int | None = None,
    weeks_in_season: int = 17,
) -> GamePlan:
    """The end-to-end weekly plan: adjust the current roster, price every
    candidate move off ONE valuation pool, bake certain free-agent adds
    into a post-pickup base lineup, and pair every start/sit change into
    a readable line -- see the module docstring for the three fixes this
    consolidates.

    `players` must already carry the correct BASELINE `selected_position`
    (live Sleeper starters, or a `weekly/lineup_state.yml` stamp on the
    file route) -- the same precondition `week.build_week_brief` has
    always had; this function does not resolve that itself.
    """
    cfg = loaded.cfg
    weekly = loaded.weekly
    board = loaded.board
    # In-season valuation reads live weekly/rest-of-season numbers only. With
    # a live projection source, a missing ROS board means that fetch failed,
    # and the answer is no waiver valuation this run -- never the draft
    # board's numbers. An offline config (projection_source board/csv) has no
    # live numbers at all, so its season board stays its only pool.
    live_source = loaded.projection_source == "sleeper"
    pool = valuation_pool(loaded)
    league_rosters = loaded.league_rosters
    layout = cfg.roster_positions

    availability = getattr(loaded, "availability", None)
    game_states = availability.game_states() if availability is not None else {}
    players = lock_started_players(players, loaded)

    opp_index = weekmod.opponent_stack_index(loaded.opponent_starters) if loaded.opponent_starters else {}
    lean = weekmod._this_week_matchup_lean(players, layout, cfg, pool, league_rosters)
    adjusted, adjustments = weekmod.adjusted_players_with_breakdown(
        players, weekly, cfg.season, loaded.stadiums, lean, loaded.opponent_starters,
    )
    current_plan = optimize(
        adjusted, layout, week_num, cfg, kickoffs=weekmod.kickoffs_by_team(weekly)
    )

    plan = GamePlan(
        week=week_num, current_plan=current_plan, base_plan=current_plan,
        opponent=cfg.league.my_opponent if cfg.league is not None else "",
    )

    # IR moves come BEFORE any pricing: a player parked in IR stops using a
    # bench spot, so every add below sees the room he leaves, and none of
    # them is asked to drop somebody for it. `current_plan` above stays the
    # real roster as it stands; everything from here on is the parked one
    # (only `selected_position` differs).
    space_before = weekmod.roster_space(adjusted, layout)
    pre_ir = adjusted
    ir_moves, adjusted = weekmod.plan_ir_moves(adjusted, layout, cfg)
    parked_before = [p for p in pre_ir if any(m.kind == "to_ir" and m.name == p.name for m in ir_moves)]
    plan.ir_moves = ir_moves
    plan.ir_freed = max(0, weekmod.roster_space(adjusted, layout).open_spots - space_before.open_spots)
    unfunded_ir = [m.name for m in ir_moves if m.kind == "to_ir"]

    def _next_ir_funder(add_name: str) -> str:
        """The next parked player whose freed spot this add uses."""
        if not unfunded_ir:
            return ""
        name = unfunded_ir.pop(0)
        plan.ir_moves = [
            replace(m, funds=add_name) if m.kind == "to_ir" and m.name == name and not m.funds else m
            for m in plan.ir_moves
        ]
        return name

    metrics = MetricsIndex(
        board=board, pool=pool,
        season_ptd=loaded.season_ptd, season_ptd_games=loaded.season_ptd_games,
        weekly_points=loaded.weekly_points,
        raw_week_points={
            normalize_name(p.name): p.projected_points for p in players if p.projected_points is not None
        },
        adjustments=adjustments,
        live_points=getattr(loaded, "live_points", None),
        game_states=game_states,
        demand=getattr(loaded, "waiver_demand", None),
    )
    plan.metrics = metrics
    plan.current_total = sum(p.projected_points or 0.0 for _, p in current_plan.assignments)
    plan.base_total = plan.current_total

    if board is None or pool is None:
        if board is not None and live_source:
            plan.notes.append(
                "No live rest-of-season projections this run -- waiver, drop and "
                "streaming recommendations skipped rather than priced off the draft board."
            )
        # No board: the per-player board valuation is unavailable, but the
        # roster-level numbers (this week's adjusted points, status,
        # ownership) still are, so the lines keep whatever metrics exist
        # rather than dropping to none at all.
        if ir_moves:
            # The lineup has to be re-seated around the players leaving for
            # IR even with no valuation to price anything else.
            parked_plan = optimize(adjusted, layout, week_num, cfg, kickoffs=weekmod.kickoffs_by_team(weekly))
            plan.base_plan = parked_plan
            plan.base_total = sum(p.projected_points or 0.0 for _, p in parked_plan.assignments)
            plan.start_sit = pair_moves(parked_plan, layout, metrics=metrics, week=week_num, parked=parked_before)
            plan.unfilled_slots = list(parked_plan.unfilled_slots)
            return plan
        plan.start_sit = pair_moves(current_plan, layout, metrics=metrics, week=week_num)
        plan.unfilled_slots = list(current_plan.unfilled_slots)
        return plan

    naive = cfg.season.waiver_value_mode == "points"
    weeks_remaining = weeks_in_season
    num_teams = max(1, cfg.draft.num_teams)
    priority = my_priority if my_priority is not None else loaded.waiver_priority

    roster_keys, missing = weekmod.roster_board_keys(adjusted, pool)
    rostered_names = {normalize_name(p.name) for p in adjusted} | league_rosters.rostered_names()

    # The wire's next-best-available snapshot -- every denial/handoff gain
    # computed below gets discounted against it (see ffbot/denial.py's
    # fungibility note: a K/DEF hole, or any position with a comparable
    # free agent still sitting on the wire, is NOT real denial value).
    # Computed once, off the SAME pool everything else here reads, and
    # skipped entirely when denial is off -- the usual "don't even ask".
    alternatives = (
        denial.best_available_by_position(pool, rostered_names)
        if cfg.season.denial_weight != 0.0 and league_rosters.teams else None
    )

    # Raw candidate scan for every NON-stream position -- stream positions
    # get their own same-position-swap valuation below instead (a shared
    # worst-hold drop misprices "drop your bye K for a streamer"; see the
    # module docstring). Denial candidates are scanned and merged in the
    # same pass, off the SAME pool, so the two can never disagree about
    # what a player is worth.
    stream_positions = {p.upper() for p in cfg.season.stream_positions}
    # The scan's own record of what it looked at and what it threw away. An
    # out-parameter, not a return value, so `waiver_candidates`' signature
    # stays what every other caller (the backtest harness included) expects.
    scan = weekmod.ScanTrace()
    raw_candidates, candidate_notes = weekmod.waiver_candidates(
        adjusted, pool, layout, cfg, my_priority=priority, weeks_remaining=weeks_remaining,
        league_rosters=league_rosters, limit=10_000, week=week_num, weekly=weekly,
        weekly_points=loaded.weekly_points or None, alternatives=alternatives,
        availability=loaded.availability, trace=scan,
        demand=getattr(loaded, "waiver_demand", None),
    )
    scale = weekmod.decision_scale(adjusted)
    # What a priority slot is worth this run -- absolute, independent of any
    # candidate's gain (see `week.claim_verdict`'s contract).
    opt_cost = weekmod.priority_option_cost(priority, num_teams, cfg, scale)
    opp_weight = cfg.season.opponent_correlation_weight
    # C5: "nothing worth recommending" and "nothing priced" must not look the
    # same. Empty at the shipped `noise_floor_weight: 0.0`.
    floored = [n for n in candidate_notes if "noise floor" in n]
    if floored:
        plan.notes.append(
            f"{len(floored)} candidate(s) inside the noise floor: {floored[0]}"
            + (f" (+{len(floored) - 1} more)" if len(floored) > 1 else "")
        )

    # The same rule one bar earlier. `gain <= 0` discards far more players
    # than the noise floor ever does and used to do it in total silence, so
    # a scan that found nothing and a scan that rejected two hundred people
    # produced identical output. The exemplar carries numbers and names the
    # player it would have cost, because a bare count answers nothing.
    if scan.zero_gain:
        lead = ""
        if scan.zero_gain_rows:
            c = scan.zero_gain_rows[0]
            lead = f": {c.add_name} {c.position} ({c.week_proj:.1f} this wk"
            if c.drop_name:
                lead += f" vs your {c.drop_name} {c.drop_week_proj:.1f}"
            lead += f"; {c.ros_proj_per_week:.1f}/wk rest-of-season)"
        plan.notes.append(
            f"{scan.zero_gain} candidate(s) below your roster at every horizon, "
            f"not priced{lead}"
        )
    # "Never looked at" and "looked at and rejected" are two different
    # answers, and before this the tool could not tell them apart.
    if scan.truncated:
        cut = f" the cut fell at {scan.cutoff_name}" if scan.cutoff_name else ""
        if scan.cutoff_vor is not None:
            cut += f" ({scan.cutoff_vor:.1f} VOR)"
        streamed = ", ".join(sorted(stream_positions)) or "no positions"
        plan.notes.append(
            f"Waiver scan saw {scan.scanned} of {scan.unrostered_total} unrostered "
            f"players (season.waiver_pool_size: {scan.pool_size});{cut}. "
            f"Only {streamed} are backfilled past it."
        )

    def _stack_reason_for_name(name: str, position: str, team: str) -> tuple[float, str]:
        if not opp_index or opp_weight == 0.0:
            return 0.0, ""
        corr, why = weekmod.opponent_overlap(position, team, opp_index)
        if corr == 0.0:
            return 0.0, ""
        delta = -opp_weight * scale * corr
        label = "opp-stack" if corr > 0 else "leverage"
        return delta, f"{label}: {why}"

    rows: list[AddDropRec] = []
    bp_by_name = {normalize_name(bp.name): bp for bp in pool.players}
    for c in raw_candidates:
        if c.position.upper() in stream_positions:
            continue  # superseded by the dedicated stream-swap valuation below
        bp = bp_by_name.get(normalize_name(c.add_name))
        stack_delta, stack_reason = (0.0, "")
        if bp is not None:
            stack_delta, stack_reason = _stack_reason_for_name(c.add_name, bp.position, bp.team)
        net = c.net + stack_delta
        if net <= 0.0:
            continue
        # `week.waiver_candidates` already applied the floor to `gain`; this
        # catches a row pushed back under it by the opponent-stack delta.
        if not policy.can_claim(
            c.week_gain, _per_week(c.ros_gain, weeks_remaining), c.position, scale, cfg, pool.predictiveness,
        ).allowed:
            continue
        reasons = [c.reason]
        if stack_reason:
            reasons.append(stack_reason)
        drop_team = ""
        drop_player = None
        if c.drop_name:
            drop_player = next((p for p in adjusted if p.name == c.drop_name), None)
            drop_team = drop_player.team if drop_player is not None else ""
        rows.append(AddDropRec(
            kind=c.kind or ("claim" if c.is_claim else "wait"),
            availability=c.availability,
            position=c.position, add_name=c.add_name, add_team=bp.team if bp is not None else "",
            drop_name=c.drop_name, drop_team=drop_team, drop_reason=c.drop_reason,
            net=net, value=c.value, claim_note=c.claim_note, reasons=tuple(reasons), on_bye=c.on_bye,
            add_metrics=metrics.for_name(
                c.add_name, c.position, bp.team if bp is not None else "", on_bye=c.on_bye,
            ),
            drop_metrics=(
                metrics.for_player(drop_player, week=week_num)
                if c.drop_name and drop_player is not None else None
            ),
            # `ros_gain`/`week_gain`/`paired_drop_cost`/`claim_cost`/`urgency`
            # are the typed components `week.waiver_candidates` has always
            # returned and which nothing has ever read -- see WaiverCandidate's
            # own note. This is the consumer they were added for.
            decision=DecisionMetrics(
                net=net, value=c.value,
                ros_gain=c.ros_gain, week_gain=c.week_gain,
                drop_cost=c.paired_drop_cost, claim_cost=c.claim_cost, urgency=c.urgency,
                stack_delta=stack_delta, decision_scale=scale,
                # A free agent spends no priority, so no slot price to show.
                priority_option_cost=0.0 if c.kind == "add" else opt_cost,
                ros_gain_per_week=_per_week(c.ros_gain, weeks_remaining),
                weeks_remaining=weeks_remaining,
            ),
        ))

    # --- Denial: merged in as a normal row, never a separate section ------
    # Capped at `denial_row_limit` (default 1) -- pure denial is meant to be
    # a rare, high-conviction call, not a routine category with its own row
    # budget the way ordinary adds get `recommend_count`.
    if cfg.season.denial_weight != 0.0 and league_rosters.teams:
        streaming_floor = weekmod.best_streaming_baseline(roster_keys, pool, cfg)
        denial_list = denial.denial_candidates(
            roster_keys, pool, layout, cfg, league_rosters, rostered_names, streaming_floor,
            limit=max(0, cfg.season.denial_row_limit), alternatives=alternatives,
        )
        if denial_list:
            verdict = policy.can_deny_claim(priority if priority is not None else num_teams, cfg)
            if not verdict.allowed:
                plan.notes.append(f"Denial claims suppressed: {verdict.reason}")
                denial_list = []
        existing_names = {normalize_name(r.add_name) for r in rows}
        for d in denial_list:
            if normalize_name(d.add_name) in existing_names:
                continue
            d_avail = (
                loaded.availability.status_for(d.add_name, getattr(pool.by_key.get(f"{normalize_name(d.add_name)}:{d.position}"), "team", ""))
                if loaded.availability is not None else None
            )
            drop_cost, claim_cost, kind, claim_note, drop_name, drop_team, drop_reason = _price_a_drop(
                adjusted, roster_keys, pool, layout, cfg, naive, priority, num_teams, d.denial_value,
                league_rosters=league_rosters, alternatives=alternatives, scale=scale, avail=d_avail,
            )
            net = d.denial_value - drop_cost - claim_cost
            if net <= 0.0:
                continue
            # No noise floor here: a denial row brings you no points of your
            # own to measure against one (`policy.can_claim` compares YOUR
            # this-week and per-week gains), and it already has to clear its
            # own `dv > streaming_floor` bar and `can_deny_claim`.
            rows.append(AddDropRec(
                kind=kind, availability=d_avail,
                position=d.position, add_name=d.add_name,
                drop_name=drop_name, drop_team=drop_team, drop_reason=drop_reason,
                net=net, value=d.denial_value, claim_note=claim_note,
                reasons=(d.reason,), denial_team=d.best_team, denial_gain=d.best_gain,
                add_metrics=metrics.for_name(d.add_name, d.position),
                drop_metrics=_drop_metrics_for(metrics, adjusted, drop_name, week_num),
                decision=DecisionMetrics(
                    net=net, value=d.denial_value,
                    drop_cost=drop_cost, claim_cost=claim_cost,
                    denial_gain=d.best_gain, denial_team=d.best_team,
                    decision_scale=scale, priority_option_cost=0.0 if kind == "add" else opt_cost,
                    weeks_remaining=weeks_remaining,
                ),
            ))

    # --- Stream-position rows: same-position swap against the incumbent ---
    stream_near: list = []
    for pos in stream_positions:
        stream_floored: list[str] = []
        rows.extend(_stream_swap_rows(
            adjusted, pool, layout, cfg, weekly, week_num, pos, priority, num_teams,
            rostered_names, weeks_remaining, loaded.weekly_points, opp_index, opp_weight, scale,
            metrics=metrics, league_rosters=league_rosters, alternatives=alternatives,
            availability=loaded.availability, floor_notes=stream_floored,
            near_misses=stream_near,
        ))
        if stream_floored:
            plan.notes.append(
                f"{len(stream_floored)} {pos} swap(s) inside the noise floor: {stream_floored[0]}"
                + (f" (+{len(stream_floored) - 1} more)" if len(stream_floored) > 1 else "")
            )

    rows.sort(key=lambda r: -r.net)
    limit = max(1, cfg.season.recommend_count)
    # A3: partition but do NOT slice yet. Both lists are re-priced below
    # against the drop actually assigned, which can move a row's `net` in
    # either direction -- slicing here discarded rows that would have cleared
    # the cut afterwards, and kept rows that no longer did. The slice happens
    # once, after repricing, requalifying and re-sorting.
    adds = [r for r in rows if r.kind != "claim"]
    claims = [r for r in rows if r.kind == "claim"]

    # A streaming position has ONE slot and `_stream_swap_rows` prices every
    # candidate against the same incumbent, so of its rows only one can be
    # made. Fold the rest onto the best as `backups` here, before the
    # acceptance loop, so `limit` counts executable moves and `post_roster`
    # gains one player per slot -- never four defenses for one Detroit.
    stream_rows = [r for r in adds if r.position.upper() in stream_positions]
    if stream_rows:
        folded = fold_backups(stream_rows, key=lambda r: (r.kind, r.position.upper()), limit=limit)
        adds = sorted(
            [r for r in adds if r.position.upper() not in stream_positions] + folded, key=lambda r: -r.net,
        )

    # --- Coherent add transaction set --------------------------------------
    # Every accepted `add` must be independently executable: distinct
    # drops for distinct adds (not all sharing `waiver_candidates`' single
    # best-hold drop), open roster spots consumed first.
    space = weekmod.roster_space(adjusted, layout)
    open_spots = space.open_spots
    droppable = weekmod.ranked_droppable(adjusted, roster_keys, pool, cfg, naive)
    key_to_player = {f"{normalize_name(p.name)}:{_primary_position(p)}": p for p in adjusted}

    # `droppable[0]` is exactly the single shared drop `week.waiver_candidates`
    # priced every non-stream row's `net` against (see that module's "one
    # shared best available drop" note) -- captured here, before any
    # handoff-aware re-sort below, so a row whose ACTUAL drop ends up
    # different can have its `net` corrected against what it was really
    # priced with, not silently drift.
    original_best_key = droppable[0] if droppable else None
    original_best_drop_cost = (
        0.0 if naive or original_best_key is None
        else max(0.0, weekmod.drop_cost(original_best_key, roster_keys, pool, cfg))
    )

    # Prefer a fungible drop (the wire has a comparable replacement) over a
    # scarce one a rival could turn around and claim, even when hold_margin
    # alone ranks them similarly -- reuses `denial.handoff_risk` directly,
    # so a drop's cost here and a candidate's denial value above are priced
    # by the identical mechanism. Skipped (bit-identical to plain hold-
    # margin order) whenever denial is off or in naive mode, which does no
    # cost/benefit accounting at all.
    handoff_by_key: dict[str, tuple[float, str]] = {}
    if cfg.season.denial_weight != 0.0 and league_rosters.teams and not naive:
        for k in droppable:
            bp_for_drop = pool.by_key.get(k)
            handoff_by_key[k] = (
                denial.handoff_risk(bp_for_drop, league_rosters, pool, layout, cfg, alternatives)
                if bp_for_drop is not None else (0.0, "")
            )
        droppable = sorted(
            droppable,
            key=lambda k: weekmod.hold_margin(k, roster_keys, pool, cfg, key_to_player[k].blocking)
            + handoff_by_key.get(k, (0.0, ""))[0],
        )

    # Claims independently reuse the SAME handoff-aware best drop too --
    # unlike adds (which must partition DISTINCT drops across one coherent
    # transaction, since they all happen at once), each claim is its own
    # hypothetical "if I make just this one move" scenario, so every claim
    # may point at the same best available drop with no conflict. Most
    # positive-gain rows end up typed "claim" under the default priority
    # economics (see `week.claim_verdict`), so this is where handoff
    # pricing actually shows up in practice, not just the `adds` list.
    if droppable:
        best_drop_key = droppable[0]
        resolved_claim_rows: list[AddDropRec] = []
        for row in claims:
            if row.position.upper() in stream_positions or row.drop_name is None:
                resolved_claim_rows.append(row)
                continue
            drop_player = key_to_player.get(best_drop_key)
            if drop_player is None:
                resolved_claim_rows.append(row)
                continue
            handoff_val, handoff_team = handoff_by_key.get(best_drop_key, (0.0, ""))
            new_drop_cost = 0.0 if naive else max(0.0, weekmod.drop_cost(best_drop_key, roster_keys, pool, cfg))
            old_drop_cost = 0.0 if row.drop_name is None else original_best_drop_cost
            reasons = list(row.reasons)
            drop_reason = row.drop_reason
            if handoff_val > 0.0 and handoff_team:
                reasons.append(f"{handoff_team} could claim him (+{handoff_val:.1f} to their lineup)")
                drop_reason = f"{handoff_team} could claim him"
            repriced_net = row.net + old_drop_cost - new_drop_cost - handoff_val
            repriced_net, claim_cost, claim_note, requalified_kind = _requalify(
                row, repriced_net, priority, num_teams, cfg, scale,
            )
            resolved_claim_rows.append(replace(
                row, drop_name=drop_player.name, drop_team=drop_player.team, drop_reason=drop_reason,
                net=repriced_net, reasons=tuple(reasons),
                kind=requalified_kind, claim_note=claim_note,
                drop_metrics=metrics.for_player(drop_player, week=week_num),
                decision=replace(
                    row.decision or DecisionMetrics(),
                    net=repriced_net, drop_cost=new_drop_cost, claim_cost=claim_cost,
                    handoff_value=handoff_val, handoff_team=handoff_team,
                    hold_margin=weekmod.hold_margin(
                        best_drop_key, roster_keys, pool, cfg, drop_player.blocking,
                    ),
                ),
            ))
        # A row re-priced out of CLAIM territory is not discarded -- it joins
        # the ordinary adds, where `scripts/autorun.py` will not notify on it
        # but a human can still pick the player up once waivers clear.
        claims = [r for r in resolved_claim_rows if r.kind == "claim"]
        adds.extend(r for r in resolved_claim_rows if r.kind != "claim")

    claims = [r for r in claims if r.net > 0.0]
    # Claims at the same POSITION that spend the same drop are one queued
    # decision (see `fold_backups`): the best is the claim, the rest its
    # ordered fallback. Claims at different positions stay separate rows
    # even when they name the same drop -- each is its own "if I make just
    # this one move" scenario (see the handoff note above), and Sleeper's
    # queue simply fails the later one once the drop is spent.
    claims = fold_backups(
        claims,
        key=lambda r: (
            r.position.upper(),
            ("drop", normalize_name(r.drop_name)) if r.drop_name else ("open", normalize_name(r.add_name)),
        ),
        limit=limit,
    )
    claims = claims[:limit]
    adds.sort(key=lambda r: -r.net)

    consumed_drop_keys: set = set()
    add_drop_by_id: dict[int, Player | None] = {}
    added_players: list[Player] = []
    dropped_players: list[Player] = []
    accepted_adds: list[AddDropRec] = []
    next_uid = _SYNTHETIC_ID_START

    # An activation that overfills the roster (his IR slot is gone and the
    # bench is full) needs a drop of its own before anything else can happen
    # -- Sleeper refuses every transaction until the roster is legal.
    if space.occupied > space.capacity:
        for i, m in enumerate(plan.ir_moves):
            if m.kind != "activate":
                continue
            drop_key = next((k for k in droppable if k not in consumed_drop_keys), None)
            if drop_key is None:
                break
            consumed_drop_keys.add(drop_key)
            drop_player = key_to_player[drop_key]
            dropped_players.append(drop_player)
            plan.ir_moves[i] = replace(m, needs_drop=True, drop_name=drop_player.name)
            break
    open_spots_used = 0

    for row in adds:
        if len(accepted_adds) >= limit:
            break
        drop_player = None
        # A stream-position row already names a SPECIFIC incumbent to swap
        # out (see `_stream_swap_rows`) -- its `gain` was computed against
        # that exact swap, so it must be honored as-is rather than
        # reassigned from the shared `droppable` ranking below (which would
        # silently re-price the row against a different player than the one
        # its `net` was actually computed for). Consumes neither an open
        # spot nor a `droppable` entry -- a same-position swap doesn't
        # change total roster size.
        if row.position.upper() in stream_positions and row.drop_name:
            drop_player = next((p for p in adjusted if p.name == row.drop_name), None)
            if drop_player is not None:
                # One executable swap per incumbent. The fold above already
                # merged same-slot rows; this is the structural guarantee
                # that a second row naming the same incumbent can never be
                # accepted as a separate add.
                incumbent_key = f"{normalize_name(drop_player.name)}:{_primary_position(drop_player)}"
                if incumbent_key in consumed_drop_keys:
                    continue
                consumed_drop_keys.add(incumbent_key)
        elif open_spots > 0:
            open_spots -= 1
            open_spots_used += 1
            if open_spots_used > space_before.open_spots and row.kind != "wait":
                row = replace(row, via_ir=_next_ir_funder(row.add_name))
        else:
            drop_key = next((k for k in droppable if k not in consumed_drop_keys), None)
            if drop_key is None:
                continue  # nobody left to drop -- this add can't actually be made
            consumed_drop_keys.add(drop_key)
            drop_player = key_to_player.get(drop_key)
            handoff_val, handoff_team = handoff_by_key.get(drop_key, (0.0, ""))
            new_drop_cost = 0.0 if naive else max(0.0, weekmod.drop_cost(drop_key, roster_keys, pool, cfg))
            old_drop_cost = 0.0 if row.drop_name is None else original_best_drop_cost
            reasons = list(row.reasons)
            drop_reason = row.drop_reason
            if handoff_val > 0.0 and handoff_team:
                reasons.append(f"{handoff_team} could claim him (+{handoff_val:.1f} to their lineup)")
                drop_reason = f"{handoff_team} could claim him"
            repriced_net = row.net + old_drop_cost - new_drop_cost - handoff_val
            if repriced_net <= 0.0:
                # A3: the drop actually assigned here costs more than the add
                # is worth, so this row is not executable after all. Release
                # the drop key -- holding it would silently deny the next add
                # a legal drop it is entitled to.
                consumed_drop_keys.discard(drop_key)
                continue
            row = replace(
                row, drop_name=drop_player.name if drop_player else row.drop_name,
                drop_team=drop_player.team if drop_player else row.drop_team,
                drop_reason=drop_reason,
                # Re-priced against the drop ACTUALLY assigned here, not the
                # single shared drop `week.waiver_candidates` guessed at.
                net=repriced_net,
                reasons=tuple(reasons),
                drop_metrics=(
                    metrics.for_player(drop_player, week=week_num)
                    if drop_player is not None else row.drop_metrics
                ),
                decision=replace(
                    row.decision or DecisionMetrics(),
                    net=repriced_net, drop_cost=new_drop_cost,
                    handoff_value=handoff_val, handoff_team=handoff_team,
                    hold_margin=weekmod.hold_margin(
                        drop_key, roster_keys, pool, cfg,
                        drop_player.blocking if drop_player is not None else False,
                    ),
                ),
            )
        row.text = _adddrop_text(row)
        if row.kind == "wait":
            # Advice to act LATER. Keep the row visible, but do not let the
            # optimizer seat a player this plan just said not to acquire yet --
            # `accepted_adds` feeds `post_roster`, and a hypothetical add shows
            # up in `start_sit` as "Add & start <player>", which directly
            # contradicts the row it came from. Releasing the drop key matters
            # too: the drop is not happening either.
            #
            # Tested by `kind`, never by the note's wording: this check once
            # matched only the "WAIT FOR FREE AGENCY" prefix, while ordinary
            # rows said "HOLD PRIORITY", and "Add & start Cam Ward" reached a
            # phone on 2026-09-13 for a row that itself said not to add him.
            if drop_player is not None:
                dropped_key = f"{normalize_name(drop_player.name)}:{_primary_position(drop_player)}"
                consumed_drop_keys.discard(dropped_key)
            accepted_adds.append(row)
            continue
        bp = bp_by_name.get(normalize_name(row.add_name))
        week_pts, _ = weekmod.candidate_week_points(bp, week_num, weekly, loaded.weekly_points, weeks_remaining, cfg.season) if bp else (0.0, False)
        added_players.append(_hypothetical_player(bp, next_uid, week_pts) if bp else None)
        if bp:
            add_drop_by_id[next_uid] = drop_player
        if drop_player is not None:
            dropped_players.append(drop_player)
        next_uid -= 1
        accepted_adds.append(row)

    # An open spot nobody cleared a bar for: fill it with the best free-agent
    # bench stash. Appended to `accepted_adds` only -- never to `added_players`
    # -- so it cannot seat anyone or change a START/SIT.
    if open_spots > 0 and cfg.season.stash_open_spot and not naive and len(accepted_adds) < limit:
        taken = {normalize_name(r.add_name) for r in accepted_adds} | {normalize_name(r.add_name) for r in claims}
        stash_positions = {"RB", "WR", "TE"} - stream_positions
        best = None
        for bp in pool.players:
            nm = normalize_name(bp.name)
            if bp.position.upper() not in stash_positions or nm in rostered_names or nm in taken:
                continue
            av = loaded.availability.status_for(bp.name, bp.team) if loaded.availability is not None else None
            if av is None or av.status != availability_mod.FREE_AGENT:
                continue  # unknown or on waivers: not a free add
            if bp.points and (best is None or bp.points > best.points):
                best = bp
        if best is not None:
            ros_pw = _per_week(best.points or 0.0, weeks_remaining)
            week_pts, on_bye = weekmod.candidate_week_points(
                best, week_num, weekly, loaded.weekly_points, weeks_remaining, cfg.season,
            )
            row = AddDropRec(
                kind="add", position=best.position, add_name=best.name, add_team=best.team,
                net=ros_pw, value=ros_pw, on_bye=on_bye, availability=av,
                reasons=(f"bench stash for the open spot: {ros_pw:.1f}/wk rest-of-season",),
                add_metrics=metrics.for_name(best.name, best.position),
                decision=DecisionMetrics(
                    net=ros_pw, value=ros_pw, ros_gain_per_week=ros_pw, week_gain=0.0,
                    decision_scale=scale, weeks_remaining=weeks_remaining,
                ),
            )
            row.text = _adddrop_text(row)
            accepted_adds.append(row)
            open_spots -= 1

    added_players = [p for p in added_players if p is not None]
    added_ids = frozenset(p.player_id for p in added_players)
    dropped_names = {p.name for p in dropped_players}
    post_roster = [p for p in adjusted if p.name not in dropped_names] + added_players
    base_plan = optimize(post_roster, layout, week_num, cfg)
    plan.base_plan = base_plan
    plan.start_sit = pair_moves(
        base_plan, layout, added_ids=added_ids, dropped=dropped_players, add_drops=add_drop_by_id,
        metrics=metrics, week=week_num, decision_scale=scale,
        opp_index=opp_index, opp_weight=opp_weight,
        noise_floor_for=lambda pos: policy.noise_floor(pos, scale, cfg, pool.predictiveness),
        parked=parked_before,
    )
    plan.unfilled_slots = list(base_plan.unfilled_slots)
    plan.adds = accepted_adds
    plan.missing = list(missing)
    plan.decision_scale = scale
    plan.open_spots = space.open_spots
    plan.roster_capacity = space.capacity
    plan.base_total = sum(p.projected_points or 0.0 for _, p in base_plan.assignments)

    # --- Per-claim conditional consequence ---------------------------------
    base_starter_names = {p.name for _, p in base_plan.assignments}

    def _with_consequence(row: AddDropRec, drop_player: Player | None) -> AddDropRec:
        """`row` with `if_clears` (and `decision.week_delta`) filled in
        against the post-pickup base lineup, spending `drop_player`."""
        nonlocal next_uid
        bp = bp_by_name.get(normalize_name(row.add_name))
        if bp is None:
            row.text = _adddrop_text(row)
            return row
        week_pts, _ = weekmod.candidate_week_points(bp, week_num, weekly, loaded.weekly_points, weeks_remaining, cfg.season)
        claim_player = _hypothetical_player(bp, next_uid, week_pts)
        next_uid -= 1
        hyp_roster = [p for p in post_roster if drop_player is None or p.name != drop_player.name] + [claim_player]
        hyp_plan = optimize(hyp_roster, layout, week_num, cfg)
        hyp_starter_names = {p.name for _, p in hyp_plan.assignments}
        if claim_player.name in hyp_starter_names:
            slot_display = next(
                (display_slot(slot) for slot, p in hyp_plan.assignments if p.name == claim_player.name), "",
            )
            displaced = base_starter_names - hyp_starter_names
            over_name = next(iter(displaced)) if displaced else ""
            base_total = sum(p.projected_points or 0.0 for _, p in base_plan.assignments)
            hyp_total = sum(p.projected_points or 0.0 for _, p in hyp_plan.assignments)
            week_delta = hyp_total - base_total
            text = (
                f"if it clears: start at {slot_display} over {over_name} (+{week_delta:.1f} this week)"
                if over_name else f"if it clears: start at {slot_display} (+{week_delta:.1f} this week)"
            )
            consequence = ClaimConsequence(
                starts=True, slot_display=slot_display, over_name=over_name,
                week_delta=week_delta, text=text,
                base_total=base_total, hyp_total=hyp_total,
            )
        else:
            consequence = ClaimConsequence(starts=False, text="if it clears: bench depth only this week")
        row.if_clears = consequence
        if row.decision is not None:
            row.decision = replace(row.decision, week_delta=consequence.week_delta)
        row.text = _adddrop_text(row)
        return row

    # A claim is its own "just this one move" scenario (see the handoff note
    # above), so one priced into an open spot that only exists because of an
    # IR move names that move, without consuming it.
    claim_ir = next((m.name for m in plan.ir_moves if m.kind == "to_ir"), "")
    if claim_ir and space_before.open_spots == 0:
        claims = [
            replace(
                r, via_ir=claim_ir if r.drop_name is None else "",
                backups=tuple(replace(b, via_ir=claim_ir if b.drop_name is None else "") for b in r.backups),
            )
            for r in claims
        ]

    # A streaming slot already filled by an accepted add in this same plan
    # has a NEW incumbent: the added player. A claim at that position is
    # priced against him, not against the player he replaces (a K on bye
    # made every waiver kicker look +8.0 while the free-agent kicker in the
    # same push already fixed the slot), and it never reaches for an
    # unrelated position's drop.
    filled_stream = {
        r.position.upper(): r.add_name for r in accepted_adds
        if r.kind != "wait" and r.position.upper() in stream_positions
    }

    resolved_claims: list[AddDropRec] = []
    for row in claims:
        if bp_by_name.get(normalize_name(row.add_name)) is None:
            row.text = _adddrop_text(row)
            resolved_claims.append(row)
            continue
        incumbent = None
        if row.position.upper() in filled_stream:
            incumbent = next(
                (p for p in post_roster if p.name == filled_stream[row.position.upper()]), None,
            )
        if incumbent is not None:
            inc_m = metrics.for_player(incumbent, week=week_num)
            add_ros = row.add_metrics.ros_proj if row.add_metrics else 0.0
            ros_pw = ((add_ros or 0.0) - (inc_m.ros_proj or 0.0)) / max(1, weeks_remaining)
            row = replace(
                row, drop_name=incumbent.name, drop_team=incumbent.team,
                drop_reason="streaming " + row.position.upper(), drop_metrics=inc_m,
            )
            row = _with_consequence(row, incumbent)
            wk = row.if_clears.week_delta if row.if_clears and row.if_clears.starts else 0.0
            if not policy.can_claim(wk, ros_pw, row.position, scale, cfg, pool.predictiveness):
                continue
            row.decision = replace(row.decision or DecisionMetrics(), week_gain=wk, ros_gain_per_week=ros_pw)
            resolved_claims.append(row)
            continue
        drop_player = next((p for p in post_roster if p.name == row.drop_name), None)
        if drop_player is None and row.drop_name:
            drop_key = next((k for k in droppable if k not in consumed_drop_keys), None)
            if drop_key is not None:
                consumed_drop_keys.add(drop_key)
                drop_player = key_to_player.get(drop_key)
                row = replace(
                    row, drop_name=drop_player.name, drop_team=drop_player.team,
                    drop_metrics=metrics.for_player(drop_player, week=week_num),
                )
        # A backup spends the primary's drop by definition -- that is what
        # makes it a backup -- so each is priced against the same one.
        backups = tuple(
            _with_consequence(
                replace(b, drop_name=row.drop_name, drop_team=row.drop_team, drop_metrics=row.drop_metrics),
                drop_player,
            )
            for b in row.backups
        )
        resolved_claims.append(_with_consequence(replace(row, backups=backups), drop_player))

    plan.claims = resolved_claims

    ir_candidates = weekmod.ir_stash_candidates(adjusted, pool, layout, weekly, cfg, league_rosters=league_rosters)
    plan.ir_stash = ir_candidates

    # LAST, and after `plan.claims` is final, for two reasons. It lets the
    # section exclude anyone a real row already names -- a player the plan
    # is telling you to claim must never also appear as a curiosity -- and
    # it puts the computation structurally downstream of the acceptance
    # loop, so it provably cannot influence a single executable move.
    plan.speculative = weekmod.speculative_candidates(
        scan,
        getattr(loaded, "waiver_demand", None),
        cfg,
        exclude_names={r.add_name for r in plan.adds} | {r.add_name for r in plan.claims},
    )

    # Best first on whichever horizon is larger; one row per player (a K can
    # be floored by both the ordinary scan and the stream swap).
    named = {r.add_name for r in plan.adds} | {r.add_name for r in plan.claims}
    seen: set = set()
    near: list = []
    # A streamed position's near miss is a swap for the incumbent (the
    # stream path's framing), never the ordinary scan's "drop your worst
    # hold" -- which paired a kicker with dropping a running back.
    for m in sorted(
        [*(m for m in scan.near_misses if m.position.upper() not in stream_positions), *stream_near],
        key=lambda m: (-max(m.week_gain, m.ros_gain_per_week), m.add_name),
    ):
        if m.add_name in seen or m.add_name in named:
            continue
        seen.add(m.add_name)
        near.append(m)
    plan.near_misses = near

    return plan


def _requalify(
    row: "AddDropRec", repriced_net: float, priority, num_teams: int, cfg: Config, scale: float,
) -> tuple[float, float, str, str]:
    """`(net, claim_cost, claim_note, kind)` after a row has been
    re-priced against the drop actually assigned to it.

    A3. Repricing happens AFTER the `net > 0` bars and after the
    `recommend_count` slice, and for a long time nothing re-examined the
    result: a row that qualified as a +8 CLAIM and was then re-priced down to
    +0.4 by a handoff penalty kept the word CLAIM, and `scripts/autorun.py`
    notifies on exactly that word. With `claim_verdict`'s cost now ABSOLUTE,
    leaving the verdict stale would reintroduce the very bug an absolute cost
    fixes, one layer later.

    The quantity to re-test against the slot price is the row's benefit with
    the old claim cost ADDED BACK -- repricing moved `drop_cost`/`handoff`,
    not the claim, so `repriced_net` still has the previous claim cost
    subtracted out of it. Paying for the slot is the decision being remade.
    """
    old_claim_cost = row.decision.claim_cost if row.decision is not None else 0.0
    available = repriced_net + old_claim_cost
    cost, note, kind = weekmod.acquisition_verdict(
        row.availability, available, priority, num_teams, cfg, scale=scale,
    )
    return available - cost, cost, note, kind


def valuation_pool(loaded: "LoadedReport") -> Board | None:
    """The board every in-season valuation reads -- the plan, roster status,
    streamer ranks and the matchup lean alike. One definition, so no weekly
    consumer can quietly price off a different board than the others.

    Under a live projection source this is the rest-of-season board built
    `live_only` (live numbers only: no player without a live projection, no
    ADP or draft intel), and None when that fetch failed. It is never the
    draft board -- a failed fetch skips the valuation instead. An offline
    config has no live numbers at all, so its season board is its pool.
    """
    if loaded.projection_source == "sleeper":
        return loaded.ros_board
    return loaded.ros_board or loaded.board


def _per_week(ros_gain: float, weeks_remaining: int) -> float:
    """`ros_gain` (a rest-of-season points total) expressed per remaining
    week, so it can be compared against a this-week number in ONE unit.

    A6: the blend of the two halves is the internal ranking key but is
    dimensionless -- averaging a season total with a single week produced the
    "+0.6" that read as points and was neither. Displaying this instead is
    what lets a human sanity-check a recommendation at all.
    """
    return ros_gain / max(1, weeks_remaining)


def _price_a_drop(
    roster: Sequence[Player], roster_keys, pool: Board, layout, cfg: Config, naive: bool,
    priority, num_teams, gain: float,
    league_rosters: LeagueRosters | None = None,
    alternatives: dict | None = None,
    *,
    scale: float,
    avail: "PlayerAvailability | None" = None,
):
    """Drop pairing + claim economics for a row NOT produced by
    `week.waiver_candidates` itself (denial rows) -- reuses the exact same
    `ranked_droppable`/`claim_verdict` machinery so a denial add is priced
    on identical footing to an ordinary one. `league_rosters`/`alternatives`
    (default `None`) add handoff-aware drop selection -- see
    `denial.handoff_risk`; `None` skips it entirely (bit-identical)."""
    key_to_player = {f"{normalize_name(p.name)}:{_primary_position(p)}": p for p in roster}
    space = weekmod.roster_space(roster, layout)
    droppable = weekmod.ranked_droppable(roster, roster_keys, pool, cfg, naive)
    handoff_val, handoff_team = 0.0, ""
    if space.open_spots > 0:
        drop_cost, drop_name, drop_team, drop_reason = 0.0, None, "", "open roster spot — no drop needed"
    elif droppable:
        best_key = droppable[0]
        if league_rosters is not None and league_rosters.teams and not naive:
            scored = [
                (
                    k,
                    weekmod.hold_margin(k, roster_keys, pool, cfg, key_to_player[k].blocking)
                    + denial.handoff_risk(pool.by_key[k], league_rosters, pool, layout, cfg, alternatives)[0],
                )
                for k in droppable if k in pool.by_key
            ]
            if scored:
                scored.sort(key=lambda t: t[1])
                best_key = scored[0][0]
        best_player = key_to_player[best_key]
        drop_cost = max(0.0, weekmod.drop_cost(best_key, roster_keys, pool, cfg)) if not naive else 0.0
        if league_rosters is not None and pool.by_key.get(best_key) is not None:
            handoff_val, handoff_team = denial.handoff_risk(pool.by_key[best_key], league_rosters, pool, layout, cfg, alternatives)
        drop_name, drop_team = best_player.name, best_player.team
        drop_reason = (
            f"{handoff_team} could claim him" if handoff_val > 0.0 and handoff_team
            else ("lowest projected points on your roster" if naive else "worst hold value on your roster")
        )
    else:
        drop_cost, drop_name, drop_team, drop_reason = 0.0, None, "", "no droppable player found — roster is full of protected players"
    claim_cost, claim_note, kind = weekmod.acquisition_verdict(
        avail, gain, priority, num_teams, cfg, scale=scale,
    )
    return drop_cost + handoff_val, claim_cost, kind, claim_note, drop_name, drop_team, drop_reason


def _stream_swap_rows(
    roster: Sequence[Player], pool: Board, layout, cfg: Config, weekly, week_num: int, position: str,
    priority, num_teams: int, rostered_names: set, weeks_remaining: int,
    weekly_points: dict | None, opp_index: dict, opp_weight: float, scale: float,
    metrics: "MetricsIndex | None" = None,
    league_rosters: LeagueRosters | None = None,
    alternatives: dict | None = None,
    availability: "Availability | None" = None,
    floor_notes: list[str] | None = None,
    near_misses: list | None = None,
) -> list[AddDropRec]:
    """Same-position swap valuation for one streaming position: candidate
    priced against the CURRENT incumbent at that position (not a shared
    worst-hold drop), so a bye/OUT/outscored K or DEF surfaces a real row
    even when nothing else on the roster is worth touching.

    `floor_notes`, when given, collects each candidate the noise floor held
    back, so the plan can say so instead of going quiet; `near_misses`
    collects the same players as typed `week.NearMiss` rows for MONITOR.
    """
    from .availability import WAIVERS
    from .draft import _season_score

    naive = cfg.season.waiver_value_mode == "points"
    incumbent = next(
        (p for p in roster if _primary_position(p) == position and p.selected_position not in IR_SLOTS), None,
    )
    week_base = sum(p.projected_points or 0.0 for _, p in optimize(list(roster), layout, week_num, cfg).assignments)
    roster_keys, _ = weekmod.roster_board_keys(roster, pool)
    incumbent_key = None
    if incumbent is not None:
        incumbent_key = f"{normalize_name(incumbent.name)}:{position}"
    base_season = _season_score(pool, roster_keys, None, cfg)

    if incumbent is not None and incumbent.game_locked:
        # His game has kicked off, so Sleeper won't let him be benched or
        # dropped: there is no swap to recommend at this position this week.
        return []

    incumbent_out = (
        incumbent is None
        or (week_num is not None and incumbent.bye_week == week_num)
        or incumbent.status in weekmod.STATUS_OUT
    )

    out: list[AddDropRec] = []
    for bp in pool.players:
        if bp.position != position or normalize_name(bp.name) in rostered_names:
            continue
        week_pts, on_bye = weekmod.candidate_week_points(bp, week_num, weekly, weekly_points, weeks_remaining, cfg.season)
        if on_bye:
            continue
        avail = availability.status_for(bp.name, bp.team) if availability is not None else None
        if avail is not None and avail.game_started:
            week_pts = 0.0
        candidate = _hypothetical_player(bp, -1, week_pts)
        trial_roster = [p for p in roster if incumbent is None or p.name != incumbent.name] + [candidate]
        trial_total = sum(p.projected_points or 0.0 for _, p in optimize(trial_roster, layout, week_num, cfg).assignments)
        week_gain = trial_total - week_base

        # Season-scale half of the blend: the SAME swap (incumbent out,
        # candidate in), not a plain marginal add -- the roster keeps a
        # player at `position` either way, so there is no replacement
        # subtraction here the way `waiver_candidates`' own pure-add gain
        # needs one. No incumbent (nobody currently rostered at this
        # position at all) makes it a plain addition instead.
        if naive:
            ros_gain = 0.0
        elif incumbent_key is not None and incumbent_key in roster_keys:
            swapped_keys = [k for k in roster_keys if k != incumbent_key] + [bp.key]
            ros_gain = _season_score(pool, swapped_keys, None, cfg) - base_season
        else:
            ros_gain = _season_score(pool, roster_keys, bp, cfg) - base_season

        blend = weekmod.effective_ros_blend(position, cfg)
        gain = week_gain if naive else (blend * ros_gain + (1.0 - blend) * week_gain)
        # A genuine need (incumbent on bye/OUT/missing) still surfaces a
        # row even at a small or borderline gain -- there is no "keep the
        # zero-point starter" alternative to compare it against. Otherwise
        # the ordinary bar applies: not worth recommending unless it's a
        # real improvement.
        if gain <= 0.0 and not incumbent_out:
            continue
        # The `incumbent_out` exemption is load-bearing: a K/DEF on bye, OUT
        # or missing has no "keep the zero-point starter" alternative to
        # compare against, so a row must surface regardless of the floor.
        if not incumbent_out:
            floor_verdict = policy.can_claim(
                week_gain, _per_week(ros_gain, weeks_remaining), position, scale, cfg, pool.predictiveness,
            )
            if not floor_verdict.allowed:
                if floor_notes is not None:
                    floor_notes.append(f"{bp.name}: {floor_verdict.reason}")
                if near_misses is not None and incumbent is not None:
                    near_misses.append(weekmod.NearMiss(
                        add_name=bp.name, position=position, team=bp.team,
                        week_gain=week_gain, ros_gain_per_week=_per_week(ros_gain, weeks_remaining),
                        floor=policy.noise_floor(position, scale, cfg, pool.predictiveness),
                        drop_name=incumbent.name, availability=avail,
                    ))
                continue

        stack_delta, stack_reason = (0.0, "")
        if opp_index and opp_weight != 0.0:
            corr, why = weekmod.opponent_overlap(position, bp.team, opp_index)
            if corr != 0.0:
                stack_delta = -opp_weight * scale * corr
                stack_reason = f"{'opp-stack' if corr > 0 else 'leverage'}: {why}"

        # C2. The alternative to claiming is NOT "don't get him" -- it is
        # "pick him up once waivers clear, at the risk a rival takes him
        # first." That risk is `denial.denial_value`, discounted for
        # fungibility by `alternatives`, and `ffbot/denial.py`'s own docstring
        # already calls "claim it before someone else does" an ordinary,
        # non-speculative reason to move now.
        #
        # It was never computed here: `_stream_swap_rows` received neither
        # `league_rosters` nor `alternatives`, so the path that produced the
        # 2026-09-09 KC DEF row could not tell whether anyone else wanted the
        # player. The ordinary-waiver path next door has always had it. With
        # the discount in place this needs no per-position rule: a fungible
        # DEF nobody needs scores ~0 and is never worth a slot, while a
        # genuinely scarce one a threatened rival needs still clears.
        urgency = 0.0
        if league_rosters is not None and cfg.season.denial_weight != 0.0:
            urgency = denial.denial_value(
                bp, league_rosters, pool, layout, cfg, alternatives=alternatives,
            )
        claim_cost, claim_note, kind = weekmod.acquisition_verdict(
            avail, gain + urgency, priority, num_teams, cfg, scale=scale,
        )
        if kind == "wait" and incumbent_out and (avail is None or avail.status == WAIVERS):
            # A K/DEF on bye or OUT has to be replaced now -- waiting would
            # leave a starting slot at zero. On waivers that means a claim;
            # with status unknown it stays the plain add it always was.
            if avail is None:
                kind = "add"
            else:
                claim_cost = weekmod.priority_option_cost(priority, num_teams, cfg, scale)
                kind, claim_note = "claim", f"CLAIM -- forced need, on waivers, {avail.label()}"
        if kind == "wait" and avail is None and claim_note.startswith("HOLD PRIORITY"):
            # Worth making, not worth a priority slot -- so say what to DO, not
            # just what not to do. At a fungible position the player is very
            # likely still there once waivers clear, which is the whole reason
            # the slot isn't worth spending.
            #
            # NOT when `incumbent_out`: a K/DEF on bye or OUT has to be
            # replaced now, and telling someone to wait would leave a starting
            # slot at zero points.
            claim_note = f"WAIT FOR FREE AGENCY -- {claim_note.split('-- ', 1)[-1]}"
        net = gain + urgency + stack_delta - claim_cost
        if net <= 0.0 and not incumbent_out:
            continue

        # A6: state the two halves in ONE unit (points per week) rather than
        # the blend. "+0.7 blended" was the number that read as points and
        # was not -- its honest components here were +0.2 this week and
        # +0.08/wk rest-of-season.
        if naive:
            reasons = [f"{week_gain:+.1f} pts this week vs your current {position}"]
        else:
            reasons = [
                f"{week_gain:+.1f} pts this week, {_per_week(ros_gain, weeks_remaining):+.1f}/wk "
                f"rest-of-season vs your current {position}"
            ]
        forced_need = ""
        if incumbent_out and incumbent is not None:
            why = "on bye this week" if incumbent.bye_week == week_num else f"status {incumbent.status}"
            forced_need = f"your {position} {incumbent.name} is {why}"
            reasons.append(forced_need)
        elif incumbent is None:
            forced_need = f"no {position} currently rostered"
            reasons.append(forced_need)
        if stack_reason:
            reasons.append(stack_reason)
        if urgency > 0.0:
            label = "add-now urgency" if kind == "add" and avail is not None else "claim urgency"
            reasons.append(f"+{urgency:.1f} {label} — a rival needs him too")

        out.append(AddDropRec(
            kind=kind, availability=avail,
            position=position, add_name=bp.name, add_team=bp.team,
            drop_name=incumbent.name if incumbent else None,
            drop_team=incumbent.team if incumbent else "",
            drop_reason="" if incumbent is None else f"streaming {position}",
            net=net, value=gain, claim_note=claim_note, reasons=tuple(reasons),
            forced_need=forced_need, on_bye=False,
            add_metrics=(
                metrics.for_name(bp.name, position, bp.team, week_proj=week_pts)
                if metrics is not None else None
            ),
            drop_metrics=(
                metrics.for_player(incumbent, week=week_num)
                if metrics is not None and incumbent is not None else None
            ),
            # `gain` here is already the ros/week BLEND (see above); keeping
            # only it is what made a one-week rental and a real rest-of-season
            # upgrade render identically. Both halves are carried now.
            decision=DecisionMetrics(
                net=net, value=gain,
                ros_gain=ros_gain, week_gain=week_gain,
                claim_cost=claim_cost, stack_delta=stack_delta, decision_scale=scale,
                urgency=urgency,
                priority_option_cost=(
                    0.0 if kind == "add" else weekmod.priority_option_cost(priority, num_teams, cfg, scale)
                ),
                ros_gain_per_week=_per_week(ros_gain, weeks_remaining),
                weeks_remaining=weeks_remaining,
            ),
        ))

    out.sort(key=lambda r: -r.net)
    return out[: max(1, cfg.season.recommend_count)]
