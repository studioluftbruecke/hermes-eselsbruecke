"""The time log: billable timers per client and project, only ever appended.

    timelog/<ISO year>-W<ISO week>.jsonl   one TimeOp per line, filed by the op's time:
        {"op_id", "op": start|stop|add|edit|delete|undo, "entry_id", "at", "by": user|agent,
         "source": chip|page|palette|agent|pomodoro|outbox, "fields"?: {client, project, note, start, end,
         billable}, "undoes"?}
    clients.json  {"clients": [{"name", "rate"?, "currency"?, "rates"?}]}   (a rate without a currency is in EUR)
        rates: [{"from": YYYY-MM-DD or null (always), "rate": number or null, "currency", "set"?: day it was saved}]
        in date order; `rate` and `currency` repeat the last one. Without `rates`, `rate` counts for every entry.

An entry is priced with the rate of the day it started: exact seconds times the rate, rounded once to a cent.

An entry is the fold of its ops in time order; an `undo` op reverts one named op (the agent's undo
defaults to its own newest op, a click to the newest op). An `op_id` already stored is acknowledged
and not written again, so an op replayed from the Desktop outbox lands once with its click time.

One timer runs at a time. A start stops the running entry with a `stop` op of its own (`caused_by` names the
start, and undoing the start undoes it), and of several stops the earliest counts. A click that arrives
late is placed where it would have been online: a late start ends the entry that ran then, and itself ends
where the next timer started.
Every write is one appended, fsynced line; a truncated last line is skipped and counted.
"""
from __future__ import annotations

import contextlib
import copy
import csv
import datetime as dt
import io
import logging
import math
import os
import re
import secrets
import threading
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any, Iterator, Optional

from . import clock
from .store import Store

DIR = "timelog"
CLIENTS = "clients.json"
OPS = ("start", "stop", "add", "edit", "delete", "undo")
OUTBOX_OPS = ("start", "stop", "add")
FIELDS = ("client", "project", "note", "start", "end", "billable")
LONG_RUNNING_H = 10
CLOCK_SKEW = dt.timedelta(minutes=2)  # between the computer's clock and the server's
MAX_ID = 64
MAX_RATE = 1e9
MAX_MINUTES = 365 * 24 * 60
log = logging.getLogger(__name__)


class TimelogError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _parse(value: Any) -> dt.datetime:
    try:
        when = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise TimelogError("invalid", f"not a time: {value!r} (use ISO, e.g. 2026-11-09T09:30)") from exc
    if when.tzinfo is None:
        when = when.replace(tzinfo=clock.now().tzinfo)
    return when


def _iso(when: dt.datetime) -> str:
    return when.isoformat(timespec="seconds")


_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


def _parse_date(value: Any) -> dt.date:
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise TimelogError("invalid", f"not a date: {value!r} (use YYYY-MM-DD)")
    try:
        return dt.date.fromisoformat(value.strip())
    except ValueError as exc:
        raise TimelogError("invalid", f"not a date: {value!r} (use YYYY-MM-DD)") from exc


def _parse_clock_or_iso(value: Any, day: Optional[dt.date], tz: Optional[dt.tzinfo]) -> dt.datetime:
    if day is not None and isinstance(value, str):
        m = _CLOCK_RE.match(value.strip())
        if m:
            h, mi, sec = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
            if not (0 <= h <= 23 and 0 <= mi <= 59 and 0 <= sec <= 59):
                raise TimelogError("invalid", f"not a time: {value!r} (use HH:MM, 00:00 to 23:59)")
            return dt.datetime(day.year, day.month, day.day, h, mi, sec, tzinfo=tz or clock.now().tzinfo)
    return _parse(value)


def _id(body: dict, key: str, known) -> Optional[str]:
    """An entry or op id from a request, or None when absent: text up to MAX_ID characters, or any id
    in `known` (0.2.0 stored the agent's ids as sent, numbers and longer text too, and its page or
    outbox may send such a number back)."""
    value = body.get(key)
    if value is None or value == "":
        return None
    if isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value) in known:
        return str(value)
    if not isinstance(value, str) or len(value) > MAX_ID:
        raise TimelogError("invalid", f"{key} must be an id (text up to {MAX_ID} characters)")
    return value


_ID_KEYS = ("entry_id", "op_id", "undoes", "caused_by")


def _text_ids(row: dict) -> dict:
    """The row with every scalar id as text: 0.2.0 stored the agent's ids as sent (`entry_id: 5`)."""
    fixed = {k: str(row[k]) for k in _ID_KEYS if isinstance(row.get(k), (int, float, bool))}
    also = row.get("also_undoes")
    if isinstance(also, list) and any(isinstance(v, (int, float, bool)) for v in also):
        fixed["also_undoes"] = [str(v) if isinstance(v, (int, float, bool)) else v for v in also]
    return {**row, **fixed} if fixed else row


def _hashable(*values: Any) -> bool:
    try:
        for v in values:
            hash(v)
    except TypeError:
        return False
    return True


def _usable_rate(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            and 0 <= value < MAX_RATE)


def _rate(value: Any) -> Optional[float]:
    """A rate from a request: a number (or numeric text) from 0 to under MAX_RATE, or None."""
    if value is None:
        return None
    try:
        rate = float(value) if not isinstance(value, (bool, list, dict)) else None
    except (TypeError, ValueError):
        rate = None
    if rate is None or not _usable_rate(rate):
        raise TimelogError("invalid", "a rate is an amount per hour from 0 to under 1,000,000,000, like 80 or 80.5")
    return rate


