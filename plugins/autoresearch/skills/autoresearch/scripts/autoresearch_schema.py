"""Table-driven checks of parsed YAML documents: types, choices, bounds, defaults, unknown keys.

A refusal is a `ConfigError` with the caller's code (`contract_invalid`, `profile_invalid`,
`retro_profile_invalid`) and `details = {"field": dotted.path, "problem": text}`.
"""

import copy
import math
from dataclasses import dataclass
from typing import Any, NoReturn

from autoresearch_errors import ConfigError

REQUIRED: Any = object()


@dataclass(frozen=True)
class Field:
    """One key: its kind, default (REQUIRED when it has none) and value rules."""

    kind: str  # str, int, number, bool, strs, map, list, any
    default: Any = REQUIRED
    choices: tuple[Any, ...] = ()
    minimum: float | None = None
    exclusive: bool = False
    nullable: bool = False


def fail(code: str, field: str, problem: str) -> NoReturn:
    raise ConfigError(code, f"{field}: {problem}", {"field": field, "problem": problem})


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


KINDS = {
    "str": lambda value: isinstance(value, str) and value.strip() != "",
    "int": lambda value: type(value) is int,
    "number": _is_number,
    "bool": lambda value: type(value) is bool,
    "strs": lambda value: isinstance(value, list) and all(isinstance(item, str) and item for item in value),
    "map": lambda value: isinstance(value, dict),
    "list": lambda value: isinstance(value, list),
    "any": lambda value: True,
}
KIND_NAMES = {
    "str": "a non-empty string",
    "int": "an integer",
    "number": "a finite number",
    "bool": "true or false",
    "strs": "a list of non-empty strings",
    "map": "a mapping",
    "list": "a list",
}


def check_value(value: Any, rule: Field, field: str, code: str) -> Any:
    """`value` after its kind, choice and bound checks."""
    if not KINDS[rule.kind](value):
        fail(code, field, f"must be {KIND_NAMES[rule.kind]}")
    if rule.choices and value not in rule.choices:
        fail(code, field, "must be one of " + ", ".join(str(choice) for choice in rule.choices))
    if rule.minimum is not None:
        low = rule.minimum
        if value < low or (rule.exclusive and value == low):
            fail(code, field, f"must be {'above' if rule.exclusive else 'at least'} {low:g}")
    return value


def mapping(raw: Any, field: str, code: str) -> dict[str, Any]:
    """`raw` as a mapping; None (an empty YAML block) is an empty one."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        fail(code, field.rstrip(".") or "document", "must be a mapping")
    return raw


def apply(raw: Any, spec: dict[str, Field], *, code: str, path: str = "") -> dict[str, Any]:
    """The checked mapping with every default filled; unknown keys are refused (typo protection)."""
    document = mapping(raw, path, code)
    unknown = sorted(set(document) - set(spec))
    if unknown:
        fail(code, path + unknown[0], "unknown key")
    result: dict[str, Any] = {}
    for name, rule in spec.items():
        value = document.get(name)
        if value is None and not (rule.nullable and name in document):
            if rule.default is REQUIRED:
                fail(code, path + name, "required")
            result[name] = copy.deepcopy(rule.default)
            continue
        result[name] = None if value is None else check_value(value, rule, path + name, code)
    return result


def unique(names: list[str], field: str, code: str) -> None:
    seen: set[str] = set()
    for name in names:
        if name in seen:
            fail(code, field, f"duplicate name {name!r}")
        seen.add(name)
