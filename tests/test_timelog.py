"""Time log: entries as a fold of appended ops, undo by name, outbox ops landing once with click times,
week totals with rates, CSV, a truncated line, the agent tool and its setting, the routes."""
import csv
import datetime as dt
import decimal
import io
import json
import random

import pytest

from esb_fakes import BERLIN, FakeCtx, load_plugin, make_store, set_clock, sub

MON = dt.datetime(2026, 11, 9, 9, 0, tzinfo=BERLIN)  # a Monday


def at(h: float) -> dt.datetime:
    return MON + dt.timedelta(hours=h)


@pytest.fixture
def tl():
    return sub("timelog")


def test_start_stop_add_and_week_totals(tmp_path, tl):
    s = make_store(tmp_path)
    tl.set_client(s, "Acme", 80)
    tl.apply_op(s, {"op": "start", "fields": {"client": "Acme", "project": "Site"}}, "user", now=at(0))
    tl.apply_op(s, {"op": "stop"}, "user", now=at(1.5))
    tl.apply_op(s, {"op": "add", "fields": {"client": "Acme", "project": "Site", "minutes": 30, "end": at(3).isoformat()}},
                "user", now=at(4))
    tl.apply_op(s, {"op": "add", "fields": {"client": "Internal", "start": at(5).isoformat(), "end": at(6).isoformat(),
                                            "billable": False}}, "user", now=at(6))
    w = tl.week(s, now=at(7))
    assert (w["from"], w["to"], w["hours"]) == ("2026-11-09", "2026-11-15", 3.0)
    acme = [t for t in w["totals"] if t["client"] == "Acme"][0]
    assert (acme["hours"], acme["billable_hours"], acme["amount"]) == (2.0, 2.0, "160.00")
    internal = [t for t in w["totals"] if t["client"] == "Internal"][0]
    assert (internal["billable_hours"], internal["amount"]) == (0.0, None)
    rows = list(csv.reader(io.StringIO(tl.to_csv(w))))
    assert rows[0] == tl.CSV_HEADER
    assert rows[1] == ["2026-11-09", "09:00", "10:30", "1.50", "Acme", "Site", "", "yes", "80.0", "120.00", "EUR"]


def test_a_currency_is_three_letters_stored_in_capitals(tmp_path, tl):
    s = make_store(tmp_path)
    tl.set_client(s, "Acme", 80, " usd ")
    assert tl.clients(s) == [{"name": "Acme", "rate": 80.0, "currency": "USD"}]
    for bad in ("dollars", "$", "U1D"):
        with pytest.raises(tl.TimelogError) as err:
            tl.set_client(s, "Acme", 90, bad)
        assert "three letters" in str(err.value)
    assert tl.clients(s)[0]["rate"] == 80.0


def test_totals_and_the_csv_name_each_clients_currency(tmp_path, tl):
    s = make_store(tmp_path)
    tl.set_client(s, "Acme", 80, "USD")
    tl.set_client(s, "Internal", None)
    s.write_json("clients.json", {"clients": [*tl.clients(s), {"name": "Oldie", "rate": 50.0}]})  # a rate, no currency
    for client in ("Acme", "Internal", "Oldie", "Walk-in"):
        tl.apply_op(s, {"op": "add", "fields": {"client": client, "minutes": 60, "end": at(2).isoformat()}}, "user",
                    now=at(3))
    w = tl.week(s, now=at(4))
    assert {t["client"]: (t["amount"], t["currency"]) for t in w["totals"]} == {
        "Acme": ("80.00", "USD"), "Internal": (None, None), "Oldie": ("50.00", "EUR"), "Walk-in": (None, None)}
    rows = list(csv.reader(io.StringIO(tl.to_csv(w))))
    assert rows[0][-1] == "currency" and len(rows[0]) == 11
    assert {r[4]: (r[9], r[10]) for r in rows[1:]} == {
        "Acme": ("80.00", "USD"), "Internal": ("", ""), "Oldie": ("50.00", "EUR"), "Walk-in": ("", "")}


def test_starting_stops_the_running_timer(tmp_path, tl):
    s = make_store(tmp_path)
    tl.apply_op(s, {"op": "start", "fields": {"client": "A"}}, "user", now=at(0))
    tl.apply_op(s, {"op": "start", "fields": {"client": "B"}}, "user", now=at(1))
    rows = tl.entries(s, at(2))
    assert [(r["client"], r["end"] is None) for r in rows] == [("A", False), ("B", True)]
    assert rows[0]["hours"] == 1.0


def test_week_starts_sunday(tmp_path, tl):
    s = make_store(tmp_path)
    tl.apply_op(s, {"op": "add", "fields": {"client": "A", "start": (MON - dt.timedelta(hours=20)).isoformat(),
                                            "end": (MON - dt.timedelta(hours=19)).isoformat()}}, "user", now=at(0))
    assert tl.week(s, now=at(0))["hours"] == 0
    assert tl.week(s, week_starts="sunday", now=at(0))["hours"] == 1.0


def test_agent_undo_reverts_its_own_newest_op_and_only_that(tmp_path, tl):
    s = make_store(tmp_path)
    user = tl.apply_op(s, {"op": "add", "fields": {"client": "A", "minutes": 60}}, "user", now=at(1))
    eid = user["entry"]["id"]
    tl.apply_op(s, {"op": "edit", "entry_id": eid, "fields": {"note": "agent note"}}, "agent", now=at(2))
    tl.apply_op(s, {"op": "edit", "entry_id": eid, "fields": {"project": "P"}}, "user", now=at(3))
    out = tl.apply_op(s, {"op": "undo"}, "agent", now=at(4))
    assert out["op"]["reverted"]["fields"] == {"note": "agent note"}
    e = tl.entries(s, at(5))[0]
    assert (e["note"], e["project"]) == ("", "P")
    with pytest.raises(tl.TimelogError) as exc:
        tl.apply_op(s, {"op": "undo"}, "agent", now=at(6))
    assert exc.value.code == "nothing_to_undo"
    files = s.listdir("timelog")
    assert files == ["2026-W46.jsonl"]
    assert len(s.read_jsonl("timelog", files[0])[0]) == 4  # every change is a new line, nothing rewritten


def test_delete_and_edit_validation(tmp_path, tl):
    s = make_store(tmp_path)
    eid = tl.apply_op(s, {"op": "add", "fields": {"client": "A", "minutes": 30}}, "user", now=at(1))["entry"]["id"]
    with pytest.raises(tl.TimelogError):
        tl.apply_op(s, {"op": "edit", "entry_id": eid, "fields": {"end": at(-5).isoformat()}}, "user", now=at(2))
    with pytest.raises(tl.TimelogError):
        tl.apply_op(s, {"op": "edit", "entry_id": eid, "fields": {"rate": 3}}, "user", now=at(2))
    with pytest.raises(tl.TimelogError):
        tl.apply_op(s, {"op": "add", "fields": {"minutes": 30}}, "user", now=at(2))  # no client
    tl.apply_op(s, {"op": "delete", "entry_id": eid}, "user", now=at(3))
    assert tl.entries(s, at(4)) == []
    tl.apply_op(s, {"op": "undo"}, "user", now=at(5))
    assert len(tl.entries(s, at(6))) == 1