def _minutes(value: Any) -> float:
    try:
        minutes = float(value) if not isinstance(value, (bool, list, dict)) else math.nan
    except (TypeError, ValueError):
        minutes = math.nan
    if not (math.isfinite(minutes) and 0 < minutes <= MAX_MINUTES):
        raise TimelogError("invalid", f"minutes must be a number above 0 and at most {MAX_MINUTES} (a year)")
    return minutes


def week_file(when: dt.datetime) -> str:
    y, w, _ = when.isocalendar()
    return f"{y}-W{w:02d}.jsonl"


class _Log:
    """The time log of one data folder, folded and kept in memory between calls.

    Week files are only ever appended, so a file whose (inode, size, mtime_ns) is unchanged holds the
    rows read last time, and a file that grew holds them as its first rows. Each call stats the week
    files, reads only a file that changed (normally the current week), and refolds only the entries
    its new ops touch. Anything else (a file shrank, was replaced or removed) rebuilds from scratch.
    Each process (gateway, dashboard, plugin host) keeps its own log and sees the others' appends
    through the stat. Callers get snapshots and copies, never the cached dicts themselves."""

    def __init__(self) -> None:
        self.files: dict[str, tuple[tuple, int, int]] = {}  # name -> ((ino, size, mtime_ns), rows, bad)
        self.by_entry: dict[Any, list[tuple]] = {}  # entry_id -> its ops as (POSIX seconds, file, line, op)
        self.op_entry: dict[Any, Any] = {}  # op_id -> entry_id: dedupe across all history
        self.undone: set = set()
        self.entries: dict[str, dict] = {}
        self.starts: dict[str, float] = {}  # entry_id -> start in POSIX seconds
        self.bad_at = 0  # lines whose `at` is no time

    def sync(self, store: Store, only: Optional[set] = None) -> bool:
        """Read what changed on disk; False when the files are no longer an append of what this log
        holds (the caller rebuilds). `only` names the files a writer holding the store lock just
        appended to, so the other weeks need no stat."""
        base = store.path(DIR)
        stats = {}
        for name in (sorted(only) if only is not None else store.listdir(DIR)):
            if name.endswith(".jsonl"):
                try:
                    st = os.stat(base / name)
                except FileNotFoundError:
                    continue
                stats[name] = (st.st_ino, st.st_size, st.st_mtime_ns)  # before reading: a later append re-reads
        if (set(only) if only is not None else set(self.files)) - set(stats):
            return False
        touched: set = set()
        for name, sig in stats.items():
            old = self.files.get(name)
            if old and old[0] == sig:
                continue
            if old and (old[0][0] != sig[0] or sig[1] < old[0][1]):
                return False
            rows, bad = store.read_jsonl(DIR, name)
            seen = old[1] if old else 0
            if len(rows) < seen:
                return False
            touched |= self._add(name, rows, seen)
            self.files[name] = (sig, len(rows), bad)
        self._refold(touched)
        return True

    def _add(self, name: str, rows: list[dict], first: int) -> set:
        touched: set = set()
        for i in range(first, len(rows)):
            row = _text_ids(rows[i]) if isinstance(rows[i], dict) else rows[i]
            try:
                key = (_parse(row.get("at")).timestamp(), name, i, row)
            except TimelogError:
                self.bad_at += 1
                continue
            eid = row.get("entry_id")
            also = row.get("also_undoes")
            if not _hashable(eid, row.get("op_id"), row.get("undoes"), *(also if isinstance(also, list) else ())) \
                    or not isinstance(row.get("fields") or {}, dict):
                self.bad_at += 1  # stored by an older version without these checks: skipped and counted
                continue
            self.op_entry[row.get("op_id")] = eid
            self.by_entry.setdefault(eid, []).append(key)
            touched.add(eid)
            if row.get("op") == "undo":
                for victim in [row.get("undoes"), *(also if isinstance(also, list) else ())]:
                    self.undone.add(victim)
                    touched.add(self.op_entry.get(victim))
        return touched

    def _refold(self, touched: set) -> None:
        for eid in touched:
            keys = self.by_entry.get(eid)
            if not keys:
                continue
            keys.sort(key=_order_key)
            folded = fold([k[3] for k in keys], self.undone).get(eid)
            self.entries.pop(eid, None)
            self.starts.pop(eid, None)
            if folded:
                try:
                    self.starts[eid] = _parse(folded["start"]).timestamp()
                except TimelogError:  # a hand-edited start that is no time: the entry is left out
                    continue
                self.entries[eid] = folded

    def ops(self) -> list[dict]:
        """Every op in time order (an undo picks its target from them)."""
        return [k[3] for k in sorted((k for keys in self.by_entry.values() for k in keys), key=_order_key)]


def _order_key(key: tuple) -> tuple:
    return key[:3]


_LOGS: dict[str, _Log] = {}
_LOGS_GUARD = threading.RLock()


@contextlib.contextmanager
def _live(store: Store) -> Iterator[_Log]:
    """This folder's log brought up to date, held for the block (writes hold it across the append).
    `at` carries the writer's UTC offset (a Desktop click the Mac's, the agent Hermes' zone), so ops
    are ordered by the instant, not the string; ops of the same instant keep file order (file name,
    then line). A line that is no JSON object or whose `at` is no time counts as skipped."""
    with _LOGS_GUARD:
        yield _synced(store)


def _synced(store: Store) -> _Log:
    key = str(store.path(DIR))
    log = _LOGS.get(key) or _Log()
    if not log.sync(store):
        log = _Log()
        log.sync(store)
    _LOGS[key] = log
    return log


def _snapshot(store: Store) -> tuple[dict, dict, int]:
    """Entries, their starts and the skipped-line count, copied for one read (folded dicts are
    replaced on refold, never changed in place, so a shallow copy is a consistent snapshot)."""
    with _live(store) as log:
        return dict(log.entries), dict(log.starts), log.bad_at + sum(f[2] for f in log.files.values())


