"""Timers (phase math across pauses and plans, ops applied once, replayed click times), the alert tick
(presence, switch, ledger, corrupt input through the real script), the job reconcile, break tips."""
import datetime as dt
import json
import os
import subprocess
import sys

import pytest

from esb_fakes import BERLIN, FakeCtx, ROOT, home_store, load_plugin, make_store, set_clock, sub

T0 = dt.datetime(2026, 11, 9, 10, 0, tzinfo=BERLIN)


def at(minutes: float) -> dt.datetime:
    return T0 + dt.timedelta(minutes=minutes)


@pytest.fixture
def tm():
    return sub("timers")


def _timer(tm, plan=None, paused=None):
    return {"id": "t1", "kind": "pomodoro", "plan": plan or tm.pomodoro_plan(), "started": tm.iso(T0),
            "paused": paused or []}


def test_pomodoro_moves_to_the_break_without_a_click(tm):
    t = _timer(tm)
    s = tm.phase_at(t, at(26))
    assert (s["phase"], s["remaining_min"], s["index"]) == ("short", 4, 1)  # "Break 4 min" at 10:26
    assert tm.phase_at(t, at(24.5))["phase"] == "work"
    assert tm.phase_at(t, at(3 * 30 + 25 + 1))["phase"] == "long"
    assert tm.phase_at(t, at(200))["done"] is True
    assert [s["phase"] for s in t["plan"]] == ["work", "short"] * 3 + ["work", "long"]


def test_pauses_shift_phases_and_freeze_the_clock(tm):
    t = _timer(tm, paused=[[tm.iso(at(10)), tm.iso(at(15))]])
    assert tm.phase_at(t, at(26))["phase"] == "work"
    assert tm.phase_at(t, at(31))["phase"] == "short"
    assert tm.wall_at(t, 25 * 60) == at(30)
    open_pause = _timer(tm, paused=[[tm.iso(at(10)), None]])
    s = tm.phase_at(open_pause, at(60))
    assert s["paused"] and s["remaining_min"] == 15 and s["ends_at"] is None
    assert tm.due_events(open_pause, at(0), at(60)) == []


def test_due_events_keys_and_text(tm):
    t = _timer(tm)
    ev = tm.due_events(t, at(24), at(26))
    assert [e["key"] for e in ev] == ["t1:0"] and ev[0]["at"] == tm.iso(at(25))
    assert tm.alert_text(ev[0]) == "Eselsbrücke: Work done (25 min). Break 5 min."
    assert tm.due_events(t, at(25), at(26)) == []  # (since, now]: an event at `since` was the last tick's
    cd = {"id": "c1", "kind": "countdown", "plan": [{"phase": "countdown", "minutes": 2}], "started": tm.iso(T0),
          "paused": [], "label": "tea"}
    assert tm.alert_text(tm.due_events(cd, at(1), at(3))[0]) == "Eselsbrücke: countdown (tea) done (2 min)."


def test_ops_apply_once_and_keep_click_times(tmp_path, tm):
    s = make_store(tmp_path)
    tm.apply_op(s, {"op": "start", "op_id": "o1", "at": tm.iso(T0)}, at(0))
    again = tm.apply_op(s, {"op": "start", "op_id": "o1", "at": tm.iso(T0)}, at(1))
    assert again["applied"] is False and again["duplicate"] is True
    # an outbox pause clicked at 10:10, replayed at 10:20
    tm.apply_op(s, {"op": "pause", "op_id": "o2", "at": tm.iso(at(10))}, at(20))
    tm.apply_op(s, {"op": "pause", "op_id": "o2", "at": tm.iso(at(10))}, at(21))
    t = tm.load(s)["active"]
    assert t["paused"] == [[tm.iso(at(10)), None]]
    tm.apply_op(s, {"op": "resume", "op_id": "o3", "at": tm.iso(at(22))}, at(22))
    assert tm.phase_at(tm.load(s)["active"], at(30))["remaining_min"] == 7
    with pytest.raises(tm.TimerError) as exc:
        tm.apply_op(s, {"op": "start"}, at(31))
    assert exc.value.code == "running"
    out = tm.apply_op(s, {"op": "stop", "op_id": "o4", "result": "export fixed"}, at(40))
    assert out["ended"]["result"] == "export fixed" and tm.load(s)["active"] is None
    assert round(tm.work_seconds(out["ended"]) / 60) == 25  # 25 work + 3 of the break, pause excluded
    with pytest.raises(tm.TimerError):
        tm.apply_op(s, {"op": "start", "at": tm.iso(at(200))}, at(41))  # future click time


def test_plan_switch_mid_session_keeps_the_running_plan(tmp_path):
    svc, tb = sub("timer_service"), sub("toolbox")
    s = make_store(tmp_path)
    set_clock(T0)
    svc.run_op(s, {"op": "start"}, "user", now=T0, dispatch=lambda *a: {"jobs": []})
    p = tb.preview(s, {"pomodoro": {"rhythm": "50/10", "work": 50, "short": 10, "long": 10}}, "user")
    tb.apply(s, p["preview_id"], "user")
    st = svc.status(s, at(26))
    assert st["state"]["phase"] == "short" and st["tip"]["title"]
    svc.run_op(s, {"op": "stop"}, "user", now=at(27), dispatch=lambda *a: {"jobs": []})
    out = svc.run_op(s, {"op": "start"}, "user", now=at(28), dispatch=lambda *a: {"jobs": []})
    assert out["timer"]["plan"][0] == {"phase": "work", "minutes": 50}


def test_stop_with_result_writes_a_done_pad_line(tmp_path):
    svc, pad = sub("timer_service"), sub("pad")
    s = make_store(tmp_path)
    set_clock(T0)
    svc.run_op(s, {"op": "start"}, "user", now=T0, dispatch=lambda *a: {"jobs": []})
    out = svc.run_op(s, {"op": "stop", "result": "fixed the export"}, "user", now=at(30),
                     dispatch=lambda *a: {"jobs": []})
    line = pad.load_day(s)["lines"][0]
    assert line["text"] == "Finished: fixed the export" and line["done"] is True and out["pad_line"] == line["id"]


