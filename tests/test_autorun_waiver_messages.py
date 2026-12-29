"""The two waiver-cycle checks' messages (`scripts/autorun.py`): the Tuesday
waiver-claims check and the Wednesday free-agent check.

2026-09-15's push led with three lineup moves days before any game, then
three defenses typed as free agents against one drop. The manager's call:
claims first, the fallback on the claim, no lineup lines at all, an explicit
"nothing worth a claim" over silence, and a Wednesday check for the free
agents once the run has processed."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from ffbot.availability import WAIVERS, Availability, ClaimOutcome, PlayerAvailability
from scripts import autorun
from scripts import week_report as wr_module

CLEARS = datetime(2026, 9, 16, 7, 5, tzinfo=timezone.utc)


def _row(kind, name, net, *, pos="DEF", drop="Detroit Lions", week_gain=3.6, ros=0.0,
         backups=(), on_waivers=True, if_clears=""):
    return SimpleNamespace(
        kind=kind, position=pos, add_name=name, add_team="", drop_name=drop, net=net,
        claim_note="", reasons=(),
        decision=SimpleNamespace(week_gain=week_gain, ros_gain_per_week=ros),
        availability=PlayerAvailability(status=WAIVERS, clears_at=CLEARS) if on_waivers else PlayerAvailability(),
        if_clears=SimpleNamespace(text=if_clears) if if_clears else None,
        backups=tuple(SimpleNamespace(add_name=b, add_team="") for b in backups),
    )


def _trigger(kind):
    if kind == "waiver":
        return autorun.Trigger(id="pre_waiver_2026-09-15", due_at=datetime(2026, 9, 15, 20), grace_minutes=720,
                               label="waiver claims (tue 20:00)", kind="waiver")
    return autorun.Trigger(id="post_waiver_2026-09-16", due_at=datetime(2026, 9, 16, 7), grace_minutes=720,
                           label="free-agent check (wed 07:00)", kind="post_waiver")


def _loaded(**kw):
    base = dict(
        waiver_priority=7, availability=None, availability_source="off", claim_outcomes=[],
        projection_source="sleeper", roster_source="sleeper", slots_source="sleeper",
        league_rosters_source="sleeper", season_ptd_source="off", ros_board=None, board=None,
        cfg=SimpleNamespace(league=None),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _run(waivers=(), start_sit=(), loaded=None):
    brief = SimpleNamespace(lineup=SimpleNamespace(assignments=[], moves=[]))
    plan = SimpleNamespace(start_sit=list(start_sit), current_plan=brief.lineup)
    return wr_module.ReportRun(
        week=2, loaded=loaded if loaded is not None else _loaded(), brief=brief,
        waivers=list(waivers), sections=["WEEK 2"], plan=plan,
    )


def _cfg(heartbeat=True, post_waiver=True):
    return SimpleNamespace(
        notify=SimpleNamespace(min_waiver_net=2.0, heartbeat=heartbeat),
        draft=SimpleNamespace(num_teams=12),
        autorun=SimpleNamespace(post_waiver_enabled=post_waiver),
    )


LINEUP = SimpleNamespace(
    kind="swap", slot="RB", slot_display="RB", start_name="Quinshon Judkins", bench_name="D'Andre Swift",
    text="RB: Start Quinshon Judkins (CLE) — Bench D'Andre Swift (CHI)",
)
ADD_START = SimpleNamespace(
    kind="add_start", slot="DEF", slot_display="DEF", start_name="Green Bay Packers", bench_name="Detroit Lions",
    text="DEF: Add & start Green Bay Packers — Drop Detroit Lions (DET)",
)


class TestWaiverClaimsMessage:
    def test_leads_with_priority_and_the_claim_with_its_backups(self):
        claim = _row(
            "claim", "Kansas City Chiefs", 2.8, backups=("Green Bay Packers", "San Francisco 49ers"),
            if_clears="if it clears: start at DEF over Detroit Lions (+3.6 this week)",
        )
        title, body = autorun.notification_for(_run([claim]), _trigger("waiver"), _cfg(), {})
        lines = body.split("\n")
        assert title == "ffbot W2: waiver claims (tue 20:00)"
        assert lines[0].startswith("WAIVERS")
        # One line per TRANSACTION: what to claim, what it costs, what it
        # gains. The clear time and the if-it-clears consequence live in the
        # report file -- they are derivation, not instruction.
        assert lines[1] == "  CLAIM DEF Kansas City Chiefs  DROP Detroit Lions  +3.6"
        # The if-it-clears consequence is deliberately NOT on the push: on
        # Tuesday the claim has not processed, so it is a hypothetical, and
        # a hypothetical is derivation. It stays in the report file.
        assert "if it clears" not in body
        # The backups a claim can fall back to are still named -- only ONE of
        # the group is executable -- but on their own indented line, not
        # trailing the instruction.
        assert lines[2] == "    alt: Green Bay Packers, San Francisco 49ers"

    def test_carries_no_lineup_lines_even_with_moves_to_make(self):
        claim = _row("claim", "Kansas City Chiefs", 2.8)
        _, body = autorun.notification_for(_run([claim], start_sit=[LINEUP]), _trigger("waiver"), _cfg(), {})
        assert "Lineup" not in body and "Judkins" not in body

    def test_what_to_leave_for_free_agency_follows_the_claims(self):
        rows = [
            _row("claim", "Kansas City Chiefs", 2.8),
            _row("wait", "Green Bay Packers", 1.9, week_gain=3.7),
            _row("wait", "Tampa Bay Buccaneers", 1.8, week_gain=4.6),
        ]
        _, body = autorun.notification_for(_run(rows), _trigger("waiver"), _cfg(), {})
        # A WAIVERS row now, indented under the header, not a loose tail line.
        wait = next(l for l in body.split(chr(10)) if l.strip().startswith("Wait for free agency"))
        assert wait.startswith("  ")
        wait = wait.strip()
        assert "clears" in wait
        assert wait.endswith(": DEF Green Bay Packers (+3.7 this wk), DEF Tampa Bay Buccaneers (+4.6 this wk)")

    def test_a_free_agent_worth_adding_tonight_is_still_pushed(self):
        # A bye team's player is a free agent on a Tuesday; worth the bar, he goes out.
        add = _row("add", "Bye Team Defense", 5.0, on_waivers=False)
        _, body = autorun.notification_for(_run([add]), _trigger("waiver"), _cfg(), {})
        assert "ADD DEF Bye Team Defense  DROP Detroit Lions" in body

    def test_nothing_over_the_bar_is_an_explicit_no_claim_message(self):
        run = _run([_row("claim", "Kansas City Chiefs", 0.6, week_gain=1.2)])
        title, body = autorun.notification_for(run, _trigger("waiver"), _cfg(), {})
        assert title == "ffbot W2: waiver claims (tue 20:00) -- nothing worth a claim"
        # The body is the four sections and nothing else: the opener
        # restated the title, and the free-agent-check promise was true
        # every week (the manager's call, 2026-09-20).
        assert body.startswith("WAIVERS")
        assert "No claim worth your priority tonight." not in body
        assert "  Rolling priority: you're 7th of 12" in body
        # The near miss now lives under MONITOR, which is exactly what that
        # section is for: close to a bar this week, could clear it next.
        assert "MONITOR" in body
        assert "  CLAIM DEF Kansas City Chiefs  DROP Detroit Lions  +1.2  under the 2.0 bar" in body
        assert "The free-agent check after the run will say who to pick up." not in body
        # Feed health is an alarm, not a status line: an all-clear every
        # week is read once and then ignored, which is how a real
        # degradation gets missed.
        assert "every Sleeper feed answered" not in body
        assert "Checked " not in body

    def test_the_no_claim_message_does_not_promise_a_check_that_is_off(self):
        """It never promises it now, on or off -- the line was identical
        every week, so it was read once and thereafter only pushed real
        content down the screen."""
        for post_waiver in (True, False):
            _, body = autorun.notification_for(
                _run(), _trigger("waiver"), _cfg(post_waiver=post_waiver), {},
            )
            assert "free-agent check" not in body

    def test_heartbeat_off_keeps_a_quiet_tuesday_silent(self):
        assert autorun.notification_for(_run(), _trigger("waiver"), _cfg(heartbeat=False), {}) is None

    def test_a_broken_research_pass_is_reported_even_when_quiet(self):
        from ffbot.research import ResearchResult

        failed = ResearchResult(ok=False, alerts=["research failed (exit 129: ...)"])
        title, body = autorun.notification_for(
            _run(), _trigger("waiver"), _cfg(heartbeat=False), {}, research=failed,
        )
        # It moved to the TITLE. The body is four sections and nothing
        # else, so there is nowhere in it for a status line to go -- but a
        # degraded run must still never look like a healthy one.
        assert title.endswith("-- RESEARCH FAILED, check the report")
        assert body == ""


class TestFreeAgentMessage:
    OUTCOME = ClaimOutcome(
        add_name="Kansas City Chiefs", drop_name="Detroit Lions", status="complete", note="", processed_at=CLEARS,
    )

    def test_lineup_moves_are_sent_even_with_nothing_to_add(self):
        # 2026-11-12: a bye-week starter sat in the lineup because Wednesday's
        # push only knew claims and adds, and the quiet heartbeat hid the swap.
        run = _run(start_sit=[LINEUP])
        title, body = autorun.notification_for(run, _trigger("post_waiver"), _cfg(), {})
        lines = body.splitlines()
        assert lines[0] == "START/SIT" and "nothing worth adding" not in title
        assert any("Swift" in l or "Judkins" in l for l in lines)

    def test_claim_outcomes_then_free_agent_adds_with_where_they_start(self):
        add = _row("add", "Green Bay Packers", 2.6, week_gain=3.7, on_waivers=False, backups=("San Francisco 49ers",))
        run = _run([add], start_sit=[ADD_START], loaded=_loaded(claim_outcomes=[self.OUTCOME]))
        title, body = autorun.notification_for(run, _trigger("post_waiver"), _cfg(), {})
        lines = body.split("\n")
        assert title == "ffbot W2: free-agent check (wed 07:00)"
        # What the run did with your claims is a WAIVERS row now, not its
        # own block -- four sections and nothing else.
        assert lines[0] == "ADD/DROP"
        assert "WAIVERS" in lines
        assert "  Your claim for Kansas City Chiefs (dropping Detroit Lions): processed" in lines
        # The add and the lineup move it causes are ONE visit to the
        # Sleeper app, so they are one line -- and the START must not be
        # repeated under START/SIT.
        assert "ADD/DROP" in lines
        assert (
            "  ADD DEF Green Bay Packers  DROP Detroit Lions  START at DEF over Detroit Lions  +3.7"
            in lines
        )
        assert "    alt: San Francisco 49ers" in lines
        assert "START/SIT" not in lines
        assert "Lineup" not in body

    def test_claims_and_waits_are_not_wednesdays_business(self):
        run = _run([_row("claim", "Kansas City Chiefs", 2.8), _row("wait", "Somebody", 2.5)])
        title, body = autorun.notification_for(run, _trigger("post_waiver"), _cfg(), {})
        assert title.endswith("nothing worth adding") and "CLAIM" not in body

    def test_a_processed_claim_alone_is_worth_a_push(self):
        run = _run(loaded=_loaded(claim_outcomes=[self.OUTCOME]))
        title, body = autorun.notification_for(run, _trigger("post_waiver"), _cfg(), {})
        assert title == "ffbot W2: free-agent check (wed 07:00)"
        assert body.startswith("WAIVERS")

    def test_nothing_to_add_is_an_all_clear_that_says_what_it_looked_at(self):
        avail = Availability(now=CLEARS, cycle_start=CLEARS, next_run=CLEARS + timedelta(days=7))
        run = _run(
            [_row("add", "Green Bay Packers", 0.9, week_gain=1.1, on_waivers=False)],
            loaded=_loaded(availability=avail, availability_source="sleeper"),
        )
        title, body = autorun.notification_for(run, _trigger("post_waiver"), _cfg(), {})
        assert title.endswith("-- nothing worth adding")
        # "No claim of yours was processed" answered a question nobody
        # asked and read as though something had failed.
        assert "No claim of yours was processed" not in body
        # The near miss is what MONITOR is for -- and it must NOT have made
        # this check actionable; the title still says nothing worth adding.
        assert "MONITOR" in body
        assert "  ADD DEF Green Bay Packers  DROP Detroit Lions  +1.1  under the 2.0 bar" in body

    def test_a_completely_quiet_wednesday_is_just_the_title_and_a_timestamp(self):
        """With nothing processed and nothing to add, the TITLE already says
        "nothing worth adding" -- repeating it in the body only pushed real
        content down the screen, and the body must not open with a blank
        line where that sentence used to be."""
        title, body = autorun.notification_for(_run(), _trigger("post_waiver"), _cfg(), {})
        assert title.endswith("-- nothing worth adding")
        assert "No claim of yours" not in body
        assert "Nothing worth a free-agent add." not in body
        # Four empty sections is an empty body. The title is the message.
        assert body == ""

    def test_heartbeat_off_keeps_a_quiet_wednesday_silent(self):
        assert autorun.notification_for(_run(), _trigger("post_waiver"), _cfg(heartbeat=False), {}) is None


# The 2026-09-16 row: worse than the man he'd cost, wanted by three rivals.
def _spec(retrospective=True, name="Kaelon Black"):
    from ffbot.demand import DemandSignal

    return SimpleNamespace(
        add_name=name, position="RB", team="SF",
        week_proj=7.0, ros_proj_per_week=4.9, ros_proj_total=83.7, on_bye=False,
        open_spot=False,
        drop_name="Tyjae Spears", drop_team="TEN", drop_position="RB",
        drop_week_proj=7.7, drop_ros_proj_per_week=7.3, drop_hold_margin=-1.0,
        drop_reason="worst hold value on your roster",
        week_delta=-0.7, ros_delta_per_week=-2.4,
        filtered_by="gain<=0", gain=-1.2,
        demand=(
            DemandSignal(
                "rival_failed_claims", 3.0, "claims", "waiver run 2026-09-16", "",
                "3 rivals claimed him at the last run", True,
            ) if retrospective else
            DemandSignal(
                "sleeper_trending_add", 41200.0, "leagues", "48h", "",
                "41,200 leagues added him in 48h", False,
            ),
        ),
        availability=None,
    )


class TestSpeculativeNeverTriggersANotification:
    """A speculative row never reaches a push. It once rode along on a
    message already going out; since 2026-09-25 it does not even do that.

    `actionable_summary` is the function that decides whether to wake a
    human, and a speculative row is by construction below the bar the
    +0.6-point defense cleared in week 1. Giving it that power would reopen
    exactly that wound.
    """

    def test_a_speculative_only_run_is_quiet(self):
        run = _run(waivers=[])
        run.speculative = [_spec(retrospective=False)]
        assert autorun.actionable_summary(run, min_waiver_net=2.0) == []

    def test_a_speculative_only_run_is_quiet_with_a_cfg_too(self):
        """The version above passed for the wrong reason for a while: `cfg`
        defaults to None, which skips the MONITOR section entirely, while
        `notification_for` ALWAYS passes one. With a cfg the section was
        rendered, `actionable_summary` returned it, and the 2026-09-20 15:05
        pre-kickoff check pushed two speculative rows and nothing else."""
        run = _run(waivers=[])
        run.speculative = [_spec(retrospective=False)]
        assert autorun.actionable_summary(run, 2.0, _cfg()) == []

    def test_it_never_reaches_a_push_at_all(self):
        """2026-09-25, the manager: "1 rival claimed him at the last run" is
        not a reason to watch anybody -- a rival who lost the claim tells you
        nothing about your roster. Speculative rows stay in the report and
        the week log; no push body carries them, even one already going out."""
        run = _run(waivers=[_row("claim", "Green Bay Packers", 5.0)])
        run.speculative = [_spec(retrospective=False), _spec(retrospective=True, name="Other Guy")]
        body = chr(10).join(autorun.actionable_summary(run, 2.0, _cfg()))
        assert "WAIVERS" in body
        assert "Kaelon Black" not in body and "Other Guy" not in body
        _title, tuesday = autorun.waiver_heartbeat(run, _trigger("waiver"), _cfg())
        assert "Kaelon Black" not in tuesday
        assert autorun.monitor_lines(run, _cfg(), pre_run=False) == []
        assert "rival" not in body

    def test_no_speculative_rows_adds_no_lines_at_all(self):
        run = _run(waivers=[])
        run.speculative = []
        assert autorun.monitor_lines(run, _cfg(), pre_run=True) == []
        assert autorun.monitor_lines(run, _cfg(), pre_run=False) == []


class TestThePushIsReadable:
    """The 2026-09-16 rewrite. The old body wrote each recommendation as a
    prose clause with its derivation attached and drew the verdict "I have
    no idea what this means"; these pin the contract that replaced it."""

    def test_sections_appear_in_the_order_the_work_gets_done(self):
        """START/SIT, ADD/DROP, WAIVERS, MONITOR -- the manager's order
        (2026-09-20), and the only four blocks a push may contain."""
        claim = _row("claim", "Kansas City Chiefs", 5.0)
        add = _row("add", "Bye Team Defense", 4.0, on_waivers=False)
        _t, body = autorun.notification_for(_run([claim, add]), _trigger("waiver"), _cfg(), {})
        order = [l for l in body.split(chr(10)) if l and not l.startswith(" ")]
        assert order[:2] == ["ADD/DROP", "WAIVERS"]
        assert set(order) <= set(autorun._SECTION_ORDER), "a push may contain nothing else"

    def test_an_empty_section_is_omitted_not_rendered_as_a_bare_header(self):
        add = _row("add", "Bye Team Defense", 4.0, on_waivers=False)
        _t, body = autorun.notification_for(_run([add]), _trigger("waiver"), _cfg(), {})
        assert "ADD/DROP" in body
        # No claim and no lineup line on a Tuesday, so neither header is
        # rendered. (WAIVERS still appears: your rolling priority is a row
        # under it now, not a loose tail line.)
        assert "START/SIT" not in body
        assert "MONITOR" not in body

    def test_every_move_line_is_verb_led(self):
        claim = _row("claim", "Kansas City Chiefs", 5.0)
        _t, body = autorun.notification_for(_run([claim]), _trigger("waiver"), _cfg(), {})
        moves = [l.strip() for l in body.split(chr(10)) if l.startswith("  ") and not l.startswith("    ")]
        assert moves and all(
            m.split()[0] in ("ADD", "DROP", "CLAIM", "START", "SIT", "MOVE") or m[0].isupper()
            for m in moves
        )

    def test_the_availability_preamble_is_gone(self):
        """It said the same thing every run, so it was read once and then
        only pushed the real content down the screen."""
        claim = _row("claim", "Kansas City Chiefs", 5.0)
        _t, body = autorun.notification_for(_run([claim]), _trigger("waiver"), _cfg(), {})
        assert "free agency open since" not in body
        assert "unrostered player is a free agent" not in body

    def test_no_line_carries_a_derivation(self):
        """Ownership shares, league-add counts and clear times belong in the
        report file. The push gets points and a short reason."""
        claim = _row("claim", "Kansas City Chiefs", 5.0)
        _t, body = autorun.notification_for(_run([claim]), _trigger("waiver"), _cfg(), {})
        for banned in ("rostered in", "leagues added him", "/wk ROS", "clears "):
            assert banned not in body, banned