def stored_op(store: Store, op_id: str) -> Optional[dict]:
    """The op with this id, undone or not, or None."""
    with _live(store) as log:
        if op_id not in log.op_entry:
            return None
        return next((dict(o) for *_key, o in log.by_entry.get(log.op_entry[op_id], ()) if o.get("op_id") == op_id), None)


def _undone(ops: list[dict]) -> set:
    """Op ids an undo reverted: the named op plus the ops it caused (a start's auto-stops)."""
    out: set = set()
    for o in ops:
        if o.get("op") == "undo":
            out.add(o.get("undoes"))
            also = o.get("also_undoes")
            out.update(also if isinstance(also, list) else ())
    return out


def fold(ops: list[dict], undone: Optional[set] = None) -> dict[str, dict]:
    """Entries from ops in time order; `undone` names reverted op_ids (default: the undos in `ops`)."""
    undone = _undone(ops) if undone is None else undone
    entries: dict[str, dict] = {}
    stopped: set = set()  # entries whose end is a stop's: of several stops the earliest end counts
    for o in ops:
        if o.get("op_id") in undone or o.get("op") == "undo":
            continue
        eid, kind, f = o.get("entry_id"), o.get("op"), o.get("fields") or {}
        if kind in ("start", "add", "edit") and (kind != "edit" or "end" in f):
            stopped.discard(eid)
        if kind in ("start", "add"):
            entries[eid] = {"id": eid, "client": f.get("client") or "", "project": f.get("project") or "",
                            "note": f.get("note") or "", "start": f.get("start") or o.get("at"),
                            "end": f.get("end") if kind == "add" else None, "billable": f.get("billable", True),
                            "by": o.get("by"), "source": o.get("source"), "deleted": False}
        elif eid in entries:
            e = entries[eid]
            if kind == "stop":
                end = f.get("end") or o.get("at")
                if not e["end"] or (eid in stopped and _earlier(end, e["end"])):
                    e["end"] = end
                    stopped.add(eid)
            elif kind == "edit":
                for k in FIELDS:
                    if k in f:
                        e[k] = f[k]
            elif kind == "delete":
                e["deleted"] = True
    return entries


def _earlier(a: Any, b: Any) -> bool:
    try:
        return _parse(a) < _parse(b)
    except TimelogError:
        return False


def _runs(e: Optional[dict]) -> bool:
    return bool(e and not e["end"] and not e["deleted"])


def _names(entries: list[dict]) -> str:
    return ", ".join(sorted({e.get("client") or e["id"] for e in entries}))


def _life(log: _Log, eid: str, undone: Optional[set] = None) -> tuple[bool, dt.datetime, Optional[dict]]:
    """Whether the entry ever ran as a timer, when it last began to run, and the op that ended it."""
    undone = log.undone if undone is None else undone
    timer, opened, ended = False, dt.datetime.min.replace(tzinfo=dt.timezone.utc), None
    for *_key, o in log.by_entry.get(eid, ()):
        kind, f = o.get("op"), o.get("fields") or {}
        if o.get("op_id") in undone or kind not in ("start", "add", "stop", "edit"):
            continue
        if kind == "start" or (kind == "edit" and "end" in f and not f["end"]):
            timer, opened, ended = True, _parse(o["at"]), None
        elif kind == "add" or (kind == "edit" and "end" in f) or (kind == "stop" and ended is None):
            ended = o
    return timer, opened, ended


def _ran_past(log: _Log, e: dict, moment: float, undone: Optional[set] = None) -> bool:
    """Whether the entry is a timer that ran at `moment` and nothing but a stop has ended it since. An end that
    somebody typed is theirs and stays."""
    if e["deleted"] or _seconds(e["start"]) > moment or (e["end"] and _seconds(e["end"]) <= moment):
        return False
    timer, _opened, ended = _life(log, e["id"], undone)
    return timer and (ended is None or ended.get("op") == "stop")


def _seconds(when: str) -> float:
    return _parse(when).timestamp()


def _stop_at(log: _Log, e: dict, at: dt.datetime, undone: Optional[set] = None) -> dict:
    """`at` and `fields` of a stop: never before the entry's start, and never sorted before what it ends."""
    end = max(at, _parse(e["start"]))
    return {"at": _iso(max(at, _life(log, e["id"], undone)[1])), "fields": {"end": _iso(end)}}


_AFTER_ALL = (math.inf,)  # sorts behind the ops of the same second


def _next_timer(log: _Log, entries: dict, undone: set, now: dt.datetime, moment: float,
                key: tuple = _AFTER_ALL) -> Optional[tuple[dict, dict]]:
    """The first timer in `entries` that started after `moment`, and the op that started it. `key` orders two
    starts of the same second; an entry somebody dated into the future is no start yet."""
    found = None
    for eid, e in entries.items():
        if e["deleted"] or not moment <= _seconds(e["start"]) <= (now + CLOCK_SKEW).timestamp():
            continue
        for *op_key, o in log.by_entry.get(eid, ()):
            if o.get("op") == "start" and o.get("op_id") not in undone:
                order = (_seconds(e["start"]), tuple(op_key))
                if order > (moment, key) and (found is None or order < found[0]):
                    found = (order, e, o)
    return found and found[1:]


def _started(log: _Log, eid: str, undone: set) -> tuple:
    return next((tuple(key) for *key, o in log.by_entry.get(eid, ()) if o.get("op") == "start" and o.get("op_id") not in undone), ())


