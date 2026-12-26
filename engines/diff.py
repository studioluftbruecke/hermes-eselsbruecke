"""The line and word diff, run as a script in a short-lived child process (engines/text.py `diff`): stdin
holds {"left", "right", "context"}, stdout the answer or {"too_large": true}. Stdlib only.

difflib's exact match takes minutes for a few KB when most lines or words repeat, as in JSON. So the exact
match gets EXACT_S of CPU time for the whole job; after that difflib matches by the rarer lines or words, which
is fast and still a correct diff, only sometimes a longer one. After TOTAL_S a changed line is shown whole,
without its words, and a line match that is not done by then is given up.
"""
from __future__ import annotations

import difflib
import json
import re
import signal
import sys
import time

EXACT_S = 1.5
TOTAL_S = 6.0


class OutOfTime(Exception):
    pass


def _stop(*_args):
    raise OutOfTime


def _opcodes(a: list, b: list, exact: bool, until: float):
    """difflib's opcodes, or None when this process has used `until` seconds of CPU before they are done."""
    left = until - time.process_time()
    if left <= 0:
        return None
    signal.signal(signal.SIGPROF, _stop)
    signal.setitimer(signal.ITIMER_PROF, left)
    try:
        return difflib.SequenceMatcher(a=a, b=b, autojunk=not exact).get_opcodes()
    except OutOfTime:
        return None
    finally:
        signal.setitimer(signal.ITIMER_PROF, 0)


def match(a: list, b: list):
    """The opcodes that turn `a` into `b`; None when there was no time for them."""
    start = 0
    while start < min(len(a), len(b)) and a[start] == b[start]:
        start += 1
    end = 0
    while end < min(len(a), len(b)) - start and a[len(a) - 1 - end] == b[len(b) - 1 - end]:
        end += 1
    core_a, core_b = a[start:len(a) - end], b[start:len(b) - end]
    ops = _opcodes(core_a, core_b, True, EXACT_S)
    if ops is None:
        ops = _opcodes(core_a, core_b, False, TOTAL_S)
    if ops is None:
        return None
    ops = [(op, i1 + start, i2 + start, j1 + start, j2 + start) for op, i1, i2, j1, j2 in ops]
    if start:
        ops.insert(0, ("equal", 0, start, 0, start))
    if end:
        ops.append(("equal", len(a) - end, len(a), len(b) - end, len(b)))
    return ops


def words(a: str, b: str) -> list[dict]:
    wa, wb = re.findall(r"\s+|\w+|[^\w\s]", a), re.findall(r"\s+|\w+|[^\w\s]", b)
    ops = match(wa, wb)
    if ops is None:
        ops = [("replace", 0, len(wa), 0, len(wb))]
    out = []
    for op, i1, i2, j1, j2 in ops:
        if op == "equal":
            out.append({"op": "same", "text": "".join(wa[i1:i2])})
        else:
            if i2 > i1:
                out.append({"op": "del", "text": "".join(wa[i1:i2])})
            if j2 > j1:
                out.append({"op": "add", "text": "".join(wb[j1:j2])})
    return out


def _span(start: int, stop: int) -> str:
    length = stop - start
    first = start + 1 if length else start  # an empty range names the line before it
    return str(first) if length == 1 else f"{first},{length}"


def unified(la: list, lb: list, ops: list, context: int) -> str:
    """The same opcodes as a unified diff (difflib.unified_diff would match the lines a second time)."""
    matcher = difflib.SequenceMatcher(None, [], [])
    matcher.opcodes = ops
    out = []
    for group in matcher.get_grouped_opcodes(context):
        out.append(f"@@ -{_span(group[0][1], group[-1][2])} +{_span(group[0][3], group[-1][4])} @@")
        for op, i1, i2, j1, j2 in group:
            if op == "equal":
                out += [" " + line for line in la[i1:i2]]
            else:
                out += ["-" + line for line in la[i1:i2]] + ["+" + line for line in lb[j1:j2]]
    return "\n".join(["--- left", "+++ right", *out]) if out else ""


def diff(left: str, right: str, context: int) -> dict:
    la, lb = left.splitlines(), right.splitlines()
    ops = match(la, lb)
    if ops is None:
        return {"too_large": True}
    rows: list[dict] = []
    added = removed = changed = 0
    for op, i1, i2, j1, j2 in ops:
        if op == "equal":
            for k in range(i2 - i1):
                rows.append({"op": "same", "left_no": i1 + k + 1, "right_no": j1 + k + 1, "text": la[i1 + k]})
        elif op == "replace" and (i2 - i1) == (j2 - j1):
            for k in range(i2 - i1):
                changed += 1
                rows.append({"op": "change", "left_no": i1 + k + 1, "right_no": j1 + k + 1,
                             "left": la[i1 + k], "right": lb[j1 + k], "words": words(la[i1 + k], lb[j1 + k])})
        else:
            for k in range(i1, i2):
                removed += 1
                rows.append({"op": "del", "left_no": k + 1, "text": la[k]})
            for k in range(j1, j2):
                added += 1
                rows.append({"op": "add", "right_no": k + 1, "text": lb[k]})
    return {"identical": left == right, "added": added, "removed": removed, "changed": changed, "rows": rows,
            "unified": unified(la, lb, ops, context)}


if __name__ == "__main__":
    job = json.loads(sys.stdin.read())
    sys.stdout.write(json.dumps(diff(job["left"], job["right"], job["context"])))