class TestTheBodyNeverOpensWithABlankLine:
    """Removing the repeated "nothing worth adding" sentence left the body
    starting on an empty line whenever MONITOR was the first thing in it."""

    def test_a_monitor_only_wednesday_starts_at_the_header(self):
        run = _run([_row("add", "Green Bay Packers", 0.9, week_gain=1.1, on_waivers=False)])
        _t, body = autorun.notification_for(run, _trigger("post_waiver"), _cfg(), {})
        assert body.startswith("MONITOR")

    def test_a_tuesday_with_content_still_separates_monitor(self):
        run = _run([_row("claim", "Kansas City Chiefs", 0.6, week_gain=1.2)])
        _t, body = autorun.notification_for(run, _trigger("waiver"), _cfg(), {})
        assert not body.startswith(chr(10))
        assert chr(10) + chr(10) + "MONITOR" in body


class TestEveryClockIsTwentyFourHour:
    """A title on a 24-hour clock beside a body on a 12-hour one read as two
    different times and made a check look like it had fired wrongly."""

    def test_no_body_carries_a_clock_at_all_any_more(self):
        """The "Checked HH:MM" stamp is gone with every other non-section
        line (2026-09-20). Nothing is left in a body to disagree with the
        title's clock."""
        for kind in ("waiver", "post_waiver"):
            _t, body = autorun.notification_for(_run(), _trigger(kind), _cfg(), {})
            assert "Checked " not in body
            assert "AM" not in body and "PM" not in body

    def test_the_helper_is_the_single_source_of_every_clock(self):
        from datetime import datetime as _dt

        assert autorun._clock(_dt(2026, 9, 16, 19, 35)) == "19:35"
        assert autorun._clock(_dt(2026, 9, 16, 7, 5)) == "07:05"