def _undo_plan(log: _Log, victim: dict, caused: list[dict], now: dt.datetime) -> tuple[list[dict], list[dict], list[tuple]]:
    """What undoing `victim` does to the other timers, so that no minute gets two of them: which of the stops it
    caused are undone with it, the entries that stay stopped, and the entries that now end where the next timer
    started, as (entry, that timer, its start op). Refused when the undo would start a second timer or bring back
    an entry over a time that another timer has."""
    eid, undone = victim.get("entry_id"), log.undone | {victim["op_id"]}
    entries = dict(log.entries)

    def without(entry_id: str, *op_id: str) -> Optional[dict]:
        return fold([k[3] for k in log.by_entry.get(entry_id, ())], undone.union(op_id)).get(entry_id)

    def until_next(e: Optional[dict], *op_id: str) -> Optional[tuple]:
        if not e:
            return None
        gone = undone.union(op_id)
        nxt = _next_timer(log, entries, gone, now, _seconds(e["start"]), _started(log, e["id"], gone))
        return (e, *nxt) if nxt and _ran_past(log, e, _seconds(nxt[0]["start"]), gone) else None

    def covering(e: Optional[dict], current: Optional[dict]) -> list[dict]:
        """Timers that ran at the moment `e` started, unless it shares time with one already (older versions)."""
        if not e or e["deleted"] or (current and not current["deleted"] and current["end"] != current["start"]
                                     and current["start"] == e["start"]):
            return []
        return [z for z in entries.values() if z["id"] != e["id"] and _ran_past(log, z, _seconds(e["start"]))]

    before, again = entries.pop(eid, None), without(eid)
    if again:
        entries[eid] = again
    running = [e for e in entries.values() if _runs(e) and e["id"] != eid]
    if _runs(again) and not _runs(before) and running:
        raise TimelogError("running", f"{_names(running)} is running now, and this undo would start a second timer. "
                                      "Stop it first, then undo.")
    over = covering(again, before) if again and _life(log, eid, undone)[0] else []
    if over:
        raise TimelogError("running", f"{_names(over)} ran at {_parse(again['start']):%H:%M}, and this undo would count that "
                                      "time twice. Change one of the two entries first, then undo.")
    cut = [c for c in [until_next(again)] if c]
    kept, left = [], []
    for o in sorted(caused, key=lambda o: log.starts.get(o.get("entry_id"), 0), reverse=True):
        current, again = log.entries.get(o.get("entry_id")), without(o.get("entry_id"), o["op_id"])
        nxt = until_next(again, o["op_id"])
        if covering(again, current) or (nxt and current and current["end"]
                                        and _seconds(current["end"]) > _seconds(nxt[1]["start"])):
            left.append(again)  # its time belongs to another timer by now, or two ran at once in an older version
            continue
        kept.append(o)
        if nxt:
            cut.append(nxt)
        elif again:
            entries[again["id"]] = again
    return kept, left, cut


def _worked(e: dict, now: dt.datetime) -> dt.timedelta:
    end = _parse(e["end"]) if e.get("end") else now
    return max(dt.timedelta(0), end - _parse(e["start"]))


def _hours(worked: dt.timedelta) -> float:
    return round(worked.total_seconds() / 3600, 4)


def _append(store: Store, op: dict) -> dict:
    store.append_jsonl((DIR, week_file(_parse(op["at"]))), op)
    return op


def _validate_fields(fields: dict, partial: bool) -> dict:
    if not isinstance(fields, dict):
        raise TimelogError("invalid", "fields must be an object")
    out = {}
    for k, v in fields.items():
        if k not in FIELDS:
            raise TimelogError("invalid", f"unknown field {k!r} (fields: {', '.join(FIELDS)})")
        if k in ("start", "end"):
            out[k] = _iso(_parse(v)) if v else None
        elif k == "billable":
            out[k] = bool(v)
        else:
            out[k] = " ".join(str(v or "").split())[:200]
    if (not partial or "client" in out) and not out.get("client"):
        raise TimelogError("invalid", "a time-log entry needs a client (a name; use 'internal' for your own work)")
    if out.get("start") and out.get("end") and _parse(out["end"]) < _parse(out["start"]):
        raise TimelogError("invalid", "end lies before start")
    return out


def _dated_back(entries: dict, other: dict, begin: dt.datetime, now: dt.datetime) -> str:
    """Why a start at `begin` is refused, since `other` began after it, and what to do without billing time twice."""
    def shown(value: Any) -> str:
        t = _parse(value).astimezone(now.tzinfo)
        return f"{t:%H:%M}" if t.date() == now.date() else f"{t:%Y-%m-%d %H:%M}"
    until = _parse(other["start"])
    took = f"from {shown(other['start'])} to {shown(other['end'])}" if other["end"] else f"since {shown(other['start'])}"
    gap = f"{shown(_iso(begin))} to {shown(other['start'])}"
    has = sorted({e.get("client") or "an entry without a client" for e in entries.values() if not e["deleted"]
                  and _parse(e["start"]) < until and (not e["end"] or _parse(e["end"]) > begin)})
    return (f"Nothing was started: {other.get('client') or 'another timer'} has the time {took}. Start the timer now. "
            + (f"{', '.join(has)} already has time between {gap}: ask the user who gets it and change that entry first, "
               "or it is billed twice." if has else f"Then add {gap} as an entry of its own."))


