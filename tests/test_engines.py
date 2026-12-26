"""Text, generate and format engines: diff rows and words, Python regex in a child process with a
time limit and no inherited environment, counts with Hermes' estimate, UUID shapes, passwords."""
import decimal
import difflib
import json
import os
import random
import re
import resource
import subprocess

import pytest

from esb_fakes import ROOT, sub

PARITY = json.loads((ROOT / "tests" / "fixtures" / "parity.json").read_text(encoding="utf-8"))


def test_diff_rows_and_words():
    t = sub("engines.text")
    out = t.diff("a\nb\nc\n", "a\nB x\nc\nd\n")
    ops = [r["op"] for r in out["rows"]]
    assert ops == ["same", "change", "same", "add"] and out["added"] == 1 and out["changed"] == 1
    words = out["rows"][1]["words"]
    assert words == [{"op": "del", "text": "b"}, {"op": "add", "text": "B x"}]
    assert {"op": "same", "text": "the "} in t.diff("the cat", "the dog")["rows"][0]["words"]
    assert out["unified"].startswith("--- left\n+++ right")
    assert t.diff("x", "x")["identical"] is True


def _records(n, step):
    return "".join('  {\n    "id": %d,\n    "on": true\n  },\n' % (i * step) for i in range(n))


def _applied(rows, side):
    """The text one side had, rebuilt from the rows."""
    skip = {"left": "add", "right": "del"}[side]
    return [r[side] if r["op"] == "change" else r["text"] for r in rows if r["op"] != skip]


@pytest.mark.parametrize("left,right", [
    (_records(1000, 1), _records(1000, 3)),
    ("\n" * 20000, "\n" * 19999 + "x"),
    ("a b " * 10000, "a c " * 10000),
    (json.dumps([{"id": i, "v": i % 7} for i in range(400)]), json.dumps([{"id": i, "v": i % 5} for i in range(400)])),
], ids=["JSON lists of 38 KB", "20,000 blank lines", "one line of 40 KB", "minified JSON"])
def test_a_diff_of_repetitive_text_answers_soon_and_is_a_correct_diff(left, right):
    """difflib's exact match needs minutes here. The children's CPU time is measured, not the clock."""
    t = sub("engines.text")
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    out = t.diff(left, right)
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    assert (after.ru_utime + after.ru_stime) - (before.ru_utime + before.ru_stime) < 9
    assert _applied(out["rows"], "left") == left.splitlines() and _applied(out["rows"], "right") == right.splitlines()
    for row in out["rows"]:
        if row["op"] == "change":
            assert "".join(w["text"] for w in row["words"] if w["op"] != "add") == row["left"]
            assert "".join(w["text"] for w in row["words"] if w["op"] != "del") == row["right"]
    assert out["identical"] is False and out["unified"].startswith("--- left\n+++ right\n@@ ")


def test_a_change_in_a_long_minified_line_shows_as_that_change():
    t = sub("engines.text")
    line = json.dumps([{"id": i, "name": f"n{i}"} for i in range(5000)], separators=(",", ":"))
    words = t.diff(line, line.replace('"n2500"', '"other"'))["rows"][0]["words"]
    assert [w["text"] for w in words if w["op"] != "same"] == ["n2500", "other"]


def test_a_diff_that_runs_out_of_time_is_refused_and_leaves_no_process(monkeypatch):
    t = sub("engines.text")
    monkeypatch.setattr(t, "DIFF_TIMEOUT_S", 0.01)
    with pytest.raises(t.TextError, match="machine was too busy"):
        t.diff("a", "b")
    with pytest.raises(ChildProcessError):
        os.waitpid(-1, os.WNOHANG)


def test_texts_that_need_too_much_work_are_called_too_large(monkeypatch):
    t = sub("engines.text")
    monkeypatch.setattr(t, "_child", lambda *a: subprocess.CompletedProcess(a, 0, '{"too_large": true}', ""))
    with pytest.raises(t.TextError, match="too large to compare"):
        t.diff("a", "b")


def test_the_unified_diff_is_written_as_difflib_writes_it():
    d = sub("engines.diff")
    rng = random.Random(5)
    for _ in range(60):
        left = [f"line {rng.randrange(90)}" for _ in range(rng.randrange(60))]
        right = [x for x in left if rng.random() > 0.1]
        for _ in range(rng.randrange(6)):
            right.insert(rng.randrange(len(right) + 1), f"new {rng.randrange(9)}")
        ops = difflib.SequenceMatcher(None, left, right).get_opcodes()
        assert d.unified(left, right, ops, 3) == "\n".join(difflib.unified_diff(left, right, "left", "right", lineterm=""))


