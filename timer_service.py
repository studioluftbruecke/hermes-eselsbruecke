"""Timer actions shared by the agent tool and the page: apply the op, keep the alert job in step,
put a finished pomodoro's answer into the pad, carry a client's work time into the time log, and
add a break tip."""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
from typing import Any, Callable, Optional

from . import alerts, clock, hermes_bridge, pad, timelog, timers, tips, toolbox

ALERT_STATE = "alerts_state.json"
log = logging.getLogger(__name__)
BREAK_TIP = "break_tip.json"  # {"key": "<timer id>:<phase index>", "tip"}: one tip per break


def _switch(store) -> bool:
    return bool(toolbox.load(store).get("alerts", {}).get("while_closed"))


def reconcile_quiet(store, dispatch: Optional[Callable[[str, dict], dict]] = None) -> dict:
    """Reconcile the alert job; never raises. The outcome is kept in alerts_state.json for the page."""
    try:
        out = {"ok": True, **alerts.reconcile(store, dispatch or hermes_bridge.dispatch)}
    except Exception as exc:
        out = {"ok": False, "wanted": _switch(store), "error": f"{type(exc).__name__}: {exc}"}
    out["at"] = clock.iso()
    try:
        store.write_json(ALERT_STATE, out)
    except Exception:
        pass
    return out


def reconcile_if_switched(store, dispatch: Optional[Callable[[str, dict], dict]] = None) -> dict:
    """For a timer click: reconcile only when the switch differs from the last reconcile (no record
    counts as off). From a page a reconcile is a `hermes cron` child of about a second, and the page
    open, the doctor and every switch change reconcile anyway; a failed one is retried there."""
    last = store.read_json(ALERT_STATE) or {}
    if bool(last.get("wanted")) == _switch(store):
        return last
    return reconcile_quiet(store, dispatch)


def _after_save(store, old: dict, new: dict) -> None:
    if bool(old.get("alerts", {}).get("while_closed")) != bool(new.get("alerts", {}).get("while_closed")):
        reconcile_quiet(store)


toolbox.AFTER_SAVE[:] = [h for h in toolbox.AFTER_SAVE if getattr(h, "__qualname__", "") != "_after_save"]
toolbox.AFTER_SAVE.append(_after_save)


def _plan_from_toolbox(store) -> list[dict]:
    p = toolbox.load(store)["pomodoro"]
    return timers.pomodoro_plan(p["work"], p["short"], p["long"], p["cycles"])


def with_tip(store, state: Optional[dict], timer: Optional[dict] = None) -> Optional[dict]:
    """The break's tip, drawn once per break and kept in break_tip.json: the page polls the timer
    every 30 s, and each Unblockbrücke draw is recorded in that plugin's journal."""
    if not state or state.get("phase") not in ("short", "long"):
        return None
    key = f"{(timer or {}).get('id')}:{state.get('index')}" if timer else f"ends:{state.get('ends_at')}"
    kept = store.read_json(BREAK_TIP) or {}
    if kept.get("key") == key and isinstance(kept.get("tip"), dict):
        return kept["tip"]
    doc = toolbox.load(store)
    # One break, one tip, in every process: hash() of a str is salted per process (PYTHONHASHSEED),
    # so the page, the agent and the alert job picked different tips for the same break.
    seed = int(hashlib.sha256((state.get("ends_at") or "").encode()).hexdigest()[:4], 16)
    tip = tips.break_tip(hermes_bridge.has_tool, lambda name, args: hermes_bridge.dispatch(name, args),
                         doc.get("tips"), seed=seed)
    try:
        store.write_json(BREAK_TIP, {"key": key, "tip": tip})
    except Exception:  # a tip that cannot be kept is still shown
        pass
    return tip