def test_outbox_replay_lands_once_with_click_times(tmp_path, tl):
    s = make_store(tmp_path)
    ops = [{"op": "start", "op_id": "d-1", "at": at(0).isoformat(), "entry_id": "eoff1", "fields": {"client": "Acme"}},
           {"op": "stop", "op_id": "d-2", "at": at(0.75).isoformat(), "entry_id": "eoff1"}]
    first = tl.replay(s, ops, now=at(2))
    again = tl.replay(s, ops, now=at(2.1))
    assert [r["applied"] for r in first] == [True, True]
    assert [r["duplicate"] for r in again] == [True, True]
    e = tl.entries(s, at(3))[0]
    assert (e["start"], e["end"], e["hours"], e["source"]) == (at(0).isoformat(), at(0.75).isoformat(), 0.75, "outbox")
    bad = tl.replay(s, [{"op": "edit", "op_id": "x", "at": at(1).isoformat()}, {"op": "stop", "op_id": "y", "at": at(1).isoformat()}],
                    now=at(3))
    assert [r.get("error") for r in bad] == ["invalid", "not_running"]


def test_truncated_last_line_is_skipped_and_counted(tmp_path, tl):
    s = make_store(tmp_path)
    tl.apply_op(s, {"op": "add", "fields": {"client": "A", "minutes": 30}}, "user", now=at(1))
    with open(s.path("timelog", "2026-W46.jsonl"), "a", encoding="utf-8") as fh:
        fh.write('{"op_id":"half","op":"add","entry_id":"e9","at":"2026-11-0')
    w = tl.week(s, now=at(2))
    assert w["hours"] == 0.5 and w["skipped_lines"] == 1
    tl.apply_op(s, {"op": "add", "fields": {"client": "B", "minutes": 30}}, "user", now=at(3))
    assert tl.week(s, now=at(4))["hours"] == 1.0


def test_long_running_flag(tmp_path, tl):
    s = make_store(tmp_path)
    tl.apply_op(s, {"op": "start", "fields": {"client": "A"}}, "user", now=at(0))
    assert tl.entries(s, at(10.5))[0]["long_running"] is True


UTC = dt.timezone.utc


def test_ops_with_different_offsets_fold_in_time_order(tmp_path, tl):
    """A page click stamped +01:00 (the Mac), then the agent's stop in UTC (Hermes without a timezone)
    30 minutes later: the stop lands, and a second stop is refused."""
    s = make_store(tmp_path)
    tl.apply_op(s, {"op": "start", "op_id": "click-1", "at": "2026-11-10T10:00:00+01:00",
                    "fields": {"client": "Acme"}}, "user", source="page", now=dt.datetime(2026, 11, 10, 10, 0, tzinfo=UTC))
    out = tl.apply_op(s, {"op": "stop"}, "agent", source="agent", now=dt.datetime(2026, 11, 10, 9, 30, tzinfo=UTC))
    assert out["entry"]["end"] == "2026-11-10T09:30:00+00:00"
    e = tl.entries(s, dt.datetime(2026, 11, 10, 12, 0, tzinfo=UTC))[0]
    assert (e["running"], e["hours"]) == (False, 0.5)
    assert tl.week(s, now=dt.datetime(2026, 11, 10, 12, 0, tzinfo=UTC))["running"] is None
    with pytest.raises(tl.TimelogError) as exc:
        tl.apply_op(s, {"op": "stop"}, "agent", now=dt.datetime(2026, 11, 10, 9, 31, tzinfo=UTC))
    assert exc.value.code == "not_running"


def test_an_edit_across_offsets_is_kept(tmp_path, tl):
    s = make_store(tmp_path)
    eid = tl.apply_op(s, {"op": "start", "op_id": "click-1", "at": "2026-11-10T10:00:00+01:00",
                          "fields": {"client": "Acme"}}, "user", now=dt.datetime(2026, 11, 10, 9, 0, tzinfo=UTC))["entry"]["id"]
    out = tl.apply_op(s, {"op": "edit", "entry_id": eid, "fields": {"note": "kickoff"}}, "agent",
                      now=dt.datetime(2026, 11, 10, 9, 20, tzinfo=UTC))  # 10:20 in Berlin, sorts before "10:00+01:00"
    assert out["entry"]["note"] == "kickoff"
    assert tl.entries(s, dt.datetime(2026, 11, 10, 9, 30, tzinfo=UTC))[0]["note"] == "kickoff"


def test_ops_across_the_dst_fall_back_hour(tmp_path, tl):
    """2026-10-25 in Berlin: 02:30+02:00 comes before 02:10+01:00 (40 minutes later)."""
    s = make_store(tmp_path)
    t = dt.datetime.fromisoformat
    tl.apply_op(s, {"op": "start", "fields": {"client": "A"}}, "user", now=t("2026-10-25T02:30:00+02:00"))
    tl.apply_op(s, {"op": "stop"}, "user", now=t("2026-10-25T02:10:00+01:00"))
    tl.apply_op(s, {"op": "add", "fields": {"client": "B", "start": "2026-10-25T02:15:00+01:00",
                                            "end": "2026-10-25T02:45:00+01:00"}}, "user", now=t("2026-10-25T02:50:00+01:00"))
    rows = tl.entries(s, t("2026-10-25T03:00:00+01:00"))
    assert [(r["client"], r["running"], round(r["hours"], 2)) for r in rows] == [("A", False, 0.67), ("B", False, 0.5)]


def test_undo_of_a_start_also_restarts_the_entry_it_stopped(tmp_path, tl):
    s = make_store(tmp_path)
    a = tl.apply_op(s, {"op": "start", "fields": {"client": "A"}}, "user", now=at(0))["entry"]["id"]
    tl.apply_op(s, {"op": "start", "fields": {"client": "B"}}, "user", now=at(0.3))
    tl.apply_op(s, {"op": "undo"}, "user", now=at(0.35))
    rows = tl.entries(s, at(0.5))
    assert [(r["id"], r["client"], r["running"]) for r in rows] == [(a, "A", True)]
    tl.apply_op(s, {"op": "stop"}, "user", now=at(0.6))  # one-step undo left one timer, and it stops normally
    assert [r["running"] for r in tl.entries(s, at(0.7))] == [False]