def apply_op(store: Store, body: dict, by: str, source: str = "page", now: Optional[dt.datetime] = None) -> dict:
    """One op from a click, the agent or the outbox. Returns {"applied", "duplicate"?, "op", "entry"}."""
    now = now or clock.now()
    kind = body.get("op")
    if kind not in OPS:
        raise TimelogError("invalid", f"op must be one of {', '.join(OPS)}")
    op_id = str(body.get("op_id") or ("s-" + secrets.token_hex(6)))[:MAX_ID]
    at = _parse(body["at"]) if body.get("at") else now
    if at > now + CLOCK_SKEW:
        raise TimelogError("invalid", "at lies in the future")
    with store.lock(), _live(store) as log:
        entry_id = _id(body, "entry_id", log.by_entry)
        undoes = _id(body, "undoes", log.op_entry)
        if op_id in log.op_entry:
            return {"applied": False, "duplicate": True, "op_id": op_id}
        entries = log.entries
        op: dict = {"op_id": op_id, "op": kind, "at": _iso(at), "by": by, "source": source}
        extra: list[dict] = []  # ops this op causes (a start's auto-stops)
        caused: list[dict] = []  # for an undo: the ops its target caused, reverted with it
        left: list[dict] = []  # for an undo: entries its target stopped that stay stopped
        cut: list[tuple] = []  # for an undo: entries that get time back, up to the next timer
        if kind == "start":
            if entry_id is not None and entry_id in log.by_entry:  # a start makes a new entry, never replaces one
                raise TimelogError("entry_exists", f"entry {entry_id!r} exists already; a start makes a new entry "
                                                   "(change an entry with edit)")
            fields = _validate_fields({**(body.get("fields") or {}), "start": (body.get("fields") or {}).get("start") or _iso(at)}, False)
            begin = _parse(fields["start"])  # `at`, unless the start is dated back
            if begin > now + CLOCK_SKEW:
                raise TimelogError("invalid", "a timer cannot start in the future")
            following = _next_timer(log, entries, log.undone, now, begin.timestamp())
            if now - begin <= CLOCK_SKEW:  # a click of this moment: what it meets was started by a clock that is ahead
                while following and following[0]["end"] and _parse(following[0]["end"]) <= now + CLOCK_SKEW:
                    begin = max(begin, _parse(following[0]["end"]))
                    following = _next_timer(log, entries, log.undone, now, begin.timestamp())
                following, fields["start"] = None, _iso(begin)
            if following and now - at <= CLOCK_SKEW and begin < at.replace(microsecond=0):
                # dated back, not a late click: whoever asks now wants a timer that runs
                raise TimelogError("overlaps", _dated_back(entries, following[0], begin, now))
            op["entry_id"] = entry_id or "e" + secrets.token_hex(5)
            op["fields"] = fields
            for e in entries.values():  # starting a timer stops the one that ran then
                if (_runs(e) and not following) or _ran_past(log, e, begin.timestamp()):
                    extra.append({"op_id": f"{op_id}:stop-{e['id']}", "op": "stop", "entry_id": e["id"], "by": by,
                                  "source": source, "caused_by": op_id, **_stop_at(log, e, begin)})
            if following:  # the click arrives late
                then = _parse(following[0]["start"])
                extra.append({"op_id": f"{op_id}:stop-{op['entry_id']}", "op": "stop", "entry_id": op["entry_id"],
                              "at": _iso(max(then, at + dt.timedelta(seconds=1))),  # sorts behind this start
                              "by": by, "source": source, "caused_by": following[1].get("op_id"), "fields": {"end": _iso(then)}})
        elif kind == "stop":
            eid = entry_id or next((e["id"] for e in entries.values() if _runs(e)), None)
            if not eid or eid not in entries or entries[eid]["deleted"]:
                raise TimelogError("not_running", "no time-log timer is running")
            e = entries[eid]
            if e["end"] and not _ran_past(log, e, at.timestamp()):
                raise TimelogError("not_running", f"that entry already ended at {_parse(e['end']):%H:%M}")
            op["entry_id"] = eid
            op.update(_stop_at(log, e, at))
        elif kind == "add":
            if not isinstance(body.get("fields") or {}, dict):
                raise TimelogError("invalid", "fields must be an object")
            f = dict(body.get("fields") or {})
            has_date = "date" in f and f["date"] is not None
            date_val = f.pop("date", None)
            day = _parse_date(date_val) if has_date else None
            has_minutes = "minutes" in f and f["minutes"] is not None
            minutes = f.pop("minutes", None)
            tz = at.tzinfo or clock.now().tzinfo
            has_start, has_end = bool(f.get("start")), bool(f.get("end"))
            if has_minutes:
                if has_start and has_end:
                    raise TimelogError("invalid", "send either start and end, or minutes")
                mins = _minutes(minutes)
                try:
                    if has_start:
                        start = _parse_clock_or_iso(f["start"], day, tz)
                        end = start + dt.timedelta(minutes=mins)
                    elif has_end:
                        end = _parse_clock_or_iso(f["end"], day, tz)
                        start = end - dt.timedelta(minutes=mins)
                    elif day is not None:
                        cand = at - dt.timedelta(minutes=mins) if day == at.date() else None
                        if cand is not None and cand.date() == day:
                            start, end = cand, at
                        else:
                            start = dt.datetime(day.year, day.month, day.day, 9, 0, tzinfo=tz)
                            end = start + dt.timedelta(minutes=mins)
                    else:
                        end = at
                        start = end - dt.timedelta(minutes=mins)
                except OverflowError as exc:
                    raise TimelogError("invalid", "that time would fall out of range") from exc
                f = {**f, "start": _iso(start), "end": _iso(end)}
            elif day is not None:
                if has_start:
                    f["start"] = _iso(_parse_clock_or_iso(f["start"], day, tz))
                if has_end:
                    f["end"] = _iso(_parse_clock_or_iso(f["end"], day, tz))
            fields = _validate_fields(f, False)
            if not fields.get("start") or not fields.get("end"):
                raise TimelogError("invalid", "add needs start and end (or minutes)")
            named = source == "pomodoro" and entry_id is not None and entry_id not in log.by_entry
            op["entry_id"] = entry_id if named else "e" + secrets.token_hex(5)
            op["fields"] = fields
        elif kind in ("edit", "delete"):
            eid = entry_id
            if eid not in entries or entries[eid]["deleted"]:
                raise TimelogError("unknown_entry", f"no entry {eid!r}")
            op["entry_id"] = eid
            if kind == "edit":
                if not isinstance(body.get("fields") or {}, dict):
                    raise TimelogError("invalid", "fields must be an object")
                raw = dict(body.get("fields") or {})
                has_date = "date" in raw and raw["date"] is not None
                date_val = raw.pop("date", None)
                day = _parse_date(date_val) if has_date else None
                has_minutes = "minutes" in raw and raw["minutes"] is not None
                minutes = raw.pop("minutes", None)
                existing = entries[eid]
                cur_start = _parse(existing["start"])
                cur_end = _parse(existing["end"]) if existing.get("end") else None
                tz = cur_start.tzinfo or at.tzinfo or clock.now().tzinfo
                has_start, has_end = bool(raw.get("start")), bool(raw.get("end"))
                clearing_end = "end" in raw and not raw["end"]
                if has_minutes:
                    if has_start and has_end:
                        raise TimelogError("invalid", "send either start and end, or minutes")
                    if clearing_end:
                        raise TimelogError("invalid", "cannot set minutes while clearing end")
                    mins = _minutes(minutes)
                if has_start:
                    new_start = _parse_clock_or_iso(raw["start"], day or cur_start.date(), tz)
                    raw["start"] = _iso(new_start)
                elif day is not None:
                    new_start = cur_start.replace(year=day.year, month=day.month, day=day.day)
                    raw["start"] = _iso(new_start)
                else:
                    new_start = cur_start
                if has_end:
                    end_day = day or (cur_end.date() if cur_end else cur_start.date())
                    new_end = _parse_clock_or_iso(raw["end"], end_day, tz)
                    raw["end"] = _iso(new_end)
                    if has_minutes:
                        try:
                            raw["start"] = _iso(new_end - dt.timedelta(minutes=mins))
                        except OverflowError as exc:
                            raise TimelogError("invalid", "that start would fall before year 1") from exc
                elif has_minutes:
                    try:
                        raw["end"] = _iso(new_start + dt.timedelta(minutes=mins))
                    except OverflowError as exc:
                        raise TimelogError("invalid", "that end would fall out of range") from exc
                elif day is not None and not clearing_end and cur_end is not None:
                    raw["end"] = _iso(new_start + (cur_end - cur_start))
                fields = _validate_fields(raw, True)
                if not fields:
                    raise TimelogError("invalid", "edit needs fields")
                merged = {**existing, **fields}
                if merged.get("end") and _parse(merged["end"]) < _parse(merged["start"]):
                    raise TimelogError("invalid", "end lies before start")
                others = [e for e in entries.values() if _runs(e) and e["id"] != eid]
                if not merged.get("end") and others:  # clearing end reopens the entry: one timer at a time
                    raise TimelogError("running", f"{_names(others)} is running now; stop it before reopening this entry "
                                                  "(only one timer runs at a time)")
                nxt = None if merged.get("end") else _next_timer(log, entries, log.undone, now, _seconds(merged["start"]),
                                                                 _started(log, eid, log.undone))
                if nxt:
                    raise TimelogError("running", f"{_names([nxt[0]])} started at {_parse(nxt[0]['start']):%H:%M}, so this entry cannot "
                                                  "run on. Give it an end instead.")
                op["fields"] = fields
        elif kind == "undo":
            target = undoes
            undone, ops = log.undone, log.ops()
            # an op another op caused (a start's auto-stop) is undone with its cause, never alone
            candidates = [o for o in ops if o.get("op") != "undo" and o.get("op_id") not in undone
                          and not o.get("caused_by")]
            if by == "agent" and not target:
                candidates = [o for o in candidates if o.get("by") == "agent"]
            if target:
                candidates = [o for o in candidates if o.get("op_id") == target]
            if not candidates:
                raise TimelogError("nothing_to_undo", "nothing to undo" + (" from the agent" if by == "agent" else ""))
            victim = candidates[-1]
            op["undoes"] = victim["op_id"]
            op["entry_id"] = victim.get("entry_id")
            op["reverted"] = copy.deepcopy({k: victim.get(k) for k in ("op", "fields", "at", "by")})
            caused, left, cut = _undo_plan(log, victim, [o for o in ops if o.get("caused_by") == victim["op_id"]
                                                         and o.get("op_id") not in undone], now)
            gone = undone | {victim["op_id"], *(o["op_id"] for o in caused)}
            for e, nxt, start in cut:
                extra.append({"op_id": f"{op_id}:stop-{e['id']}", "op": "stop", "entry_id": e["id"], "by": by, "source": source,
                              "caused_by": start.get("op_id"), **_stop_at(log, e, _parse(nxt["start"]), gone)})
            if caused:
                op["also_undoes"] = [o["op_id"] for o in caused]
        for e in extra:
            _append(store, e)
        _append(store, op)
        if not log.sync(store, only={week_file(_parse(o["at"])) for o in (*extra, op)}):
            log = _synced(store)
        after = log.entries
    entry = after.get(op.get("entry_id"))
    out = {"applied": True, "op": op, "entry": dict(entry) if entry else None}
    restarted = [after[o["entry_id"]] for o in caused if _runs(after.get(o.get("entry_id")))]
    if restarted or left or cut:  # the entry a start had stopped runs again
        out["restarted"] = [dict(e) for e in restarted]
    notes = [f"{_names([e])} now ends at {_parse(nxt['start']):%H:%M}, when {_names([nxt])} started" for e, nxt, _start in cut]
    if left:
        notes.append(f"{_names(left)} stays stopped, because another timer has the time after it")
    if notes:
        out["note"] = "; ".join(notes) + " (only one timer runs at a time)"
    return out


