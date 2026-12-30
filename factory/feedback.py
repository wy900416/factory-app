"""Translate gate reports, contract checks, and violations into compact Agent feedback."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from factory.gate import CheckReport, ContractCheckReport, GateReport


@dataclass(frozen=True)
class FeedbackBundle:
    text: str
    signature: str
    failed_checks: tuple[str, ...]


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix = "\n... [truncated]\n"
    suffix_bytes = suffix.encode("utf-8")
    if max_bytes <= len(suffix_bytes):
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    clipped = encoded[: max_bytes - len(suffix_bytes)].decode("utf-8", errors="ignore")
    return clipped.rstrip() + suffix


def _compact_value(value: Any, limit: int = 240) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    text = text.replace("\n", "\\n")
    return (text[: limit - 3] + "...") if len(text) > limit else text


def build_violation_feedback(violations: Sequence[str], *, history_rewritten: bool = False) -> str:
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
    lines += ["", "Implement the required behavior solely inside non-protected application code."]
    return "\n".join(lines) + "\n"


def _format_trace_diffs(check_report: CheckReport, *, max_traces: int = 6) -> list[str]:
    lines: list[str] = []
    failing = [res for res in check_report.results if res.get("class") in ("regression", "ambiguity")]
    for res in failing[:max_traces]:
        lines.append(f"  - `{res.get('trace', '?')}` ({res.get('behavior', '?')}, {res.get('class', 'regression')}):")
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
    failing = [check for check in report.checks if not check.ok]
    failed_names = tuple(check.name for check in failing)
    sig_parts: list[str] = []
    lines = ["## Gate Feedback (Only Failing Checks)", ""]

    if repeat_count >= 2:
        lines += [
            "> **Note:** The exact same failure set repeated in consecutive attempts. "
            "Step back, inspect the root cause, and try a different approach.",
            "",
        ]

    for check in failing:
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
    return FeedbackBundle(text=text, signature=signature, failed_checks=failed_names)


def contract_check_issues(report: ContractCheckReport, *, max_items: int = 20) -> list[str]:
    """Return formatted contract check error/warning messages for logging and signatures."""
    items: list[str] = []
    for feat in report.raw.get("features") or []:
        fid = feat.get("feature", "?")
        for issue in feat.get("issues") or []:
            items.append(f"[{fid}:{issue.get('level', 'error')}] {issue.get('message', '')}")
    for issue in report.raw.get("changes") or []:
        items.append(f"[changes:{issue.get('level', 'error')}] {issue.get('message', '')}")
    return items[:max_items]


def contract_check_signature(report: ContractCheckReport) -> str:
    """Stable hash of contract validation issues for stuck-loop detection."""
    parts: list[str] = []
    for feat in report.raw.get("features") or []:
        fid = feat.get("feature", "?")
        for issue in feat.get("issues") or []:
            if issue.get("level", "error") == "error":
                parts.append(f"{fid}:{issue.get('code', '')}:{issue.get('message', '')}")
    for issue in report.raw.get("changes") or []:
        if issue.get("level", "error") == "error":
            parts.append(f"changes:{issue.get('code', '')}:{issue.get('message', '')}")
    if not parts:
        return ""
    return hashlib.sha256("|".join(sorted(parts)).encode("utf-8")).hexdigest()[:16]


def summarize_contract_check(report: ContractCheckReport, *, max_bytes: int = 6144, repeat_count: int = 0) -> str:
    lines = [
        f"## Contract Check Failed ({report.errors} error(s), {report.warnings} warning(s))",
        "",
    ]
    if repeat_count >= 2:
        lines += [
            "> **Note:** The exact same contract validation errors repeated in consecutive attempts. "
            "Re-read the schema rules and worked example carefully and fix every listed error.",
            "",
        ]
    for feat in report.raw.get("features") or []:
        fid = feat.get("feature", "?")
        for issue in feat.get("issues") or []:
            lines.append(f"- [{fid}:{issue.get('level', 'error')}] {issue.get('message', '')}")
    for issue in report.raw.get("changes") or []:
        lines.append(f"- [changes:{issue.get('level', 'error')}] {issue.get('message', '')}")
    lines += ["", "Fix every reported contract issue without loosening comparators."]
    return _truncate_utf8("\n".join(lines).rstrip() + "\n", max_bytes=max_bytes)


def summarize_adopt_replay_failure(
    stage: str,
    *,
    check_report: CheckReport | None = None,
    errors: Sequence[str] = (),
    max_bytes: int = 6144,
    repeat_count: int = 0,
) -> FeedbackBundle:
    """Build compact repair feedback when an ADOPT baseline replay check fails."""
    lines = [f"## Baseline Verification Failed ({stage})", ""]
    if repeat_count >= 2:
        lines += [
            "> **Note:** The exact same baseline verification failure repeated in consecutive attempts. "
            "Inspect the actual baseline implementation behavior and runner configuration carefully.",
            "",
        ]
    sig_parts: list[str] = [stage]
    if check_report is not None:
        trace_lines = _format_trace_diffs(check_report)
        if trace_lines:
            lines.append("Your contract passed schema validation, but live replay against the baseline failed:")
            lines.extend(trace_lines)
            for res in check_report.results:
                if res.get("class") in ("regression", "ambiguity"):
                    diffs = res.get("differences") or []
                    first_path = diffs[0].get("path", "") if diffs else ""
                    sig_parts.append(f"{res.get('trace', '?')}:{res.get('class', '')}:{first_path}")
        else:
            lines.append("Baseline replay reported a non-zero exit code without diff details.")
        lines += [
            "",
            "Either update `corpus.jsonl` expected `outbound` / `runner.yaml` to match the real baseline behavior, "
            "or record a confirmed legacy defect in `ledger/known-deviations.yaml`.",
        ]
    else:
        for err in list(errors)[:15]:
            compact = _compact_value(err, limit=300)
            lines.append(f"- {compact}")
            sig_parts.append(compact)
        if len(errors) > 15:
            lines.append(f"- ... and {len(errors) - 15} more error(s)")
        if stage == "reconcile":
            lines += [
                "",
                "Ensure every declared upstream operation (`commands` / `routes` / `topics`), outcome, behavior, and store "
                "matches the real implementation and has corpus coverage.",
            ]
        elif stage == "discriminating":
            lines += [
                "",
                "Strengthen the public traces for the failing behavior(s) so they kill the listed trivial stub(s), "
                "or ensure mapped integration tests (`verifier: test-adapter`) contain genuine assertions.",
            ]
        elif stage == "test-adapter":
            lines += [
                "",
                "Ensure `runner.yaml` `test_command` runs and passes every mapped `ClassName#methodName` test, "
                "and ensure every mapped test method contains genuine non-vacuous assertions exercising the "
                "behavior's declared `operation`.",
            ]

    signature = hashlib.sha256("|".join(sorted(sig_parts)).encode("utf-8")).hexdigest()[:16]
    text = _truncate_utf8("\n".join(lines).rstrip() + "\n", max_bytes=max_bytes)
    return FeedbackBundle(text=text, signature=signature, failed_checks=(stage,))


def summarize_coverage_failure(
    kind: str,
    *,
    errors: Sequence[str] = (),
    exclusions: Sequence[str] = (),
    warnings: Sequence[str] = (),
    max_bytes: int = 6144,
    repeat_count: int = 0,
) -> FeedbackBundle:
    """Build repair feedback when business coverage is incomplete or scope was reduced."""
    title_map = {
        "coverage": "Business Coverage Completeness Failed (Missing Business Paths)",
        "scope_shrinking": "Verification Scope Reduction Blocked",
        "unilateral_exclusion": "Unauthorized Business Path Exclusion Blocked",
    }
    lines = [f"## {title_map.get(kind, 'Coverage Check Failed')}", ""]
    if repeat_count >= 2:
        lines += [
            "> **Note:** The exact same coverage / scope violation repeated in consecutive attempts. "
            "Do NOT shrink the contract or drop protocols/endpoints; add executable behaviors and traces.",
            "",
        ]
    sig_parts: list[str] = [kind]
    for err in list(errors)[:20]:
        compact = _compact_value(err, limit=300)
        lines.append(f"- {compact}")
        sig_parts.append(compact)
    for ex in list(exclusions)[:15]:
        compact = _compact_value(ex, limit=300)
        lines.append(f"- {compact}")
        sig_parts.append(compact)
    for warn in list(warnings)[:8]:
        lines.append(f"- [note] {_compact_value(warn, limit=260)}")

    lines.append("")
    if kind == "scope_shrinking":
        lines.append(
            "You removed previously declared protocols, operations, requirements (`FR-*`), or behaviors to make "
            "checks pass. Restore the full scope and fix the failing traces or `runner.yaml` instead."
        )
    elif kind == "unilateral_exclusion":
        lines.append(
            "Do NOT unilaterally exclude discovered business operations in `boundary.exclude` or excuse behaviors via "
            "`ledger/known-deviations.yaml` without human authorization. Either verify those business paths with "
            "executable traces, or record an unchecked `- [ ] Exclude <operation>: <reason>?` item under "
            "`## Open questions` in `spec.md` for human sign-off."
        )
    else:
        lines.append(
            "Every discovered business protocol, operation, and declared `FR-*` requirement must be covered by "
            "at least one `BEH-*` behavior and executable trace in `corpus.jsonl` (or explicitly raised under "
            "`## Open questions` in `spec.md` if human exclusion sign-off is required)."
        )

    signature = hashlib.sha256("|".join(sorted(sig_parts)).encode("utf-8")).hexdigest()[:16]
    text = _truncate_utf8("\n".join(lines).rstrip() + "\n", max_bytes=max_bytes)
    return FeedbackBundle(text=text, signature=signature, failed_checks=(kind,))