# --- a pomodoro with a client in the time log ---------------------------------------------------------

@pytest.fixture
def desk(tmp_path):
    """The routes and the time log over one store, with a clock in minutes after T0."""
    api, store = sub("api"), make_store(tmp_path)
    api.set_store_factory(lambda: store)
    clock = set_clock(T0)

    class Desk:
        def go(self, minutes):
            clock.when = at(minutes)

        def timer(self, op, minute=None, **body):
            """A click now, or one made at `minute` that waited in the outbox."""
            when = clock.when if minute is None else at(minute)
            return api.timer_post({"op": op, "op_id": f"{op}{when.isoformat()}", "at": when.isoformat(), **body})

        def day(self, minutes):
            return at(minutes).date().isoformat()

        def log(self, day=None):
            week = api.timelog_get(day)[1]["week"]
            return [(e["client"], round((dt.datetime.fromisoformat(e["start"]) - T0).total_seconds() / 60, 2),
                     round((dt.datetime.fromisoformat(e["end"]) - T0).total_seconds() / 60, 2)) for e in week["entries"]]

    desk = Desk()
    desk.api, desk.store = api, store
    yield desk
    api.set_store_factory(None)


# 25/5 four times with a long break of 15: the last work phase ends 115 minutes after the start, 100 of them work
FULL = [("Acme", 15.0, 115.0)]


@pytest.mark.parametrize("then", ["the time log is read", "the page polls", "the next timer starts", "it is finished",
                                  "the agent stops it the next morning", "the week is exported"])
def test_a_pomodoro_that_runs_to_its_end_is_logged_once_when_its_last_work_phase_ended(desk, then):
    svc = sub("timer_service")
    desk.timer("start", client="Acme")
    desk.go(24 * 60 if "morning" in then else 150)
    if then == "the page polls":
        assert desk.api.timer_get()[1]["state"]["done"] is True
    elif then == "the next timer starts":
        assert desk.timer("start", client="Beta")[0] == 200
    elif then == "it is finished":
        assert desk.timer("stop", result="the export")[1]["pad_line"]
    elif "morning" in then:
        assert svc.run_op(desk.store, {"op": "stop"}, "agent")["applied"]
    elif then == "the week is exported":
        assert ",1.666667," in desk.api.timelog_export()[1]["csv"]
    assert desk.log() == FULL
    desk.go(26 * 60)
    desk.api.timer_get()
    desk.timer("stop")
    assert [e for e in desk.log() if e[0] == "Acme"] == FULL


def test_the_result_can_be_added_after_the_plan_ran_out(desk):
    desk.timer("start", client="Acme")
    desk.go(200)
    state = desk.api.timer_get()[1]
    assert state["state"]["done"] and state["timer"]["ended"] == at(130).isoformat()
    body = desk.timer("stop", result="the export")[1]
    assert body["ended"]["work_minutes"] == 100 and body["timer"] is None
    lines = desk.api.pad_get()[1]["day"]["lines"]
    assert [(x["text"], x["done"]) for x in lines] == [("Finished: the export", True)]


