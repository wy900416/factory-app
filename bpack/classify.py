"""Change scopes, known deviations, and four-class diff classification."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import yaml

from bpack.compare import Difference, compare
from bpack.corpus import Trace
from bpack.validate import safe_load_yaml

CHANGE_STATUSES = {"proposed", "accepted", "rejected"}
KD_REQUIRED = (
    "id", "system", "behaviors", "symptom", "repro", "why_excluded", "risk",
    "owner", "review_by",
)
KD_STATUSES = {"open", "closed"}
MATCH_KEYS = {"path", "contains", "regex", "equals"}
MATCH_OPERATORS = ("contains", "regex", "equals")

CLEAN = "clean"
REGRESSION = "regression"
DECLARED_CHANGE = "declared change"
AMBIGUITY = "ambiguity"
KNOWN_DEVIATION = "known deviation"
CLASSES = (CLEAN, REGRESSION, DECLARED_CHANGE, AMBIGUITY, KNOWN_DEVIATION)


class ChangeError(ValueError):
    pass


class DeviationError(ValueError):
    def __init__(self, errors):
        if isinstance(errors, str):
            errors = [errors]
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class ClassificationError(ValueError):
    pass


@dataclass(frozen=True)
class Change:
    change: str
    pack: str
    boundary: str
    behaviors: frozenset[str]
    status: str
    reason: str = ""
    owner: str = ""
    declared_at: str | None = None

    @property
    def approved(self) -> bool:
        return self.status == "accepted"


def change_from_dict(data: dict) -> Change:
    if not isinstance(data, dict):
        raise ChangeError(f"change must be an object, got {type(data).__name__}")
    errors: list[str] = []
    for field in ("change", "pack", "boundary", "behaviors", "status"):
        if not data.get(field):
            errors.append(f"missing `{field}`")
    status = data.get("status")
    if status not in CHANGE_STATUSES:
        errors.append(f"status must be one of {sorted(CHANGE_STATUSES)}, got {status!r}")
    behaviors = data.get("behaviors")
    if not isinstance(behaviors, list) or not behaviors or not all(isinstance(b, str) and b for b in behaviors):
        errors.append("behaviors must be a non-empty list of behavior ids")
        behaviors = []
    if len(set(behaviors)) != len(behaviors):
        errors.append("behaviors must not contain duplicates")
    if errors:
        raise ChangeError("; ".join(errors))
    return Change(
        change=str(data["change"]),
        pack=str(data["pack"]),
        boundary=str(data["boundary"]),
        behaviors=frozenset(behaviors),
        status=str(status),
        reason=str(data.get("reason", "")),
        owner=str(data.get("owner", "")),
        declared_at=str(data["declared_at"]) if data.get("declared_at") is not None else None,
    )


def load_change(path: str | Path) -> Change:
    try:
        data = safe_load_yaml(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ChangeError(f"{path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ChangeError(f"{path}: invalid YAML ({exc})") from exc
    return change_from_dict(data)


@dataclass(frozen=True)
class Deviation:
    id: str
    system: str
    symptom: str
    repro: str
    why_excluded: str
    risk: str
    owner: str
    review_by: date
    status: str = "open"
    behaviors: tuple[str, ...] = ()
    traces: tuple[str, ...] = ()
    match: dict | None = None

    def due(self, today: date) -> bool:
        return self.status == "open" and self.review_by <= today


def _as_date(value) -> date:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    raise ValueError(f"not a date: {value!r}")


def _check_traces(value, where: str) -> tuple[tuple[str, ...], list[str]]:
    if value is None:
        return (), []
    if not isinstance(value, list) or not value or not all(isinstance(i, str) and i for i in value):
        return (), [f"{where}: traces must be a non-empty list of trace ids"]
    if len(set(value)) != len(value):
        return (), [f"{where}: traces must not contain duplicates"]
    return tuple(value), []


def _check_match(value, where: str) -> tuple[dict | None, list[str]]:
    if not isinstance(value, dict):
        return None, [f"{where}: match must be a mapping"]
    unknown = sorted(set(value) - MATCH_KEYS)
    errors = [f"{where}: unknown match key(s): {', '.join(unknown)}"] if unknown else []
    path = value.get("path")
    if not isinstance(path, str) or not path:
        errors.append(f"{where}: match needs a non-empty `path`")
    if not [key for key in MATCH_OPERATORS if key in value]:
        errors.append(f"{where}: match needs one of {', '.join(MATCH_OPERATORS)}")
    for key in ("contains", "regex"):
        if key not in value:
            continue
        if not isinstance(value[key], str) or not value[key]:
            errors.append(f"{where}: match.{key} must be a non-empty string")
        elif key == "regex":
            try:
                re.compile(value[key])
            except re.error as exc:
                errors.append(f"{where}: match.regex is invalid ({exc})")
    return (dict(value) if not errors else None), errors


def load_deviations(path: str | Path) -> list[Deviation]:
    try:
        data = safe_load_yaml(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise DeviationError([f"{path}: {exc}"]) from exc
    except yaml.YAMLError as exc:
        raise DeviationError([f"{path}: invalid YAML ({exc})"]) from exc
    if not isinstance(data, list):
        raise DeviationError([f"{path}: expected a list of entries"])

    errors: list[str] = []
    deviations: list[Deviation] = []
    seen: set[str] = set()
    for index, entry in enumerate(data):
        where = f"{path}[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{where}: expected a mapping")
            continue
        missing = [field for field in KD_REQUIRED if not entry.get(field)]
        if missing:
            errors.append(f"{where}: missing {', '.join(missing)}")
            continue
        kd_id = str(entry["id"])
        if kd_id in seen:
            errors.append(f"{where}: duplicate id {kd_id!r}")
        seen.add(kd_id)
        status = str(entry.get("status", "open"))
        if status not in KD_STATUSES:
            errors.append(f"{where}: status must be one of {sorted(KD_STATUSES)}, got {status!r}")
        behaviors_raw = entry.get("behaviors")
        if not isinstance(behaviors_raw, list) or not behaviors_raw or not all(
            isinstance(item, str) and item for item in behaviors_raw
        ):
            errors.append(f"{where}: behaviors must be a non-empty list of behavior ids")
            continue
        try:
            review_by = _as_date(entry["review_by"])
        except (ValueError, TypeError) as exc:
            errors.append(f"{where}: review_by: {exc}")
            continue
        traces, trace_errors = _check_traces(entry.get("traces"), where)
        errors.extend(trace_errors)
        match = None
        match_errors: list[str] = []
        if "match" in entry:
            match, match_errors = _check_match(entry["match"], where)
            errors.extend(match_errors)
        if trace_errors or match_errors:
            continue
        deviations.append(Deviation(
            id=kd_id,
            system=str(entry["system"]),
            symptom=str(entry["symptom"]),
            repro=str(entry["repro"]),
            why_excluded=str(entry["why_excluded"]),
            risk=str(entry["risk"]),
            owner=str(entry["owner"]),
            review_by=review_by,
            status=status,
            behaviors=tuple(behaviors_raw),
            traces=traces,
            match=match,
        ))
    if errors:
        raise DeviationError(errors)
    return deviations


def known_deviation_entries(
    path: str | Path | None,
    *,
    all_traces: list[Trace],
    boundary: dict,
    behavior_ids: set[str],
    today: date,
) -> list[dict]:
    if not path:
        return []
    trace_ids = {trace.id for trace in all_traces}
    comparator_paths = {
        str(spec.get("path"))
        for spec in boundary.get("comparators") or []
        if isinstance(spec, dict) and spec.get("path")
    }
    known: list[dict] = []
    current_system = str(boundary.get("system") or "")
    for deviation in load_deviations(path):
        if deviation.status != "open":
            continue
        dev_system = str(deviation.system or "").split("@", 1)[0]
        if current_system and dev_system and dev_system != current_system:
            continue
        unknown_behaviors = sorted(set(deviation.behaviors) - behavior_ids)
        if unknown_behaviors:
            raise ClassificationError(
                f"known deviation {deviation.id}: behavior(s) not in the pack: {unknown_behaviors}"
            )
        if deviation.traces:
            unknown_traces = sorted(set(deviation.traces) - trace_ids)
            if unknown_traces:
                raise ClassificationError(
                    f"known deviation {deviation.id}: trace(s) not in the corpus: {unknown_traces}"
                )
        if deviation.match is not None:
            match_path = deviation.match.get("path")
            if match_path not in comparator_paths:
                raise ClassificationError(
                    f"known deviation {deviation.id}: match.path {match_path!r} is not a declared comparator"
                )
        if deviation.due(today):
            raise DeviationError(
                f"known deviation {deviation.id} is due for review (review_by {deviation.review_by})"
            )
        known.append({
            "id": deviation.id,
            "behaviors": list(deviation.behaviors),
            "traces": list(deviation.traces),
            "match": deviation.match,
        })
    return known


@dataclass(frozen=True)
class TraceResult:
    trace_id: str
    behavior: str
    klass: str
    action: str
    differences: tuple[Difference, ...] = ()
    change: str | None = None
    known_deviation: str | None = None

    @property
    def clean(self) -> bool:
        return self.klass == CLEAN


@dataclass(frozen=True)
class Report:
    boundary: str
    pack: str | None
    change: str | None
    change_status: str | None
    results: tuple[TraceResult, ...]
    require_accepted: bool = True
    available_traces: int | None = None

    def summary(self) -> dict[str, int]:
        counts = Counter(result.klass for result in self.results)
        return {klass: counts.get(klass, 0) for klass in CLASSES}

    def has_regressions(self) -> bool:
        return any(result.klass == REGRESSION for result in self.results)

    @property
    def has_unapproved_changes(self) -> bool:
        return (
            self.change_status is not None
            and self.change_status != "accepted"
            and any(result.klass == DECLARED_CHANGE for result in self.results)
        )

    @property
    def exit_code(self) -> int:
        if self.has_regressions():
            return 1
        if self.require_accepted and self.has_unapproved_changes:
            return 1
        return 0

    def to_dict(self) -> dict:
        data = {
            "boundary": self.boundary,
            "pack": self.pack,
            "change": self.change,
            "change_status": self.change_status,
            "require_accepted": self.require_accepted,
            "unapproved": self.has_unapproved_changes,
            "exit_code": self.exit_code,
            "summary": self.summary(),
            "results": [{
                "trace": result.trace_id,
                "behavior": result.behavior,
                "class": result.klass,
                "action": result.action,
                "change": result.change,
                "known_deviation": result.known_deviation,
                "differences": [asdict(diff) for diff in result.differences],
            } for result in self.results],
        }
        if self.available_traces is not None:
            data["selection"] = {
                "selected": len(self.results),
                "total": self.available_traces,
            }
        return data

    def to_markdown(self) -> str:
        traces = len(self.results)
        trace_count = (
            f"{traces}/{self.available_traces} (filtered)"
            if self.available_traces is not None and self.available_traces != traces
            else str(traces)
        )
        lines = [
            "# Diff report",
            "",
            "| field | value |",
            "|---|---|",
            f"| boundary | `{self.boundary}` |",
            f"| pack | `{self.pack or '-'}` |",
            f"| change | `{self.change or '-'}` ({self.change_status or '-'}) |",
            f"| traces | {trace_count} |",
            f"| exit code | {self.exit_code} |",
            "",
            "| trace | behavior | class | action | detail |",
            "|---|---|---|---|---|",
        ]
        for result in self.results:
            detail = result.differences[0].detail if result.differences else "-"
            detail = detail.replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| {result.trace_id} | {result.behavior} | {result.klass} | "
                f"{result.action} | {detail} |"
            )
        return "\n".join(lines) + "\n"


def _known_deviations(value: Sequence[dict]) -> list[dict]:
    entries: list[dict] = []
    for entry in value:
        if not isinstance(entry, dict):
            raise ClassificationError("known deviation entries must be objects")
        kd_id = entry.get("id")
        behaviors = entry.get("behaviors")
        if not kd_id or not isinstance(behaviors, list) or not behaviors:
            raise ClassificationError("known deviation entries need `id` and `behaviors`")
        traces = entry.get("traces") or []
        match = entry.get("match")
        entries.append({
            "id": kd_id,
            "behaviors": frozenset(str(item) for item in behaviors),
            "traces": frozenset(str(item) for item in traces),
            "match": match,
        })
    return entries


def _difference_matches(difference: Difference, match: dict) -> bool:
    if difference.path != match["path"]:
        return False
    actual = difference.actual
    if "contains" in match and str(match["contains"]) not in str(actual):
        return False
    if "regex" in match and re.search(str(match["regex"]), str(actual)) is None:
        return False
    if "equals" in match and actual != match["equals"]:
        return False
    return True


def _matching_deviation(trace: Trace, differences: Sequence[Difference], entries: Sequence[dict]) -> dict | None:
    for entry in entries:
        if trace.behavior not in entry["behaviors"]:
            continue
        if entry["traces"] and trace.id not in entry["traces"]:
            continue
        match = entry["match"]
        if match is None or all(_difference_matches(difference, match) for difference in differences):
            return entry
    return None


def classify(
    traces: Sequence[Trace],
    actuals: Mapping[str, dict],
    comparators: Sequence[dict],
    *,
    behavior_comparators: Mapping[str, Sequence[dict]] | None = None,
    change: Change | None = None,
    divergences: Mapping[str, Sequence[Difference]] | None = None,
    known_deviations: Sequence[dict] = (),
    pack: str | None = None,
    require_accepted: bool = True,
    known_behaviors: Iterable[str] | None = None,
    total_traces: int | None = None,
) -> Report:
    if not traces:
        raise ClassificationError("no traces to classify")
    trace_ids = [trace.id for trace in traces]
    if len(set(trace_ids)) != len(trace_ids):
        raise ClassificationError("duplicate trace ids in the corpus")
    expected = set(trace_ids)
    supplied = set(actuals)
    if expected - supplied:
        raise ClassificationError(f"missing actual observation(s): {sorted(expected - supplied)}")
    if supplied - expected:
        raise ClassificationError(f"unexpected actual observation(s): {sorted(supplied - expected)}")

    boundary = traces[0].boundary
    for trace in traces:
        if trace.boundary != boundary:
            raise ClassificationError(
                f"trace {trace.id}: boundary {trace.boundary!r} does not match {boundary!r}"
            )
    if change is not None:
        if change.boundary != boundary:
            raise ClassificationError(
                f"change {change.change}: boundary {change.boundary!r} does not match {boundary!r}"
            )
        behaviors = (
            {str(behavior) for behavior in known_behaviors}
            if known_behaviors is not None
            else {trace.behavior for trace in traces}
        )
        unknown = change.behaviors - behaviors
        if unknown:
            raise ClassificationError(
                f"change {change.change}: behavior(s) not in the corpus: {sorted(unknown)}"
            )

    kd_entries = _known_deviations(known_deviations)
    divergences = divergences or {}
    results: list[TraceResult] = []

    for trace in traces:
        active_comparators = (
            list(behavior_comparators[trace.behavior])
            if behavior_comparators is not None and trace.behavior in behavior_comparators
            else list(comparators)
        )
        differences = tuple(compare(trace.outbound, actuals[trace.id], active_comparators))
        divergence = tuple(divergences.get(trace.id, ()))

        if divergence:
            results.append(TraceResult(
                trace.id, trace.behavior, AMBIGUITY, "open behavior question",
                divergence, change=change.change if change else None,
            ))
        elif not differences:
            results.append(TraceResult(trace.id, trace.behavior, CLEAN, "none"))
        elif change is not None and trace.behavior in change.behaviors:
            results.append(TraceResult(
                trace.id, trace.behavior, DECLARED_CHANGE,
                "accept" if change.approved else "hold",
                differences, change=change.change,
            ))
        else:
            deviation = _matching_deviation(trace, differences, kd_entries)
            if deviation is not None:
                results.append(TraceResult(
                    trace.id, trace.behavior, KNOWN_DEVIATION, "record",
                    differences, known_deviation=deviation["id"],
                ))
            else:
                results.append(TraceResult(
                    trace.id, trace.behavior, REGRESSION, "block", differences,
                    change=change.change if change else None,
                ))

    return Report(
        boundary=boundary,
        pack=pack or (change.pack if change else None),
        change=change.change if change else None,
        change_status=change.status if change else None,
        results=tuple(results),
        require_accepted=require_accepted,
        available_traces=total_traces,
    )
