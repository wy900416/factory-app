"""Comparator registry: exact, normalized, invariant, membership, distributional, sequence."""

from __future__ import annotations

import functools
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

MODES = frozenset({
    "exact", "normalized", "invariant", "membership", "distributional", "sequence",
})

NORMALIZERS: dict[str, Callable[[Any, dict], Any]] = {}
CHECKS: dict[str, Callable[[Any, dict], tuple[bool, str]]] = {}


class ComparatorError(ValueError):
    """A comparator declaration or observation is unusable."""


@dataclass(frozen=True)
class Difference:
    path: str
    mode: str
    expected: Any
    actual: Any
    detail: str

    def __str__(self) -> str:
        return f"{self.path} ({self.mode}): {self.detail}"


def normalizer(name: str):
    def register(fn: Callable[[Any, dict], Any]):
        NORMALIZERS[name] = fn
        return fn
    return register


def checker(name: str):
    def register(fn: Callable[[Any, dict], tuple[bool, str]]):
        CHECKS[name] = fn
        return fn
    return register


ISO_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})"
)


@normalizer("mask-timestamp")
def mask_timestamp(value: Any, spec: dict) -> Any:
    if not isinstance(value, str):
        raise ComparatorError(
            f"{spec.get('path')}: mask-timestamp needs a string, got {type(value).__name__}"
        )
    return ISO_TIMESTAMP.sub("<ts>", value)


@functools.lru_cache(maxsize=64)
def _json_field_pattern(field: str) -> re.Pattern[str]:
    return re.compile(r'("' + re.escape(field) + r'"\s*:\s*)"(?:[^"\\]|\\.)*"')


@normalizer("mask-json-field")
def mask_json_field(value: Any, spec: dict) -> Any:
    """Mask one field's value in the first JSON line, leaving every other byte alone."""
    if not isinstance(value, str):
        raise ComparatorError(
            f"{spec.get('path')}: mask-json-field needs a string, got {type(value).__name__}"
        )
    field = spec.get("field")
    if not field or not isinstance(field, str):
        raise ComparatorError(f"{spec.get('path')}: mask-json-field needs a `field` name")
    line, sep, rest = value.partition("\n")
    return _json_field_pattern(field).sub(r'\1"<ts>"', line, count=1) + sep + rest


@checker("unique")
def check_unique(value: Any, spec: dict) -> tuple[bool, str]:
    if not isinstance(value, list):
        return False, f"expected a list, got {type(value).__name__}"
    seen: set[str] = set()
    for item in value:
        key = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if key in seen:
            return False, f"duplicate item {item!r}"
        seen.add(key)
    return True, "all items are unique"


@checker("sorted")
def check_sorted(value: Any, spec: dict) -> tuple[bool, str]:
    if not isinstance(value, list):
        return False, f"expected a list, got {type(value).__name__}"
    try:
        ok = value == sorted(value)
    except TypeError as exc:
        return False, f"items are not comparable: {exc}"
    return (True, "sorted") if ok else (False, "not sorted")


@checker("non-empty")
def check_non_empty(value: Any, spec: dict) -> tuple[bool, str]:
    ok = bool(value)
    return ok, "non-empty" if ok else "empty"


UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
BASE62_6_RE = re.compile(r"^[0-9A-Za-z]{6}$")


@checker("uuid")
def check_uuid(value: Any, spec: dict) -> tuple[bool, str]:
    ok = isinstance(value, str) and bool(UUID_RE.fullmatch(value))
    return ok, "uuid" if ok else f"not a uuid: {value!r}"


@checker("base62-6")
def check_base62(value: Any, spec: dict) -> tuple[bool, str]:
    ok = isinstance(value, str) and bool(BASE62_6_RE.fullmatch(value))
    return ok, "6-char base62" if ok else f"not a 6-char base62 value: {value!r}"


@checker("one-of")
def check_one_of(value: Any, spec: dict) -> tuple[bool, str]:
    values = spec.get("values")
    if not isinstance(values, list) or not values:
        return False, "one-of needs a non-empty `values` list"
    ok = value in values
    return ok, "allowed" if ok else f"{value!r} is not one of {values!r}"


NUMERIC_GATE = re.compile(r"(lt|le|gt|ge):(-?\d+(?:\.\d+)?)")


def _numeric_gate(rule: str) -> tuple[str, float] | None:
    match = NUMERIC_GATE.fullmatch(rule or "")
    if not match:
        return None
    return match.group(1), float(match.group(2))


def _passes_gate(value: float, gate: str, threshold: float) -> bool:
    return {
        "lt": value < threshold,
        "le": value <= threshold,
        "gt": value > threshold,
        "ge": value >= threshold,
    }[gate]


def resolve(observation: dict, path: str) -> Any:
    if not isinstance(observation, dict):
        raise ComparatorError(
            f"observation must be an object, got {type(observation).__name__}"
        )
    current: Any = observation
    parts = path.split(".")
    for idx, part in enumerate(parts):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, dict):
            remainder = ".".join(parts[idx:])
            if remainder in current:
                return current[remainder]
            raise ComparatorError(f"path {path!r} not found at segment {part!r}")
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            raise ComparatorError(f"path {path!r} not found at segment {part!r}")
    return current