def test_agent_undo_of_its_start_restarts_the_entry_it_stopped(tmp_path):
    ctx = FakeCtx(tmp_path / "data")
    load_plugin().register(ctx)
    set_clock(at(0))
    ctx.call("eselsbruecke_timelog", action="start", client="A")
    set_clock(at(0.5))
    ctx.call("eselsbruecke_timelog", action="start", client="B")
    set_clock(at(0.6))
    undone = ctx.call("eselsbruecke_timelog", action="undo")
    assert undone["reverted"]["op"] == "start" and undone["entry"] is None
    assert [e["client"] for e in undone["restarted"]] == ["A"]
    week = ctx.call("eselsbruecke_timelog", action="week")
    assert [(e["client"], e["running"]) for e in week["entries"]] == [("A", True)]
    assert week["running"]["client"] == "A"


def test_agent_undo_never_restarts_while_another_timer_runs(tmp_path):
    # the agent starts B (stops A), the user starts C (stops B); undoing B must not restart A beside C
    ctx = FakeCtx(tmp_path / "data")
    load_plugin().register(ctx)
    set_clock(at(0))
    ctx.call("eselsbruecke_timelog", action="start", client="A")
    set_clock(at(0.2))
    ctx.call("eselsbruecke_timelog", action="start", client="B")
    s = make_store(tmp_path)
    sub("timelog").apply_op(s, {"op": "start", "fields": {"client": "C"}}, "user", now=at(0.4))
    set_clock(at(0.5))
    undone = ctx.call("eselsbruecke_timelog", action="undo")
    assert undone["reverted"]["op"] == "start" and undone["entry"] is None
    assert undone["restarted"] == []
    assert "A now ends at 09:24, when C started" in undone["note"]
    week = ctx.call("eselsbruecke_timelog", action="week")
    assert [(e["client"], e["running"]) for e in week["entries"]] == [("A", False), ("C", True)]


def test_undo_gives_the_stopped_entry_its_time_until_the_next_timer_only(tmp_path, tl):
    s = make_store(tmp_path)
    tl.apply_op(s, {"op": "start", "fields": {"client": "A"}}, "user", now=at(0))
    tl.apply_op(s, {"op": "start", "fields": {"client": "B"}}, "agent", source="agent", now=at(0.2))
    tl.apply_op(s, {"op": "start", "fields": {"client": "C"}}, "user", now=at(0.4))
    tl.apply_op(s, {"op": "stop"}, "user", now=at(0.5))
    out = tl.apply_op(s, {"op": "undo"}, "agent", source="agent", now=at(0.6))
    assert out["restarted"] == [] and "A now ends at 09:24" in out["note"]
    assert spans(tl, s, at(0.7)) == {"A": (0.0, 0.4), "C": (0.4, 0.5)}


def test_history_is_read_once_and_then_only_the_changed_week(tmp_path, tl, monkeypatch):
    """Week files are only appended, so a file whose size and mtime are unchanged is not read again;
    op_id dedupe still sees every week ever written."""
    s = make_store(tmp_path)
    for k in range(6):  # six weeks of history
        tl.apply_op(s, {"op": "add", "op_id": f"old-{k}", "at": at(-24 * 7 * (k + 1)).isoformat(),
                        "fields": {"client": "A", "minutes": 30}}, "user", now=at(0))
    tl.week(s, now=at(1))
    reads = []
    real = type(s).read_jsonl
    monkeypatch.setattr(type(s), "read_jsonl", lambda self, *parts: reads.append(parts[-1]) or real(self, *parts))
    w = tl.week(s, now=at(1))
    assert reads == [] and w["hours"] == 0
    assert tl.apply_op(s, {"op": "add", "op_id": "old-5", "fields": {"client": "A", "minutes": 5}}, "user",
                       now=at(1))["duplicate"] is True
    assert reads == []
    tl.apply_op(s, {"op": "add", "fields": {"client": "A", "minutes": 30}}, "user", now=at(1))
    assert reads == ["2026-W46.jsonl"]
    other = type(s)(s.root)  # another process appends: its write is seen
    other.append_jsonl(("timelog", "2026-W46.jsonl"), {"op_id": "x", "op": "add", "entry_id": "ex", "at": at(1.5).isoformat(),
                                                      "by": "user", "fields": {"client": "B", "start": at(1).isoformat(),
                                                                               "end": at(1.5).isoformat()}})
    assert tl.week(s, now=at(2))["hours"] == 1.0


def test_a_returned_entry_is_a_copy(tmp_path, tl):
    """Folded history is cached between calls, so nothing a caller gets back may alias it."""
    s = make_store(tmp_path)
    tl.apply_op(s, {"op": "start", "fields": {"client": "A"}}, "user", now=at(0))["entry"]["client"] = "mutated"
    tl.entries(s, at(0.1))[0]["client"] = "mutated"
    tl.week(s, now=at(0.1))["running"]["client"] = "mutated"
    assert tl.entries(s, at(0.2))[0]["client"] == "A"


def test_agent_tool_and_the_edits_setting(tmp_path):
    ctx = FakeCtx(tmp_path / "data")
    load_plugin().register(ctx)
    set_clock(at(1))
    out = ctx.call("eselsbruecke_timelog", action="add", client="Acme", minutes=45, note="call")
    assert out["ok"] and out["entry"]["by"] == "agent" and "undo" in out["undo"]
    eid = out["entry"]["id"]
    assert ctx.call("eselsbruecke_timelog", action="edit", entry_id=eid, fields={"note": "kickoff"})["entry"]["note"] == "kickoff"
    week = ctx.call("eselsbruecke_timelog", action="week")
    assert week["hours"] == 0.75 and week["entries"][0]["note"] == "kickoff"
    exp = ctx.call("eselsbruecke_timelog", action="export")
    assert exp["rows"] == 1 and exp["path"].endswith("exports/timelog-2026-11-09.csv")
    assert ctx.call("eselsbruecke_timelog", action="undo")["reverted"]["op"] == "edit"

    ctx.settings["agent_timelog_edits"] = "never"
    refused = ctx.call("eselsbruecke_timelog", action="delete", entry_id=eid)
    assert refused["error"] == "agent_timelog_edits"
    assert ctx.call("eselsbruecke_timelog", action="stop")["error"] == "not_running"  # start/stop/add still allowed


def test_agent_writes_refused_unattended(tmp_path, monkeypatch):
    ctx = FakeCtx(tmp_path / "data")
    load_plugin().register(ctx)
    monkeypatch.setattr(sub("hermes_bridge"), "unattended_reason", lambda _ctx=None: "cron job")
    out = ctx.call("eselsbruecke_timelog", action="start", client="Acme")
    assert out["error"] == "unattended"
    assert ctx.call("eselsbruecke_timelog", action="week")["hours"] == 0


