"""JSON and YAML formatting and conversion for `eselsbruecke_format` and the page's formatter (one
engine for both). JSON uses the stdlib; YAML uses ruamel.yaml, a core Hermes
dependency. Parse errors carry line and column (1-based). Numbers keep the digits they were written with,
and what a format cannot hold is refused instead of changed.

Markdown, TypeScript, JavaScript, CSS and HTML are formatted by Prettier inside the Desktop page;
this engine answers them with `not_here` and says where they are.
"""
from __future__ import annotations

import functools
import io
import json
import math
import re
import secrets
from collections.abc import Set
from decimal import Decimal
from typing import Any

LANGS = ("json", "yaml")
DESKTOP_ONLY = ("markdown", "typescript", "javascript", "css", "scss", "html")
MAX_TEXT = 500_000
MAX_ALIAS_EXPANSION = 100_000  # values plus string characters that YAML aliases may add when written as JSON
MAX_INDENT = 8


class FormatError(ValueError):
    def __init__(self, message: str, line: int | None = None, column: int | None = None):
        super().__init__(message)
        self.line = line
        self.column = column


# Python's json writes a float with its own digits and has no hook for it, so a number travels as a string
# with this prefix and loses prefix and quotes on the way out. The prefix is random: no input holds it.
_NUM = secrets.token_hex(16)
_JSON_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][-+]?\d+)?")
_YAML_FLOAT = re.compile(r"[-+]?(?:\d[\d_]*(?:\.[\d_]*)?|\.\d[\d_]*)(?:[eE][-+]?\d+)?")


@functools.lru_cache(maxsize=1)
def _yaml_parts():
    """ruamel's round-trip classes with numbers kept as written, and what YAML 1.1 reads as no string."""
    try:
        from ruamel.yaml import YAML, RoundTripConstructor, RoundTripRepresenter
        from ruamel.yaml.resolver import implicit_resolvers
        from ruamel.yaml.scalarstring import PlainScalarString, SingleQuotedScalarString
    except ImportError as exc:
        raise FormatError("ruamel.yaml is not installed (it ships with Hermes)") from exc

    class Number(PlainScalarString):
        tag = "tag:yaml.org,2002:float"

    class Constructor(RoundTripConstructor):
        def construct_yaml_float(self, node):
            if _YAML_FLOAT.fullmatch(node.value):
                return Number(node.value, anchor=node.anchor)
            return super().construct_yaml_float(node)

    class Representer(RoundTripRepresenter):
        def represent_number(self, data):
            return self.represent_scalar(data.tag, data, anchor=data.yaml_anchor(any=True))

    Constructor.add_constructor(Number.tag, Constructor.construct_yaml_float)
    Representer.add_representer(Number, Representer.represent_number)
    typed = [regexp for versions, _tag, regexp, _first in implicit_resolvers if (1, 1) in versions]

    def text(value: str):
        special = value in ("y", "Y", "n", "N") or any(regexp.match(value) for regexp in typed)
        return SingleQuotedScalarString(value) if special else value

    return YAML, Constructor, Representer, Number, text


def _yaml():
    YAML, constructor, representer, _number, _text = _yaml_parts()
    y = YAML(typ="rt")
    y.Constructor, y.Representer = constructor, representer
    y.indent(mapping=2, sequence=4, offset=2)
    y.width = 4096
    y.preserve_quotes = True
    return y


def _object(pairs: list) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise FormatError(f'JSON: the key "{key}" appears twice in one object, and only one can stay. Remove one.')
        out[key] = value
    return out


def _no_constant(name: str) -> Any:
    raise FormatError(f"JSON: {name} is not a JSON value. Use null, a number or a text in quotes.")


def _parse_json(text: str) -> Any:
    """The document, each number as _NUM and its text."""
    try:
        return json.loads(text, object_pairs_hook=_object, parse_constant=_no_constant,
                          parse_float=_NUM.__add__, parse_int=_NUM.__add__)
    except json.JSONDecodeError as exc:
        raise FormatError(f"JSON: {exc.msg}", exc.lineno, exc.colno) from exc


def _dump_json(data: Any, indent: int, sort_keys: bool = False) -> str:
    out = json.dumps(data, indent=indent or None, ensure_ascii=False, sort_keys=sort_keys, allow_nan=False)
    return re.sub(f'"{_NUM}([^"]*)"', r"\1", out) + "\n"


def _parse_yaml(text: str) -> Any:
    y = _yaml()
    try:
        return y.load(text)
    except Exception as exc:  # ruamel raises several classes; all carry problem_mark when it knows
        mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
        line = mark.line + 1 if mark is not None else None
        col = mark.column + 1 if mark is not None else None
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        raise FormatError(f"YAML: {problem}", line, col) from exc


def _dump_yaml(data: Any) -> str:
    buf = io.StringIO()
    _yaml().dump(data, buf)
    return buf.getvalue()


