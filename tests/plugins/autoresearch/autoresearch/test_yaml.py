"""The YAML subset of section 4.8: the accepted grammar, JSON input and every documented error."""

from __future__ import annotations

from typing import Any

import pytest
from autoresearch_yaml import YamlError, load, load_bytes

MINIMAL = """\
task_id: bundle-size
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/]
evaluation: {profile: bundle-bytes-v1}
budget: {max_trials: 8}
"""


def test_the_design_s_minimal_contract_parses() -> None:
    assert load(MINIMAL, source="c.yaml") == {
        "task_id": "bundle-size",
        "objective": "Reduce packaged bytes while preserving behavior.",
        "mutable_paths": ["src/"],
        "evaluation": {"profile": "bundle-bytes-v1"},
        "budget": {"max_trials": 8},
    }


def test_block_maps_lists_and_comments() -> None:
    text = """\
---
# a comment line
a:
  b: 1   # trailing comment
  c:
    - x
    - y: 2
      z: [1, 2.5, "q"]
    -
      nested: true
  d:
  - indentless
  - {k: v, e: }
e: 'it''s'
"""
    assert load(text, source="s") == {
        "a": {
            "b": 1,
            "c": ["x", {"y": 2, "z": [1, 2.5, "q"]}, {"nested": True}],
            "d": ["indentless", {"k": "v", "e": None}],
        },
        "e": "it's",
    }


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("null", None),
        ("~", None),
        ("", None),
        ("true", True),
        ("false", False),
        ("yes", "yes"),
        ("off", "off"),
        ("True", "True"),
        ("-12", -12),
        ("3.", 3.0),
        ("-1.5e3", -1500.0),
        ("2E-2", 0.02),
        ("1.0.0", "1.0.0"),
        ('"a\\"b\\\\c\\n\\t\\r\\/\\u00e9"', 'a"b\\c\n\t\r/\u00e9'),
        ('""', ""),
        ("''", ""),
        ("plain words  # comment", "plain words"),
        ("a#b", "a#b"),
        ("[]", []),
        ("{}", {}),
        ("[a, [b, {c: d}], ]", ["a", ["b", {"c": "d"}]]),
        ("{\"q k\": 1, 's': [x]}", {"q k": 1, "s": ["x"]}),
        ("[ 1 , 2 ]  # c", [1, 2]),
        ("café", "café"),
    ],
)
def test_scalars_and_flow_values(text: str, value: Any) -> None:
    assert load(f"k: {text}\n", source="s") == {"k": value}


def test_indentless_lists_end_at_the_next_key_and_items_take_block_scalars() -> None:
    text = "a:\n- x\n- |\n  text\nb: 1\n"
    assert load(text, source="s") == {"a": ["x", "text\n"], "b": 1}


def test_block_scalars_literal_and_folded() -> None:
    text = "lit: |\n  one\n    two\n\n  three\n\nfold: >-\n  a\n  b\n\n  c\nempty: |\nlast: 1\n"
    assert load(text, source="s") == {"lit": "one\n  two\n\nthree\n", "fold": "a b\nc", "empty": "", "last": 1}


def test_quoted_keys_crlf_and_a_byte_order_mark() -> None:
    assert load("\ufeff\"a b\": 1\r\n'c': 2\r\n", source="s") == {"a b": 1, "c": 2}


def test_json_is_accepted() -> None:
    assert load('  {"a": [1, 2.5, null, true], "b": {"c": "d"}}', source="c.json") == {
        "a": [1, 2.5, None, True],
        "b": {"c": "d"},
    }


def test_bytes_are_decoded_as_utf8() -> None:
    assert load_bytes("k: é\n".encode(), source="s") == {"k": "é"}


def _error(text: str) -> YamlError:
    with pytest.raises(YamlError) as raised:
        load(text, source="c.yaml")
    return raised.value