def _row(e: dict, now: dt.datetime) -> dict:
    """A copy of a folded entry with its hours and running flags."""
    row = dict(e)
    row["hours"] = _hours(_worked(e, now))
    row["running"] = not e["end"]
    row["long_running"] = row["running"] and row["hours"] >= LONG_RUNNING_H
    return row


def entries(store: Store, now: Optional[dt.datetime] = None, include_deleted: bool = False) -> list[dict]:
    now = now or clock.now()
    folded, starts, _bad = _snapshot(store)
    ids = sorted((eid for eid, e in folded.items() if include_deleted or not e["deleted"]), key=starts.__getitem__)
    return [_row(folded[eid], now) for eid in ids]


def week_range(day: dt.date, week_starts: str = "monday") -> tuple[dt.date, dt.date]:
    offset = day.weekday() if week_starts != "sunday" else (day.weekday() + 1) % 7
    first = day - dt.timedelta(days=offset)
    return first, first + dt.timedelta(days=7)


RATE_IGNORED = "the stored rate is not a usable amount and is ignored; set the rate again"


def _rates(row: dict) -> list[dict]:
    """The client's rates in date order; the first has no `from` when it counts for every earlier entry."""
    if row.get("rates"):
        return row["rates"]
    return [] if row.get("rate") is None else [{"from": None, "rate": row["rate"], "currency": row.get("currency") or "EUR"}]


