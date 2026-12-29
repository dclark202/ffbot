#!/usr/bin/env python3
"""Unattended trigger brain for the weekly report.

Runs on a schedule (Windows Task Scheduler, every ~15 min is the
recommended interval) and decides whether anything is due right now: a
per-kickoff-slot pre-game check (~80 min before each distinct kickoff
WINDOW this week's games use -- Thursday night, Sunday afternoon, Sunday
night and Monday night are separate slots, while kickoffs within half an
hour of each other are one check), a waiver-claims
check the evening before this league's weekly waiver run, and a free-agent
check the morning after it (both slots in config.yml's `autorun:` block;
`--waiver-weekday`/`--waiver-hour` override the first). Each check has a
purpose and its message is shaped by it -- see `notification_for`. Each
trigger that fires runs the exact same scripts/week_report.py pipeline, with
--no-save-state so an unattended what-if-shaped check can never poison
next week's real lineup baseline, and writes reports/YYYY-wNN-<trigger>.md.

    python scripts/autorun.py --dry-run                # print this week's trigger schedule, fire nothing
    python scripts/autorun.py                           # check now, fire anything due, exit
    python scripts/autorun.py --waivers --priority 6     # forwarded to week_report.py for every fired run

One-shot by design, not a long-running daemon -- Task Scheduler owns the
polling interval; every invocation does a single check-and-maybe-fire and
exits immediately either way. Idempotent via a small JSON state file
(default data/autorun_state.json) keyed on a stable trigger id, so a
15-minute poll never double-fires the same trigger, and a window missed
entirely (machine asleep/off) fires LATE within a grace period rather than
never -- see _is_due. Past the grace period a missed trigger is simply
skipped, never fired: a start/sit brief for a game that already kicked off
helps nobody.

This module must not import ffbot.sleeper/ffbot.markets at module level --
same offline-importability invariant as scripts/draft.py and
scripts/week_report.py; every network call here goes through
ffbot.live.schedule or scripts/week_report.py's own already-lazy imports.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ffbot import projections  # noqa: E402
from ffbot.config import Config  # noqa: E402
from ffbot.console import make_streams_safe  # noqa: E402
from ffbot.live.schedule import (  # noqa: E402
    ScheduleError,
    _eastern_is_dst,  # noqa: F401 -- re-exported; tests pin the DST rule here
    current_week,
    eastern_to_utc,
    this_week_games,
)
from scripts import week_report  # noqa: E402

_WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}

# How long past a kickoff-tied trigger's due time it's still worth firing --
# a small buffer for "the poll landed a few minutes late," not a real grace
# window: past kickoff itself a start/sit check is moot regardless.
_KICKOFF_GRACE_MINUTES = 30.0

# Kickoffs this close together are ONE check. A normal Sunday afternoon
# splits into 15:05 and 15:25 windows, which produced two nearly identical
# pushes twenty minutes apart.
#
# 30 minutes is chosen to be far below the gap between any two genuinely
# different slots, because the schedule is not as regular as it looks and
# the irregular ones are exactly the checks worth keeping separate: a London
# game kicks at 09:30 (150 minutes clear of the 12:00 window), a late-season
# Saturday slate is a different day entirely, and Thursday/Sunday/Monday
# night games are hours apart. Anything the real schedule puts within half an
# hour is the same viewing window and the same lineup decision.
#
# The cluster is bounded by its total SPAN, not by adjacent gaps, so a run of
# closely-spaced kickoffs cannot chain into one enormous window.
_KICKOFF_MERGE_MINUTES = 30.0

# The pre-waiver check has no hard cutoff the way kickoff does -- a
# half-day grace covers a machine that was briefly asleep/off without
# firing a bizarrely stale report the next day.
_WAIVER_GRACE_MINUTES = 12 * 60.0

# A due-diligence look has no hard cutoff either, and the same half-day
# covers a machine that was asleep at 19:00: a Saturday look that fires late
# still lands before Sunday noon, which is the point of it. Longer would let
# Friday's look arrive after Saturday's had already been sent.
_LOOK_GRACE_MINUTES = 12 * 60.0


@dataclass(frozen=True)
class Trigger:
    id: str  # stable across polls -- the state-file key
    due_at: datetime
    grace_minutes: float
    label: str  # human-readable, for --dry-run output
    # Pre-kickoff triggers only (None for the pre-waiver check). `kickoff` is
    # the schedule's own US-Eastern time -- what `games` carries and what `id`
    # is keyed on -- and `local_kickoff` is the same moment on this machine's
    # clock, which is what `due_at` and every human-facing time use.
    kickoff: datetime | None = None
    local_kickoff: datetime | None = None
    # EVERY kickoff this check covers, in the schedule's own US-Eastern
    # clock, earliest first -- `kickoff` above is just the earliest of them.
    # Kickoffs within `_KICKOFF_MERGE_MINUTES` are one check, so a consumer
    # asking "does this player lock at this check" must test membership here
    # rather than equality with `kickoff`; doing the latter silently dropped
    # every team in the later half of a merged window.
    kickoffs: tuple = ()
    kind: str = ""  # "kickoff" | "waiver" | "post_waiver" | "look" | "grade" -- set by build_triggers


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument(
        "--chdir", default=None, metavar="DIR",
        help="chdir here before doing anything else -- every path this script and "
             "week_report.py resolve (config.yml, roster.yml, weekly/, reports/, "
             "data/autorun_state.json) is CWD-relative. A scheduled task has no "
             "notion of 'start in' the way a terminal does, so scripts/"
             "schedule_autorun.py always passes this, pointed at the repo root.",
    )
    p.add_argument("--config", default="config.yml", help="path to config.yml")
    p.add_argument("--roster", default="roster.yml", help="path to roster.yml")
    p.add_argument("--season", type=int, default=None, help="override the inferred current NFL season")
    p.add_argument("--week", type=int, default=None, help="override the inferred current NFL week")
    p.add_argument("--lead-minutes", type=float, default=80.0, help="how long before each kickoff slot the pre-game check starts (default: 80 -- just after NFL inactives post at 90 minutes; with research on, a research pass runs first and the message still lands about an hour before kickoff)")
    p.add_argument("--waiver-weekday", choices=list(_WEEKDAYS), default=None, help="weekday the waiver-claims check fires on -- the evening before this league's weekly waiver run (default: config.yml's autorun.waiver_weekday, tue)")
    p.add_argument("--waiver-hour", type=int, default=None, help="local hour 0-23 the waiver-claims check fires at (default: config.yml's autorun.waiver_hour, 20 = 8pm)")
    p.add_argument(
        "--look", action="append", default=None, metavar="DAY=HOUR",
        help="a due-diligence look at the roster, repeatable (e.g. --look fri=19 --look sat=18). "
             "Given at all, it replaces config.yml's autorun.looks entirely",
    )
    p.add_argument("--state-file", default="data/autorun_state.json", help="idempotency state (default: data/autorun_state.json)")
    p.add_argument("--reports-dir", default="reports", help="where fired reports are written (default: reports/)")
    p.add_argument(
        "--refresh-league-rosters", action="store_true",
        help="also refresh league_rosters.yml via import_league_rosters.py --live before a fired run (needs sleeper.league_id) -- "
             "unnecessary under config.yml's league_rosters_source: sleeper, which already fetches live on every fired run; "
             "still the freshness mechanism for the file route",
    )
    p.add_argument("--league-rosters", default="league_rosters.yml", help="path passed through to week_report.py / import_league_rosters.py")
    p.add_argument("--dry-run", action="store_true", help="print this week's trigger schedule and exit -- fires nothing, writes no state")
    # Forwarded straight to week_report.py for every trigger that fires.
    p.add_argument("--stream", nargs="*", default=None, metavar="POS", help="positions to scan for a streaming upgrade (default: config.yml's season.stream_positions)")
    p.add_argument("--waivers", action=argparse.BooleanOptionalAction, default=True, help="show ranked waiver-add candidates (default: on -- pass --no-waivers to skip)")
    p.add_argument("--priority", type=int, default=None)
    p.add_argument("--weeks-in-season", type=int, default=17)
    return p.parse_args(argv)


def _load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}  # a corrupt/unreadable state file degrades to "nothing fired yet", never a crash


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


def _this_calendar_week_at(now: datetime, weekday: int, hour: int) -> datetime:
    """The occurrence of `weekday`/`hour` in `now`'s own Mon-Sun calendar
    week -- computed from that week's Monday forward, so it resolves
    correctly whether `weekday` falls before OR after `now` within the
    same week (a plain "most recent past occurrence" calculation would
    wrongly jump back a full week when `now` is earlier in the week than
    `weekday` -- e.g. Monday looking for Tuesday must return TOMORROW, not
    last week's Tuesday). A run mid-week compares against THIS week's
    waiver check either way, whether that moment is already past (now
    within/past its grace period) or still ahead.
    """
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return (monday + timedelta(days=weekday)).replace(hour=hour, minute=0, second=0, microsecond=0)


def eastern_to_local(kickoff: datetime) -> datetime:
    """A naive US-Eastern kickoff as a naive time on THIS machine's clock --
    the same clock `datetime.now()` reads in `main`."""
    return eastern_to_utc(kickoff).astimezone().replace(tzinfo=None)


def _clock(t: datetime) -> str:
    """`19:35` -- 24-hour, the manager's call (2026-09-16).

    Every clock a person reads here goes through this one function, so a
    trigger label and the "Checked" stamp beside it can never disagree about
    what kind of clock they are on -- which they did while labels were
    `%H:%M` and this was `%I:%M%p`.
    """
    return t.strftime("%H:%M")


def _merge_kickoffs(kickoffs: list) -> list[list]:
    """Sorted kickoff times -> clusters that are one check each.

    A cluster grows only while its TOTAL span stays inside
    `_KICKOFF_MERGE_MINUTES`. Testing the span rather than the gap to the
    previous entry is what stops a chain of 20-minute steps from merging an
    entire afternoon into a single check.
    """
    clusters: list[list] = []
    for kickoff in kickoffs:
        if clusters and (kickoff - clusters[-1][0]).total_seconds() <= _KICKOFF_MERGE_MINUTES * 60:
            clusters[-1].append(kickoff)
        else:
            clusters.append([kickoff])
    return clusters


def _kickoff_label(local, cluster, to_local) -> str:
    """`pre-kickoff (sun 15:05)`, or `pre-kickoff (sun 15:05+15:25)` when the
    check covers more than one window -- a merged check must not claim to be
    about a single kickoff it is not."""
    if len(cluster) == 1:
        return f"pre-kickoff ({local:%a} {_clock(local)})".lower()
    times = [_clock(to_local(k) if to_local is not None else k) for k in cluster]
    return f"pre-kickoff ({local:%a} {'+'.join(times)})".lower()


def build_triggers(
    games: dict, now: datetime, lead_minutes: float, waiver_weekday: str, waiver_hour: int,
    to_local: Callable[[datetime], datetime] | None = None,
    looks: dict | None = None,
    grade_weekday: str | None = None,
    grade_hour: int = 8,
    post_waiver_weekday: str | None = None,
    post_waiver_hour: int = 7,
) -> list[Trigger]:
    """Every trigger for the current week: one per distinct kickoff WINDOW
    (several games routinely share a slot, and kickoffs within
    `_KICKOFF_MERGE_MINUTES` are one check -- see `_merge_kickoffs`), one
    waiver-claims check, one free-agent check the morning after the weekly
    run (when `post_waiver_weekday` is given), and one due-diligence look
    per entry in `looks` (`{weekday: local hour}`).
    `Trigger.id` must stay stable across polls within the same week; it's
    what the state file's idempotency keys on.
    """
    triggers: list[Trigger] = []

    distinct_kickoffs = sorted({g.kickoff for g in games.values() if g.kickoff is not None})
    clusters = _merge_kickoffs(distinct_kickoffs)
    for cluster in clusters:
        kickoff = cluster[0]  # the EARLIEST -- see the due_at note below
        # `games` carries the schedule's US-Eastern kickoff, but `now` is this
        # machine's local clock. Comparing the two directly shifted every
        # check by the machine's distance from Eastern -- the old "2h" lead
        # actually ran 1h out in Central time, and would have fired AT
        # kickoff in Pacific. `main` passes `eastern_to_local`; None
        # (identity) keeps this function pure for tests.
        local = to_local(kickoff) if to_local is not None else kickoff
        triggers.append(
            Trigger(
                # Keyed on the schedule's own time, NOT the local one, so a
                # state file written before this conversion existed still
                # matches -- re-keying would re-fire checks that already ran.
                id=f"pre_kickoff_{kickoff.isoformat()}",
                # Lead time is measured from the EARLIEST kickoff in the
                # cluster. Anyone playing in it locks then, so a check timed
                # off the later one would arrive after their lineup was
                # already frozen -- the merge must never cost a decision.
                due_at=local - timedelta(minutes=lead_minutes),
                grace_minutes=lead_minutes + _KICKOFF_GRACE_MINUTES,
                label=_kickoff_label(local, cluster, to_local),
                kickoff=kickoff,
                local_kickoff=local,
                kickoffs=tuple(cluster),
                kind="kickoff",
            )
        )

    waiver_due = _this_calendar_week_at(now, _WEEKDAYS[waiver_weekday], waiver_hour)
    triggers.append(
        Trigger(
            id=f"pre_waiver_{waiver_due.date().isoformat()}",
            due_at=waiver_due,
            grace_minutes=_WAIVER_GRACE_MINUTES,
            label=f"check ({waiver_weekday} {waiver_hour:02d}:00)",
            kind="waiver",
        )
    )

    # The free-agent check the morning after the weekly run: what happened
    # to the claims, and who is worth a free pickup now. Built only when
    # `autorun.post_waiver_enabled`; a typo'd weekday skips it loudly.
    if post_waiver_weekday is not None:
        post_index = _WEEKDAYS.get(post_waiver_weekday)
        if post_index is None:
            print(
                f"autorun: autorun.post_waiver_weekday {post_waiver_weekday!r} is not one of "
                f"{sorted(_WEEKDAYS)} -- the free-agent check is skipped",
                file=sys.stderr,
            )
        else:
            post_due = _this_calendar_week_at(now, post_index, post_waiver_hour)
            triggers.append(
                Trigger(
                    id=f"post_waiver_{post_due.date().isoformat()}",
                    due_at=post_due,
                    grace_minutes=_WAIVER_GRACE_MINUTES,
                    label=f"check ({post_waiver_weekday} {post_waiver_hour:02d}:00)",
                    kind="post_waiver",
                )
            )

    # The due-diligence looks before the slate (`autorun.looks`): due
    # diligence on what moved in the last day. Each one researches the week
    # and then pushes the lineup-and-adds body, so a look is a look at the
    # ROSTER -- the Friday slot this grew out of sent the research status
    # line alone, which is not a check on anything you own. A typo'd weekday
    # skips that slot loudly rather than taking down every poll of the week.
    for look_weekday, look_hour in sorted(
        (looks or {}).items(), key=lambda kv: (_WEEKDAYS.get(kv[0], 99), kv[1]),
    ):
        weekday_index = _WEEKDAYS.get(look_weekday)
        if weekday_index is None:
            print(
                f"autorun: autorun.looks weekday {look_weekday!r} is not one of "
                f"{sorted(_WEEKDAYS)} -- that look is skipped",
                file=sys.stderr,
            )
            continue
        look_due = _this_calendar_week_at(now, weekday_index, int(look_hour))
        # The kickoff window this look is ABOUT: the first one that has not
        # started when it fires. Attached so the all-clear can name who
        # locks first -- and never a research `slot`, which reads `kind`.
        ahead = [c for c in clusters if (to_local(c[0]) if to_local is not None else c[0]) > look_due]
        cluster = ahead[0] if ahead else []
        first = cluster[0] if cluster else None
        triggers.append(
            Trigger(
                id=f"look_{look_due.date().isoformat()}",
                due_at=look_due,
                grace_minutes=_LOOK_GRACE_MINUTES,
                label=f"look ({look_weekday} {int(look_hour):02d}:00)",
                kickoff=first,
                local_kickoff=(to_local(first) if (to_local is not None and first is not None) else first),
                kickoffs=tuple(cluster),
                kind="look",
            )
        )

    # The projection grade (scripts/grade_week.py): after Monday night's game,
    # before the waiver check. Built only when grade.enabled; a typo'd weekday
    # skips it loudly, same as research.
    if grade_weekday is not None:
        grade_index = _WEEKDAYS.get(grade_weekday)
        if grade_index is None:
            print(
                f"autorun: grade.weekday {grade_weekday!r} is not one of "
                f"{sorted(_WEEKDAYS)} -- the projection grade is skipped",
                file=sys.stderr,
            )
        else:
            grade_due = _this_calendar_week_at(now, grade_index, grade_hour)
            triggers.append(
                Trigger(
                    id=f"grade_{grade_due.date().isoformat()}",
                    due_at=grade_due,
                    grace_minutes=_WAIVER_GRACE_MINUTES,
                    label=f"grade ({grade_weekday} {grade_hour:02d}:00)",
                    kind="grade",
                )
            )

    return triggers


def resolve_looks(flags: list[str] | None, cfg: Config) -> dict[str, int]:
    """`{weekday: local hour}` for this run's due-diligence looks.

    `--look fri=19` (repeatable) wins over config entirely, since that is
    how every other schedule flag behaves; otherwise `autorun.looks`; and an
    empty `autorun.looks` falls back to the single legacy slot in
    `research.injury_report_*`, so a config written before looks existed
    keeps its Friday pass rather than silently losing it. A malformed flag is
    reported and skipped, never a crash in an unattended poll.
    """
    if flags:
        looks: dict[str, int] = {}
        for raw in flags:
            weekday, _, hour = raw.partition("=")
            try:
                looks[weekday.strip().lower()] = int(hour)
            except ValueError:
                print(f"autorun: --look {raw!r} is not DAY=HOUR -- skipped", file=sys.stderr)
        return looks
    if cfg.autorun.looks:
        return {str(k).lower(): int(v) for k, v in cfg.autorun.looks.items()}
    if cfg.research.enabled:
        return {cfg.research.injury_report_weekday: cfg.research.injury_report_hour}
    return {}


def _is_due(trigger: Trigger, now: datetime, fired: set[str]) -> bool:
    if trigger.id in fired:
        return False
    if now < trigger.due_at:
        return False
    if now > trigger.due_at + timedelta(minutes=trigger.grace_minutes):
        return False  # missed the window entirely -- firing this late helps nobody
    return True


def _fire(
    trigger: Trigger, args: argparse.Namespace, cfg: Config, season: int, week_num: int,
    games: dict | None = None, skip_research: bool = False,
) -> "tuple[bool, week_report.ReportRun | None, research.ResearchResult | None]":
    """Run `week_report.run_report`'s exact pipeline for `trigger`, writing
    reports/YYYY-wNN-<trigger-suffix>.md, and hand back the structured
    `ReportRun` too (for `actionable_summary`/notifications below) instead
    of only the rendered text `week_report.main()` used to produce.
    `--refresh` is always passed -- the whole point of a pre-kickoff/
    pre-waiver check firing at a specific moment is that it wants the
    latest information right then, not whatever happened to be cached from
    an earlier poll this week.

    With `research.enabled`, a research pass runs between a live report and a
    second report that reads it (see `_run_research`). `skip_research` is set
    when this trigger already paid for its research on an earlier poll.

    Returns `(True, run, research)` on success; `(False, None, research)` on
    failure, so the caller does NOT mark the trigger fired -- an unattended
    run that failed should be retried on the next poll, within the trigger's
    own grace window, not silently treated as done. `research` is None when no
    pass ran.
    """
    reports_dir = Path(args.reports_dir)
    # `trigger.id` embeds an ISO kickoff timestamp (colons and all) for a
    # pre-kickoff trigger -- fine as a state-file dict key, but ":" is not
    # a legal Windows filename character. Sanitized here, only for the
    # filename; `trigger.id` itself (the idempotency key) is untouched.
    trigger_suffix = re.sub(r'[<>:"/\\|?*]', "-", trigger.id)
    out_path = reports_dir / f"{datetime.now():%Y}-w{week_num:02d}-{trigger_suffix}.md"

    stream_positions = args.stream if args.stream is not None else cfg.season.stream_positions

    week_report_argv = [
        "--config", args.config,
        "--roster", args.roster,
        "--week", str(week_num),
        "--season", str(season),
        "--weeks-in-season", str(args.weeks_in_season),
        "--league-rosters", args.league_rosters,
        "--no-save-state",
        "--refresh",
        # The structured counterpart to `out_path`'s markdown. Reuses the
        # SAME sanitized suffix, so a check's rendered report and its
        # recommendation log are named for the same trigger and are trivial
        # to line up afterwards. `trigger.id` itself stays untouched -- it is
        # the idempotency key, and `trigger_suffix` exists precisely because
        # a pre-kickoff id embeds an ISO timestamp whose colons are illegal
        # in a Windows filename.
        "--week-log-source", trigger_suffix,
    ]
    if stream_positions:
        week_report_argv += ["--stream", *stream_positions]
    if args.waivers:
        week_report_argv.append("--waivers")
    if args.priority is not None:
        week_report_argv += ["--priority", str(args.priority)]

    print(f"autorun: firing {trigger.label!r} ({trigger.id}) -> {out_path}", file=sys.stderr)
    research_result = None
    try:
        run = week_report.run_report(week_report.parse_args(week_report_argv))
        if cfg.research.enabled and not skip_research:
            research_result = _run_research(trigger, run, cfg, season, week_num, games or {})
            if research_result.ok:
                # Re-read with the fresh research. The first report just
                # refreshed every live feed and they are still cached, so this
                # costs a re-read, not a second round of fetches.
                rerun_argv = [a for a in week_report_argv if a != "--refresh"]
                run = week_report.run_report(week_report.parse_args(rerun_argv))
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
        print(f"autorun: {trigger.id} exited {rc}", file=sys.stderr)
        return False, None, research_result
    except Exception as exc:  # noqa: BLE001 -- one bad trigger must never take down the whole poll
        print(f"autorun: {trigger.id} failed ({exc})", file=sys.stderr)
        return False, None, research_result

    if research_result is not None:
        run.sections.insert(min(1, len(run.sections)), research_section(research_result))
    report_text = week_report.render_report(run.sections, week_num, "markdown")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report_text, encoding="utf-8")
    return True, run, research_result


def _fire_grade(
    trigger: Trigger, cfg: Config, season: int, week_num: int,
) -> "tuple[bool, tuple[str, str] | None]":
    """Run the projection grade (`scripts/grade_week.scheduled_grade`) -- no
    weekly report, no research. `(False, None)` when nothing has finished yet
    or it failed, so the next poll retries inside the grace window."""
    from scripts import grade_week

    print(f"autorun: firing {trigger.label!r} ({trigger.id})", file=sys.stderr)
    try:
        result = grade_week.scheduled_grade(season, week_num, cfg)
    except Exception as exc:  # noqa: BLE001 -- one bad trigger must never take down the whole poll
        print(f"autorun: {trigger.id} failed ({exc})", file=sys.stderr)
        return False, None
    for alert in result.alerts:
        print(f"autorun: grade: {alert}", file=sys.stderr)
    if result.week is None:
        return False, None
    return True, result.message


# Prefix on the result of a slot pass that had nothing to research. Not a
# failure, so a notification must never call it one.
_NOT_NEEDED = "not needed"
_MAX_CANDIDATES = 12


def _run_research(
    trigger: Trigger, run: "week_report.ReportRun", cfg: Config, season: int, week_num: int, games: dict,
) -> "research.ResearchResult":
    """One research pass for `trigger`, built from the live report `run`. A
    pre-kickoff pass with nothing on the slot's teams is skipped outright:
    none of your players or candidates play, so it would spend Claude usage
    researching games you have no stake in."""
    from ffbot import research
    from ffbot.report import default_weekly_path

    ctx = research_context(trigger, run, season, week_num, games)
    if ctx.mode == "slot" and not ctx.roster and not ctx.candidates:
        when = _clock(trigger.local_kickoff or trigger.kickoff)
        return research.ResearchResult(
            ok=False, alerts=[f"{_NOT_NEEDED} -- none of your players or candidates play at {when}"],
        )
    week_path = default_weekly_path(week_num)
    print(f"autorun: researching ({ctx.mode}) -> {week_path}", file=sys.stderr)
    return research.run_research(ctx, cfg.research, week_path, repo_root=Path("."))


def research_context(
    trigger: Trigger, run: "week_report.ReportRun", season: int, week_num: int, games: dict,
) -> "research.ResearchContext":
    """What the research run is told, from a live report. A pre-kickoff pass
    is scoped to the teams playing at that kickoff; every other pass covers
    the whole roster. Candidates are the plan's claims and adds plus the top
    streamers, so research reaches the players the waiver side is weighing."""
    from ffbot import research
    from ffbot.models import BENCH, IR_SLOTS

    slot = trigger.kind == "kickoff" and trigger.kickoff is not None
    covered = trigger.kickoffs or ((trigger.kickoff,) if trigger.kickoff else ())
    slot_teams = tuple(sorted(t for t, g in games.items() if slot and g.kickoff in covered))

    def in_scope(team: str) -> bool:
        return (team in slot_teams) if slot else True

    roster: list[str] = []
    loaded = getattr(run, "loaded", None)
    for p in getattr(loaded, "players", None) or []:
        if not in_scope(p.team):
            continue
        pos = p.eligible_positions[0] if p.eligible_positions else ""
        if p.selected_position in IR_SLOTS:
            where = "IR"
        elif not p.selected_position or p.selected_position == BENCH:
            where = "bench"
        else:
            where = "starter"
        roster.append(f"{p.name} ({pos}, {p.team}, {where}, Sleeper status: {p.status or '-'})")

    seen: set[str] = set()
    candidates: list[str] = []

    def add(name: str, position: str, team: str, status: str = "") -> None:
        if not name or name in seen or not in_scope(team):
            return
        seen.add(name)
        fields = [f for f in (position, team, status) if f]
        candidates.append(f"{name} ({', '.join(fields)})")

    plan = getattr(run, "plan", None)
    for row in list(getattr(plan, "claims", None) or []) + list(getattr(plan, "adds", None) or []):
        # A row's `backups` are candidates the waiver side is weighing too.
        for r in (row, *getattr(row, "backups", ())):
            avail = getattr(r, "availability", None)
            add(
                r.add_name, getattr(r, "position", ""), getattr(r, "add_team", ""),
                avail.label() if avail is not None else "",
            )
    for rows in (getattr(run, "streamers", None) or {}).values():
        for c in rows[:3]:
            add(c.name, c.position, c.team)

    return research.ResearchContext(
        season=season,
        week=week_num,
        mode="slot" if slot else "full",
        kickoff_et=trigger.kickoff.isoformat(timespec="minutes") if slot else "",
        slot_teams=slot_teams,
        roster=tuple(roster),
        candidates=tuple(candidates[:_MAX_CANDIDATES]),
    )


def research_line(result: "research.ResearchResult") -> str:
    """One notification line saying whether research ran and what it found.
    An override is named, because it is a status that will beat Sleeper's."""
    if result.ok:
        if result.overrides:
            line = (
                f"Research: updated -- {len(result.overrides)} official status(es): "
                + "; ".join(result.overrides[:3])
            )
        else:
            line = "Research: updated -- no official status changes"
        if result.downgraded:
            line += f"; {len(result.downgraded)} unverified kept as notes"
        return line
    first = result.alerts[0] if result.alerts else "research did not complete"
    if first.startswith(_NOT_NEEDED):
        return f"Research: {first}"
    return f"Research FAILED: {first}"


def research_section(result: "research.ResearchResult") -> str:
    """The report file's own record of a research pass."""
    lines = ["RESEARCH", "-" * 60, f"  {research_line(result)}"]
    lines.extend(f"  status override: {o}" for o in result.overrides)
    lines.extend(f"  kept as a note (no official source): {d}" for d in result.downgraded)
    lines.extend(f"  {a}" for a in result.alerts[1:])
    if result.transcript:
        lines.append("  summary:")
        lines.extend(f"    {ln}" for ln in result.transcript.splitlines()[:12])
    return "\n".join(lines)


def actionable_summary(run: "week_report.ReportRun", min_waiver_net: float, cfg=None) -> list[str]:
    """What is worth waking a human up for. Empty means "stay quiet".

    A lineup move ALWAYS counts -- the tool wants a change made in the
    Sleeper app right now. A waiver row only counts when it is typed
    `kind == "claim"` (never `"add"`: HOLD-PRIORITY economics say "don't
    spend anything on this yet") AND its `net` clears `min_waiver_net`. A
    week where nothing clears the bar stays quiet rather than buzzing a
    phone for a marginal row.

    Returns the rendered SECTIONS, so `notification_for` can hand the same
    list to the transport whether or not there is anything else to add.
    """
    sections: dict[str, list[str]] = {}
    claims, adds = [], []
    rendered = []
    for c in run.waivers:
        if c.net < min_waiver_net:
            continue
        if c.kind == "claim":
            claims.extend(move_line(run, c, "CLAIM"))
            rendered.append(c)
        elif c.kind == "add" and getattr(c, "availability", None) is not None:
            adds.extend(move_line(run, c, "ADD"))
            rendered.append(c)
    # IR moves are free and executable, so they are ADD/DROP rows. An
    # activation always wakes the phone (Sleeper blocks every transaction
    # until it is done); a lone move to IR does under `notify.ir_moves_wake`,
    # and otherwise rides along on a message already going out.
    ir_lines, activation = ir_move_lines(run, _merged_ir(rendered))
    ir_wakes = bool(ir_lines) and (
        activation or cfg is None or getattr(cfg.notify, "ir_moves_wake", True)
    )
    sections["WAIVERS"] = claims
    sections["ADD/DROP"] = adds

    if run.plan is not None and run.plan.start_sit:
        sections["START/SIT"] = start_sit_lines(run)
    elif (
        run.plan is None
        and getattr(getattr(run, "brief", None), "lineup", None) is not None and run.brief.lineup.moves
    ):
        # Board-less runs only. With a plan, an empty `start_sit` IS the
        # answer: this used to fall through to the brief's raw moves, which
        # is how "Brissett: BN -> QB" reached the phone on 2026-10-11.
        sections["START/SIT"] = _lineup_fallback_lines(run)

    # Your own DEF facing your own QB/K/pass-catchers is a lineup defect the
    # optimizer cannot see, and it lived only in the brief's alerts -- which
    # never reach a push (it cost a week on 2026-10-18). A START/SIT row.
    conflicts = conflict_lines(run)
    if conflicts:
        sections["START/SIT"] = [*sections.get("START/SIT", []), *conflicts]

    # MONITOR is added ONLY once the decision sections have proved
    # non-empty. A speculative row may ride along on a message already
    # going out; it may never be the reason one is sent -- it is by
    # construction below the bar, and this function is what decides whether
    # to wake a human. `TestSpeculativeNeverTriggersANotification` asserted
    # exactly that and passed vacuously, because it called this function
    # WITHOUT `cfg` while `notification_for` always passes one. So the
    # 2026-09-20 15:05 pre-kickoff check sent a MONITOR section and nothing
    # else -- bypassing `heartbeat_message`, which would have said the
    # lineup was set and named the starters locking at 15:05.
    body = render_sections(sections)
    if not body and not ir_wakes:
        return []
    sections["ADD/DROP"] = [*ir_lines, *adds]
    body = render_sections(sections)
    if cfg is not None:
        monitor = monitor_lines(run, cfg, pre_run=False)
        if monitor:
            sections["MONITOR"] = monitor
            body = render_sections(sections)
    return [body]


def _backups_suffix(row) -> str:
    """` -- backups: GB, SF` when a row carries an ordered fallback (the other
    candidates for the same slot, or the other claims spending the same
    drop); empty otherwise."""
    backups = getattr(row, "backups", None) or ()
    if not backups:
        return ""
    return " -- backups: " + ", ".join(b.add_name for b in backups)


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _priority_line(run: "week_report.ReportRun", cfg) -> str | None:
    """`Rolling priority: you're 7th of 12` -- what a claim would spend."""
    priority = getattr(getattr(run, "loaded", None), "waiver_priority", None)
    if priority is None:
        return None
    num_teams = getattr(getattr(cfg, "draft", None), "num_teams", 0) or 0
    return f"Rolling priority: you're {_ordinal(int(priority))}" + (f" of {num_teams}" if num_teams else "")


def _gain_text(row) -> str:
    d = getattr(row, "decision", None)
    if d is None:
        return ""
    return f"{d.week_gain:+.1f} this wk, {d.ros_gain_per_week:+.1f}/wk ROS"


def _clears_text(row) -> str:
    clears = getattr(getattr(row, "availability", None), "clears_at", None)
    if clears is None:
        return ""
    from ffbot.availability import local_clock

    return f"clears {local_clock(clears)}"


def _who(row) -> str:
    return f"{getattr(row, 'position', '') or ''} {row.add_name}".strip()


def claim_line(row) -> str:
    """`CLAIM DEF Kansas City Chiefs (drop Detroit Lions) -- +3.6 this wk,
    -0.0/wk ROS; clears Wed 3:05AM; if it clears: start at DEF over Detroit
    Lions (+3.6 this week) -- backups: Green Bay Packers, San Francisco 49ers`"""
    if_clears = getattr(getattr(row, "if_clears", None), "text", "") or ""
    parts = [t for t in (_gain_text(row), _clears_text(row), if_clears) if t]
    body = f" -- {'; '.join(parts)}" if parts else ""
    return f"CLAIM {_who(row)} (drop {row.drop_name or '-'}){body}{_backups_suffix(row)}"


def _seat_note(run: "week_report.ReportRun", name: str) -> str:
    """`starts at DEF over Detroit Lions` when the plan seats a free-agent
    add -- the row carries its own consequence, so no lineup section is
    needed to say it."""
    for line in getattr(getattr(run, "plan", None), "start_sit", None) or []:
        if getattr(line, "kind", "") == "add_start" and getattr(line, "start_name", "") == name:
            slot = getattr(line, "slot_display", "") or getattr(line, "slot", "")
            over = getattr(line, "bench_name", "")
            return f"starts at {slot}" + (f" over {over}" if over else "")
    return ""


def add_line(run: "week_report.ReportRun", row) -> str:
    """`ADD (free agent) DEF Green Bay Packers (drop Detroit Lions) -- +3.7
    this wk, -0.0/wk ROS; starts at DEF over Detroit Lions -- backups: ...`"""
    parts = [t for t in (_gain_text(row), _seat_note(run, row.add_name)) if t]
    body = f" -- {'; '.join(parts)}" if parts else ""
    return f"ADD (free agent) {_who(row)} (drop {row.drop_name or '-'}){body}{_backups_suffix(row)}"


def _wait_line(rows) -> str | None:
    """`Wait for free agency (clears Wed 3:05AM): DEF Green Bay Packers (+3.7
    this wk), ...` -- the best rows on waivers that are NOT worth priority:
    the free-agent check's list, previewed."""
    waits = [r for r in rows if getattr(r, "kind", "") == "wait"][:3]
    if not waits:
        return None
    clears = next((t for t in (_clears_text(r) for r in waits) if t), "")
    items = []
    for r in waits:
        d = getattr(r, "decision", None)
        items.append(_who(r) + (f" ({d.week_gain:+.1f} this wk)" if d is not None else ""))
    return "Wait for free agency" + (f" ({clears})" if clears else "") + ": " + ", ".join(items)


# --- The push body: instructions, not sentences ----------------------------
#
# This is the surface the manager actually reads (CLAUDE.md, "the push IS the
# product"). The first version wrote each recommendation as a prose clause
# with its full derivation attached, which on a phone produced lines like
# "WR Caleb Douglas (MIA) -- 8.5 this wk vs your Tyjae Spears 7.6; rostered
# in 21.9% -> 50.7% of leagues; 3,062,888 leagues added him in 48h" and drew
# the verdict "I have no idea what this means" (2026-09-16).
#
# The rules that replaced it, all from that feedback:
#
#   * LABELLED SECTIONS, and NOTHING ELSE: START/SIT, ADD/DROP, WAIVERS,
#     MONITOR, in that order. The manager's call, 2026-09-20 -- he marked
#     every other line of a quiet check as unnecessary and said "that's it,
#     nothing else. Merge the fields as needed too." So anything that used
#     to ride outside a section is now a ROW INSIDE one (rolling priority
#     and what to leave for free agency are WAIVERS rows; what the run did
#     with your claims is the top of WAIVERS; the closest call the plan
#     declined is a MONITOR row) or it is gone. What is gone: the "No
#     lineup changes" opener, which restates the title; the locking-at and
#     projected-lineup lines; the availability preamble; the research
#     status line; the feed-health all-clear; and "Checked HH:MM". See
#     `_title_suffix` for the one thing that survived, in the title.
#   * ONE LINE PER TRANSACTION, not per component. An add, the drop that
#     pays for it and the lineup move it causes are a single thing you do in
#     the Sleeper app, so they read as one instruction -- "ADD x DROP y
#     START at RB" -- and the lineup half is NOT repeated under START/SIT.
#     `_consequence_names` is what keeps that promise.
#   * VERB-LED, capitalised: ADD, DROP, CLAIM, START, SIT, MOVE. The line is
#     a thing to do, not a finding to interpret.
#   * The DERIVATION stays out. Ownership percentages, league-add counts,
#     clear times, if-it-clears consequences and backup rationale all live in
#     the report file and the GUI. The push gets points and, at most, a
#     three-word reason.
#   * Nothing that is true every week earns a line. The availability
#     preamble ("free agency open since Wed 2:08AM...") was identical on
#     every run, so it was read once and thereafter only pushed the real
#     content further down the screen.
#
# MONITOR is specifically the NEAR MISSES -- players who came close to a bar
# and could clear it next week (the manager's definition, 2026-09-16). Three
# kinds qualify: the best row that did not clear `notify.min_waiver_net`, a
# row refused by the noise floor, and a speculative row (below your worst
# rostered player, but the league is moving on him). It is explicitly not a
# list of everything the scan rejected.
_SECTION_ORDER = ("START/SIT", "ADD/DROP", "WAIVERS", "MONITOR")


def _pts(value) -> str:
    return f"{value:+.1f}" if value is not None else ""


def _row_gain(row):
    d = getattr(row, "decision", None)
    return getattr(d, "week_gain", None) if d is not None else None


def _short_who(row) -> str:
    pos = getattr(row, "position", "") or ""
    return f"{pos} {row.add_name}".strip()


def _alt_line(row) -> str | None:
    """`alt: Green Bay, San Francisco` -- the backups for a move only ONE of
    which can be executed. Named, never explained."""
    names = [b.add_name for b in (getattr(row, "backups", ()) or ())][:2]
    return ("    alt: " + ", ".join(names)) if names else None


def _seat_clause(run: "week_report.ReportRun", name: str) -> str:
    """`START at RB over D'Andre Swift` when the plan seats this add.

    This is the blending: the lineup consequence rides on the add's own
    line, because in the Sleeper app it is the same visit.
    """
    for line in getattr(getattr(run, "plan", None), "start_sit", None) or []:
        if getattr(line, "kind", "") == "add_start" and getattr(line, "start_name", "") == name:
            slot = getattr(line, "slot_display", "") or getattr(line, "slot", "")
            over = getattr(line, "bench_name", "")
            return f"START at {slot}" + (f" over {over}" if over else "")
    return ""


def _consequence_names(run: "week_report.ReportRun") -> set:
    """Players whose lineup line is already carried by an add/claim line.

    START/SIT must not repeat them -- that is what made the old body read as
    two unrelated instructions for one move.
    """
    return {
        getattr(line, "start_name", "")
        for line in (getattr(getattr(run, "plan", None), "start_sit", None) or [])
        if getattr(line, "kind", "") == "add_start"
    }


def move_line(run: "week_report.ReportRun", row, verb: str) -> list[str]:
    """`CLAIM DEF Kansas City Chiefs  DROP Detroit Lions  START at DEF  +3.5`

    A row whose open spot comes from parking a player in IR leads with that
    move -- `IR Jayden Reed  ADD WR X  START at FLEX  +4.1` -- because in
    the Sleeper app it is one visit, and the add is impossible without it.
    """
    parts = [f"{verb} {_short_who(row)}"]
    via_ir = getattr(row, "via_ir", "") or ""
    if via_ir:
        parts.insert(0, f"IR {via_ir}")
    if getattr(row, "drop_name", ""):
        parts.append(f"DROP {row.drop_name}")
    seat = _seat_clause(run, row.add_name)
    if seat:
        parts.append(seat)
    gain = _pts(_row_gain(row))
    line = "  " + "  ".join(parts) + (f"  {gain}" if gain else "")
    out = [line]
    alt = _alt_line(row)
    if alt:
        out.append(alt)
    return out


def ir_move_lines(
    run: "week_report.ReportRun", merged: set | frozenset = frozenset(), *, to_ir: bool = True,
) -> tuple[list[str], bool]:
    """ADD/DROP rows for the plan's IR moves (`GamePlan.ir_moves`) that no
    add line already carries (`merged`: names rendered as `IR X  ADD ...`).

    `  ACTIVATE X from IR  (Sleeper blocks adds until done)` comes first: a
    player whose IR eligibility lapsed freezes every transaction. Then
    `  IR Reed (IR)  frees a bench spot`. `to_ir=False` renders activations
    only. Returns `(lines, has_activation)`.
    """
    moves = list(getattr(getattr(run, "plan", None), "ir_moves", None) or [])
    lines: list[str] = []
    activation = False
    for m in moves:
        if m.kind != "activate":
            continue
        activation = True
        drop = f"  DROP {m.drop_name}" if getattr(m, "needs_drop", False) and m.drop_name else ""
        lines.append(f"  ACTIVATE {m.name} from IR{drop}  (Sleeper blocks adds until done)")
    if to_ir:
        fills = _ir_fills(run, merged)
        for m in moves:
            if m.kind == "to_ir" and m.name not in merged:
                status = f" ({m.status})" if m.status else ""
                fill = fills.pop(0) if fills else None
                tail = f"  ->  ADD {fill[1]}" if fill else ""
                lines.append(f"  IR {m.name}{status}  frees a bench spot{tail}")
    return lines, activation


def _ir_fills(run: "week_report.ReportRun", merged: set | frozenset = frozenset()) -> list[tuple[str, str]]:
    """Who to put in each bench spot a move to IR frees and no add already
    funds: `[(name, "POS Name  +0.9 wk"), ...]`, best first, one per spot.

    The spot is free -- no drop, no waiver priority -- so the noise floor
    (which guards a move that costs something) does not apply: the best
    free agent you could add right now with positive gain fills it. Real
    executable rows come first, then the plan's near misses. The manager's
    call, 2026-10-07: "it's a FREE position", and a push that says "frees a
    bench spot" without naming anyone leaves the decision half made.
    """
    plan = getattr(run, "plan", None)
    open_moves = [m for m in (getattr(plan, "ir_moves", None) or []) if m.kind == "to_ir" and m.name not in merged]
    if not open_moves:
        return []
    cands: list[tuple[float, str, str]] = []
    for r in getattr(run, "waivers", None) or []:
        if _addable_now(r) and getattr(r, "kind", "") == "add" and not getattr(r, "drop_name", "")                 and not getattr(r, "via_ir", "") and r.net > 0.0:
            gain = _pts(_row_gain(r))
            cands.append((r.net, r.add_name, f"{_short_who(r)}" + (f"  {gain}" if gain else "")))
    for m in getattr(plan, "near_misses", None) or []:
        if m.drop_name or getattr(m.availability, "status", "") == "waivers":
            continue
        cands.append((m.week_gain + m.ros_gain_per_week, m.add_name,
                      f"{m.position} {m.add_name}  {m.week_gain:+.1f} wk"))
    out: list[tuple[str, str]] = []
    seen: set = set()
    for _, name, text in sorted(cands, key=lambda c: -c[0]):
        if name in seen:
            continue
        seen.add(name)
        out.append((name, text))
        if len(out) >= len(open_moves):
            break
    return out


def _merged_ir(rows) -> set:
    return {getattr(r, "via_ir", "") for r in rows if getattr(r, "via_ir", "")}


def auth_probe(cfg: Config, state: dict, now: datetime, *, probe=None, send=None) -> None:
    """Probe the research CLI's login on a throttle and push when it is dead.

    State lives under `_auth` in the autorun state file: `checked_at`, `ok`
    and `pushed_at`. Healthy -> re-probe every `auth_check_hours`; broken ->
    re-probe every poll, push at most every `auth_nag_hours`. A dead login
    otherwise surfaces only as a failed research pass minutes before kickoff.
    """
    rc = cfg.research
    if not rc.enabled or rc.auth_check_hours <= 0:
        return
    last = state.get("_auth") or {}
    checked = _parse_dt(last.get("checked_at"))
    if last.get("ok", True) and checked is not None and now - checked < timedelta(hours=rc.auth_check_hours):
        return
    if probe is None:
        from ffbot import research

        probe = research.check_login
    ok, reason = probe(rc)
    entry = {"checked_at": now.isoformat(timespec="seconds"), "ok": ok, "pushed_at": last.get("pushed_at")}
    state["_auth"] = entry
    if ok or cfg.notify.channel == "off":
        return
    pushed = _parse_dt(last.get("pushed_at"))
    if pushed is not None and now - pushed < timedelta(hours=rc.auth_nag_hours):
        return
    if send is None:
        from ffbot import notify

        send = lambda t, b: notify.send(cfg.notify, t, b)  # noqa: E731
    for alert in send("Claude login problem -- research will FAIL", reason):
        print(f"autorun: notify: {alert}", file=sys.stderr)
    entry["pushed_at"] = now.isoformat(timespec="seconds")


def _parse_dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def conflict_lines(run: "week_report.ReportRun") -> list[str]:
    """Rows for `week.same_game_conflicts`, taken from the brief's alerts --
    but only a conflict the plan ALSO acts on: one of the players named in it
    is benched or dropped by a START/SIT row. Naming a defect and then not
    recommending a change to either player gave the manager nothing to do
    (2026-11-16). With no plan there is no recommendation, so no row."""
    from ffbot import week

    alerts = getattr(getattr(run, "brief", None), "alerts", None) or []
    plan = getattr(run, "plan", None)
    changed = {getattr(m, "bench_name", "") for m in (getattr(plan, "start_sit", None) or ())} - {""}
    out = []
    for a in alerts:
        if week.SAME_GAME_MARKER not in a:
            continue
        head, _, tail = a.partition(week.SAME_GAME_MARKER)
        named = {head.replace("(DEF)", "").strip(), *(n.strip() for n in tail.split(","))}
        if named & changed:
            out.append(f"  CONFLICT {a}")
    return out


def start_sit_lines(run: "week_report.ReportRun", limit: int = 4) -> list[str]:
    """Pure lineup work -- the moves NOT already carried by an add's line.

    Built from `gameplan.SwapLine`'s typed fields rather than reformatting
    its rendered `.text`, which carries the reason clause this section drops.
    """
    plan = getattr(run, "plan", None)
    lines = list(getattr(plan, "start_sit", None) or []) if plan is not None else []
    already = _consequence_names(run)
    out: list[str] = []
    shown = 0
    for line in lines:
        kind = getattr(line, "kind", "")
        if kind == "add_start":
            continue  # blended onto the add's own line
        start = getattr(line, "start_name", "")
        if start and start in already:
            continue
        if shown >= limit:
            out.append(f"    +{len(lines) - shown} more")
            break
        bench = getattr(line, "bench_name", "")
        delta = _delta_of(line)
        if kind == "slot_shift":
            frm = getattr(line, "from_slot_display", "") or getattr(line, "from_slot", "")
            to = getattr(line, "slot_display", "") or getattr(line, "slot", "")
            out.append(f"  MOVE {start}  {frm} -> {to}".rstrip())
        elif start and bench:
            # The label never reached a push before 2026-10-10: a +0.4 call
            # and a +6 one read identically on the phone.
            toss = " toss-up" if getattr(line, "toss_up_note", "") else ""
            out.append(f"  START {start}  SIT {bench}  {_pts(delta)}{toss}".rstrip())
        elif start:
            slot = getattr(line, "slot_display", "") or getattr(line, "slot", "")
            out.append(f"  START {start}  at {slot}  {_pts(delta)}".rstrip())
        elif bench:
            out.append(f"  SIT {bench}  {_pts(delta)}".rstrip())
        else:
            continue
        shown += 1
    return out


def _delta_of(line):
    """This-week points the swap is worth, from the typed metrics rather
    than parsed out of the rendered text."""
    start = getattr(line, "start_proj", None)
    bench = getattr(line, "bench_proj", None)
    if start is None or bench is None:
        return None
    return start - bench


def _lineup_fallback_lines(run: "week_report.ReportRun", limit: int = 4) -> list[str]:
    """A board-less run has no `plan`, only the optimizer's raw moves."""
    moves = list(getattr(getattr(run, "brief", None), "lineup", None).moves or [])
    out = [f"  {m}" for m in moves[:limit]]
    if len(moves) > limit:
        out.append(f"    +{len(moves) - limit} more")
    return out


# How many near misses MONITOR carries. The manager's call, 2026-09-25: two
# or three is fine, as long as every one is somebody he could actually add.
_MONITOR_LIMIT = 3


def _addable_now(row) -> bool:
    """A near miss has to be a move he could make in the Sleeper app right
    now, not a curiosity: a free agent (known availability, so no claim is
    needed) or a player on waivers he can put a claim in for. A `wait` row,
    an add with unknown availability, and a speculative row (below the
    worst player on the roster) are all out."""
    kind = getattr(row, "kind", "")
    if kind == "claim":
        return True
    return kind == "add" and getattr(row, "availability", None) is not None


def monitor_lines(run: "week_report.ReportRun", cfg, pre_run: bool = True) -> list[str]:
    """Near misses: up to `_MONITOR_LIMIT` real, executable moves that just
    missed `notify.min_waiver_net`, best first, each written as the move it
    would be (`ADD WR X  DROP Y  +1.2  under the 2.0 bar`); then, filling the
    rest, players whose gain is real but inside the noise floor
    (`GamePlan.near_misses`), one per position.

    Speculative rows -- players BELOW your worst rostered player, listed
    because other managers were moving on them -- used to appear here too,
    with a demand note ("1 rival claimed him at the last run"). The manager's
    call on 2026-09-25: a player a rival failed to win is not something to
    watch. They stay in the report and the week log (`GamePlan.speculative`);
    they never reach the push. `pre_run` is kept for callers.
    """
    min_net = cfg.notify.min_waiver_net
    # Names already carried by an IR row's fill are not repeated here.
    seen: set = {n for n, _ in _ir_fills(run, _merged_ir(getattr(run, "waivers", None) or []))}
    out: list[str] = []
    rows = sorted(
        (r for r in (getattr(run, "waivers", None) or []) if _addable_now(r) and 0.0 < r.net < min_net),
        key=lambda r: -r.net,
    )
    for r in rows:
        if r.add_name in seen:
            continue
        seen.add(r.add_name)
        verb = "CLAIM" if r.kind == "claim" else "ADD"
        parts = [f"{verb} {_short_who(r)}"]
        if getattr(r, "via_ir", ""):
            parts.insert(0, f"IR {r.via_ir}")
        elif getattr(r, "drop_name", ""):
            parts.append(f"DROP {r.drop_name}")
        gain = _pts(_row_gain(r))
        out.append("  " + "  ".join(parts) + (f"  {gain}" if gain else "") + f"  under the {min_net:.1f} bar")
        if len(out) >= _MONITOR_LIMIT:
            return out

    # Then players whose gain is real but inside the noise floor -- the
    # manager's call, 2026-09-27: a kicker worth +0.7/wk over yours is what
    # MONITOR is for. Only someone you could add now: a free agent, or a
    # player on waivers you can put a claim in for.
    # One per position: three kickers are one decision, not three.
    positions = {getattr(r, "position", "").upper() for r in rows if r.add_name in seen}
    for m in getattr(getattr(run, "plan", None), "near_misses", None) or []:
        if m.add_name in seen or m.position.upper() in positions:
            continue
        seen.add(m.add_name)
        positions.add(m.position.upper())
        on_waivers = getattr(m.availability, "status", "") == "waivers"
        parts = [f"{'CLAIM' if on_waivers else 'ADD'} {m.position} {m.add_name}"]
        if m.drop_name:
            parts.append(f"DROP {m.drop_name}")
        parts.append(f"{m.week_gain:+.1f} wk  {m.ros_gain_per_week:+.1f}/wk ROS")
        parts.append(f"under the {m.floor:.1f} noise floor")
        out.append("  " + "  ".join(parts))
        if len(out) >= _MONITOR_LIMIT:
            break
    return out


def render_sections(sections: dict, tail=None) -> str:
    """`{"START/SIT": [...], ...}` -> the push body.

    An empty section is omitted rather than rendered as a header with
    nothing under it: a heading that says "nothing here" costs the same
    screen space as one that says something.
    """
    blocks = []
    for name in _SECTION_ORDER:
        lines = sections.get(name) or []
        if lines:
            blocks.append("\n".join([name, *lines]))
    body = "\n\n".join(blocks)
    for extra in tail or []:
        if extra:
            body += ("\n\n" if body else "") + extra
    return body


def waiver_summary(run: "week_report.ReportRun", cfg) -> list[str]:
    """The Tuesday claims check.

    Deliberately NO start/sit section: the run is the night before waivers
    process, nothing has moved yet, and a lineup line here is noise you
    cannot act on -- the standing rule that each check's message is shaped
    by its purpose.
    """
    min_net = cfg.notify.min_waiver_net
    claims, adds = [], []
    for c in run.waivers:
        if c.net < min_net:
            continue
        if getattr(c, "kind", "") == "claim":
            claims.extend(move_line(run, c, "CLAIM"))
        elif getattr(c, "kind", "") == "add" and getattr(c, "availability", None) is not None:
            adds.extend(move_line(run, c, "ADD"))
    # Only an activation: it blocks the very claims this check is for. A
    # plain move to IR already leads any claim that needs it (`move_line`).
    activations, _ = ir_move_lines(run, to_ir=False)
    if not claims and not adds and not activations:
        return []
    adds = [*activations, *adds]

    # Priority and "leave it for free agency" are WAIVERS ROWS now, not a
    # tail hanging off the body -- four sections and nothing else.
    sections = {"WAIVERS": [*claims, *_waiver_context_rows(run, cfg)], "ADD/DROP": adds,
                "MONITOR": monitor_lines(run, cfg, pre_run=True)}
    body = render_sections(sections)
    return [body] if body else []


def _waiver_context_rows(run: "week_report.ReportRun", cfg) -> list[str]:
    """`Rolling priority: ...` and `Wait for free agency: ...`, indented as
    rows under WAIVERS. They used to hang off the body as loose lines."""
    return [f"  {t}" for t in (_priority_line(run, cfg), _wait_line(run.waivers)) if t]


def _claim_outcome_lines(run: "week_report.ReportRun", say_none: bool = False) -> list[str]:
    """What Sleeper did with your claims at the run (`LoadedReport.claim_outcomes`).

    `say_none` is accepted and ignored. An explicit "No claim of yours was
    processed at the run." was removed on 2026-09-16 as unreadable: if you
    put no claims in, being told none processed answers a question you did
    not ask and reads as though something failed. A claim that DID process
    is still reported -- that one is news.
    """
    return [o.text() for o in (getattr(getattr(run, "loaded", None), "claim_outcomes", None) or [])]


def post_waiver_summary(run: "week_report.ReportRun", cfg) -> list[str]:
    """The Wednesday free-agent check: any START/SIT the plan holds, what the run did with your claims,
    then who to pick up. The rival-claim demand signal is knowable here and
    not on Tuesday, so MONITOR carries it (`pre_run=False`)."""
    min_net = cfg.notify.min_waiver_net
    adds = []
    rendered = []
    for c in run.waivers:
        if getattr(c, "kind", "") == "add" and getattr(c, "availability", None) is not None and c.net >= min_net:
            adds.extend(move_line(run, c, "ADD"))
            rendered.append(c)
    ir_lines, _ = ir_move_lines(run, _merged_ir(rendered))
    adds = [*ir_lines, *adds]
    outcomes = _claim_outcome_lines(run)
    # The lineup moves the plan already holds ride along (2026-11-12): a bye
    # starter sat in the lineup all week because only Thursday's check
    # carried START/SIT, and the manager reads the Wednesday push.
    lineup = start_sit_lines(run) if run.plan is not None and run.plan.start_sit else []
    if not adds and not outcomes and not lineup:
        # MONITOR alone must never make a check "actionable" -- it is
        # information, not work. With nothing to do, the heartbeat carries
        # it instead, the same rule that stops a speculative row from ever
        # triggering a notification of its own.
        return []
    # What the run did with your claims is a WAIVERS row, not its own
    # "WAIVER RESULTS" block -- four sections and nothing else.
    sections = {"START/SIT": lineup, "ADD/DROP": adds, "WAIVERS": [f"  {o}" for o in outcomes],
                "MONITOR": monitor_lines(run, cfg, pre_run=False)}
    body = render_sections(sections)
    return [body] if body else []


def _title_suffix(run: "week_report.ReportRun", research) -> str:
    """The ONE thing that survived the move to four sections, and it lives
    in the TITLE rather than the body.

    A check whose research pass failed, or that fell back on a live feed,
    produced its four sections from partial data -- and with the body
    stripped to sections there is nowhere in it for that to go. Silence
    would make a degraded run look exactly like a healthy one, which is the
    failure the whole all-clear design exists to prevent. So it goes where
    it costs no body line and is still unmissable. Empty on a healthy run,
    which is every run.
    """
    if research is not None and research_line(research).startswith("Research FAILED"):
        return " -- RESEARCH FAILED, check the report"
    health = _data_health(run)
    if health and not health.startswith("Live data: every"):
        return " -- NOT fully live, check the report"
    return ""


def _quiet_message(
    run: "week_report.ReportRun", trigger: Trigger, headline: str, lines: list[str],
    research: "research.ResearchResult | None", checked_at: datetime | None = None,
) -> tuple[str, str]:
    """Title plus the four sections `lines` already holds. Nothing is
    appended: no research status, no feed-health all-clear, no "Checked
    HH:MM" (the manager's call, 2026-09-20). A degraded run says so in the
    title -- see `_title_suffix`.

    `checked_at` is accepted and ignored; callers and tests still pass it.
    """
    title = f"ffbot W{run.week}: {trigger.label} -- {headline}" + _title_suffix(run, research)
    return title, "\n".join(lines)


def _quiet_sections(run: "week_report.ReportRun", cfg, *, pre_run: bool) -> dict:
    """MONITOR for a check with nothing to do. One helper so all four quiet
    messages agree. There is no "closest call" fallback any more: it named
    whichever row came first, including a wait-for-free-agency player or a
    zero-gain row, and MONITOR is only people you could add now (2026-09-25)."""
    return {"MONITOR": monitor_lines(run, cfg, pre_run=pre_run)}


def waiver_heartbeat(
    run: "week_report.ReportRun", trigger: Trigger, cfg,
    research: "research.ResearchResult | None" = None, checked_at: datetime | None = None,
) -> tuple[str, str]:
    """Tuesday, nothing worth a claim. The title says that; the body is
    WAIVERS (your priority, and what to leave for free agency) and MONITOR.
    The "No claim worth your priority tonight." opener restated the title
    and the "the free-agent check will say who to pick up" line was true
    every single week, so both are gone."""
    sections = _quiet_sections(run, cfg, pre_run=True)
    sections["WAIVERS"] = _waiver_context_rows(run, cfg)
    return _quiet_message(
        run, trigger, "nothing worth a claim", _body_lines(sections), research, checked_at,
    )


def post_waiver_heartbeat(
    run: "week_report.ReportRun", trigger: Trigger, cfg,
    research: "research.ResearchResult | None" = None, checked_at: datetime | None = None,
) -> tuple[str, str]:
    """Wednesday, nothing worth adding: what the run did with your claims,
    under WAIVERS, and MONITOR."""
    sections = _quiet_sections(run, cfg, pre_run=False)
    sections["WAIVERS"] = [f"  {o}" for o in _claim_outcome_lines(run)]
    return _quiet_message(
        run, trigger, "nothing worth adding", _body_lines(sections), research, checked_at,
    )


def _body_lines(sections: dict) -> list[str]:
    """`render_sections` output as the line list `_quiet_message` takes."""
    body = render_sections(sections)
    return body.split("\n") if body else []


def notification_for(
    run: "week_report.ReportRun", trigger: Trigger, cfg: Config, games: dict,
    research: "research.ResearchResult | None" = None,
) -> "tuple[str, str] | None":
    """`(title, body)` to push for a completed check, or None to stay quiet.

    Pure, and shaped by `trigger.kind`. A pre-kickoff check sends its
    lineup-first `actionable_summary`, or an all-clear (`heartbeat_message`)
    when `cfg.notify.heartbeat` is on. The waiver-claims check sends
    `waiver_summary` -- claims with their fallback, never a lineup line --
    or, when nothing clears the bar, says so (`waiver_heartbeat`); the
    free-agent check sends `post_waiver_summary` or its own all-clear. A
    due-diligence look sends the same lineup-first body a pre-kickoff check
    does, or `look_heartbeat` -- it is a check on the ROSTER, which is the
    manager's call (2026-09-19) for every slot before the slate. The Friday
    slot this grew out of sent the research status line ALONE, no lineup and
    no adds, so an evening push had never once carried a decision.
    Whenever a research pass ran, the message says how it went, and a pass
    that FAILED is reported even from a check that would otherwise stay
    quiet: a broken login would otherwise leave every check silently running
    on live data alone. Anything else stays quiet.
    """
    failed = research is not None and research_line(research).startswith("Research FAILED")
    title = f"ffbot W{run.week}: {trigger.label}" + _title_suffix(run, research)

    def with_tail(lines: list[str]) -> str:
        # Nothing is appended any more -- the body is the four sections
        # and nothing else, and a failed research pass is in the title.
        return "\n".join(lines)

    if trigger.kind in ("waiver", "post_waiver"):
        body = waiver_summary(run, cfg) if trigger.kind == "waiver" else post_waiver_summary(run, cfg)
        if body:
            return title, with_tail(body)
        if cfg.notify.heartbeat:
            quiet = waiver_heartbeat if trigger.kind == "waiver" else post_waiver_heartbeat
            return quiet(run, trigger, cfg, research=research)
        if failed:
            return title, ""
        return None
    summary = actionable_summary(run, cfg.notify.min_waiver_net, cfg)
    if trigger.kind == "look":
        if summary:
            # No separate "Status override" block: `research_line` already
            # names up to three of them, and phone space is the constraint.
            return title, with_tail(summary)
        if cfg.notify.heartbeat:
            return look_heartbeat(run, trigger, cfg, games, research=research)
        if failed:
            return title, ""
        return None
    if summary:
        return title, with_tail(summary)
    if cfg.notify.heartbeat and trigger.kickoff is not None:
        return heartbeat_message(
            run, trigger, games, cfg.notify.min_waiver_net, research=research, cfg=cfg,
        )
    if failed:
        return title, ""
    return None


# The seams whose silent fallback would make an all-clear a lie.
_LIVE_SEAMS = ("projection", "roster", "slots", "league_rosters", "availability", "ir_rules")


def look_heartbeat(
    run: "week_report.ReportRun", trigger: Trigger, cfg, games: dict,
    research: "research.ResearchResult | None" = None, checked_at: datetime | None = None,
) -> tuple[str, str]:
    """A due-diligence look that found nothing to do still says so -- in the
    title. The body is MONITOR, the same as every other quiet check.

    This used to carry the starters that lock first, the projected lineup
    total and the research status line, on the reasoning that a look should
    show what it checked and came back clean on. The manager's call on
    2026-09-20 was that none of that is worth the screen space when the
    answer is "nothing to do". `games` is still taken so the signature does
    not churn.
    """
    return _quiet_message(
        run, trigger, "nothing to do",
        _body_lines(_quiet_sections(run, cfg, pre_run=False)), research, checked_at,
    )


def heartbeat_message(
    run: "week_report.ReportRun", trigger: Trigger, games: dict, min_waiver_net: float,
    checked_at: datetime | None = None,
    research: "research.ResearchResult | None" = None,
    cfg=None,
) -> tuple[str, str]:
    """The pre-kickoff all-clear. The TITLE is the all-clear; the body is
    MONITOR and nothing else.

    A quiet check used to produce no output at all, which made "ran and
    found nothing" indistinguishable from "never ran" -- on 2026-09-10 the
    18:47 check ran correctly and, forty minutes from kickoff, there was no
    way to tell. The fix over-corrected into a wall of reassurance, and on
    2026-09-20 the manager marked every line of it unnecessary: the "No
    lineup changes" opener (which restates the title), the locking-at and
    projected-lineup lines, the availability preamble, the research status
    line and the feed-health all-clear. The absence of the message is still
    the failure signal -- the message is just the title now.

    `games` and `min_waiver_net` are still taken: `min_waiver_net` is the
    fallback bar for `_quiet_sections`' closest call when `cfg` is absent,
    and `games` is kept so the signature does not churn for callers.
    """
    local = trigger.local_kickoff or trigger.kickoff
    title = f"ffbot W{run.week}: all clear for {local:%a} {_clock(local)} kickoff"
    monitor = monitor_lines(run, cfg, pre_run=True) if cfg is not None else []
    body = render_sections({"MONITOR": monitor})
    return title + _title_suffix(run, research), body


def _data_health(run: "week_report.ReportRun") -> str | None:
    """Whether every live Sleeper feed actually answered this run. Reads
    `week_log.live_sources` -- the same summary the week log records -- and
    deliberately not the alert lists, which carry a permanent scoring note
    even on a perfectly healthy run."""
    loaded = getattr(run, "loaded", None)
    if loaded is None:
        return None
    from ffbot import week_log

    sources = week_log.live_sources(loaded)
    fell_back = [
        f"{k}={sources.get(k)}" for k in _LIVE_SEAMS
        if sources.get(k) != "sleeper"
        and not (k == "availability" and sources.get(k) in (None, "off"))
        and not (k == "ir_rules" and sources.get(k) in (None, "config"))
    ]
    if not fell_back:
        return "Live data: every Sleeper feed answered."
    return "NOT fully live: " + ", ".join(fell_back) + " -- check the report."


def _refresh_league_rosters(args: argparse.Namespace) -> None:
    """Best-effort `import_league_rosters.py --live` refresh, gated by
    `--refresh-league-rosters`. Any failure prints a warning and continues
    -- a stale league_rosters.yml degrades denial/free-agent-pool accuracy,
    it never crashes an otherwise-working scheduled run."""
    from scripts import import_league_rosters

    try:
        rc = import_league_rosters.main([
            "--live", "--config", args.config, "--out", args.league_rosters,
        ])
        if rc != 0:
            print(f"autorun: league_rosters.yml refresh exited {rc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 -- a stale roster file is better than a crashed poll
        print(f"autorun: league_rosters.yml refresh failed ({exc})", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    # A legacy Windows console is cp1252; this repo's prose is not.
    # Without this the whole run completes and then dies on print.
    make_streams_safe()
    args = parse_args(argv)
    if args.chdir:
        os.chdir(args.chdir)
    cfg = Config.load(args.config)
    now = datetime.now()

    season = args.season if args.season is not None else projections.current_nfl_season()
    try:
        week_num = args.week if args.week is not None else current_week(season)
        games = this_week_games(season, week_num)
    except ScheduleError as exc:
        print(f"autorun: schedule fetch failed ({exc}) -- cannot determine this week's triggers", file=sys.stderr)
        return 1

    # The waiver-claims check's slot comes from config.yml's `autorun:`
    # block; the command-line flags (what the registered task passes) win
    # when given. A typo'd config weekday falls back to the dataclass
    # default, loudly.
    waiver_weekday = args.waiver_weekday or cfg.autorun.waiver_weekday
    if waiver_weekday not in _WEEKDAYS:
        print(
            f"autorun: autorun.waiver_weekday {waiver_weekday!r} is not one of {sorted(_WEEKDAYS)} "
            "-- using tue",
            file=sys.stderr,
        )
        waiver_weekday = "tue"
    waiver_hour = args.waiver_hour if args.waiver_hour is not None else cfg.autorun.waiver_hour
    triggers = build_triggers(
        games, now, args.lead_minutes, waiver_weekday, waiver_hour,
        to_local=eastern_to_local,
        looks=resolve_looks(args.look, cfg),
        grade_weekday=cfg.grade.weekday if cfg.grade.enabled else None,
        grade_hour=cfg.grade.hour,
        post_waiver_weekday=cfg.autorun.post_waiver_weekday if cfg.autorun.post_waiver_enabled else None,
        post_waiver_hour=cfg.autorun.post_waiver_hour,
    )

    if args.dry_run:
        print(f"season {season}, week {week_num} -- {len(triggers)} trigger(s):")
        for t in sorted(triggers, key=lambda t: t.due_at):
            window = f"{t.due_at:%a %Y-%m-%d %H:%M} .. +{t.grace_minutes:.0f}min"
            print(f"  {t.id:<40} due {window}   {t.label}")
        notify_note = (
            f" (min_waiver_net={cfg.notify.min_waiver_net}, heartbeat={cfg.notify.heartbeat})"
            if cfg.notify.channel != "off" else ""
        )
        print(f"notify: channel={cfg.notify.channel!r}{notify_note}")
        if cfg.research.enabled:
            from ffbot import research

            cli = research.resolve_claude(cfg.research)
            print(f"research: on (Claude Code CLI: {cli or 'NOT FOUND -- set research.claude_path'})")
        else:
            print("research: off")
        return 0

    state_path = Path(args.state_file)
    state = _load_state(state_path)
    fired: set[str] = set(state.get(f"{season}-w{week_num:02d}", []))

    auth_probe(cfg, state, now)
    _save_state(state_path, state)

    due = [t for t in triggers if _is_due(t, now, fired)]
    if not due:
        return 0

    if args.refresh_league_rosters:
        _refresh_league_rosters(args)

    week_key = f"{season}-w{week_num:02d}"
    for trigger in sorted(due, key=lambda t: t.due_at):
        if trigger.kind == "grade":
            ok, message = _fire_grade(trigger, cfg, season, week_num)
            if not ok:
                continue
            fired.add(trigger.id)
            state[week_key] = sorted(fired)
            _save_state(state_path, state)
            if message is not None and cfg.notify.channel != "off":
                from ffbot import notify

                for alert in notify.send(cfg.notify, *message):
                    print(f"autorun: notify: {alert}", file=sys.stderr)
            continue

        # The free-agent check never researches: Tuesday's full pass already
        # covers the week (and its failure was reported Tuesday).
        research_key = f"research:{trigger.id}"
        ok, run, research_result = _fire(
            trigger, args, cfg, season, week_num, games=games,
            skip_research=research_key in fired or trigger.kind == "post_waiver",
        )
        if research_result is not None:
            # Recorded even when the report after it failed: the retry on the
            # next poll re-runs the report, not another paid research pass.
            fired.add(research_key)
            state[week_key] = sorted(fired)
            _save_state(state_path, state)
        if not ok:
            continue
        fired.add(trigger.id)
        state[week_key] = sorted(fired)
        _save_state(state_path, state)  # persisted per-trigger, not batched -- a mid-run crash still keeps earlier successes recorded

        # A successful fire's own failure to NOTIFY never un-marks it as
        # fired -- the report itself is the artifact of record; a missed
        # push is a lesser problem than re-running (and re-notifying for)
        # an already-completed check.
        if run is not None and cfg.notify.channel != "off":
            message = notification_for(run, trigger, cfg, games, research=research_result)
            if message is not None:
                from ffbot import notify

                title, body = message
                for alert in notify.send(cfg.notify, title, body):
                    print(f"autorun: notify: {alert}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
