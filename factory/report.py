"""M5 metrics aggregation and report rendering across factory runs."""

from __future__ import annotations

import statistics
from typing import Any, Sequence

from factory.models import RunState


def summarize_runs(runs: Sequence[RunState], *, last_n: int | None = None) -> dict[str, Any]:
    """Compute delivery, retry, human-minutes, violation, failure, usage, timing, and mutation stats."""
    selected = list(runs[-last_n:]) if (last_n is not None and last_n > 0) else list(runs)
    by_status: dict[str, int] = {}
    by_mode: dict[str, int] = {}
    failure_categories: dict[str, int] = {}
    human_minutes_values: list[float] = []
    coding_attempts_values: list[int] = []
    contract_attempts_values: list[int] = []
    mutation_trend: list[dict[str, Any]] = []
    total_violations = 0
    total_tokens = 0
    total_cost_usd = 0.0
    stage_durations_total: dict[str, float] = {}

    for run in selected:
        by_status[run.status] = by_status.get(run.status, 0) + 1
        by_mode[run.mode] = by_mode.get(run.mode, 0) + 1
        total_violations += run.protected_violations
        if run.human_minutes > 0:
            human_minutes_values.append(run.human_minutes)
        coding_attempts_values.append(run.coding_attempts)
        contract_attempts_values.append(run.contract_attempts)
        for cat, count in run.gate_failure_categories.items():
            failure_categories[cat] = failure_categories.get(cat, 0) + count
        if run.mutation_score is not None:
            mutation_trend.append(
                {"run_id": run.run_id, "feature_id": run.feature_id, "score": run.mutation_score}
            )
        usage = run.usage_summary or {}
        tokens = usage.get("total_tokens")
        if isinstance(tokens, (int, float)):
            total_tokens += int(tokens)
        cost = usage.get("estimated_cost_usd")
        if isinstance(cost, (int, float)):
            total_cost_usd += float(cost)
        for stage, dur in (run.stage_durations or {}).items():
            if isinstance(dur, (int, float)):
                stage_durations_total[stage] = round(
                    stage_durations_total.get(stage, 0.0) + float(dur), 3
                )

    return {
        "total_runs": len(selected),
        "by_status": by_status,
        "by_mode": by_mode,
        "median_human_minutes": (
            round(statistics.median(human_minutes_values), 2) if human_minutes_values else 0.0
        ),
        "total_human_minutes": round(sum(human_minutes_values), 2),
        "avg_contract_attempts": (
            round(sum(contract_attempts_values) / len(selected), 2) if selected else 0.0
        ),
        "avg_coding_attempts": (
            round(sum(coding_attempts_values) / len(selected), 2) if selected else 0.0
        ),
        "protected_violations": total_violations,
        "gate_failure_categories": failure_categories,
        "mutation_trend": mutation_trend,
        "usage_summary": {
            "total_tokens": total_tokens,
            "estimated_cost_usd": round(total_cost_usd, 6),
        },
        "stage_durations": stage_durations_total,
    }


def format_report_markdown(summary: dict[str, Any]) -> str:
    """Render aggregated metrics as concise Markdown."""
    lines = [
        "# Factory Metrics Report",
        "",
        f"- **Runs analyzed:** {summary['total_runs']}",
        f"- **Median human minutes:** {summary['median_human_minutes']}",
        f"- **Total human minutes:** {summary['total_human_minutes']}",
        f"- **Avg contract attempts:** {summary['avg_contract_attempts']}",
        f"- **Avg coding attempts:** {summary['avg_coding_attempts']}",
        f"- **Protected-path violations:** {summary['protected_violations']}",
    ]
    usage = summary.get("usage_summary") or {}
    if usage.get("total_tokens") or usage.get("estimated_cost_usd"):
        lines.append(
            f"- **Total tokens:** {usage.get('total_tokens', 0)} "
            f"(estimated cost: ${usage.get('estimated_cost_usd', 0.0):.6f})"
        )
    lines.append("")
    if summary.get("by_status"):
        lines += ["## By Status", ""]
        for status, count in sorted(summary["by_status"].items()):
            lines.append(f"- `{status}`: {count}")
        lines.append("")
    if summary.get("by_mode"):
        lines += ["## By Mode", ""]
        for mode, count in sorted(summary["by_mode"].items()):
            lines.append(f"- `{mode}`: {count}")
        lines.append("")
    if summary.get("gate_failure_categories"):
        lines += ["## Gate Failure Categories", ""]
        for cat, count in sorted(summary["gate_failure_categories"].items()):
            lines.append(f"- `{cat}`: {count}")
        lines.append("")
    if summary.get("stage_durations"):
        lines += ["## Stage Durations (s)", ""]
        for stage, dur in sorted(summary["stage_durations"].items()):
            lines.append(f"- `{stage}`: {dur}")
        lines.append("")
    if summary.get("mutation_trend"):
        lines += [
            "## Mutation Score Trend",
            "",
            "| Run | Feature | Score |",
            "|---|---|---|",
        ]
        for entry in summary["mutation_trend"]:
            lines.append(
                f"| `{entry['run_id']}` | `{entry.get('feature_id') or '-'}` | {entry['score']} |"
            )
        lines.append("")
    return "\n".join(lines)