@pytest.mark.parametrize(
    ("text", "line", "column", "message"),
    [
        ("a:\n\tb: 1\n", 2, 1, "tab character in indentation"),
        ("a: 1\na: 2\n", 2, 1, "duplicate key 'a'"),
        ("a: {b: 1, b: 2}\n", 1, 11, "duplicate key 'b'"),
        ("a: &x 1\n", 1, 4, "unsupported YAML feature: anchor or alias"),
        ("a: *x\n", 1, 4, "unsupported YAML feature: anchor or alias"),
        ("a: !tag x\n", 1, 4, "unsupported YAML feature: tag"),
        ("a: 1\n---\nb: 2\n", 2, 1, "unsupported YAML feature: multiple documents"),
        ("a: 1\n...\n", 2, 1, "unsupported YAML feature: multiple documents"),
        ("? a\n: b\n", 1, 1, "unsupported YAML feature: complex key"),
        ("a: [1,\n  2]\n", 1, 4, "unsupported YAML feature: multi-line flow collection"),
        ("a: plain\n  more\n", 2, 3, "unsupported YAML feature: multi-line plain scalar"),
        ('a: "open\n', 1, 4, "unterminated quoted string"),
        ("a: 'open\n", 1, 4, "unterminated quoted string"),
        ("a: [1, 2\nb: 1\n", 1, 4, "unterminated flow collection"),
        ("a: {b: 1\n", 1, 4, "unterminated flow collection"),
        ("a: [1}\n", 1, 4, "unterminated flow collection"),
        ('a: "x\\q"\n', 1, 6, "invalid escape '\\q'"),
        ('a: "\\u12"\n', 1, 5, "invalid escape '\\u'"),
        ('a: "x\\\n', 1, 4, "unterminated quoted string"),
        ("a: {b: 1,\n", 1, 4, "unterminated flow collection"),
        ("a: {[x]: 1}\n", 1, 5, "expected 'key: value'"),
        ("a:\n  b:\n    - x\n   c: 1\n", 4, 4, "bad indentation: expected 2 spaces, found 3"),
        ("a:\n  -\n    b: 1\n   - c\n", 4, 4, "bad indentation: expected 2 spaces, found 3"),
        ("a:\n  b: 1\n   c: 2\n", 3, 4, "bad indentation: expected 2 spaces, found 3"),
        ("  a: 1\n", 1, 3, "bad indentation: expected 0 spaces, found 2"),
        ('a: "x"\n  b: 1\n', 2, 3, "bad indentation: expected 0 spaces, found 2"),
        ("a: 1\njust text\n", 2, 1, "expected 'key: value'"),
        ("a: 1\n- b\n", 2, 1, "expected 'key: value'"),
        ("a:b\n", 1, 1, "expected 'key: value'"),
        ("a: b: c\n", 1, 4, "expected 'key: value'"),
        ('a: "x" y\n', 1, 8, "expected 'key: value'"),
        ("a: {b c}\n", 1, 5, "expected 'key: value'"),
        ("a: |x\n", 1, 4, "expected 'key: value'"),
        ("a: [1] x\n", 1, 8, "unexpected content after flow collection"),
        ("a: .inf\n", 1, 4, "non-finite number not allowed"),
        ("a: -.NaN\n", 1, 4, "non-finite number not allowed"),
        ("a: 1e999\n", 1, 4, "non-finite number not allowed"),
        ("- a\n", 1, 1, "document must be a mapping"),
        ("# only a comment\n", 1, 1, "document must be a mapping"),
        ("--- x\n", 1, 1, "document must be a mapping"),
        ("a: @x\n", 1, 4, "unsupported YAML feature: reserved indicator '@'"),
        ("a: |\n    x\n  y\n", 3, 3, "bad indentation: expected 4 spaces, found 2"),
    ],
)
def test_documented_errors_carry_line_and_column(text: str, line: int, column: int, message: str) -> None:
    error = _error(text)
    assert (error.line, error.column) == (line, column)
    assert str(error) == f"c.yaml:{line}:{column}: {message}"
    assert error.code == "yaml_error"
    assert error.exit_code == 4
    assert error.details == {"source": "c.yaml", "line": line, "column": column, "problem": message}


@pytest.mark.parametrize(
    ("text", "line", "column", "message"),
    [
        ('{"a": NaN}', 1, 7, "non-finite number not allowed"),
        ('{"a":\n 1e999}', 2, 2, "non-finite number not allowed"),
        ('{"a": 1,}', 1, 9, "invalid JSON: Expecting property name enclosed in double quotes"),
    ],
)
def test_json_errors(text: str, line: int, column: int, message: str) -> None:
    error = _error(text)
    assert str(error) == f"c.yaml:{line}:{column}: {message}"


def test_invalid_utf8_is_refused_at_its_line() -> None:
    with pytest.raises(YamlError) as raised:
        load_bytes(b"a: 1\nb: \xff\n", source="c.yaml")
    assert str(raised.value) == "c.yaml:2:4: file is not valid UTF-8"
