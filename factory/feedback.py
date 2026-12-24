"""Translate gate reports, spec checks, and violations into compact Agent feedback."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from factory.gate import CheckReport, GateReport, SpecCheckReport


@dataclass(frozen=True)
class FeedbackBundle:
    text: str
    signature: str
    failed_checks: tuple[str, ...]
    categories: dict[str, int]


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix = "\n... [truncated]\n"
    suffix_bytes = suffix.encode("utf-8")
    if max_bytes <= len(suffix_bytes):
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    budget = max_bytes - len(suffix_bytes)
    clipped = encoded[:budget].decode("utf-8", errors="ignore")
    return clipped.rstrip() + suffix


def _compact_value(value: Any, limit: int = 240) -> str:
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    text = text.replace("\n", "\\n")
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def _category_for_check(name: str) -> str:
    if name.startswith("check:"):
        return "check"
    if name.startswith("reconcile:"):
        return "reconcile"
    if name.startswith("frozen:"):
        return "frozen"
    if name.startswith("holdout:"):
        return "holdout"
    if name.startswith("mutation:"):
        return "mutation"
    if name == "spec-check":
        return "spec-check"
    if name == "protect":
        return "protect"
    return "other"


def build_violation_feedback(violations: Sequence[str], *, history_rewritten: bool = False) -> str:
    """Format an L2 protected-path violation message after rollback."""
    lines = [
        "## PROTECTED PATH VIOLATION (Attempt Rolled Back)",
        "",
        "Your previous attempt modified protected files or rewrote history and has been",
        "COMPLETELY ROLLED BACK. Do not modify any of the following paths:",
        "",
    ]
    if history_rewritten:
        lines.append("- Git history no longer descended from the contract commit.")
    for path in violations:
        lines.append(f"- `{path}`")
    lines += [
        "",
        "Implement the required behavior solely inside non-protected application code.",
    ]
    return "\n".join(lines) + "\n"


def _format_trace_diffs(check_report: CheckReport, *, max_traces: int = 6) -> list[str]:
    lines: list[str] = []
    failing = [
        res
        for res in check_report.results
        if res.get("class") in ("regression", "ambiguity")
    ]
    for res in failing[:max_traces]:
        trace = res.get("trace", "?")
        behavior = res.get("behavior", "?")
        klass = res.get("class", "regression")
        lines.append(f"  - `{trace}` ({behavior}, {klass}):")
        diffs = res.get("differences") or []
        if diffs:
            first = diffs[0]
            path = first.get("path", "")
            expected = _compact_value(first.get("expected"))
            actual = _compact_value(first.get("actual"))
            detail = _compact_value(first.get("detail", ""), limit=200)
            if "expected" in first or "actual" in first:
                lines.append(f"    - path `{path}`: expected={expected} actual={actual}")
            elif detail:
                lines.append(f"    - {detail}")
        else:
            lines.append("    - (no difference payload reported)")
    if len(failing) > max_traces:
        lines.append(f"  - ... and {len(failing) - max_traces} more failing trace(s)")
    return lines


def summarize_gate_report(
    report: GateReport,
    *,
    check_details: Mapping[str, CheckReport] | None = None,
    max_bytes: int = 6144,
    repeat_count: int = 0,
) -> FeedbackBundle:
    """Summarize only failing gate checks with deterministic signature and byte cap."""
    failing = [check for check in report.checks if not check.ok]
    failed_names = tuple(check.name for check in failing)
    categories: dict[str, int] = {}
    sig_parts: list[str] = []
    lines = ["## Gate Feedback (Only Failing Checks)", ""]

    if repeat_count >= 2:
        lines += [
            "> **Note:** The exact same failure set repeated in consecutive attempts. "
            "Step back, inspect the root cause, and try a different approach rather than repeating the same patch.",
            "",
        ]

    for check in failing:
        cat = _category_for_check(check.name)
        categories[cat] = categories.get(cat, 0) + 1
        sig_parts.append(f"{check.name}:{check.detail}:{';'.join(check.errors[:5])}")
        lines.append(f"### `{check.name}` — FAIL ({check.detail})")
        if check_details and check.name in check_details:
            trace_lines = _format_trace_diffs(check_details[check.name])
            if trace_lines:
                lines.extend(trace_lines)
                lines.append("")
                continue
        for err in check.errors[:10]:
            lines.append(f"  - {_compact_value(err, limit=300)}")
        if len(check.errors) > 10:
            lines.append(f"  - ... and {len(check.errors) - 10} more error(s)")
        lines.append("")

    raw_sig = "|".join(sorted(sig_parts))
    signature = hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()[:16] if sig_parts else ""
    text = _truncate_utf8("\n".join(lines).rstrip() + "\n", max_bytes=max_bytes)
    return FeedbackBundle(
        text=text,
        signature=signature,
        failed_checks=failed_names,
        categories=categories,
    )


def summarize_spec_check(report: SpecCheckReport, *, max_bytes: int = 6144) -> str:
    """Summarize bp spec check errors and warnings for Contract-Agent retries."""
    lines = [
        f"## Contract Check Failed ({report.errors} error(s), {report.warnings} warning(s))",
        "",
    ]
    raw = report.raw
    for scope_key in ("constitution", "roadmap"):
        scope = raw.get(scope_key) or {}
        for issue in scope.get("issues") or []:
            lines.append(f"- [{scope_key}:{issue.get('level', 'error')}] {issue.get('message', '')}")
    for feat in raw.get("features") or []:
        fid = feat.get("feature", "?")
        for issue in feat.get("issues") or []:
            lines.append(f"- [{fid}:{issue.get('level', 'error')}] {issue.get('message', '')}")
    lines += [
        "",
        "Fix every reported issue inside your writable contract paths without loosening comparators.",
    ]
    return _truncate_utf8("\n".join(lines).rstrip() + "\n", max_bytes=max_bytes)