def test_routes(tmp_path):
    api, store_mod = sub("api"), sub("store")
    store = store_mod.Store(tmp_path / "data")
    api.set_store_factory(lambda: store)
    set_clock(at(1))
    try:
        status, body = api.timelog_post({"op": "client", "name": "Acme", "rate": 90})
        assert status == 200 and body["clients"] == [{"name": "Acme", "rate": 90.0, "currency": "EUR"}]
        status, body = api.timelog_post({"op": "start", "fields": {"client": "Acme"}, "source": "chip"})
        assert status == 200 and body["week"]["running"]["client"] == "Acme"
        assert api.timelog_post({"op": "edit", "entry_id": "nope", "fields": {"note": "x"}})[0] == 404
        status, body = api.timelog_ops({"ops": [{"op": "stop", "op_id": "o1", "at": at(1).isoformat()}]})
        assert body["results"][0]["applied"] is True
        status, body = api.timelog_export()
        assert body["filename"] == "timelog-2026-11-09.csv" and body["csv"].startswith("date,start,end")
        assert body["csv"].splitlines()[0].endswith(",amount,currency") and body["csv"].splitlines()[1].endswith(",EUR")
        assert api.timelog_get()[1]["week"]["totals"][0]["currency"] == "EUR"
        store.write_json("toolbox.json", {**sub("toolbox").load(store),
                                          "modules": {**sub("toolbox").load(store)["modules"],
                                                      "timelog": {"on": False}}})
        assert api.timelog_get()[0] == 409
    finally:
        api.set_store_factory(None)


def test_add_manual_entry_with_date_and_duration_or_times(tmp_path, tl):
    """Manual add accepts a past date (e.g. yesterday) with minutes or HH:MM start/end."""
    s = make_store(tmp_path)
    # Today is Monday 2026-11-09 10:00; add 2h worked yesterday (Sunday 2026-11-08, previous ISO week)
    out = tl.apply_op(s, {"op": "add", "fields": {"client": "Acme", "project": "Site", "note": "forgot",
                                                  "date": "2026-11-08", "minutes": 120}}, "user", now=at(1))
    e = out["entry"]
    assert e["start"].startswith("2026-11-08T09:00:00") and e["end"].startswith("2026-11-08T11:00:00")
    assert tl.week(s, now=at(1))["entries"] == []  # current week stays empty
    prev = tl.week(s, day=dt.date(2026, 11, 8), now=at(1))
    assert len(prev["entries"]) == 1 and prev["hours"] == 2.0 and prev["entries"][0]["note"] == "forgot"

    # Date with HH:MM start and end
    e2 = tl.apply_op(s, {"op": "add", "fields": {"client": "Acme", "date": "2026-11-08",
                                                 "start": "14:00", "end": "16:30"}}, "user", now=at(1))["entry"]
    assert e2["start"].startswith("2026-11-08T14:00:00") and e2["end"].startswith("2026-11-08T16:30:00")
    assert tl.week(s, day=dt.date(2026, 11, 8), now=at(1))["hours"] == 4.5

    # Date with start + minutes, and date with end + minutes
    e3 = tl.apply_op(s, {"op": "add", "fields": {"client": "Acme", "date": "2026-11-07",
                                                 "start": "10:15", "minutes": 90}}, "user", now=at(1))["entry"]
    assert e3["start"].startswith("2026-11-07T10:15:00") and e3["end"].startswith("2026-11-07T11:45:00")
    e4 = tl.apply_op(s, {"op": "add", "fields": {"client": "Acme", "date": "2026-11-07",
                                                 "end": "17:00", "minutes": 120}}, "user", now=at(1))["entry"]
    assert e4["start"].startswith("2026-11-07T15:00:00") and e4["end"].startswith("2026-11-07T17:00:00")

    # Explicit today shortly after midnight does not slip into yesterday
    early = dt.datetime(2026, 11, 9, 0, 30, tzinfo=BERLIN)
    e5 = tl.apply_op(s, {"op": "add", "fields": {"client": "Acme", "date": "2026-11-09", "minutes": 120}},
                     "user", now=early)["entry"]
    assert e5["start"].startswith("2026-11-09T09:00:00") and e5["end"].startswith("2026-11-09T11:00:00")


def test_edit_entry_date_times_duration_and_undo(tmp_path, tl):
    """Editing an entry's date moves it across days/weeks while preserving wall times and undo."""
    s = make_store(tmp_path)
    eid = tl.apply_op(s, {"op": "add", "fields": {"client": "Acme", "project": "Site",
                                                  "start": at(0).isoformat(), "end": at(2).isoformat()}},
                      "user", now=at(3))["entry"]["id"]
    # Move from Monday 2026-11-09 to Sunday 2026-11-08 (previous week)
    moved = tl.apply_op(s, {"op": "edit", "entry_id": eid, "fields": {"date": "2026-11-08"}}, "user", now=at(3.5))["entry"]
    assert moved["start"].startswith("2026-11-08T09:00:00") and moved["end"].startswith("2026-11-08T11:00:00")
    assert tl.week(s, now=at(4))["entries"] == []
    assert len(tl.week(s, day=dt.date(2026, 11, 8), now=at(4))["entries"]) == 1

    # Edit date + HH:MM times, then duration via minutes
    edited = tl.apply_op(s, {"op": "edit", "entry_id": eid,
                             "fields": {"date": "2026-11-07", "start": "13:00", "end": "14:30",
                                        "project": "App", "note": "adjusted"}}, "user", now=at(4))["entry"]
    assert (edited["project"], edited["note"]) == ("App", "adjusted")
    assert edited["start"].startswith("2026-11-07T13:00:00") and edited["end"].startswith("2026-11-07T14:30:00")

    resized = tl.apply_op(s, {"op": "edit", "entry_id": eid, "fields": {"minutes": 120}}, "user", now=at(4.5))["entry"]
    assert resized["start"].startswith("2026-11-07T13:00:00") and resized["end"].startswith("2026-11-07T15:00:00")

    # Undo reverts back through each step
    tl.apply_op(s, {"op": "undo"}, "user", now=at(5))
    tl.apply_op(s, {"op": "undo"}, "user", now=at(5.1))
    tl.apply_op(s, {"op": "undo"}, "user", now=at(5.2))
    assert len(tl.week(s, now=at(6))["entries"]) == 1
    assert tl.week(s, day=dt.date(2026, 11, 8), now=at(6))["entries"] == []


def test_agent_tool_add_and_edit_with_date(tmp_path):
    ctx = FakeCtx(tmp_path / "data")
    load_plugin().register(ctx)
    set_clock(at(2))
    added = ctx.call("eselsbruecke_timelog", action="add", client="Acme", project="Site", note="yesterday work",
                     date="2026-11-08", minutes=120)
    assert added["ok"] and added["entry"]["start"].startswith("2026-11-08T")
    assert ctx.call("eselsbruecke_timelog", action="week", date="2026-11-08")["hours"] == 2.0
    eid = added["entry"]["id"]
    edited = ctx.call("eselsbruecke_timelog", action="edit", entry_id=eid, date="2026-11-09", minutes=90, note="moved")
    assert edited["ok"] and edited["entry"]["start"].startswith("2026-11-09T")
    assert ctx.call("eselsbruecke_timelog", action="week", date="2026-11-09")["hours"] == 1.5
    assert ctx.call("eselsbruecke_timelog", action="week", date="2026-11-08")["hours"] == 0


