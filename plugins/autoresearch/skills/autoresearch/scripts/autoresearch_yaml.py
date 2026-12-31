"""Parse the YAML subset of section 4.8, or JSON, into plain Python values.

Text whose first non-space character is `{` is JSON. Anything else is the subset: block maps and
lists, single-line flow lists and maps, literal and folded block scalars, quoted and plain scalars,
comments. Every refusal is a `YamlError` rendered `<source>:<line>:<column>: <message>`.
"""

import json
import math
import re
from dataclasses import dataclass, replace
from typing import Any, NoReturn

from autoresearch_errors import ConfigError

PLAIN_KEY = re.compile(r"[A-Za-z0-9_.-]+")
INT = re.compile(r"-?[0-9]+")
FLOAT = re.compile(r"-?[0-9]+\.[0-9]*([eE][+-]?[0-9]+)?|-?[0-9]+[eE][+-]?[0-9]+")
NON_FINITE = re.compile(r"[-+]?\.(inf|Inf|INF|nan|NaN|NAN)")
HEX4 = re.compile(r"[0-9a-fA-F]{4}")
ESCAPES = {'"': '"', "\\": "\\", "n": "\n", "t": "\t", "r": "\r", "/": "/"}
NULLS = frozenset({"null", "~", ""})
RESERVED = "%@`|>"
FLOW_STOP = ",[]{}"

KEY_VALUE = "expected 'key: value'"
ANCHOR = "unsupported YAML feature: anchor or alias"
TAG = "unsupported YAML feature: tag"
DOCUMENTS = "unsupported YAML feature: multiple documents"
COMPLEX_KEY = "unsupported YAML feature: complex key"
MULTILINE_FLOW = "unsupported YAML feature: multi-line flow collection"
MULTILINE_PLAIN = "unsupported YAML feature: multi-line plain scalar"
UNTERMINATED_QUOTE = "unterminated quoted string"
UNTERMINATED_FLOW = "unterminated flow collection"
AFTER_FLOW = "unexpected content after flow collection"
NON_FINITE_NUMBER = "non-finite number not allowed"
NOT_MAPPING = "document must be a mapping"


class YamlError(ConfigError):
    """A refused document, with the 1-based line and column of the problem."""

    def __init__(self, source: str, line: int, column: int, problem: str) -> None:
        super().__init__(
            "yaml_error",
            f"{source}:{line}:{column}: {problem}",
            {"source": source, "line": line, "column": column, "problem": problem},
        )
        self.line = line
        self.column = column


class _ProblemError(Exception):
    """A problem at a 0-based index of the line being parsed."""

    def __init__(self, index: int, message: str) -> None:
        super().__init__(message)
        self.index = index
        self.message = message


class _FlowOpenError(Exception):
    """The line ended inside the flow collection opened at `index`."""

    def __init__(self, index: int) -> None:
        super().__init__(index)
        self.index = index


@dataclass(frozen=True)
class _Line:
    number: int
    indent: int
    src: str

    @property
    def text(self) -> str:
        return self.src[self.indent :].rstrip()

    @property
    def blank(self) -> bool:
        return self.src.strip() == ""

    @property
    def significant(self) -> bool:
        return not self.blank and not self.src.lstrip().startswith("#")


def _make_line(number: int, raw: str) -> _Line:
    src = raw.removesuffix("\r")
    return _Line(number, len(src) - len(src.lstrip(" ")), src)


def _is_dash(text: str) -> bool:
    return text == "-" or text.startswith("- ")


def _is_marker(text: str, marker: str) -> bool:
    return text == marker or re.fullmatch(rf"{re.escape(marker)}\s+#.*", text) is not None


def _skip_spaces(src: str, index: int) -> int:
    while index < len(src) and src[index] == " ":
        index += 1
    return index


def _at_comment(src: str, index: int) -> bool:
    return src[index] == "#" and (index == 0 or src[index - 1] in " \t")


def _feature(src: str, index: int) -> None:
    """Refuse the indicators the subset does not support at the start of a value or key."""
    char = src[index] if index < len(src) else ""
    if char and char in "&*":
        raise _ProblemError(index, ANCHOR)
    if char == "!":
        raise _ProblemError(index, TAG)
    if char and char in RESERVED:
        raise _ProblemError(index, f"unsupported YAML feature: reserved indicator '{char}'")