def test_regex_python_flavour():
    t = sub("engines.text")
    out = t.regex(r"(?P<y>\d{4})-(\d{2})", "on 2026-11 and 2027-01", "")
    assert out["flavour"] == "python re" and out["count"] == 2
    assert out["matches"][0] == {"match": "2026-11", "start": 3, "end": 10, "groups": ["2026", "11"],
                                 "named": {"y": "2026"}}
    assert t.regex("abc", "ABC", "i")["count"] == 1
    bad = t.regex("(", "x")
    assert bad["valid"] is False and "position" in bad
    with pytest.raises(t.TextError):
        t.regex("a", "a", "q")


def test_regex_answer_size_is_capped():
    t = sub("engines.text")
    out = t.regex("(?=(.*))", "a" * 199_000)
    size = len(json.dumps(out))
    assert size < 200_000, size
    assert out["truncated"] is True and out["clipped"] is True
    assert out["matches"][0]["groups"][0].startswith("aaa")
    small = t.regex(r"(\w+)@(\w+)", "me@host you@there")
    assert small["clipped"] is False and [m["groups"] for m in small["matches"]] == [["me", "host"], ["you", "there"]]


def test_regex_catastrophic_pattern_is_stopped():
    t = sub("engines.text")
    with pytest.raises(t.TextError) as exc:
        t.regex(r"(a+)+$", "a" * 40 + "!", timeout_s=1.0)
    assert "longer than" in str(exc.value)


def test_regex_child_gets_no_environment(monkeypatch):
    t = sub("engines.text")
    monkeypatch.setenv("ESB_SENTINEL_SECRET", "s3cr3t-value")
    env = t._child_env()
    assert "ESB_SENTINEL_SECRET" not in env and set(env) == {"PATH", "LANG", "LC_ALL", "PYTHONIOENCODING"}


def test_counts_match_the_parity_fixture():
    t = sub("engines.text")
    for row in PARITY["count"]:
        out = t.count(row["text"])
        out.pop("tokens_label")
        assert out == row["out"]
    assert "estimate" in t.count("x")["tokens_label"]


def test_uuid_shapes_and_v7_order():
    g = sub("engines.generate")
    v4 = g.uuids(4, 20)
    assert all(re.match(PARITY["uuid"]["v4"], u) for u in v4) and len(set(v4)) == 20
    v7 = [g.uuid7(ms) for ms in (1794245079976, 1794245079977)]
    assert all(re.match(PARITY["uuid"]["v7"], u) for u in v7)
    assert v7[0][:13].replace("-", "") == format(1794245079976, "012x") and v7[0] < v7[1]


def test_passwords_and_passphrases():
    g = sub("engines.generate")
    out = g.password(24, symbols=False)
    assert len(out["password"]) == 24 and re.fullmatch(r"[A-Za-z0-9]+", out["password"])
    assert any(c.isdigit() for c in out["password"]) and out["entropy_bits"] == round(24 * 5.954196310386876, 1)
    assert not set(g.password(64, avoid_ambiguous=True)["password"]) & set("Il1O0o")
    with pytest.raises(g.GenerateError):
        g.password(10, False, False, False, False)
    p = g.passphrase(5, ".")
    assert len(p["passphrase"].split(".")) == 5 and p["wordlist_size"] == 1296
    assert all(w in g.WORDS for w in p["passphrase"].split("."))


@pytest.mark.parametrize("lang,text,says", [
    ("json", '{"id": 1, "name": "a", "id": 2}', 'the key "id" appears twice'),
    ("json", '[{"a": {"x": 1, "x": 1}}]', 'the key "x" appears twice'),
    ("json", '{"x": NaN}', "NaN is not a JSON value"),
    ("json", '{"x": -Infinity}', "-Infinity is not a JSON value"),
])
def test_json_that_would_lose_data_is_refused(lang, text, says):
    f = sub("engines.fmt")
    for run in (lambda: f.format_text(text, lang), lambda: f.convert(text, "json", "yaml")):
        with pytest.raises(f.FormatError, match=re.escape(says)):
            run()


NUMBERS = ["12345678901234.123456", "1.23456789012345678901234", "19.90", "1.0", "1E5", "1e999", "-0", "-0.0", "0",
           "123456789012345678901234567890", "1.5e-7", "9" * 5000]