# --- one timer at a time: undo, and clicks that arrive late ------------------------------------------

def spans(tl, s, now):
    """client -> (start, end) as hours after MON; a running entry ends in None."""
    def h(value):
        return None if value is None else round((dt.datetime.fromisoformat(value) - MON).total_seconds() / 3600, 4)
    return {e["client"]: (h(e["start"]), h(e["end"])) for e in tl.entries(s, now)}


def click(tl, s, op, h, by="user", now=None, **more):
    """An op stamped `h` hours after MON; `now` later than that is a click that waited in the outbox."""
    body = {"op": op, "op_id": f"{op}-{h}-{more.get('entry_id', '')}{by}", "at": at(h).isoformat(), **more}
    return tl.apply_op(s, body, by, source="page" if now is None else "outbox", now=at(h if now is None else now))


def start(tl, s, client, h, by="user", now=None):
    return click(tl, s, "start", h, by, now, entry_id="e-" + client, fields={"client": client})


@pytest.mark.parametrize("undone", ["stop", "delete", "edit"])
def test_an_undo_never_starts_a_second_timer(tmp_path, tl, undone):
    s = make_store(tmp_path)
    start(tl, s, "A", 0, "agent")
    change = {"stop": {}, "delete": {}, "edit": {"fields": {"end": at(1).isoformat()}}}[undone]
    click(tl, s, undone, 1, "agent", entry_id="e-A", **change)
    start(tl, s, "B", 2)
    before = spans(tl, s, at(3))
    with pytest.raises(tl.TimelogError) as err:
        tl.apply_op(s, {"op": "undo"}, "agent", now=at(3))
    assert err.value.code == "running" and "B is running" in str(err.value)
    assert spans(tl, s, at(3)) == before and before["B"] == (2.0, None)
    click(tl, s, "stop", 4)
    out = tl.apply_op(s, {"op": "undo"}, "agent", now=at(5))  # nothing else runs now, but B did
    assert spans(tl, s, at(5)) == {"A": (0.0, 2.0), "B": (2.0, 4.0)} and "when B started" in out["note"]


def test_an_undo_that_starts_nothing_works_beside_a_running_timer(tmp_path, tl):
    s = make_store(tmp_path)
    start(tl, s, "A", 0, "agent")
    click(tl, s, "stop", 1, "agent")
    click(tl, s, "edit", 1.5, "agent", entry_id="e-A", fields={"note": "x"})
    start(tl, s, "B", 2)
    assert tl.apply_op(s, {"op": "undo"}, "agent", now=at(3))["entry"]["note"] == ""


def test_a_start_that_arrives_late_ends_where_the_next_timer_started(tmp_path, tl):
    """What would have happened online: the agent's start at 2 h stops the timer the user started at 1 h."""
    s = make_store(tmp_path)
    start(tl, s, "Agent", 2, "agent")
    start(tl, s, "Offline", 1, now=3)
    assert spans(tl, s, at(4)) == {"Offline": (1.0, 2.0), "Agent": (2.0, None)}
    assert tl.week(s, now=at(4))["hours"] == 3.0
    # undoing the agent's start restarts what it stopped, as online
    out = tl.apply_op(s, {"op": "undo"}, "agent", now=at(4))
    assert [e["client"] for e in out["restarted"]] == ["Offline"]
    assert spans(tl, s, at(4)) == {"Offline": (1.0, None)}


def test_late_clicks_give_the_hours_they_would_have_given_online(tmp_path, tl):
    """Every arrival order of the same clicks ends in the same log."""
    clicks = [("start", 0, "W"), ("start", 1, "N"), ("stop", 1.75, "N"), ("start", 2, "M"), ("start", 3, "X")]
    want = {"W": (0.0, 1.0), "N": (1.0, 1.75), "M": (2.0, 3.0), "X": (3.0, None)}
    for k, late in enumerate([(), (1, 2), (0,), (1, 2, 3), (0, 1, 2, 3), (3,), (4,)]):
        s = make_store(tmp_path / str(k))
        order = [c for i, c in enumerate(clicks) if i not in late] + [clicks[i] for i in late]
        for i, (op, h, client) in enumerate(order):
            now = 4 if i >= len(clicks) - len(late) else None
            start(tl, s, client, h, now=now) if op == "start" else click(tl, s, op, h, now=now, entry_id="e-" + client)
        assert spans(tl, s, at(5)) == want, late


def test_a_late_stop_after_the_entry_ended_is_refused_with_the_time_it_ended(tmp_path, tl):
    s = make_store(tmp_path)
    start(tl, s, "A", 0)
    start(tl, s, "B", 1, "agent")
    with pytest.raises(tl.TimelogError) as err:
        click(tl, s, "stop", 1.5, now=2, entry_id="e-A")
    assert err.value.code == "not_running" and "10:00" in str(err.value)
    click(tl, s, "stop", 0.5, now=2, entry_id="e-A")  # clicked before the agent's start stopped it
    assert spans(tl, s, at(3)) == {"A": (0.0, 0.5), "B": (1.0, None)}


def test_a_computer_clock_a_little_behind_still_stops_and_replaces_a_timer(tmp_path, tl):
    """The agent's start carries the server's time, the click the computer's, here 90 seconds behind."""
    s = make_store(tmp_path)
    start(tl, s, "A", 1, "agent")
    stopped = tl.apply_op(s, {"op": "stop", "entry_id": "e-A", "at": at(1 - 0.025).isoformat()}, "user", now=at(1.001))
    assert stopped["entry"]["end"] == stopped["entry"]["start"]
    start(tl, s, "B", 2, "agent")
    tl.apply_op(s, {"op": "start", "entry_id": "e-C", "at": at(2 - 0.025).isoformat(), "fields": {"client": "C"}}, "user",
                now=at(2.001))
    assert [e["client"] for e in tl.entries(s, at(3)) if e["running"]] == ["C"]


def test_undoing_a_start_after_two_timers_ran_restarts_one(tmp_path, tl):
    """0.2.4 could leave two running timers in the log; a start stops both, its undo restarts the newer."""
    s = make_store(tmp_path)
    for i, client in enumerate("AB"):
        s.append_jsonl(("timelog", "2026-W46.jsonl"), {"op_id": f"old{i}", "op": "start", "entry_id": "e-" + client,
                                                        "at": at(i).isoformat(), "by": "user", "fields": {"client": client}})
    start(tl, s, "C", 2)
    out = tl.apply_op(s, {"op": "undo"}, "user", now=at(3))
    assert [e["client"] for e in out["restarted"]] == ["B"] and "A stays stopped" in out["note"]
    assert spans(tl, s, at(3)) == {"A": (0.0, 2.0), "B": (1.0, None)}