def validate_comparator(spec: dict) -> None:
    if not isinstance(spec, dict):
        raise ComparatorError(f"comparator must be an object, got {type(spec).__name__}")
    path = spec.get("path")
    mode = spec.get("mode")
    rule = spec.get("rule")
    if not isinstance(path, str) or not path:
        raise ComparatorError("comparator.path must be a non-empty string")
    if mode not in MODES:
        raise ComparatorError(f"{path}: unknown mode {mode!r}")
    if mode == "exact" and rule:
        raise ComparatorError(f"{path}: exact comparator must not declare a rule")
    if mode != "exact" and not isinstance(rule, str):
        raise ComparatorError(f"{path}: mode {mode!r} needs a `rule`")
    if mode == "normalized" and rule not in NORMALIZERS:
        raise ComparatorError(f"{path}: unknown normalizer {rule!r}")
    if mode in {"invariant", "membership"} and rule not in CHECKS:
        raise ComparatorError(f"{path}: unknown {mode} rule {rule!r}")
    if mode == "sequence" and rule not in {"ordered", "multiset"}:
        raise ComparatorError(f"{path}: unknown sequence rule {rule!r}")
    if mode == "distributional" and _numeric_gate(rule) is None:
        raise ComparatorError(
            f"{path}: distributional rule must be lt/le/gt/ge:<number>, got {rule!r}"
        )
    if spec.get("clock") and not (spec.get("reason") and spec.get("owner")):
        raise ComparatorError(f"{path}: clock comparator needs `reason` and `owner`")


def comparators_for_behavior(boundary: dict, behavior: dict) -> list[dict]:
    """Return boundary comparator specs selected by `behavior.comparators`."""
    catalog: dict[str, list[dict]] = {}
    for spec in boundary.get("comparators") or []:
        if isinstance(spec, dict) and isinstance(spec.get("path"), str) and spec["path"]:
            catalog.setdefault(spec["path"], []).append(spec)
    paths = behavior.get("comparators")
    if not isinstance(paths, list) or not paths:
        return list(boundary.get("comparators") or [])
    selected: list[dict] = []
    seen_paths: set[str] = set()
    for raw_path in paths:
        path = str(raw_path)
        if path in seen_paths:
            continue
        seen_paths.add(path)
        if path not in catalog:
            raise ComparatorError(
                f"{behavior.get('id', '?')}: comparator {path!r} is not declared in the boundary"
            )
        selected.extend(catalog[path])
    return selected


def behavior_comparators_map(boundary: dict, pack: dict) -> dict[str, list[dict]]:
    """Build `{behavior_id: [comparator_spec, ...]}` projected from boundary.comparators."""
    mapping: dict[str, list[dict]] = {}
    for beh in pack.get("behaviors") or []:
        if isinstance(beh, dict) and beh.get("id"):
            mapping[str(beh["id"])] = comparators_for_behavior(boundary, beh)
    return mapping


def compare(expected: dict, actual: dict, comparators: list[dict]) -> list[Difference]:
    """Apply every comparator; return differences. Raises on unusable declarations."""
    differences: list[Difference] = []
    for spec in comparators:
        validate_comparator(spec)
        path = spec["path"]
        mode = spec["mode"]
        rule = spec.get("rule")
        expected_value = resolve(expected, path)
        actual_value = resolve(actual, path)

        if mode == "exact":
            if expected_value != actual_value:
                differences.append(Difference(
                    path, mode, expected_value, actual_value,
                    f"expected {expected_value!r}, got {actual_value!r}",
                ))
            continue

        if mode == "normalized":
            left = NORMALIZERS[rule](expected_value, spec)
            right = NORMALIZERS[rule](actual_value, spec)
            if left != right:
                differences.append(Difference(
                    path, mode, left, right,
                    f"{rule}: expected {left!r}, got {right!r}",
                ))
            continue

        if mode in {"invariant", "membership"}:
            ok, detail = CHECKS[rule](actual_value, spec)
            if not ok:
                differences.append(Difference(
                    path, mode, expected_value, actual_value, f"{rule}: {detail}",
                ))
            continue

        if mode == "distributional":
            gate, threshold = _numeric_gate(rule)  # type: ignore[misc]
            if not isinstance(actual_value, (int, float)):
                differences.append(Difference(
                    path, mode, expected_value, actual_value,
                    f"{rule}: actual is not numeric ({type(actual_value).__name__})",
                ))
            elif not _passes_gate(float(actual_value), gate, threshold):
                differences.append(Difference(
                    path, mode, expected_value, actual_value,
                    f"{rule}: actual {actual_value} does not satisfy {rule}",
                ))
            continue

        if rule == "ordered":
            if expected_value != actual_value:
                differences.append(Difference(
                    path, mode, expected_value, actual_value, "ordered: lists differ",
                ))
        elif rule == "multiset":
            left = sorted(json.dumps(x, sort_keys=True, ensure_ascii=False) for x in expected_value)
            right = sorted(json.dumps(x, sort_keys=True, ensure_ascii=False) for x in actual_value)
            if left != right:
                differences.append(Difference(
                    path, mode, expected_value, actual_value, "multiset: lists differ",
                ))
        else:  # pragma: no cover
            raise ComparatorError(f"{path}: unknown sequence rule {rule!r}")
    return differences