@pytest.mark.parametrize("number", NUMBERS, ids=lambda n: n[:24])
def test_numbers_keep_every_digit_as_written(number):
    pytest.importorskip("ruamel.yaml")
    f = sub("engines.fmt")
    text = '{"a": %s, "b": [%s]}' % (number, number)
    assert f.format_text(text, "json", indent=0)["text"] == text + "\n"
    as_yaml = f.convert(text, "json", "yaml")["text"]
    if number.isdigit() and len(number) > 4000:
        return  # Python's own limit when YAML is read back
    value = decimal.Decimal(yaml_1_1(as_yaml, str)["a"])
    assert value == decimal.Decimal(number) and "'" not in as_yaml and "!!" not in as_yaml
    back = json.loads(f.convert(as_yaml, "yaml", "json")["text"], parse_float=decimal.Decimal, parse_int=decimal.Decimal)
    assert back["a"] == back["b"][0] == decimal.Decimal(number)


def yaml_1_1(text, floats=None):
    """The document as PyYAML reads it, which follows YAML 1.1 like many other tools."""
    yaml = pytest.importorskip("yaml")

    class Loader(yaml.SafeLoader):
        pass

    if floats:
        for tag in ("float", "int"):
            Loader.add_constructor(f"tag:yaml.org,2002:{tag}", lambda loader, node: floats(node.value))
    return yaml.load(text, Loader)


def test_yaml_numbers_keep_every_digit_as_written():
    pytest.importorskip("ruamel.yaml")
    f = sub("engines.fmt")
    text = "a: 1.23456789012345678901234  # rate\nb: &x 1_000.5\nc: *x\nd: 1e999\ne: .5\nf: 0x1F\ng: .inf\nh: +1.50\n"
    assert f.format_text(text, "yaml")["text"] == text
    out = f.convert(text.replace("g: .inf\n", ""), "yaml", "json", indent=0)["text"]
    assert out == '{"a": 1.23456789012345678901234, "b": 1000.5, "c": 1000.5, "d": 1e999, "e": 0.5, "f": 31, "h": 1.50}\n'
    for word in (".inf", "-.inf", ".nan"):
        with pytest.raises(f.FormatError, match="JSON has no"):
            f.convert(f"a: {word}\n", "yaml", "json")


def test_yaml_that_json_cannot_hold_is_refused():
    pytest.importorskip("ruamel.yaml")
    f = sub("engines.fmt")
    for text, says in (("1: a\n'1': b\n", 'the key "1" twice'), ("s: !!set {x, y}\n", "a set"), ("b: !!binary aGk=\n", "binary")):
        with pytest.raises(f.FormatError, match=re.escape(says)):
            f.convert(text, "yaml", "json")


def test_strings_stay_strings_for_tools_that_read_yaml_1_1():
    pytest.importorskip("ruamel.yaml")
    f = sub("engines.fmt")
    data = {"country": "NO", "sw": "on", "answer": "yes", "port": "22:22", "t": "1:30.5", "on": {"push": "off"}, "y": "n",
            "list": ["No", "true", "0b11", "1_000", "010", "<<", "=", "~", "2026-01-01", "1.5", "1e5", "", "plain", "a: b"]}
    out = f.convert(json.dumps(data), "json", "yaml")["text"]
    assert yaml_1_1(out) == data
    assert json.loads(f.convert(out, "yaml", "json")["text"]) == data
    assert "\n  - plain\n" in out and "'y': 'n'" in out


def test_format_json_and_yaml():
    f = sub("engines.fmt")
    out = f.format_text('{"b":1,"a":[1,2]}', "json")
    assert out["text"] == '{\n  "b": 1,\n  "a": [\n    1,\n    2\n  ]\n}\n'
    with pytest.raises(f.FormatError) as exc:
        f.format_text('{"a": 1,\n "b": }', "json")
    assert exc.value.line == 2 and exc.value.column == 7
    assert f.format_text("x", "typescript")["error"] == "not_here"
    pytest.importorskip("ruamel.yaml")
    y = f.format_text("a:   1\nlist:\n- x\n- y\n", "yaml")
    assert y["text"] == "a: 1\nlist:\n  - x\n  - y\n"
    assert f.convert('{"a": {"b": [1, "two"]}}', "json", "yaml")["text"] == "a:\n  b:\n    - 1\n    - two\n"
    assert json.loads(f.convert("a:\n  b: [1, two]\n", "yaml", "json")["text"]) == {"a": {"b": [1, "two"]}}
    with pytest.raises(f.FormatError) as exc:
        f.format_text("a: [1, 2\nb: 3\n", "yaml")
    assert exc.value.line is not None