def _usable_rates(rates: Any) -> bool:
    try:
        days = [r["from"] and dt.date.fromisoformat(r["from"]).isoformat() for r in rates]
        return (isinstance(rates, list) and days == [r["from"] for r in rates]
                and all(days[1:]) and [d or "" for d in days] == sorted({d or "" for d in days})
                and all((r["rate"] is None or _usable_rate(r["rate"])) and isinstance(r["currency"], str) for r in rates))
    except (TypeError, KeyError, ValueError):
        return False


def _rate_on(rates: list[dict], day: dt.date) -> tuple[Optional[float], Optional[str]]:
    at = next((r for r in reversed(rates) if (r["from"] or "") <= day.isoformat()), None)
    return (at["rate"], at["currency"]) if at and at["rate"] is not None else (None, None)


def clients(store: Store) -> list[dict]:
    """The clients as shown: `rates` only when the rate changed or starts on a day."""
    out = []
    for c in _clients(store):
        rates = [{k: r[k] for k in ("from", "rate", "currency")} for r in _rates(c)]
        shown = {"rates": rates} if len(rates) > 1 or (rates and rates[0]["from"]) else {}
        out.append({**{k: v for k, v in c.items() if k != "rates"}, **shown})
    return out


def _clients(store: Store) -> list[dict]:
    """The clients as stored; a stored rate that is no usable amount (written before rates were checked) is
    left out and the row carries a note, so the week view and the export still answer."""
    rows = (store.read_json(CLIENTS) or {}).get("clients") or []
    out = []
    for c in rows if isinstance(rows, list) else []:
        if not isinstance(c, dict) or not isinstance(c.get("name"), str):
            continue
        if (c.get("rate") is not None and not _usable_rate(c["rate"])) or ("rates" in c and not _usable_rates(c["rates"])):
            c = {k: v for k, v in c.items() if k not in ("rate", "currency", "rates")}
            c["note"] = RATE_IGNORED
        out.append(c)
    return out


def _day(start: Any) -> Optional[str]:
    try:
        return dt.date.fromisoformat(start).isoformat() if start else None
    except (TypeError, ValueError):
        raise TimelogError("invalid", f"{start!r} is not a date like 2026-11-09") from None


def _write_rates(store: Store, known: list[dict], name: str, rates: list[dict]) -> None:
    last = rates[-1] if rates and rates[-1]["rate"] is not None else None
    rows = [{k: v for k, v in c.items() if k != "note"} for c in known if c["name"] != name]
    rows.append({"name": name, **({"rate": last["rate"], "currency": last["currency"]} if last else {}),
                 **({"rates": rates} if rates else {})})
    store.write_json(CLIENTS, {"clients": sorted(rows, key=lambda c: c["name"].lower())})


def set_client(store: Store, name: str, rate: Optional[float], currency: str = "EUR",
               start: Optional[str] = None) -> dict:
    """Save the client's rate (None: no rate) from the day `start` on, by default today. It replaces a rate that
    starts on the same day and touches no other. Without `start`, a client's first rate counts for every entry,
    and as long as it is the only one, saving again on the same day corrects it. Returns the rate as stored."""
    name = " ".join(str(name or "").split())[:200]
    if not name:
        raise TimelogError("invalid", "a client needs a name")
    currency = str(currency or "EUR").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise TimelogError("invalid", "a currency is three letters, like EUR or USD")
    rate = _rate(rate)
    today = clock.today().isoformat()
    start = _day(start)
    with store.lock():
        known = _clients(store)
        rates = _rates(next((c for c in known if c["name"] == name), {}))
        first = not rates or (len(rates) == 1 and rates[0]["from"] is None and rates[0].get("set") == today)
        if not start and not first:
            start = today
        saved = {"from": start, "rate": rate, "currency": currency}
        rates = [r for r in rates if r["from"] != start]
        if start or rate is not None:
            rates.append({**saved, "set": today})
        _write_rates(store, known, name, sorted(rates, key=lambda r: r["from"] or ""))
    return {"name": name, **saved}


def remove_rate(store: Store, name: str, start: Optional[str]) -> dict:
    """Take the client's rate that starts on the day `start` (None: the one without a day) out again; the rate
    before it then counts on. Returns the removed rate."""
    name, start = " ".join(str(name or "").split())[:200], _day(start)
    with store.lock():
        known = _clients(store)
        rates = _rates(next((c for c in known if c["name"] == name), {}))
        gone = next((r for r in rates if r["from"] == start), None)
        if not gone:
            raise TimelogError("invalid", f"{name} has no rate from {start}" if start else f"{name} has no rate without a day")
        _write_rates(store, known, name, [r for r in rates if r is not gone])
    return {"name": name, **{k: gone[k] for k in ("from", "rate", "currency")}}


