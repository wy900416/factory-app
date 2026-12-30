"""Corpus check runner: boundary + pack + corpus -> classified diff report."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from bpack.classify import (
    CLEAN,
    REGRESSION,
    Report,
    TraceResult,
    classify,
    known_deviation_entries,
    load_change,
)
from bpack.compare import Difference, behavior_comparators_map
from bpack.corpus import CorpusError, Trace, load_corpus, select_traces
from bpack.runner import run_traces
from bpack.test_adapter import mapped_test_behaviors, trace_verified_behaviors
from bpack.validate import boundary_id


@dataclass
class CheckOutcome:
    report: Report
    actuals: dict[str, dict]
    traces: list[Trace]
    all_traces: list[Trace]
    boundary: dict
    pack: dict
    change: object | None
    known_deviations: list[dict]
    filters: dict


def load_actuals(path: str | Path) -> dict[str, dict]:
    actuals: dict[str, dict] = {}
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or "id" not in row or "actual" not in row:
            raise ValueError(f"{path}:{number}: expected {{'id': ..., 'actual': ...}}")
        actuals[row["id"]] = row["actual"]
    return actuals


def _check_declarative_invariants(
    traces: list[Trace],
    observations: Mapping[str, dict],
    pack: dict,
) -> dict[str, list[Difference]]:
    beh_invariants: dict[str, list[dict]] = {}
    for beh in pack.get("behaviors") or []:
        if not isinstance(beh, dict) or not beh.get("id"):
            continue
        items = [inv for inv in (beh.get("invariants") or []) if isinstance(inv, dict) and inv.get("type")]
        if items:
            beh_invariants[str(beh["id"])] = items
    if not beh_invariants:
        return {}

    failures: dict[str, list[Difference]] = {}
    for trace in traces:
        specs = beh_invariants.get(trace.behavior)
        if not specs:
            continue
        actual = observations.get(trace.id)
        if not isinstance(actual, dict):
            continue
        diffs: list[Difference] = []
        for spec in specs:
            inv_type = str(spec.get("type"))
            if inv_type == "exit_code_in":
                allowed = spec.get("values") or []
                exit_code = actual.get("exit_code")
                if exit_code not in allowed:
                    diffs.append(Difference(
                        f"invariant:{inv_type}", "invariant", allowed, exit_code,
                        f"exit_code {exit_code!r} not in {allowed!r}",
                    ))
            elif inv_type == "stdout_contains":
                needle = str(spec.get("value", ""))
                stdout = str(actual.get("stdout", ""))
                if needle not in stdout:
                    diffs.append(Difference(
                        f"invariant:{inv_type}", "invariant", needle, stdout[:80],
                        f"stdout missing required substring {needle!r}",
                    ))
            elif inv_type in ("stderr_empty_on_success", "no_stderr_on_success"):
                if actual.get("exit_code") == 0 and str(actual.get("stderr", "")):
                    diffs.append(Difference(
                        f"invariant:{inv_type}", "invariant", "", str(actual.get("stderr", ""))[:80],
                        "non-empty stderr on exit_code 0",
                    ))
            elif inv_type == "json_valid":
                stdout = str(actual.get("stdout", ""))
                try:
                    json.loads(stdout)
                except json.JSONDecodeError as exc:
                    diffs.append(Difference(
                        f"invariant:{inv_type}", "invariant", "valid JSON", stdout[:80],
                        f"stdout is not valid JSON: {exc.msg}",
                    ))
            else:
                diffs.append(Difference(
                    f"invariant:{inv_type}", "invariant", "known invariant type", inv_type,
                    f"unsupported declarative invariant type {inv_type!r}",
                ))
        if diffs:
            failures[trace.id] = diffs
    return failures


def evaluate_check(
    boundary: dict,
    pack: dict,
    corpus: str | Path,
    *,
    source: str | Path | None = None,
    interpreter: Sequence[str] | None = None,
    runner_config: dict | None = None,
    actuals: Mapping[str, dict] | None = None,
    root: str | Path = ".",
    change_path: str | Path | None = None,
    known_deviations_path: str | Path | None = None,
    allow_proposed: bool = False,
    today: date | None = None,
    trace_ids: list[str] | tuple[str, ...] = (),
    behaviors: list[str] | tuple[str, ...] = (),
    limit: int | None = None,
    subset: bool = False,
) -> CheckOutcome:
    all_traces = load_corpus(
        corpus, boundary=boundary, pack=pack, check_paths=True, root=root, subset=subset,
    )
    behavior_ids = {
        str(behavior.get("id"))
        for behavior in pack.get("behaviors") or []
        if isinstance(behavior, dict) and behavior.get("id")
    }
    adapter_behs = mapped_test_behaviors(pack)
    has_trace_behs = bool(trace_verified_behaviors(pack))

    if not all_traces and adapter_behs and not has_trace_behs and not trace_ids:
        # Pure `verifier: test-adapter` contract (0 direct corpus traces).
        change = load_change(change_path) if change_path else None
        empty_report = Report(
            boundary=boundary_id(boundary),
            pack=f"{pack['pack']}@{pack['version']}",
            change=change.change if change else None,
            change_status=change.status if change else None,
            results=(),
            require_accepted=not allow_proposed,
            available_traces=0,
        )
        return CheckOutcome(
            report=empty_report,
            actuals={},
            traces=[],
            all_traces=[],
            boundary=boundary,
            pack=pack,
            change=change,
            known_deviations=[],
            filters={
                "trace": list(trace_ids),
                "behavior": list(behaviors),
                "limit": limit,
                "allow_proposed": allow_proposed,
            },
        )

    traces = select_traces(
        all_traces,
        trace_ids=trace_ids,
        behaviors=behaviors,
        limit=limit,
        known_behaviors=behavior_ids,
    )
    if not traces:
        raise CorpusError(["0 traces selected/executed (fail-closed)"])
    selected_ids = {trace.id for trace in traces}
    if actuals is not None:
        if trace_ids or behaviors or limit is not None:
            observations = {tid: act for tid, act in actuals.items() if tid in selected_ids}
        else:
            observations = dict(actuals)
    elif source:
        observations = run_traces(
            source,
            traces,
            root,
            boundary=boundary,
            command_prefix=interpreter,
            runner_config=runner_config,
        )
    else:
        raise ValueError("one of --source or --actuals is required")

    change = load_change(change_path) if change_path else None
    check_day = today or date.today()
    known = known_deviation_entries(
        known_deviations_path,
        all_traces=all_traces,
        boundary=boundary,
        behavior_ids=behavior_ids,
        today=check_day,
    )
    beh_comps = behavior_comparators_map(boundary, pack)
    report = classify(
        traces,
        observations,
        boundary["comparators"],
        behavior_comparators=beh_comps,
        change=change,
        known_deviations=known,
        pack=f"{pack['pack']}@{pack['version']}",
        require_accepted=not allow_proposed,
        known_behaviors=behavior_ids,
        total_traces=len(all_traces),
    )
    inv_failures = _check_declarative_invariants(traces, observations, pack)
    if inv_failures:
        merged_results = []
        for res in report.results:
            extra = inv_failures.get(res.trace_id)
            if extra:
                merged_results.append(TraceResult(
                    trace_id=res.trace_id,
                    behavior=res.behavior,
                    klass=REGRESSION,
                    action="block",
                    differences=tuple(res.differences) + tuple(extra),
                    change=res.change,
                    known_deviation=None,
                ))
            else:
                merged_results.append(res)
        report = Report(
            boundary=report.boundary,
            pack=report.pack,
            change=report.change,
            change_status=report.change_status,
            results=tuple(merged_results),
            require_accepted=report.require_accepted,
            available_traces=report.available_traces,
        )
    return CheckOutcome(
        report=report,
        actuals=observations,
        traces=traces,
        all_traces=all_traces,
        boundary=boundary,
        pack=pack,
        change=change,
        known_deviations=known,
        filters={
            "trace": list(trace_ids),
            "behavior": list(behaviors),
            "limit": limit,
            "allow_proposed": allow_proposed,
        },
    )