def _double_quoted(src: str, start: int) -> tuple[str, int]:
    out: list[str] = []
    index = start + 1
    while index < len(src):
        char = src[index]
        if char == '"':
            return "".join(out), index + 1
        if char == "\\" and index + 1 < len(src):
            text, index = _escape(src, index)
            out.append(text)
            continue
        out.append(char)
        index += 1
    raise _ProblemError(start, UNTERMINATED_QUOTE)


def _escape(src: str, index: int) -> tuple[str, int]:
    code = src[index + 1 : index + 2]
    if code in ESCAPES:
        return ESCAPES[code], index + 2
    digits = src[index + 2 : index + 6]
    if code == "u" and HEX4.fullmatch(digits):
        return chr(int(digits, 16)), index + 6
    raise _ProblemError(index, f"invalid escape '\\{code}'")


def _single_quoted(src: str, start: int) -> tuple[str, int]:
    out: list[str] = []
    index = start + 1
    while index < len(src):
        if src[index] == "'":
            if src[index + 1 : index + 2] != "'":
                return "".join(out), index + 1
            index += 1
        out.append(src[index])
        index += 1
    raise _ProblemError(start, UNTERMINATED_QUOTE)


def _quoted(src: str, start: int) -> tuple[str, int]:
    return _double_quoted(src, start) if src[start] == '"' else _single_quoted(src, start)


def _resolve(text: str, index: int) -> Any:
    """The value of a plain scalar."""
    if text in NULLS:
        return None
    if text in ("true", "false"):
        return text == "true"
    if INT.fullmatch(text):
        return int(text)
    if NON_FINITE.fullmatch(text):
        raise _ProblemError(index, NON_FINITE_NUMBER)
    if FLOAT.fullmatch(text):
        value = float(text)
        if not math.isfinite(value):
            raise _ProblemError(index, NON_FINITE_NUMBER)
        return value
    return text


def _plain_end(src: str, start: int, flow: bool) -> int:
    index = start
    while index < len(src):
        if (flow and src[index] in FLOW_STOP) or (index > start and _at_comment(src, index)):
            break
        index += 1
    return index


def _plain(src: str, start: int, flow: bool) -> tuple[Any, int]:
    _feature(src, start)
    end = _plain_end(src, start, flow)
    text = src[start:end].strip()
    if not flow and (": " in text or text.endswith(":")):
        raise _ProblemError(start, KEY_VALUE)
    return _resolve(text, start), end


def _split_key(src: str, start: int) -> tuple[str, int]:
    """The key starting at `start` and the index just after its colon."""
    _feature(src, start)
    if src[start : start + 1] in ("'", '"'):
        key, end = _quoted(src, start)
    else:
        match = PLAIN_KEY.match(src, start)
        if match is None:
            raise _ProblemError(start, KEY_VALUE)
        key, end = match.group(), match.end()
    if src[end : end + 1] != ":" or src[end + 1 : end + 2] not in ("", " "):
        raise _ProblemError(start, KEY_VALUE)
    return key, end + 1


def _flow_item(src: str, index: int) -> tuple[Any, int]:
    if index >= len(src) or _at_comment(src, index):
        raise _FlowOpenError(index)
    if src[index] == "[":
        return _flow_seq(src, index)
    if src[index] == "{":
        return _flow_map(src, index)
    if src[index] in "'\"":
        return _quoted(src, index)
    return _plain(src, index, flow=True)


def _flow_next(src: str, index: int, close: str, opened: int) -> tuple[bool, int]:
    """After an item: (True, index) at the closing bracket, (False, index) after a comma."""
    index = _skip_spaces(src, index)
    if index >= len(src) or _at_comment(src, index):
        raise _FlowOpenError(opened)
    if src[index] == ",":
        index = _skip_spaces(src, index + 1)
        if index < len(src) and src[index] == close:
            return True, index
        return False, index
    if src[index] != close:
        raise _ProblemError(opened, UNTERMINATED_FLOW)
    return True, index


def _flow_seq(src: str, start: int) -> tuple[list[Any], int]:
    items: list[Any] = []
    index = _skip_spaces(src, start + 1)
    done = index < len(src) and src[index] == "]"
    while not done:
        value, index = _flow_item(src, index)
        items.append(value)
        done, index = _flow_next(src, index, "]", start)
    return items, index + 1


def _flow_key(src: str, index: int) -> tuple[str, int]:
    if index >= len(src) or _at_comment(src, index):
        raise _FlowOpenError(index)
    start = index
    if src[index] in "'\"":
        key, index = _quoted(src, index)
    else:
        match = PLAIN_KEY.match(src, index)
        if match is None:
            raise _ProblemError(index, KEY_VALUE)
        key, index = match.group(), match.end()
    index = _skip_spaces(src, index)
    if src[index : index + 1] != ":":
        raise _ProblemError(start, KEY_VALUE)
    return key, _skip_spaces(src, index + 1)