class TestMonitorIsPeopleYouCouldAdd:
    """2026-09-25, the manager: two or three near misses are welcome, but
    every one must be somebody he could actually add right now."""

    def test_up_to_three_executable_near_misses_best_first(self):
        rows = [_row("claim", f"Team {i}", 0.2 * (i + 1), week_gain=0.5) for i in range(5)]
        lines = autorun.monitor_lines(_run(rows), _cfg())
        assert len(lines) == 3
        assert [l.split("DEF ")[1].split("  ")[0] for l in lines] == ["Team 4", "Team 3", "Team 2"]
        assert all("DROP Detroit Lions" in l for l in lines)

    def test_nothing_you_could_not_add_right_now(self):
        wait = _row("wait", "Waiting Guy", 1.0)
        unknown = _row("add", "Unknown Status", 1.0)
        unknown.availability = None
        over_bar = _row("claim", "Already Pushed", 5.0)
        worthless = _row("claim", "No Gain", 0.0)
        assert autorun.monitor_lines(_run([wait, unknown, over_bar, worthless]), _cfg()) == []

    def test_a_player_is_named_once(self):
        rows = [_row("claim", "Same Guy", 1.0), _row("add", "Same Guy", 0.9, on_waivers=False)]
        assert len(autorun.monitor_lines(_run(rows), _cfg())) == 1