def _exact_hours(worked: dt.timedelta) -> Decimal:
    return Decimal(worked // dt.timedelta(microseconds=1)) / 3_600_000_000


def _price(e: dict, worked: dt.timedelta, rates: list[dict]) -> dict:
    """The entry's rate and currency on the day it started, its amount, and its hours for the CSV."""
    rate, currency = _rate_on(rates, _parse(e["start"]).date())
    with localcontext() as ctx:
        ctx.prec = 40  # a Decimal context belongs to one thread; set it per call
        hours = _exact_hours(worked)
        amount = (None if rate is None else Decimal("0.00") if not e["billable"] else
                  (hours * Decimal(str(rate))).quantize(Decimal("0.01"), ROUND_HALF_UP))
        whole, digits = str(hours.quantize(Decimal("0.000001"), ROUND_HALF_UP)).split(".")
    return {"rate": rate, "currency": currency, "amount": amount, "hours_exact": f"{whole}.{digits.rstrip('0').ljust(2, '0')}"}


def week(store: Store, day: Optional[dt.date] = None, week_starts: str = "monday",
         now: Optional[dt.datetime] = None) -> dict:
    now = now or clock.now()
    day = day or now.date()
    first, last = week_range(day, week_starts)
    rates = {c["name"]: _rates(c) for c in _clients(store)}
    folded, starts, bad = _snapshot(store)
    lo, hi = (dt.datetime.combine(d, dt.time(), tzinfo=now.tzinfo).timestamp() for d in (first, last))  # local midnights
    ids = sorted((eid for eid, e in folded.items() if not e["deleted"] and lo <= starts[eid] < hi), key=starts.__getitem__)
    rows = [_row(folded[eid], now) for eid in ids]
    running = min((e for e in folded.values() if not e["end"] and not e["deleted"]),
                  key=lambda e: starts[e["id"]], default=None)
    totals: dict[tuple, list] = {}  # the total adds the rounded lines, so it equals the sum of the CSV
    for e in rows:
        worked = _worked(e, now)
        e.update(_price(e, worked, rates.get(e["client"], [])))
        totals.setdefault((e["client"], e["project"], e["currency"]), []).append((worked, e))
    nothing, out_totals = dt.timedelta(0), []
    for (client, project, currency), lines in totals.items():
        used = sorted({e["rate"] for _worked_time, e in lines if e["rate"] is not None})
        out_totals.append({
            "client": client, "project": project, "hours": _hours(sum((w for w, _e in lines), nothing)),
            "billable_hours": _hours(sum((w for w, e in lines if e["billable"]), nothing)),
            "rate": used[0] if len(used) == 1 else None, **({"rates": used} if len(used) > 1 else {}),
            "amount": str(sum(e["amount"] for _worked_time, e in lines)) if currency else None, "currency": currency})
    for e in rows:
        e["amount"] = None if e["amount"] is None else str(e["amount"])
    return {"from": first.isoformat(), "to": (last - dt.timedelta(days=1)).isoformat(), "week_starts": week_starts,
            "entries": rows, "totals": sorted(out_totals, key=lambda t: (t["client"].lower(), t["project"].lower())),
            "hours": _hours(sum((_worked(e, now) for e in rows), nothing)),
            "running": _row(running, now) if running else None,
            "skipped_lines": bad}


CSV_HEADER = ["date", "start", "end", "hours", "client", "project", "note", "billable", "rate", "amount",
              "currency"]


def _cell(text: Any) -> str:
    """A text cell a spreadsheet will not run as a formula (a leading = + - @ tab or CR gets a ')."""
    text = str(text or "")
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def to_csv(view: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_HEADER)
    for e in view["entries"]:
        start = _parse(e["start"])
        end = _parse(e["end"]) if e.get("end") else None
        w.writerow([start.date().isoformat(), start.strftime("%H:%M"), end.strftime("%H:%M") if end else "running",
                    e["hours_exact"], _cell(e["client"]), _cell(e["project"]), _cell(e["note"]), "yes" if e["billable"] else "no",
                    "" if e["rate"] is None else e["rate"], e["amount"] if e["billable"] and e["amount"] else "",
                    e["currency"] or ""])
    return buf.getvalue()


def replay(store: Store, ops: list[dict], now: Optional[dt.datetime] = None) -> list[dict]:
    """The outbox: start, stop and add ops with client op_id and at, in order. Each answers
    applied, duplicate or an error; an error does not stop the rest."""
    results = []
    for body in ops if isinstance(ops, list) else []:
        if not isinstance(body, dict) or body.get("op") not in OUTBOX_OPS or not body.get("op_id") or not body.get("at"):
            results.append({"op_id": isinstance(body, dict) and body.get("op_id"), "error": "invalid",
                            "message": "outbox ops need op (start, stop, add), op_id and at"})
            continue
        try:
            out = apply_op(store, body, "user", source="outbox", now=now)
            results.append({"op_id": body["op_id"], "applied": out["applied"], "duplicate": out.get("duplicate", False)})
        except TimelogError as exc:
            results.append({"op_id": body["op_id"], "error": exc.code, "message": str(exc)})
        except Exception as exc:  # one op the checks above missed is refused alone; the rest still replay
            log.warning("time-log outbox op %r refused: %s", body.get("op_id"), type(exc).__name__)
            results.append({"op_id": body["op_id"], "error": "invalid",
                            "message": f"this op could not be applied ({type(exc).__name__})"})
    return results