def _flow_map(src: str, start: int) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    index = _skip_spaces(src, start + 1)
    done = index < len(src) and src[index] == "}"
    while not done:
        key_index = index
        key, index = _flow_key(src, index)
        if key in result:
            raise _ProblemError(key_index, f"duplicate key '{key}'")
        value = None
        if src[index : index + 1] not in (",", "}"):
            value, index = _flow_item(src, index)
        result[key] = value
        done, index = _flow_next(src, index, "}", start)
    return result, index + 1


def _inline_value(src: str, start: int) -> tuple[Any, int, str]:
    if src[start] in "[{":
        value, end = _flow_item(src, start)
        return value, end, "flow"
    if src[start] in "'\"":
        value, end = _quoted(src, start)
        return value, end, "quoted"
    value, end = _plain(src, start, flow=False)
    return value, end, "plain"


def _check_tail(src: str, end: int, kind: str) -> None:
    index = _skip_spaces(src, end)
    if index >= len(src) or _at_comment(src, index):
        return
    raise _ProblemError(index, AFTER_FLOW if kind == "flow" else KEY_VALUE)


def _fold(lines: list[str]) -> str:
    result = ""
    for line in lines:
        if line == "":
            result += "\n"
            continue
        if result and not result.endswith("\n"):
            result += " "
        result += line
    return result