@pytest.mark.parametrize("entry", ["e-A", None], ids=["stopped by a click", "stopped by the agent"])
def test_a_late_start_ends_a_timer_that_a_stop_ended_later(tmp_path, tl, entry):
    s = make_store(tmp_path)
    start(tl, s, "A", 0)
    click(tl, s, "stop", 2, "user" if entry else "agent", **({"entry_id": entry} if entry else {}))
    start(tl, s, "B", 1, now=2.5)
    assert spans(tl, s, at(3)) == {"A": (0.0, 1.0), "B": (1.0, None)}
    tl.apply_op(s, {"op": "undo", "undoes": "start-1-e-Buser"}, "user", now=at(3))
    assert spans(tl, s, at(3)) == {"A": (0.0, 2.0)}  # the undo gives A its hour back


def test_the_earlier_of_two_stops_counts_in_any_order(tmp_path, tl):
    s = make_store(tmp_path)
    start(tl, s, "A", 0)
    click(tl, s, "stop", 3, "agent")
    click(tl, s, "stop", 1, now=4, entry_id="e-A")
    assert spans(tl, s, at(5)) == {"A": (0.0, 1.0)}


def test_a_start_that_is_dated_back_ends_the_running_timer_then(tmp_path, tl):
    s = make_store(tmp_path)
    start(tl, s, "A", 0)
    tl.apply_op(s, {"op": "start", "entry_id": "e-B", "fields": {"client": "B", "start": at(1).isoformat()}}, "agent", now=at(2))
    assert spans(tl, s, at(3)) == {"A": (0.0, 1.0), "B": (1.0, None)}


@pytest.mark.parametrize("ends", [None, 1.5], ids=["another timer runs", "nothing runs"])
def test_a_start_dated_back_over_another_timer_is_refused_and_says_what_to_do(tmp_path, tl, ends):
    """It could only end where that timer began, so what the user asked for would not run."""
    s = make_store(tmp_path)
    start(tl, s, "B", 1)
    if ends:
        click(tl, s, "stop", ends, entry_id="e-B")
    before = spans(tl, s, at(3))
    with pytest.raises(tl.TimelogError) as err:
        tl.apply_op(s, {"op": "start", "op_id": "x", "entry_id": "e-C", "fields": {"client": "C", "start": at(0.5).isoformat()}}, "agent", now=at(3))
    said = str(err.value)
    assert err.value.code == "overlaps" and spans(tl, s, at(3)) == before
    assert f"{at(1):%H:%M}" in said and f"{at(0.5):%H:%M}" in said and "B" in said and "Nothing was started" in said and "add" in said
    tl.apply_op(s, {"op": "add", "fields": {"client": "C", "start": at(0.5).isoformat(), "end": at(1).isoformat()}}, "agent", now=at(3))
    tl.apply_op(s, {"op": "start", "entry_id": "e-C", "fields": {"client": "C"}}, "agent", now=at(3))
    assert spans(tl, s, at(4))["C"] == (3.0, None)


def test_the_refusal_never_advises_to_bill_time_that_an_entry_has(tmp_path, tl):
    s = make_store(tmp_path)
    start(tl, s, "A", 0)
    start(tl, s, "B", 2)
    with pytest.raises(tl.TimelogError) as err:
        tl.apply_op(s, {"op": "start", "fields": {"client": "C", "start": at(1.5).isoformat()}}, "agent", now=at(3))
    said = str(err.value)
    assert "A already has" in said and "billed twice" in said and "add " not in said.split("A already has")[0]


def test_the_refusal_names_every_time_in_the_zone_of_the_page(tmp_path, tl):
    s = make_store(tmp_path)
    start(tl, s, "B", 1)
    with pytest.raises(tl.TimelogError) as err:
        tl.apply_op(s, {"op": "start", "fields": {"client": "C", "start": at(0.5).astimezone(dt.timezone.utc).isoformat()}}, "agent", now=at(3))
    assert f"{at(0.5):%H:%M} to {at(1):%H:%M}" in str(err.value)


def test_a_click_two_minutes_behind_is_no_start_dated_back(tmp_path, tl):
    """The entry's start has whole seconds, the click has not: 120 s old by the one, more by the other."""
    s = make_store(tmp_path)
    start(tl, s, "B", 1.99)
    now, clicked = at(2) + dt.timedelta(microseconds=600_000), at(2) - dt.timedelta(seconds=119, microseconds=400_000 - 1)
    out = tl.apply_op(s, {"op": "start", "entry_id": "e-C", "at": clicked.isoformat(), "fields": {"client": "C"}}, "user", now=now)
    assert out["applied"]


def test_an_undo_leaves_a_timer_stopped_when_another_one_has_its_time(tmp_path, tl):
    """A and B in the same second, then a click for C from a clock 30 seconds behind."""
    s = make_store(tmp_path)
    start(tl, s, "A", 1)
    start(tl, s, "B", 1)
    tl.apply_op(s, {"op": "start", "entry_id": "e-C", "at": at(1 - 30 / 3600).isoformat(), "fields": {"client": "C"}}, "user", now=at(1.01))
    out = tl.apply_op(s, {"op": "undo", "undoes": "start-1-e-Buser"}, "user", now=at(2))
    assert spans(tl, s, at(3)) == {"A": (1.0, 1.0), "C": (1.0, None)} and "A stays stopped" in out["note"]


def test_an_undone_delete_never_covers_a_minute_another_timer_has(tmp_path, tl):
    s = make_store(tmp_path)
    start(tl, s, "B", 2, "agent")
    click(tl, s, "stop", 3, "agent", entry_id="e-B")
    click(tl, s, "delete", 3.5, "agent", entry_id="e-B")
    start(tl, s, "A", 1, now=4)
    with pytest.raises(tl.TimelogError) as err:
        tl.apply_op(s, {"op": "undo"}, "agent", now=at(5))
    assert err.value.code == "running" and "A" in str(err.value)
    assert spans(tl, s, at(5)) == {"A": (1.0, None)}


def test_an_entry_is_not_reopened_over_a_timer_that_ran_after_it(tmp_path, tl):
    s = make_store(tmp_path)
    for client, h in (("A", 0), ("B", 1)):
        start(tl, s, client, h)
    click(tl, s, "stop", 2, entry_id="e-B")
    with pytest.raises(tl.TimelogError, match="B started at 10:00"):
        click(tl, s, "edit", 3, entry_id="e-A", fields={"end": ""})


def test_an_entry_moved_to_a_coming_day_does_not_end_or_move_a_timer(tmp_path, tl):
    s = make_store(tmp_path)
    start(tl, s, "Plan", 0)
    click(tl, s, "stop", 1, entry_id="e-Plan")
    click(tl, s, "edit", 1.5, entry_id="e-Plan", fields={"date": "2026-11-20"})
    start(tl, s, "Now", 2)
    start(tl, s, "Late", 1.6, now=3)
    assert {k: v for k, v in spans(tl, s, at(4)).items() if k != "Plan"} == {"Late": (1.6, 2.0), "Now": (2.0, None)}
    click(tl, s, "stop", 4, "agent")
    tl.apply_op(s, {"op": "undo"}, "agent", now=at(5))
    assert spans(tl, s, at(5))["Now"] == (2.0, None)