def _for_yaml(node: Any) -> Any:
    """Parsed JSON as ruamel writes it: numbers as written, and quotes around a text that YAML 1.1 (which many
    tools still read) takes for a boolean, a number or a date."""
    _yaml_class, _constructor, _representer, number, text = _yaml_parts()
    if isinstance(node, dict):
        return {text(key): _for_yaml(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_for_yaml(value) for value in node]
    if isinstance(node, str) and node.startswith(_NUM):
        raw = node[len(_NUM):]
        digits, e, exponent = raw.replace("E", "e").partition("e")
        if e:  # YAML 1.1 reads 1E5 as a text; 1.0e+5 is a number everywhere
            raw = (digits if "." in digits else digits + ".0") + "e" + (exponent if exponent[0] in "+-" else "+" + exponent)
        out = number(raw)
        if not e and "." not in digits:
            out.tag = "tag:yaml.org,2002:int"
        return out
    return text(node) if isinstance(node, str) else node


def _key(key: Any) -> str:
    return {True: "true", False: "false", None: "null"}[key] if key is None or isinstance(key, bool) else str(key)


def _plain(data: Any) -> Any:
    """ruamel's round-trip types to plain JSON types (keeps order).

    YAML aliases share one loaded node, and JSON has no references, so every alias is written out in
    full. A 333-byte alias bomb used to become 25.6 MB in 2.6 s. Each shared node (a container, or
    a string over 64 characters; shorter ones may be interned by Python anyway) is converted once; every
    later reference to it adds its size (values plus string characters) to a budget, and past
    MAX_ALIAS_EXPANSION the conversion stops. A container that contains itself is refused, and so is
    what JSON cannot hold: two keys that become one text, an infinite number, a set, binary data."""
    number = _yaml_parts()[3]
    done: dict[int, tuple[Any, int]] = {}
    busy: set[int] = set()
    spent = 0

    def again(key: int) -> tuple[Any, int]:
        nonlocal spent
        plain, size = done[key]
        spent += size
        if spent > MAX_ALIAS_EXPANSION:
            raise FormatError(f"YAML: aliases expand past {MAX_ALIAS_EXPANSION} values and characters; "
                              "JSON cannot share them, so this document is refused")
        return plain, size

    def walk(node: Any) -> tuple[Any, int]:
        key = id(node)
        if key in done:
            return again(key)
        if isinstance(node, (dict, list, tuple)):
            if key in busy:
                raise FormatError("YAML: a recursive alias (a node that contains itself) has no JSON form")
            busy.add(key)
            size = 1
            if isinstance(node, dict):
                plain = {}
                for k, v in node.items():
                    name = _key(k)
                    if name in plain:
                        raise FormatError(f'YAML: JSON would have the key "{name}" twice in one object. Rename one.')
                    plain[name], n = walk(v)
                    size += n + len(name)
            else:
                plain = []
                for v in node:
                    p, n = walk(v)
                    plain.append(p)
                    size += n
            busy.discard(key)
            done[key] = (plain, size)
            return plain, size
        if isinstance(node, number):
            text = node.replace("_", "")
            return _NUM + (text if _JSON_NUMBER.fullmatch(text) else str(Decimal(text))), 1
        if isinstance(node, float) and not math.isfinite(node):
            raise FormatError("YAML: JSON has no infinite number and no NaN (.inf, .nan). Use null, a number or a text.")
        if isinstance(node, (bytes, Set)):
            raise FormatError(f"YAML: JSON has no form for {'a set' if isinstance(node, Set) else 'binary data'} "
                              f"({'!!set' if isinstance(node, Set) else '!!binary'}).")
        if isinstance(node, bool) or node is None or isinstance(node, (int, float)):
            return node, 1
        text = node.isoformat() if hasattr(node, "isoformat") else str(node)
        if len(text) > 64:
            done[key] = (text, 1 + len(text))
        return text, 1 + len(text)

    return walk(data)[0]


def _check(text: Any) -> str:
    if not isinstance(text, str):
        raise FormatError("text must be a string")
    if len(text) > MAX_TEXT:
        raise FormatError(f"text is longer than {MAX_TEXT} characters")
    return text


def _indent(indent: Any) -> int:
    """0 means compact JSON; a request can ask for at most MAX_INDENT spaces (100000 was once accepted)."""
    if isinstance(indent, bool) or not isinstance(indent, int) or not 0 <= indent <= MAX_INDENT:
        raise FormatError(f"indent must be a whole number from 0 to {MAX_INDENT}")
    return indent


def format_text(text: str, lang: str, indent: int = 2, sort_keys: bool = False) -> dict:
    text = _check(text)
    indent = _indent(indent)
    lang = (lang or "").lower()
    if lang in DESKTOP_ONLY:
        return {"ok": False, "error": "not_here",
                "message": f"{lang} is formatted by Prettier on the Formatter page in Hermes Desktop; this tool "
                           "formats JSON and YAML."}
    if lang == "json":
        data = _parse_json(text)
        out = _dump_json(data, indent, sort_keys)
        return {"ok": True, "lang": "json", "text": out, "changed": out != text}
    if lang == "yaml":
        data = _parse_yaml(text)
        out = _dump_yaml(data)
        return {"ok": True, "lang": "yaml", "text": out, "changed": out != text}
    raise FormatError(f"lang must be one of {', '.join(LANGS)} (and {', '.join(DESKTOP_ONLY)} on the Desktop page)")


def convert(text: str, source: str, target: str, indent: int = 2) -> dict:
    text = _check(text)
    indent = _indent(indent)
    source, target = (source or "").lower(), (target or "").lower()
    if {source, target} != {"json", "yaml"}:
        raise FormatError("convert goes json -> yaml or yaml -> json")
    if source == "json":
        return {"ok": True, "lang": "yaml", "text": _dump_yaml(_for_yaml(_parse_json(text)))}
    data = _plain(_parse_yaml(text))
    return {"ok": True, "lang": "json", "text": _dump_json(data, indent)}


def guess(text: str) -> str:
    s = text.lstrip() if isinstance(text, str) else ""
    return "json" if s[:1] in ("{", "[") else "yaml"