def test_a_finished_pomodoro_is_logged_from_the_record_alone_after_a_restart(tmp_path):
    """Another process with an empty cache: nothing but timers.json says that the plan ran."""
    code = ("import datetime as dt, pathlib, sys; sys.path.insert(0, sys.argv[1]); from esb_fakes import *;"
            "s = make_store(pathlib.Path(sys.argv[2])); now = dt.datetime(2026, 11, 9, int(sys.argv[3]), 0, tzinfo=BERLIN);"
            "set_clock(now); api = sub('api'); api.set_store_factory(lambda: s);"
            "sys.argv[3] == '10' and api.timer_post({'op': 'start', 'client': 'Acme'});"
            "print(json.dumps([(e['start'], e['end']) for e in api.timelog_get()[1]['week']['entries']]))")
    seen = []
    for hour in ("10", "15", "16"):
        run = subprocess.run([sys.executable, "-c", code, str(ROOT / "tests"), str(tmp_path), hour], capture_output=True, text=True,
                             timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        assert run.returncode == 0, run.stderr[-1500:]
        seen.append(json.loads(run.stdout.splitlines()[-1]))
    assert seen[0] == [] and seen[1] == seen[2] == [[at(15).isoformat(), at(115).isoformat()]]


def test_pauses_move_the_logged_time_and_never_add_to_it(desk):
    desk.timer("start", client="Acme")
    desk.go(10)
    desk.timer("pause")
    desk.go(40)
    desk.timer("resume")
    desk.go(300)
    assert desk.log() == [("Acme", 45.0, 145.0)]


def test_a_stop_in_a_break_is_logged_at_the_end_of_the_work(desk):
    desk.timer("start", client="Acme")
    desk.go(28)
    desk.timer("stop")
    assert desk.log() == [("Acme", 0.0, 25.0)]


@pytest.mark.parametrize("replaced", [False, True], ids=["still shown", "replaced by a new timer"])
def test_clicks_that_arrive_after_the_plan_was_logged_correct_the_log(desk, replaced):
    """Paused at 10, resumed at 30, stopped at 60, all while Desktop could not reach Hermes: 35 minutes of work."""
    desk.timer("start", client="Acme")
    desk.go(200)
    assert desk.log() == FULL
    if replaced:
        desk.timer("start", client="Beta")
    desk.go(210)
    for op, minute in (("pause", 10), ("resume", 30), ("stop", 60)):
        assert desk.timer(op, minute)[0] == 200, op
    # work until 10, from 30 to 45, a break until 50, work until 60
    assert desk.log() == [("Acme", 25.0, 60.0)]
    assert (desk.api.timer_get()[1]["timer"] is not None) is replaced
    if replaced:
        desk.go(200 + 131)
        assert desk.log() == [("Acme", 25.0, 60.0), ("Beta", 215.0, 315.0)]


@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_a_crash_before_the_timer_is_saved_logs_the_work_once(desk, monkeypatch, fail_at):
    """The time log and timers.json are two files. The click is sent again after the crash, as the outbox does."""
    timers = sub("timers")
    desk.timer("start", client="Acme")
    desk.go(210)
    real, saves = timers._save, []

    def save(store, data):
        saves.append(1)
        if len(saves) == fail_at:
            raise RuntimeError("the process ended here")
        real(store, data)

    monkeypatch.setattr(timers, "_save", save)
    desk.log()
    for op, minute in (("pause", 10), ("resume", 30), ("stop", 60)):
        if desk.timer(op, minute)[0] == 500:
            assert desk.timer(op, minute)[0] == 200
    assert desk.log() == [("Acme", 25.0, 60.0)]


def test_undo_never_brings_a_replaced_pomodoro_entry_back_beside_the_right_one(desk):
    desk.timer("start", client="Acme")
    desk.go(200)
    desk.log()
    desk.timer("stop", 60)
    assert desk.log() == [("Acme", 5.0, 55.0)]
    desk.api.timelog_post({"op": "undo"})
    assert desk.log() == FULL


def old_timer(desk, minute=0, **more):
    """timers.json as 0.2.4 leaves it: a plan that ran out stays the active timer, and nothing says so."""
    desk.store.write_json("timers.json", {"active": {"id": "told", "kind": "pomodoro", "plan": sub("timers").pomodoro_plan(), "paused": [],
                                                     "started": at(minute).isoformat(), "client": "Acme", **more},
                                          "history": [], "applied_op_ids": []})


def test_a_pomodoro_that_ended_before_the_update_is_logged_by_finish_only(desk):
    old_timer(desk)
    desk.go(24 * 60)
    for _ in range(2):
        status = desk.api.timer_get()[1]
        assert status["state"]["done"] and "ended" not in status["timer"] and desk.log() == []
    body = desk.timer("stop", result="the export")[1]
    assert body["ended"]["ended"] == at(130).isoformat() and body["ended"]["work_minutes"] == 100
    assert desk.log() == FULL


def test_starting_over_an_unlogged_pomodoro_says_which_time_is_missing(desk):
    old_timer(desk)
    desk.go(24 * 60)
    body = desk.timer("start", client="Beta")[1]
    assert "Acme" in body["note"] and "2026-11-09 12:10" in body["note"] and "100 minutes" in body["note"]
    assert desk.log() == []
    desk.go(26 * 60 + 10)
    assert [c for c, *_times in desk.log(desk.day(26 * 60))] == ["Beta"]
    assert "note" not in desk.timer("start")[1]  # Beta is in the log


def test_a_pomodoro_that_runs_during_the_update_is_logged_at_its_end(desk):
    old_timer(desk)
    desk.go(60)
    desk.api.timer_get()  # the first look of this version, while it runs
    desk.go(500)
    assert desk.log() == FULL


def test_the_plugin_sees_a_running_pomodoro_when_it_loads(tmp_path):
    ctx = FakeCtx(tmp_path / "data")
    s = make_store(tmp_path)
    s.write_json("timers.json", {"active": {"id": "told", "kind": "pomodoro", "plan": sub("timers").pomodoro_plan(), "paused": [],
                                            "started": T0.isoformat(), "client": "Acme"}, "history": [], "applied_op_ids": []})
    set_clock(at(60))
    load_plugin().register(ctx)
    set_clock(at(500))
    assert [e["client"] for e in ctx.call("eselsbruecke_timelog", action="week")["entries"]] == ["Acme"]


def test_the_agents_undo_never_takes_the_time_of_a_pomodoro_the_user_started(desk):
    svc, tl = sub("timer_service"), sub("timelog")
    desk.timer("start", client="Acme")
    tl.apply_op(desk.store, {"op": "add", "fields": {"client": "Z", "minutes": 5}}, "agent", now=at(5))
    desk.go(200)
    svc.run_op(desk.store, {"op": "start", "kind": "countdown", "minutes": 5}, "agent")  # nothing had read the timer before
    assert [(e["client"], e["by"]) for e in tl.entries(desk.store)] == [("Z", "agent"), ("Acme", "user")]
    assert tl.apply_op(desk.store, {"op": "undo"}, "agent")["op"]["reverted"]["fields"]["client"] == "Z"
    assert desk.log() == FULL


def test_the_agents_pomodoro_is_the_agents_also_when_the_page_logs_it(desk):
    sub("timer_service").run_op(desk.store, {"op": "start", "client": "Acme"}, "agent")
    desk.go(200)
    desk.api.timer_get()
    assert [e["by"] for e in sub("timelog").entries(desk.store)] == ["agent"]


MINE = {"client": "Acme GmbH", "project": "Site", "note": "export", "billable": False}


@pytest.mark.parametrize("clicks,times", [
    ([("stop", 60)], (5.0, 55.0)),
    ([("pause", 10), ("resume", 30), ("stop", 60)], (25.0, 60.0)),
    ([("pause", 0.5), ("resume", 20)], (34.5, 134.5)),  # half a minute of work in between is no entry
], ids=["stop", "pause, resume, stop", "pause, resume"])
@pytest.mark.parametrize("replaced", [False, True], ids=["still shown", "replaced by a new timer"])
def test_late_clicks_change_the_times_of_the_entry_and_nothing_else(desk, clicks, times, replaced):
    desk.timer("start", client="Acme")
    desk.go(200)
    desk.log()
    entry = desk.api.timelog_get()[1]["week"]["entries"][0]["id"]
    desk.api.timelog_post({"op": "edit", "entry_id": entry, "fields": MINE})
    if replaced:
        desk.timer("start", kind="countdown", minutes=1)
    desk.go(210)
    for op, minute in clicks:
        assert desk.timer(op, minute)[0] == 200, op
    assert desk.log() == [("Acme GmbH", *times)]
    row = desk.api.timelog_get()[1]["week"]["entries"][0]
    assert {k: row[k] for k in MINE} == MINE and row["id"] == entry


NO_CLIENT = pytest.mark.parametrize("other", [{"kind": "countdown", "minutes": 5}, {}], ids=["countdown", "pomodoro without a client"])


@NO_CLIENT
@pytest.mark.parametrize("seen", [True, False], ids=["logged before", "not looked at yet"])
def test_a_late_timer_without_a_client_takes_no_minute_from_a_clients_pomodoro(desk, other, seen):
    desk.timer("start", client="Acme")
    desk.go(200)
    if seen:
        assert desk.log() == FULL
    assert desk.timer("start", 30, **other)[0] == 200
    assert desk.log() == FULL
    desk.go(400)
    assert desk.log() == FULL


@NO_CLIENT
def test_nor_from_one_the_user_finished(desk, other):
    desk.timer("start", client="Acme")
    desk.go(60)
    desk.timer("stop", result="done")
    before = desk.log()
    desk.go(200)
    desk.timer("start", 5, **other)
    assert desk.log() == before != []


def test_a_clients_pomodoro_started_without_a_connection_outlives_a_countdown_set_meanwhile(desk):
    desk.go(30)
    desk.timer("start", kind="countdown", minutes=5)
    desk.go(60)
    assert desk.timer("start", 0, client="Acme")[1]["timer"]["client"] == "Acme"
    assert desk.api.timer_get()[1]["timer"]["client"] == "Acme"
    history = sub("timers").load(desk.store)["history"]
    assert [(t["kind"], t["ended"]) for t in history] == [("countdown", at(35).isoformat())]
    assert desk.timer("stop", 50)[0] == 200
    assert desk.log() == [("Acme", 5.0, 50.0)]  # 25 and 20 minutes of work


@pytest.mark.parametrize("clicks", [[("stop", 80)], [("stop", 32)], [("stop", 20)], [("pause", 10), ("resume", 20)], [("pause", 10), ("resume", 50)],
                                    [("pause", 32), ("resume", 33)], [("pause", 40), ("resume", 45), ("stop", 90)], []], ids=str)
@pytest.mark.parametrize("next_timer", [{"client": "Beta"}, None], ids=["then Beta", "nothing after"])
@pytest.mark.parametrize("late", ["pomodoro", "countdown"])
def test_a_countdown_changes_nothing_about_late_clicks_on_a_clients_pomodoro(tmp_path, clicks, next_timer, late):
    """The same day with and without a five minute countdown at 30: Acme gets the same minutes."""
    api = sub("api")

    def day(name, countdown):
        store, clock = make_store(tmp_path / name), set_clock(T0)
        api.set_store_factory(lambda: store)

        def click(op, minute, now, **body):
            clock.when = at(now)
            return api.timer_post({"op": op, "op_id": f"{op}{minute}", "at": at(minute).isoformat(), **body})[0]
        try:
            if late == "countdown":
                assert click("start", 0, 0, client="Acme") == 200
            elif countdown:
                assert click("start", 30, 30, kind="countdown", minutes=5) == 200
            if next_timer:
                begin = 120 if late == "pomodoro" else 150
                assert click("start", begin, begin, **next_timer) == 200
            if late == "pomodoro":
                assert click("start", 0, 400, client="Acme") == 200
            elif countdown:
                assert click("start", 30, 400, kind="countdown", minutes=5) == 200
            answers = [click(op, minute, 400) for op, minute in clicks]
            clock.when = at(700)
            api.timer_get()
            entries = api.timelog_get()[1]["week"]["entries"]
            return answers, sorted((e["client"], e["start"], e["end"]) for e in entries)
        finally:
            api.set_store_factory(None)

    if late == "countdown":  # a click at 32 or 33 is meant for the countdown that came with it
        clicks = [c for c in clicks if c[1] not in (32, 33)]
    (tmp_path / "with").mkdir()
    (tmp_path / "without").mkdir()
    assert day("with", True) == day("without", False)


def test_a_late_stop_of_a_late_countdown_leaves_the_pomodoro_alone(desk):
    desk.timer("start", client="Acme")
    desk.go(200)
    desk.timer("start", 30, kind="countdown", minutes=5)
    assert desk.timer("stop", 33)[0] == 200
    assert desk.log() == FULL


def test_a_click_of_this_moment_is_for_the_timer_on_the_page(desk):
    desk.timer("start", client="Acme")
    desk.go(200)
    desk.timer("start", 30, kind="countdown", minutes=5)
    assert desk.api.timer_get()[1]["timer"]["kind"] == "countdown"
    assert desk.timer("stop")[1]["ended"]["kind"] == "countdown"
    assert desk.api.timer_get()[1]["timer"] is None and desk.log() == FULL


def test_a_late_finish_reaches_the_pomodoro_and_not_the_countdown_inside_it(desk):
    desk.timer("start", client="Acme")
    desk.go(200)
    desk.timer("start", 30, kind="countdown", minutes=5)
    out = desk.timer("stop", 160, result="the export")[1]
    assert out["ended"]["kind"] == "pomodoro" and desk.log() == FULL


def test_a_late_pomodoro_of_another_client_still_ends_the_one_that_ran(desk):
    desk.timer("start", client="Acme")
    desk.go(200)
    desk.log()
    desk.timer("start", 10, client="Beta")
    log = desk.log()
    assert ("Acme", 0.0, 10.0) in log and [c for c, *_ in log].count("Beta") == 1


def test_a_crash_before_the_timer_is_saved_keeps_what_the_user_edited_since(desk, monkeypatch):
    timers = sub("timers")
    desk.timer("start", client="Acme")
    desk.go(200)
    with monkeypatch.context() as m:
        m.setattr(timers, "_save", lambda *a: (_ for _ in ()).throw(RuntimeError("the process ended here")))
        desk.log()
    entry = sub("timelog").entries(desk.store)[0]["id"]
    sub("timelog").apply_op(desk.store, {"op": "edit", "entry_id": entry, "fields": {"start": at(30).isoformat(), "note": "mine"}}, "user")
    assert desk.log() == [("Acme", 30.0, 115.0)]
    assert desk.timer("stop", result="x")[0] == 200 and desk.log() == [("Acme", 30.0, 115.0)]


def test_finish_logs_a_pomodoro_that_ended_while_the_time_log_was_off(desk):
    tb = sub("toolbox")
    desk.timer("start", client="Acme")
    tb.set_switch(desk.store, "timelog", False, "user")
    desk.go(200)
    assert "entry" not in desk.api.timer_get()[1]["timer"]
    tb.set_switch(desk.store, "timelog", True, "user")
    assert desk.log() == []
    desk.timer("stop")
    assert desk.log() == FULL


@pytest.mark.parametrize("ending", ["ran out", "stopped", "not looked at"])
def test_two_pomodoros_on_two_computers_never_count_a_minute_twice(desk, ending):
    """Acme from 0. Beta was started at 60 on a computer without a connection, which syncs at 200."""
    desk.timer("start", client="Acme")
    if ending == "stopped":
        desk.go(100)
        desk.timer("stop")
    desk.go(200)
    if ending == "ran out":
        assert desk.log() == FULL
    assert desk.timer("start", 60, client="Beta")[0] == 200
    assert desk.log() == [("Acme", 5.0, 55.0), ("Beta", 75.0, 175.0)]


@pytest.mark.parametrize("shown", ["running", "ended"])
def test_a_pomodoro_started_offline_before_the_one_on_the_page_ends_where_that_one_started(desk, shown):
    desk.go(60)
    desk.timer("start", client="Beta")
    desk.go(100 if shown == "running" else 300)
    status, body = desk.timer("start", 0, client="Acme")
    assert status == 200 and body["timer"]["client"] == "Beta"  # the page goes on with the later one
    assert desk.log()[0] == ("Acme", 5.0, 55.0)
    assert desk.timer("stop", 20)[0] == 200  # and the stop that waited behind it
    assert desk.log()[0] == ("Acme", 0.0, 20.0)
    desk.go(400)
    assert desk.log() == [("Acme", 0.0, 20.0), ("Beta", 75.0, 175.0)]


def test_a_stop_from_before_the_running_timer_leaves_it_running(desk):
    desk.go(60)
    desk.timer("start", client="Beta")
    desk.go(70)
    status, body = desk.timer("stop", 30)
    assert status == 409 and body["error"] == "not_running"
    assert desk.api.timer_get()[1]["timer"]["client"] == "Beta"


def test_an_entry_the_user_deleted_is_not_logged_again(desk):
    desk.timer("start", client="Acme")
    desk.go(150)
    entry = desk.api.timelog_get()[1]["week"]["entries"][0]
    desk.api.timelog_post({"op": "delete", "entry_id": entry["id"]})
    desk.timer("stop", result="x")
    assert desk.log() == []


def test_a_damaged_timer_file_does_not_take_the_time_log_down(desk):
    desk.api.timelog_post({"op": "add", "fields": {"client": "Acme", "minutes": 30, "end": T0.isoformat()}})
    desk.store.path("timers.json").write_text("{ not json", encoding="utf-8")
    assert desk.log() == [("Acme", -30.0, 0.0)]


# --- the tick ---------------------------------------------------------------------------------------

def _tick_setup(tmp_path, tm, switch=True):
    s = home_store(tmp_path)
    s.write_json("toolbox.json", {**sub("toolbox").default_doc(first_run=False), "alerts": {"while_closed": switch}})
    tm.apply_op(s, {"op": "start", "kind": "countdown", "minutes": 2, "label": "tea"}, T0)
    return s


def test_tick_prints_once_then_silent(tmp_path, tm):
    tick = sub("alerts_tick")
    s = _tick_setup(tmp_path, tm)
    assert tick.tick(s.root, ROOT, "Europe/Berlin", now=at(1)) == []
    lines = tick.tick(s.root, ROOT, "Europe/Berlin", now=at(2.5))
    assert lines == ["Eselsbrücke: countdown (tea) done (2 min)."]
    assert tick.tick(s.root, ROOT, "Europe/Berlin", now=at(3.5)) == []
    ledger = [json.loads(x) for x in (s.root / "alerts_sent.jsonl").read_text().splitlines()]
    assert [(r["key"].split(":")[1], r["by"]) for r in ledger] == [("0", "tick")]


def test_tick_with_fresh_presence_records_but_prints_nothing(tmp_path, tm):
    tick = sub("alerts_tick")
    s = _tick_setup(tmp_path, tm)
    tick.tick(s.root, ROOT, "Europe/Berlin", now=at(1))
    s.write_json("presence.json", {"at": tm.iso(at(2))})
    assert tick.tick(s.root, ROOT, "Europe/Berlin", now=at(2.5)) == []
    assert json.loads((s.root / "alerts_sent.jsonl").read_text())["by"] == "desktop"


def test_tick_with_stale_presence_prints(tmp_path, tm):
    tick = sub("alerts_tick")
    s = _tick_setup(tmp_path, tm)
    tick.tick(s.root, ROOT, "Europe/Berlin", now=at(1))
    s.write_json("presence.json", {"at": tm.iso(at(0))})  # 150 s old at 10:02:30
    assert tick.tick(s.root, ROOT, "Europe/Berlin", now=at(2.5)) != []


def test_tick_switch_off_is_silent(tmp_path, tm):
    tick = sub("alerts_tick")
    s = _tick_setup(tmp_path, tm, switch=False)
    tick.tick(s.root, ROOT, "Europe/Berlin", now=at(1))
    assert tick.tick(s.root, ROOT, "Europe/Berlin", now=at(2.5)) == []
    assert not (s.root / "alerts_sent.jsonl").exists()


def test_tick_reminders(tmp_path, tm):
    tick, pad = sub("alerts_tick"), sub("pad")
    s = home_store(tmp_path)
    s.write_json("toolbox.json", {**sub("toolbox").default_doc(first_run=False), "alerts": {"while_closed": True}})
    set_clock(T0)
    pad.add_lines(s, [{"text": "Call mom", "kind": "reminder", "remind_at": "10:05"}], "user")
    tick.tick(s.root, ROOT, "Europe/Berlin", now=at(4))
    assert tick.tick(s.root, ROOT, "Europe/Berlin", now=at(5.5)) == ["Eselsbrücke reminder: Call mom"]
    assert tick.tick(s.root, ROOT, "Europe/Berlin", now=at(6.5)) == []


def test_tick_reminders_with_days_written_ahead(tmp_path, tm):
    """Three future day files used to push today's file out of the tick's window."""
    tick, pad = sub("alerts_tick"), sub("pad")
    s = home_store(tmp_path)
    s.write_json("toolbox.json", {**sub("toolbox").default_doc(first_run=False), "alerts": {"while_closed": True}})
    set_clock(T0)
    pad.add_lines(s, [{"text": "Call mom", "kind": "reminder", "remind_at": "10:05"}], "user")
    for date in ("2026-11-10", "2026-11-11", "2026-11-12"):
        pad.add_lines(s, [{"text": "later", "kind": "reminder", "remind_at": "10:05"}], "user", date)
    tick.tick(s.root, ROOT, "Europe/Berlin", now=at(4))
    assert tick.tick(s.root, ROOT, "Europe/Berlin", now=at(5.5)) == ["Eselsbrücke reminder: Call mom"]


def _script(tmp_path, tm):
    alerts = sub("alerts")
    s = _tick_setup(tmp_path, tm)
    path = alerts.write_script(s)
    return s, path


def test_script_runs_the_tick_and_survives_corrupt_input(tmp_path, tm):
    s, path = _script(tmp_path, tm)
    assert path == tmp_path / "home" / "scripts" / "eselsbruecke_alerts.py"
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    run = subprocess.run([sys.executable, str(path)], capture_output=True, text=True, env=env, timeout=30)
    assert run.returncode == 0 and run.stdout == ""  # first tick only sets its start
    (s.root / "timers.json").write_text("{ not json", encoding="utf-8")
    run = subprocess.run([sys.executable, str(path)], capture_output=True, text=True, env=env, timeout=30)
    assert run.returncode == 0 and run.stdout == "" and run.stderr == ""
    errors = (s.root / "tick_errors.jsonl").read_text().splitlines()
    assert len(errors) == 1 and "JSONDecodeError" in json.loads(errors[0])["error"]


def test_script_keeps_only_the_newest_tick_errors(tmp_path, tm):
    """A persistent error appended about 1.7 KB a minute without end; the newest 20 rows stay, and the
    newest error is what the doctor and /alerts show."""
    alerts = sub("alerts")
    s, path = _script(tmp_path, tm)
    old = [json.dumps({"at": "2026-11-01T00:00:00+01:00", "error": f"old {i}", "trace": "x" * 1500}) for i in range(30)]
    (s.root / "tick_errors.jsonl").write_text("\n".join(old) + "\n" + '{"at": "trunc', encoding="utf-8")
    (s.root / "timers.json").write_text("{ not json", encoding="utf-8")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    for _ in range(2):
        run = subprocess.run([sys.executable, str(path)], capture_output=True, text=True, env=env, timeout=30)
        assert run.returncode == 0 and run.stdout == "" and run.stderr == ""
    rows = (s.root / "tick_errors.jsonl").read_text().splitlines()
    assert len(rows) == 20 and json.loads(rows[0])["error"] == "old 13" and rows[17] == '{"at": "trunc'
    assert ["JSONDecodeError" in json.loads(r)["error"] for r in rows[-2:]] == [True, True]
    assert alerts.newest_error(s) == json.loads(rows[-1])
    assert alerts.status(s)["newest_error"] == json.loads(rows[-1])


def test_script_is_silent_when_the_plugin_folder_is_gone(tmp_path, tm):
    s, path = _script(tmp_path, tm)
    text = path.read_text().replace(repr(str(ROOT)), repr(str(tmp_path / "uninstalled")))
    path.write_text(text)
    run = subprocess.run([sys.executable, str(path)], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0 and run.stdout == "" and not (s.root / "tick_errors.jsonl").exists()


# --- reconcile -------------------------------------------------------------------------------------

class FakeCron:
    def __init__(self, jobs=None):
        self.jobs = list(jobs or [])
        self.calls = []

    def __call__(self, tool, args):
        assert tool == "cronjob_manage"
        self.calls.append(args)
        if args["action"] == "list":
            return {"success": True, "jobs": [dict(j) for j in self.jobs]}
        if args["action"] == "create":
            job = {"job_id": f"j{len(self.jobs) + 1}", "name": args["name"]}
            self.jobs.append(job)
            return {"success": True, "job_id": job["job_id"]}
        if args["action"] == "remove":
            self.jobs = [j for j in self.jobs if j["job_id"] != args["job_id"]]
            return {"success": True}
        raise AssertionError(args)


def test_reconcile_creates_one_job_and_removes_it_with_the_script(tmp_path):
    alerts, tb = sub("alerts"), sub("toolbox")
    s = home_store(tmp_path)
    cron = FakeCron([{"job_id": "x", "name": "someone-else"}])
    assert alerts.reconcile(s, cron)["wanted"] is False and len(cron.jobs) == 1
    p = tb.preview(s, {"alerts": {"while_closed": True}}, "user")
    tb.apply(s, p["preview_id"], "user")
    out = alerts.reconcile(s, cron)
    create = [c for c in cron.calls if c["action"] == "create"][0]
    assert out["created"] and create == {
        "action": "create", "name": "eselsbruecke-alerts", "schedule": "every 1m", "no_agent": True,
        "script": "eselsbruecke_alerts.py", "deliver": "all", "failure_deliver": "local", "catch_up": False,
        "prompt": create["prompt"]}
    assert alerts.script_path(s).exists()
    assert alerts.reconcile(s, cron)["created"] is False  # idempotent
    cron.jobs.append({"job_id": "dup", "name": "eselsbruecke-alerts"})
    assert alerts.reconcile(s, cron)["removed"] == ["dup"]
    p = tb.preview(s, {"alerts": {"while_closed": False}}, "user")
    tb.apply(s, p["preview_id"], "user")
    off = alerts.reconcile(s, cron)
    assert off["removed"] and not alerts.script_path(s).exists()
    assert [j["name"] for j in cron.jobs] == ["someone-else"]


def test_a_failed_job_list_creates_nothing(tmp_path):
    alerts = sub("alerts")
    s = home_store(tmp_path)
    s.write_json("toolbox.json", {**sub("toolbox").default_doc(first_run=False), "alerts": {"while_closed": True}})
    calls = []

    def failing(tool, args):
        calls.append(args["action"])
        return {"success": False, "error": "the scheduler is busy"} if args["action"] == "list" else {"success": True}

    with pytest.raises(RuntimeError, match="busy"):
        alerts.reconcile(s, failing)
    assert calls == ["list"]


def _jobs_dispatched(ctx):
    return [args["action"] for name, args in ctx.dispatched if name == "cronjob_manage"]


def test_the_agent_cannot_switch_on_the_every_minute_job(tmp_path):
    s = home_store(tmp_path)
    ctx = FakeCtx(s.root)
    load_plugin().register(ctx)
    tb, alerts = sub("toolbox"), sub("alerts")
    out = ctx.call("eselsbruecke_toolbox", action="preview", changes={"alerts": {"while_closed": True}})
    assert out["ok"] is False and out["error"] == "user_only" and "Settings" in out["message"], out
    # a preview the user's side made, and a version saved while the switch was on, are no way around it
    p = tb.preview(s, {"alerts": {"while_closed": True}}, "user")
    out = ctx.call("eselsbruecke_toolbox", action="apply", preview_id=p["preview_id"])
    assert out["ok"] is False and out["error"] == "user_only", out
    on = tb.apply(s, p["preview_id"], "user")["version"]
    doc = tb.load(s)
    doc["alerts"]["while_closed"] = False
    tb.save(s, doc, "user")
    out = ctx.call("eselsbruecke_toolbox", action="restore", version=on)
    assert out["ok"] is False and out["error"] == "user_only", out
    assert tb.load(s)["alerts"]["while_closed"] is False and _jobs_dispatched(ctx) == []
    assert not alerts.script_path(s).exists()


def test_with_the_switch_on_the_agent_can_change_other_things_and_switch_it_off(tmp_path):
    s = home_store(tmp_path)
    ctx = FakeCtx(s.root)
    load_plugin().register(ctx)
    tb = sub("toolbox")
    tb.apply(s, tb.preview(s, {"alerts": {"while_closed": True}}, "user")["preview_id"], "user")
    assert ctx.call("eselsbruecke_toolbox", action="set_switch", tool="qr", on=False)["ok"]
    out = ctx.call("eselsbruecke_toolbox", action="preview", changes={"alerts": {"while_closed": False}})
    assert ctx.call("eselsbruecke_toolbox", action="apply", preview_id=out["preview_id"])["ok"]
    # the change reaches the job through the turn's own dispatch
    assert tb.load(s)["alerts"]["while_closed"] is False and _jobs_dispatched(ctx)[0] == "list"


# --- tips -------------------------------------------------------------------------------------------

def test_break_card_contract_and_fallbacks():
    tips = sub("tips")
    card = tips.break_tip(lambda n: True, lambda n, a: {"title": "Honour thy error", "text": "as a hidden intention"})
    assert card == {"source": "unblockbruecke", "title": "Honour thy error", "text": "as a hidden intention"}
    seen = []
    tips.break_tip(lambda n: True, lambda n, a: seen.append((n, a)) or {})
    assert seen == [("unblockbruecke_card", {"action": "draw", "context": "break"})]
    assert tips.break_tip(lambda n: True, lambda n, a: {"title": 3})["source"] == "builtin"
    assert tips.break_tip(lambda n: True, lambda n, a: (_ for _ in ()).throw(RuntimeError("x")))["source"] == "builtin"
    assert tips.break_tip(lambda n: False, None)["source"] == "builtin"
    own = tips.break_tip(lambda n: False, None, [{"title": "Mine", "why": "because"}], seed=len(tips.BUILTIN))
    assert own == {"source": "user", "title": "Mine", "text": "because"}


def test_break_tip_for_one_break_is_the_same_in_every_process(tmp_path):
    """The seed came from hash(), which Python salts per process, so the page, the
    agent and the alert job showed different tips for the same break."""
    code = ("import pathlib, sys; sys.path.insert(0, sys.argv[1]); from esb_fakes import make_store, sub;"
            "s = make_store(pathlib.Path(sys.argv[2]));"
            "print(sub('timer_service').with_tip(s, {'phase': 'short', 'ends_at': '2026-11-11T10:25:00+01:00'})['title'])")
    titles = set()
    for seed in range(1, 9):
        run = subprocess.run([sys.executable, "-c", code, str(ROOT / "tests"), str(tmp_path / str(seed))], capture_output=True,
                             text=True, timeout=60, env={**os.environ, "PYTHONHASHSEED": str(seed), "PYTHONDONTWRITEBYTECODE": "1"})
        assert run.returncode == 0, run.stderr[-1500:]
        titles.add(run.stdout.strip())
    assert len(titles) == 1, titles


def test_timer_tool_and_routes(tmp_path):
    ctx = FakeCtx(tmp_path / "data")
    load_plugin().register(ctx)
    set_clock(T0)
    out = ctx.call("eselsbruecke_timer", action="start", kind="countdown", minutes=2, label="tea")
    assert out["ok"] and out["state"]["phase"] == "countdown" and out["summary"] == "Countdown, 2 min left"
    assert ctx.call("eselsbruecke_timer", action="start")["error"] == "running"
    api = sub("api")
    store = sub("store").Store(tmp_path / "data")
    api.set_store_factory(lambda: store)
    try:
        status, body = api.timer_post({"op": "pause", "op_id": "c1", "at": T0.isoformat()})
        assert status == 200 and body["applied"] is True
        status, body = api.timer_post({"op": "pause", "op_id": "c1", "at": T0.isoformat()})
        assert status == 200 and body["duplicate"] is True
        assert api.timer_post({"op": "pause"})[0] == 409
        assert api.presence()[0] == 200 and store.read_json("presence.json")["at"]
        assert api.tips_get()[1]["tips"][0]["source"] == "builtin"
    finally:
        api.set_store_factory(None)


def test_one_unblockbruecke_card_per_break_however_often_the_page_polls(tmp_path, monkeypatch):
    api, bridge = sub("api"), sub("hermes_bridge")
    store = make_store(tmp_path)
    api.set_store_factory(lambda: store)
    clock = set_clock(T0)
    draws = []
    monkeypatch.setattr(bridge, "has_tool", lambda name: name == "unblockbruecke_card")
    monkeypatch.setattr(bridge, "dispatch", lambda tool, args, ctx=None: (
        draws.append(tool) or {"title": f"card {len(draws)}", "text": "t"}) if tool == "unblockbruecke_card" else {})
    try:
        assert api.timer_post({"op": "start", "kind": "pomodoro"})[0] == 200
        clock.when = at(26)  # the first short break; the page polls every 30 s
        titles = set()
        for _ in range(10):
            status, body = api.timer_get()
            titles.add(body["tip"]["title"])
            clock.advance(seconds=20)
        assert (len(draws), titles) == (1, {"card 1"})
        clock.when = at(57)  # the second break draws its own card
        assert api.timer_get()[1]["tip"]["title"] == "card 2" and len(draws) == 2
        clock.when = at(40)  # work time: no tip, no draw
        assert "tip" not in api.timer_get()[1] and len(draws) == 2
    finally:
        api.set_store_factory(None)


@pytest.mark.parametrize("plugins,silent", [
    ("enabled: []\n  disabled: [eselsbruecke]", True),
    ("enabled: [other]", True),
    ("enabled: [eselsbruecke]\n  disabled: [eselsbruecke]", True),
    ("enabled: [eselsbruecke]", False),
])
def test_tick_stays_silent_while_the_plugin_is_disabled_and_says_so_once(tmp_path, plugins, silent):
    tick, pad, tb = sub("alerts_tick"), sub("pad"), sub("toolbox")
    s = home_store(tmp_path)
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home" / "config.yaml").write_text(f"plugins:\n  {plugins}\n", encoding="utf-8")
    doc = tb.load(s)
    doc["alerts"]["while_closed"] = True
    tb.save(s, doc, "user")
    set_clock(at(0))
    pad.add_lines(s, [{"text": "call the bank", "kind": "reminder", "remind_at": "10:02"}], "user")
    ticks = [tick.tick(s.root, ROOT, "Europe/Berlin", now=at(m)) for m in (1, 2.5, 3.5)]
    if silent:
        assert len(ticks[0]) == 1 and "disabled" in ticks[0][0] and "hermes cron remove" in ticks[0][0], ticks
        assert ticks[1:] == [[], []]
        assert not (s.root / "alerts_sent.jsonl").exists()
    else:
        assert ticks == [[], ["Eselsbrücke reminder: call the bank"], []]


def _tick_with_config(tmp_path, config_text):
    tick, pad, tb = sub("alerts_tick"), sub("pad"), sub("toolbox")
    s = home_store(tmp_path)
    (tmp_path / "home").mkdir(exist_ok=True)
    if config_text is not None:
        (tmp_path / "home" / "config.yaml").write_text(config_text, encoding="utf-8")
    doc = tb.load(s)
    doc["alerts"]["while_closed"] = True
    tb.save(s, doc, "user")
    set_clock(at(0))
    pad.add_lines(s, [{"text": "call the bank", "kind": "reminder", "remind_at": "10:02"}], "user")
    return [tick.tick(s.root, ROOT, "Europe/Berlin", now=at(m)) for m in (1, 2.5)]


def test_tick_follows_the_managed_scope_that_enables_the_plugin(tmp_path, monkeypatch, capsys):
    pytest.importorskip("hermes_cli.config")
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "config.yaml").write_text("plugins:\n  enabled: [eselsbruecke]\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    before = os.environ.get("HERMES_HOME")
    assert _tick_with_config(tmp_path, "model:\n  default: a\n") == [[], ["Eselsbrücke reminder: call the bank"]]
    assert os.environ.get("HERMES_HOME") == before and capsys.readouterr().out == ""


@pytest.mark.parametrize("config_text,expected", [
    ("plugins:\n  enabled: [eselsbruecke]\n", [[], ["Eselsbrücke reminder: call the bank"]]),
    ("plugins:\n  enabled: [other]\n", "disabled"),
    ("model:\n  default: a\nmodel:\n  default: b\nplugins:\n  enabled: [eselsbruecke]\n", "disabled"),
    (None, [[], ["Eselsbrücke reminder: call the bank"]]),
])
def test_tick_reads_the_profile_file_alone_where_hermes_cannot_be_imported(tmp_path, monkeypatch, capsys,
                                                                           config_text, expected):
    monkeypatch.setitem(sys.modules, "hermes_cli.config", None)  # an import of it raises ImportError
    ticks = _tick_with_config(tmp_path, config_text)
    if expected == "disabled":
        assert "disabled" in ticks[0][0] and ticks[1] == []
    else:
        assert ticks == expected
    assert capsys.readouterr().out == ""


def test_the_alert_ledger_keeps_only_its_newest_rows(tmp_path):
    tick = sub("alerts_tick")
    s = make_store(tmp_path)
    s.root.mkdir(parents=True, exist_ok=True)
    path = s.root / "alerts_sent.jsonl"
    path.write_text("".join(json.dumps({"key": f"k{i}", "at": "x", "by": "tick"}) + "\n"
                            for i in range(tick.SENT_KEEP * 2 + 5)), encoding="utf-8")
    tick._append_sent(path, {"key": "new", "at": "x", "by": "tick"})
    rows = path.read_text(encoding="utf-8").splitlines()
    assert len(rows) == tick.SENT_KEEP and json.loads(rows[-1])["key"] == "new"