def by_the_clock(ops):
    """The log as one person with one timer would have made it: the ops in the order of their times."""
    log, running = {}, None
    for op, h, client in sorted(ops, key=lambda o: o[1]):
        if op == "start":
            if running:
                log[running][1] = h
            log[client], running = [h, None], client
        elif running == client:
            log[client][1], running = h, None
    return {client: tuple(span) for client, span in log.items()}


def random_clicks(tl, s, rng, steps, undo):
    """Two devices, each with its own outbox that syncs now and then. Returns the ops that were taken and not undone."""
    outbox, seen, taken, h = {"laptop": [], "agent": []}, {"laptop": None, "agent": None}, {}, 0
    for i in range(steps):
        h = round(h + rng.randrange(1, 9) / 10, 1)
        device = rng.choice(list(outbox))
        kind = rng.choice(["start", "start", "stop"] + ["undo"] * undo)
        if kind == "undo" and not outbox[device]:
            try:
                out = tl.apply_op(s, {"op": "undo"}, rng.choice(["user", "agent"]), now=at(h))
                del taken[out["op"]["undoes"]]
            except tl.TimelogError:
                pass
        elif kind == "start" or (kind == "stop" and seen[device]):
            client = f"c{i}" if kind == "start" else seen[device]
            seen[device] = client if kind == "start" else None
            outbox[device].append((kind, h, client))
        for name in outbox if i == steps - 1 else [device]:
            if i == steps - 1 or rng.random() < 0.6:
                for op, when, client in outbox[name]:
                    late = None if when == h else h
                    try:
                        op_id = click(tl, s, op, when, "user" if name == "laptop" else "agent", now=late, entry_id="e-" + client,
                                      **({"fields": {"client": client}} if op == "start" else {}))["op"]["op_id"]
                        taken[op_id] = (op, when, client)
                    except tl.TimelogError:
                        pass
                outbox[name] = []
    return h, list(taken.values())


@pytest.mark.parametrize("undo", [False, True], ids=["starts and stops", "and undos"])
def test_any_order_of_clicks_gives_the_log_of_the_clock(tmp_path, tl, undo):
    rng = random.Random(3)
    for k in range(150):
        s = make_store(tmp_path / str(k))
        h, taken = random_clicks(tl, s, rng, 9, undo)
        assert spans(tl, s, at(h + 1)) == by_the_clock(taken), taken


# --- amounts: exact seconds, one rounding per entry, and rates with a start date ----------------------

def add(tl, s, client, h, seconds, project="", day=0, billable=True):
    begin = at(h) + dt.timedelta(days=day)
    tl.apply_op(s, {"op": "add", "fields": {"client": client, "project": project, "start": begin.isoformat(), "billable": billable,
                                            "end": (begin + dt.timedelta(seconds=seconds)).isoformat()}}, "user", now=at(24 * 20))


def csv_rows(tl, week):
    return list(csv.DictReader(io.StringIO(tl.to_csv(week))))


@pytest.mark.parametrize("minutes,rate,amounts,total", [
    ([20], 90, ["30.00"], "30.00"),
    ([20, 20, 20], 90, ["30.00"] * 3, "90.00"),
    ([10, 10, 10], 100, ["16.67"] * 3, "50.01"),  # each line is rounded once, and the total adds the lines
    ([3], 0.1, ["0.01"], "0.01"),  # half a cent goes up
])
def test_amounts_come_from_exact_seconds_and_the_total_adds_the_lines(tmp_path, tl, minutes, rate, amounts, total):
    s = make_store(tmp_path)
    tl.set_client(s, "Acme", rate)
    for i, m in enumerate(minutes):
        add(tl, s, "Acme", i, m * 60)
    w = tl.week(s, now=at(9))
    assert [t["amount"] for t in w["totals"]] == [total]
    assert [r["amount"] for r in csv_rows(tl, w)] == amounts


def test_the_page_total_equals_the_sum_of_the_csv_lines_for_any_week(tmp_path, tl):
    rng = random.Random(11)
    for k in range(15):
        s = make_store(tmp_path / str(k))
        for client, currency in (("A", "EUR"), ("B", "USD")):
            tl.set_client(s, client, round(rng.uniform(5, 300), 2), currency)
        for i in range(20):
            add(tl, s, rng.choice("ABC"), i / 4, rng.randrange(1, 9000), rng.choice(["", "p"]), rng.randrange(6), rng.random() > 0.2)
        w = tl.week(s, MON.date(), now=at(24 * 20))
        rows = csv_rows(tl, w)
        assert len(rows) == 20
        for t in w["totals"]:
            mine = [r for r in rows if (r["client"], r["project"]) == (t["client"], t["project"])]
            if t["amount"] is None:
                assert t["client"] == "C" and all(r["amount"] == "" for r in mine)
            else:
                assert decimal.Decimal(t["amount"]) == sum(decimal.Decimal(r["amount"] or 0) for r in mine)
            seconds = sum(decimal.Decimal(r["hours"]) * 3600 for r in mine)
            assert abs(seconds - decimal.Decimal(str(t["hours"])) * 3600) < 1


def test_csv_hours_are_exact_to_a_millionth(tmp_path, tl):
    s = make_store(tmp_path)
    for i, seconds in enumerate((5400, 1200, 1, 3600)):
        add(tl, s, "Acme", i * 2, seconds)
    w = tl.week(s, now=at(9))
    assert [r["hours"] for r in csv_rows(tl, w)] == ["1.50", "0.333333", "0.000278", "1.00"]


def test_a_new_rate_counts_from_the_day_it_is_set_and_past_weeks_keep_their_amounts(tmp_path, tl):
    s = make_store(tmp_path)
    s.write_json("clients.json", {"clients": [{"name": "Acme", "rate": 80.0, "currency": "EUR"}]})  # as 0.2.4 wrote it
    for day in (-7, 0, 2, 3):
        add(tl, s, "Acme", 0, 3600, day=day)
    set_clock(at(24 * 2 + 5))  # Wednesday
    tl.set_client(s, "Acme", 120)
    last, this = tl.week(s, dt.date(2026, 11, 2)), tl.week(s, dt.date(2026, 11, 9))
    assert [t["amount"] for t in last["totals"]] == ["80.00"]
    assert [(r["rate"], r["amount"]) for r in csv_rows(tl, this)] == [("80.0", "80.00"), ("120.0", "120.00"), ("120.0", "120.00")]
    assert [t["amount"] for t in this["totals"]] == ["320.00"]
    # corrected the same day: the typo leaves no trace
    tl.set_client(s, "Acme", 110)
    assert [t["amount"] for t in tl.week(s, dt.date(2026, 11, 9))["totals"]] == ["300.00"]
    # no rate any more: from today on, the invoices before keep theirs
    set_clock(at(24 * 3))
    tl.set_client(s, "Acme", None)
    this = tl.week(s, dt.date(2026, 11, 9))
    assert sorted((t["hours"], t["amount"]) for t in this["totals"]) == [(1.0, None), (2.0, "190.00")]
    assert [t["amount"] for t in tl.week(s, dt.date(2026, 11, 2))["totals"]] == ["80.00"]