def run_op(store, body: dict, author: str, now: Optional[dt.datetime] = None,
           dispatch: Optional[Callable[[str, dict], dict]] = None) -> dict:
    now = now or clock.now()
    body = dict(body)
    plan = None  # the server builds the plan; a client `plan` is ignored
    if body.get("op") == "start" and (body.get("kind") or "pomodoro") == "pomodoro":
        plan = _plan_from_toolbox(store)
    logged: list[dict] = []
    result = timers.apply_op(store, body, now, plan=plan, by=author,
                             log=lambda t: _log_work(store, t, author, now, logged))
    out: dict[str, Any] = {"applied": result["applied"], "duplicate": result.get("duplicate", False),
                           "timer": result["timer"], "state": result["state"]}
    if result["applied"] and body["op"] in ("start", "stop"):
        out["alerts"] = reconcile_if_switched(store, dispatch)
    if logged:
        out["timelog"] = logged[-1]
    missing = result.get("replaced")
    if missing and not missing.get("logs") and _minutes(missing) and toolbox.is_on(store, "timelog"):
        out["note"] = (f"The pomodoro for {missing['client']} that ended {timers.parse(missing['ended']):%Y-%m-%d %H:%M} is not in the "
                       f"time log. Add its {_minutes(missing)} minutes there if they are missing.")
    ended = result.get("ended")
    if ended:
        out["ended"] = {"id": ended["id"], "kind": ended["kind"], "started": ended["started"], "ended": ended["ended"],
                        "work_minutes": round(timers.work_seconds(ended) / 60, 1)}
        if ended.get("result") and toolbox.is_on(store, "pad"):
            added = pad.add_lines(store, [{"text": f"Finished: {ended['result']}", "kind": "note"}], author)
            pad.update_line(store, added["date"], added["added"][0]["id"], {"done": True})
            out["pad_line"] = added["added"][0]["id"]
    tip = with_tip(store, out["state"], out["timer"])
    if tip:
        out["tip"] = tip
    return out


def _minutes(timer: dict) -> int:
    return int(timers.work_seconds(timer) // 60) if timer["kind"] == "pomodoro" and timer.get("client") else 0


def _log_work(store, timer: dict, author: str, now: dt.datetime, logged: list) -> None:
    """Keep the time log equal to a pomodoro that carried a client: one entry with its work minutes, ending when the
    last work was done. Called again when a late click moved the end: only the entry's times change then. The time
    of a plan that ended by itself belongs to whoever started it, not to whoever looked first."""
    if not timer.get("client") or timer["kind"] != "pomodoro" or not toolbox.is_on(store, "timelog"):
        return
    ran_out = timer.get("auto") or (timer.get("ended") and timers.phase_at(timer, now)["done"])
    by = (timer.get("by") or "user") if ran_out else author
    end = timers.work_end(timer) if _minutes(timer) else None
    times = {"start": timers.iso(end - dt.timedelta(seconds=timers.work_seconds(timer))), "end": timers.iso(end)} if end else {}
    entry, n = f"e-{timer['id']}", timer.get("logs", 0)

    def op_id(k: int) -> str:
        return f"pomodoro-{timer['id']}-{k}"

    def write(body: dict) -> None:
        logged.append(timelog.apply_op(store, {"op_id": op_id(n + 1), "entry_id": entry, **body}, by, source="pomodoro", now=now))

    while timelog.stored_op(store, op_id(n + 1)):  # written before Hermes stopped, so the timer does not know of it
        n += 1
    last = timelog.stored_op(store, op_id(n)) if n else None
    try:
        # only a new end is written: the same times again would take back what the user edited since
        if times != {k: v for k, v in ((last or {}).get("fields") or {}).items() if k in ("start", "end")}:
            if not last:
                write({"op": "add", "at": timers.iso(min(end, now)), "fields": {
                    "client": timer["client"], "project": timer.get("project") or "", "note": "Pomodoro", "billable": True, **times}})
            elif not times:
                write({"op": "delete"})
            else:
                if last["op"] == "delete":  # deleted by a click that came before the others
                    write({"op": "undo", "op_id": f"{op_id(n + 1)}-back", "undoes": op_id(n)})
                write({"op": "edit", "fields": times})
            n += 1
    except timelog.TimelogError as exc:  # the user deleted the entry, or a client name the log refuses
        log.warning("eselsbruecke: the time log did not take pomodoro %s: %s", timer.get("id"), exc)
    if n:
        timer["logs"] = n
    timer.pop("entry", None)
    if times and n:
        timer["entry"] = entry


def settle(store, now: Optional[dt.datetime] = None) -> None:
    """End and log a timer whose plan ran out (timers.py says which). Nothing runs in the background, so everything that shows the timer
    or the time log calls this first; a timer file that cannot be read is the timer page's problem to show."""
    now = now or clock.now()
    try:
        timers.settle(store, now, lambda t: _log_work(store, t, "user", now, []))
    except Exception:
        log.warning("eselsbruecke: the finished timer could not be logged", exc_info=True)


def status(store, now: Optional[dt.datetime] = None) -> dict:
    now = now or clock.now()
    settle(store, now)
    out = timers.status(store, now)
    tip = with_tip(store, out["state"], out["timer"])
    if tip:
        out["tip"] = tip
    return out