class _Parser:
    def __init__(self, text: str, source: str) -> None:
        self.source = source
        self.lines = [_make_line(number, raw) for number, raw in enumerate(text.split("\n"), 1)]
        self.index = 0
        self.current = 1

    def fail(self, line: int, column: int, problem: str) -> NoReturn:
        raise YamlError(self.source, line, column, problem)

    def peek(self) -> _Line | None:
        """The next significant line, refusing a tab in its indentation; comments and blanks are skipped."""
        while self.index < len(self.lines):
            line = self.lines[self.index]
            if line.significant:
                if line.src[line.indent] == "\t":
                    self.fail(line.number, line.indent + 1, "tab character in indentation")
                return line
            self.index += 1
        return None

    def bad_indent(self, line: _Line, expected: int) -> NoReturn:
        self.fail(line.number, line.indent + 1, f"bad indentation: expected {expected} spaces, found {line.indent}")

    def document(self) -> dict[str, Any]:
        first = self.peek()
        if first is not None and first.indent == 0 and _is_marker(first.text, "---"):
            self.index += 1
            first = self.peek()
        if first is None:
            self.fail(1, 1, NOT_MAPPING)
        if _is_dash(first.text) or first.text.startswith("---"):
            self.fail(first.number, first.indent + 1, NOT_MAPPING)
        if first.indent != 0:
            self.bad_indent(first, 0)
        try:
            return self.block_map(0)
        except _ProblemError as problem:
            self.fail(self.current, problem.index + 1, problem.message)

    def block(self, indent: int) -> Any:
        line = self.peek()
        if line is not None and _is_dash(line.text):
            return self.block_seq(indent)
        return self.block_map(indent)

    def block_map(self, indent: int) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while (line := self.peek()) is not None and line.indent >= indent:
            if line.indent > indent:
                self.bad_indent(line, indent)
            self.map_entry(line, result)
        return result

    def refuse_line(self, line: _Line) -> None:
        text = line.text
        if text == "?" or text.startswith("? "):
            raise _ProblemError(line.indent, COMPLEX_KEY)
        if line.indent == 0 and (_is_marker(text, "---") or text.startswith("--- ") or _is_marker(text, "...")):
            raise _ProblemError(0, DOCUMENTS)
        if _is_dash(text):
            raise _ProblemError(line.indent, KEY_VALUE)

    def map_entry(self, line: _Line, result: dict[str, Any]) -> None:
        self.current = line.number
        self.refuse_line(line)
        key, after = _split_key(line.src, line.indent)
        if key in result:
            raise _ProblemError(line.indent, f"duplicate key '{key}'")
        self.index += 1
        result[key] = self.entry_value(line, after)

    def entry_value(self, line: _Line, after: int) -> Any:
        start = _skip_spaces(line.src, after)
        if start >= len(line.src) or line.src[start:].strip() == "" or line.src[start] == "#":
            return self.nested(line.indent, indentless=True)
        if line.src[start] in "|>":
            return self.block_scalar(line, start)
        return self.inline(line, start)

    def nested(self, indent: int, *, indentless: bool) -> Any:
        following = self.peek()
        if following is None or following.indent < indent:
            return None
        if following.indent == indent:
            return self.block_seq(indent) if indentless and _is_dash(following.text) else None
        return self.block(following.indent)

    def block_seq(self, indent: int) -> list[Any]:
        items: list[Any] = []
        while (line := self.peek()) is not None and line.indent >= indent:
            if line.indent > indent:
                self.bad_indent(line, indent)
            if not _is_dash(line.text):
                break
            self.current = line.number
            items.append(self.seq_item(line))
        return items

    def seq_item(self, line: _Line) -> Any:
        start = _skip_spaces(line.src, line.indent + 1)
        if start >= len(line.src) or line.src[start:].strip() == "" or line.src[start] == "#":
            self.index += 1
            return self.nested(line.indent, indentless=False)
        if self.starts_key(line.src, start):
            self.lines[self.index] = replace(line, indent=start)
            return self.block_map(start)
        self.index += 1
        if line.src[start] in "|>":
            return self.block_scalar(line, start)
        return self.inline(line, start)

    @staticmethod
    def starts_key(src: str, start: int) -> bool:
        try:
            _split_key(src, start)
        except _ProblemError:
            return False
        return True

    def inline(self, line: _Line, start: int) -> Any:
        try:
            value, end, kind = _inline_value(line.src, start)
        except _FlowOpenError as opened:
            following = self.peek()
            continued = following is not None and following.indent > line.indent
            raise _ProblemError(start, MULTILINE_FLOW if continued else UNTERMINATED_FLOW) from opened
        _check_tail(line.src, end, kind)
        following = self.peek()
        if following is not None and following.indent > line.indent:
            if kind == "plain" and not self.starts_key(following.src, following.indent):
                self.fail(following.number, following.indent + 1, MULTILINE_PLAIN)
            self.bad_indent(following, line.indent)
        return value

    def block_scalar(self, line: _Line, start: int) -> str:
        header = line.src[start:].rstrip()
        strip = header[1:2] == "-"
        rest = header[2:] if strip else header[1:]
        if (rest.strip() and not rest.lstrip().startswith("#")) or (rest and rest[0] != " "):
            raise _ProblemError(start, KEY_VALUE)
        lines = self.scalar_lines(line.indent)
        while lines and lines[-1] == "":
            lines.pop()
        if not lines:
            return ""
        text = _fold(lines) if header[0] == ">" else "\n".join(lines)
        return text if strip else text + "\n"

    def scalar_lines(self, parent: int) -> list[str]:
        lines: list[str] = []
        content: int | None = None
        while self.index < len(self.lines):
            raw = self.lines[self.index]
            if not raw.blank:
                if raw.indent <= parent:
                    break
                content = raw.indent if content is None else content
                if raw.indent < content:
                    self.bad_indent(raw, content)
            lines.append("" if raw.blank else raw.src[content:])
            self.index += 1
        return lines


def _json_position(text: str, token: str) -> tuple[int, int]:
    offset = max(text.find(token), 0)
    line = text.count("\n", 0, offset) + 1
    return line, offset - (text.rfind("\n", 0, offset) + 1) + 1


def _load_json(text: str, source: str) -> dict[str, Any]:
    def refuse(token: str) -> NoReturn:
        line, column = _json_position(text, token)
        raise YamlError(source, line, column, NON_FINITE_NUMBER)

    def number(token: str) -> float:
        value = float(token)
        if not math.isfinite(value):
            refuse(token)
        return value

    try:
        return json.loads(text, parse_constant=refuse, parse_float=number)
    except json.JSONDecodeError as error:
        raise YamlError(source, error.lineno, error.colno, f"invalid JSON: {error.msg}") from None


def load(text: str, *, source: str) -> dict[str, Any]:
    """The mapping `text` holds: JSON when it starts with `{`, else the YAML subset."""
    text = text.removeprefix("\ufeff")
    if text.lstrip().startswith("{"):
        return _load_json(text, source)
    return _Parser(text, source).document()


def load_bytes(data: bytes, *, source: str) -> dict[str, Any]:
    """`load` of UTF-8 bytes; invalid UTF-8 is refused at the line and column of the first bad byte."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        line = data.count(b"\n", 0, error.start) + 1
        column = error.start - (data.rfind(b"\n", 0, error.start) + 1) + 1
        raise YamlError(source, line, column, "file is not valid UTF-8") from None
    return load(text, source=source)