def test_a_first_rate_also_prices_the_time_before_it(tmp_path, tl):
    s = make_store(tmp_path)
    add(tl, s, "Acme", 0, 3600, day=-7)
    set_clock(at(5))
    tl.set_client(s, "Acme", 80)
    assert tl.week(s, dt.date(2026, 11, 2))["totals"][0]["amount"] == "80.00"


def test_a_rate_can_start_on_another_day(tmp_path, tl):
    s = make_store(tmp_path)
    set_clock(at(5))
    for day in (-7, 0, 7):
        add(tl, s, "Acme", 0, 3600, day=day)
    tl.set_client(s, "Acme", 80)
    tl.set_client(s, "Acme", 90, start="2026-11-16")  # agreed for next week
    amounts = lambda: [tl.week(s, dt.date(2026, 11, d))["totals"][0]["amount"] for d in (2, 9, 16)]  # noqa: E731
    assert amounts() == ["80.00", "80.00", "90.00"]
    tl.set_client(s, "Acme", 85, start="2026-11-09")
    assert amounts() == ["80.00", "85.00", "90.00"]  # the rate agreed for next week stays
    with pytest.raises(tl.TimelogError, match="not a date"):
        tl.set_client(s, "Acme", 85, start="soon")


def test_two_currencies_are_never_added_up(tmp_path, tl):
    s = make_store(tmp_path)
    tl.set_client(s, "Acme", 80, "USD")
    for day in (0, 2):
        add(tl, s, "Acme", 0, 3600, day=day)
    set_clock(at(24 * 2))
    tl.set_client(s, "Acme", 80, "EUR")
    totals = tl.week(s, dt.date(2026, 11, 9))["totals"]
    assert sorted((t["amount"], t["currency"], t["hours"]) for t in totals) == [("80.00", "EUR", 1.0), ("80.00", "USD", 1.0)]


def test_an_older_version_still_reads_the_newest_rate(tmp_path, tl):
    """It reads `rate` and `currency` and copies the keys it does not know."""
    s = make_store(tmp_path)
    set_clock(at(0))
    tl.set_client(s, "Acme", 80)
    tl.set_client(s, "Acme", 90, "USD")
    row = json.loads(s.path("clients.json").read_text(encoding="utf-8"))["clients"][0]
    assert (row["rate"], row["currency"]) == (90.0, "USD")


def test_an_empty_from_is_today_and_no_save_touches_another_rate(tmp_path, tl):
    s = make_store(tmp_path)
    s.write_json("clients.json", {"clients": [{"name": "Acme", "rate": 80.0, "currency": "EUR"}]})
    set_clock(at(5))
    tl.set_client(s, "Acme", 100, start="2026-10-01")  # the history first, then the rate from today on
    tl.set_client(s, "Acme", 120)
    tl.set_client(s, "Acme", 150, start="2027-01-01")
    set_clock(at(24))
    tl.set_client(s, "Acme", 130)
    tl.set_client(s, "Acme", 100, start="2026-10-20")  # equal to the one before it, and kept
    tl.set_client(s, "Acme", 90, start="2026-10-01")
    assert [(r["from"], r["rate"]) for r in tl.clients(s)[0]["rates"]] == [
        (None, 80.0), ("2026-10-01", 90.0), ("2026-10-20", 100.0), ("2026-11-09", 120.0), ("2026-11-10", 130.0), ("2027-01-01", 150.0)]


def test_a_stored_rate_can_be_taken_out(tmp_path, tl):
    s = make_store(tmp_path)
    set_clock(at(0))
    for rate, day in ((80, None), (100, "2026-11-01"), (120, "2026-11-05")):
        tl.set_client(s, "Acme", rate, start=day)
    assert tl.remove_rate(s, "Acme", "2026-11-01")["rate"] == 100.0
    assert [(r["from"], r["rate"]) for r in tl.clients(s)[0]["rates"]] == [(None, 80.0), ("2026-11-05", 120.0)]
    with pytest.raises(tl.TimelogError, match="no rate from 2026-11-01"):
        tl.remove_rate(s, "Acme", "2026-11-01")
    tl.remove_rate(s, "Acme", None)
    tl.remove_rate(s, "Acme", "2026-11-05")
    assert tl.clients(s) == [{"name": "Acme"}]
    set_clock(at(24))
    assert tl.set_client(s, "Acme", 70)["from"] is None  # a client without a rate starts over


class RateModel:
    """What the rates mean, kept as one price per day and no list: the day a rate starts on, and those after it up to
    the next start, have it."""
    FIRST, DAYS = dt.date(2026, 10, 1), 120

    def __init__(self):
        self.starts, self.always, self.always_set = {}, None, None

    def save(self, today, rate, currency, day):
        if day is None and not self.starts and (self.always is None or self.always_set == today):
            self.always, self.always_set = (rate, currency) if rate is not None else None, today
        else:
            self.starts[day or today] = (rate, currency)

    def remove(self, day):
        if day is None:
            self.always = None
        else:
            del self.starts[day]

    def prices(self):
        now, out = self.always, []
        for i in range(self.DAYS):
            day = self.FIRST + dt.timedelta(days=i)
            now = self.starts.get(day, now)
            out.append((None, None) if now is None or now[0] is None else (float(now[0]), now[1]))
        return out


@pytest.mark.parametrize("seed", range(4))
def test_random_saves_price_every_day_like_an_independent_model(tmp_path, tl, seed):
    rng = random.Random(seed)
    for k in range(40):
        s, model, today = make_store(tmp_path / str(k)), RateModel(), dt.date(2026, 11, 1)
        for _ in range(rng.randrange(1, 12)):
            today += dt.timedelta(days=rng.choice([0, 0, 0, 1, 9]))
            set_clock(dt.datetime.combine(today, dt.time(10), tzinfo=BERLIN))
            stored = ([None] if model.always else []) + sorted(model.starts)
            if stored and rng.random() < 0.2:
                day = rng.choice(stored)
                tl.remove_rate(s, "Acme", day and day.isoformat())
                model.remove(day)
                continue
            rate, currency = rng.choice([None, 80, 90.5, 120]), rng.choice(["EUR", "EUR", "USD"])
            day = rng.choice([None, None, today, today - dt.timedelta(days=rng.randrange(25)), today + dt.timedelta(days=rng.randrange(30))])
            tl.set_client(s, "Acme", rate, currency, start=day and day.isoformat())
            model.save(today, rate, currency, day)
        rates = tl._rates(tl._clients(s)[0])
        assert [tl._rate_on(rates, model.FIRST + dt.timedelta(days=i)) for i in range(model.DAYS)] == model.prices()