class TestTossUpReachesThePush:
    def _line(self, note):
        return SimpleNamespace(
            kind="swap", slot="W/R/T", slot_display="FLEX", start_name="Keon Coleman",
            bench_name="Quinshon Judkins", start_proj=14.3, bench_proj=14.0, toss_up_note=note,
        )

    def test_a_sub_floor_swap_says_so_on_its_own_row(self):
        run = _run(start_sit=[self._line("+0.3 this week, inside the 1.7-point noise floor")])
        assert autorun.start_sit_lines(run) == ["  START Keon Coleman  SIT Quinshon Judkins  +0.3 toss-up"]

    def test_a_real_swap_does_not(self):
        assert autorun.start_sit_lines(_run(start_sit=[self._line("")])) == [
            "  START Keon Coleman  SIT Quinshon Judkins  +0.3"
        ]


class TestAnEmptyPlanIsTheAnswer:
    def test_the_brief_never_fills_in_for_a_plan_with_no_moves(self):
        # 2026-10-11: plan.start_sit was empty (Lawrence was locked) and the
        # push fell through to the brief's raw, lock-blind moves.
        run = _run()
        run.brief.lineup.moves = ["Jacoby Brissett: BN -> QB (proj 20.4)"]
        assert autorun.actionable_summary(run, 2.0, _cfg()) == []
        run.plan = None
        assert any("Brissett" in line for line in autorun.actionable_summary(run, 2.0, _cfg()))
