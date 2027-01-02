"""Human escalation artifact generation, parsing, and answer handling."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Sequence

import yaml

from factory.models import DecisionItem, DecisionOption, Escalation, json_safe

OPEN_QUESTION_RE = re.compile(r"^\s*[-*]\s+\[\s\]\s+(.*\S)\s*$")
OPEN_QUESTIONS_HEADER_RE = re.compile(r"^##\s+Open questions\s*$", re.I | re.M)
NEXT_H2_RE = re.compile(r"^##\s+", re.M)


def extract_open_questions(spec_path: str | Path) -> list[DecisionItem]:
    """Parse unchecked `- [ ] ...` items from the `## Open questions` section of spec.md."""
    path = Path(spec_path)
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    header = OPEN_QUESTIONS_HEADER_RE.search(text)
    if not header:
        return []
    rest = text[header.end():]
    next_h2 = NEXT_H2_RE.search(rest)
    section = rest[: next_h2.start()] if next_h2 else rest

    items: list[DecisionItem] = []
    for line in section.splitlines():
        match = OPEN_QUESTION_RE.match(line)
        if not match:
            continue
        question = match.group(1).strip()
        qid = f"Q-{len(items) + 1:03d}"
        items.append(
            DecisionItem(
                id=qid,
                question=question,
                options=(
                    DecisionOption(id="A", label="Clarify / provide answer via --answer"),
                    DecisionOption(id="B", label="Defer / exclude from scope"),
                ),
            )
        )
    return items


def open_questions_to_decisions(open_questions: Sequence[dict[str, Any]]) -> list[DecisionItem]:
    """Convert structured `bp check-contract --json` open_questions into DecisionItems."""
    items: list[DecisionItem] = []
    for idx, oq in enumerate(open_questions, 1):
        qid = str(oq.get("id") or f"OQ-{idx:03d}")
        location = str(oq.get("location") or "").strip()
        question = str(oq.get("question") or "").strip()
        if not question:
            continue
        label_q = f"[{location}] {question}" if location else question
        items.append(
            DecisionItem(
                id=qid,
                question=label_q,
                options=(
                    DecisionOption(id="A", label="Clarify / provide answer via --answer"),
                    DecisionOption(id="B", label="Defer / exclude from scope"),
                ),
            )
        )
    return items


def build_contract_summary(
    repo_root: str | Path,
    feature_id: str,
    change_path: str | None = None,
) -> tuple[str, list[dict[str, Any]], dict[str, Any] | None]:
    """Build a human-readable summary, behavior list, and change scope dict."""
    root = Path(repo_root).resolve()
    feature_dir = root / "specs" / feature_id
    behaviors_path = feature_dir / "behaviors.yaml"
    behaviors_summary: list[dict[str, Any]] = []
    if behaviors_path.is_file():
        pack = yaml.safe_load(behaviors_path.read_text(encoding="utf-8")) or {}
        for beh in (pack.get("behaviors") or []) if isinstance(pack, dict) else []:
            if not isinstance(beh, dict):
                continue
            ev = beh.get("evidence") if isinstance(beh.get("evidence"), dict) else {}
            ev_items = list(ev.get("tests") or ev.get("examples") or beh.get("examples") or [])
            behaviors_summary.append(
                {
                    "id": str(beh.get("id") or ""),
                    "title": str(beh.get("title") or beh.get("then") or ""),
                    "requirements": list(beh.get("requirements") or []),
                    "examples": ev_items,
                }
            )

    change_scope: dict[str, Any] | None = None
    if change_path:
        chg_file = root / change_path
        if chg_file.is_file():
            chg_data = yaml.safe_load(chg_file.read_text(encoding="utf-8")) or {}
            if isinstance(chg_data, dict):
                change_scope = json_safe(
                    {
                        "path": change_path,
                        "change": chg_data.get("change"),
                        "pack": chg_data.get("pack"),
                        "status": chg_data.get("status"),
                        "behaviors": list(chg_data.get("behaviors") or []),
                        "reason": chg_data.get("reason", ""),
                    }
                )

    parts = [f"Feature `{feature_id}`: {len(behaviors_summary)} behavior(s)"]
    if change_scope and change_scope.get("change"):
        parts.append(
            f"change scope `{change_scope['change']}` ({change_scope.get('pack') or '-'})"
        )
    return " | ".join(parts), behaviors_summary, change_scope


def render_escalation_markdown(escalation: Escalation) -> str:
    """Render an Escalation into concise Markdown for human review."""
    lines = [
        f"# Human Escalation: `{escalation.run_id}`",
        "",
        f"- **Reason:** `{escalation.reason}`",
        f"- **Summary:** {escalation.summary}",
        f"- **Created:** {escalation.created_at}",
        "",
    ]

    adopt_rev = escalation.details.get("adopt_review")
    if isinstance(adopt_rev, dict):
        plan_rev = adopt_rev.get("recon_plan") or {}
        runner_rev = adopt_rev.get("runner_mapping") or {}
        lines += [
            "## Pending Execution Approval (Statically Validated — Not Yet Executed)",
            "",
            f"- Command status: `{plan_rev.get('command_status', 'structurally_valid')}`",
            f"- Target module(s): `{plan_rev.get('target_modules', [])}` (`build_tool={plan_rev.get('build_tool', '-')}`)",
        ]
        for k in ("build", "build_cwd", "test_command", "test_cwd", "source", "interpreter"):
            if k in runner_rev:
                lines.append(f"- `runner.{k}`: `{runner_rev[k]}`")
        lines.append("")

        excl_list = plan_rev.get("excluded_test_paths") or []
        out_scope = plan_rev.get("out_of_target_scope_tests") or 0
        if excl_list or out_scope:
            lines += ["## Excluded Test Paths (Audit Highlight)", ""]
            for ex in excl_list:
                if isinstance(ex, dict):
                    lines.append(f"- `{ex.get('path', '-')}`: **{ex.get('reason', '-')}**")
            if out_scope:
                lines.append(f"- Out-of-target-scope tests in repo: `{out_scope}` file(s)")
            lines.append("")

        gap_list = adopt_rev.get("gaps") or []
        if gap_list:
            lines += ["## Identified Test Gaps", ""]
            for g in gap_list:
                if isinstance(g, dict):
                    lines.append(f"- [GAP] (`{g.get('module', '-')}`) {g.get('title', '-')}")
            lines.append("")

    if escalation.change_scope:
        scope = escalation.change_scope
        lines += [
            "## Change Scope",
            "",
            f"- Path: `{scope.get('path', '-')}`",
            f"- Change: `{scope.get('change', '-')}` (`{scope.get('status', '-')}`)",
            f"- Pack: `{scope.get('pack', '-')}`",
            f"- Behaviors: {', '.join(f'`{b}`' for b in (scope.get('behaviors') or [])) or '-'}",
        ]
        if scope.get("reason"):
            lines.append(f"- Reason: {scope['reason']}")
        lines.append("")

    if escalation.behaviors_summary:
        lines += [
            "## Behaviors",
            "",
            "| ID | Summary | Requirements | Examples |",
            "|---|---|---|---|",
        ]
        for beh in escalation.behaviors_summary:
            bid = beh.get("id", "-")
            title = str(beh.get("title", "-")).replace("|", "\\|").replace("\n", " ")
            reqs = ", ".join(str(r) for r in (beh.get("requirements") or [])) or "-"
            examples = ", ".join(str(e) for e in (beh.get("examples") or [])) or "-"
            lines.append(f"| `{bid}` | {title} | {reqs} | {examples} |")
        lines.append("")

    if escalation.details.get("src_main_diff"):
        lines += [
            "## Commit 1 `src/main` Skeleton Diff",
            "",
            "```diff",
            str(escalation.details["src_main_diff"]).rstrip(),
            "```",
            "",
        ]

    if escalation.details.get("build_script_diff"):
        lines += [
            "## Build Script Diff (Commit 1 Window)",
            "",
            "```diff",
            str(escalation.details["build_script_diff"]).rstrip(),
            "```",
            "",
        ]

    if escalation.details.get("conflict_files") or escalation.details.get("conflict_file"):
        c_files = list(escalation.details.get("conflict_files") or [escalation.details["conflict_file"]])
        lines += [
            "## Conflicting Tier-2 Test Path(s)",
            "",
            f"- Associated behavior(s): `{escalation.details.get('conflict_behavior') or '-'}`",
            *[f"- Test path: `{cf}`" for cf in c_files],
            "",
        ]

    if escalation.details.get("diff_summary"):
        lines += [
            "## Conflicting Test Diff",
            "",
            "```diff",
            str(escalation.details["diff_summary"]).rstrip(),
            "```",
            "",
        ]

    if escalation.decisions:
        lines += ["## Decisions Required", ""]
        for dec in escalation.decisions:
            beh_note = f" (`{dec.behavior}`)" if dec.behavior else ""
            lines.append(f"### {dec.id}{beh_note}: {dec.question}")
            if dec.trace:
                lines.append(f"- Trace: `{dec.trace}`")
            for opt in dec.options:
                src = f" [{opt.source}]" if opt.source else ""
                lines.append(f"- **{opt.id}**: {opt.label}{src}")
                if opt.detail:
                    lines.append(f"  - {opt.detail}")
            lines.append("")

    if escalation.reason == "TEST_CONFLICT":
        c_files = list(
            escalation.details.get("conflict_files")
            or ([escalation.details["conflict_file"]] if escalation.details.get("conflict_file") else [])
        )
        edit_flags = " ".join(f"--approve-test-edit {cf}" for cf in c_files) or "--approve-test-edit <path>"
        approve_cmd = f'factory approve {escalation.run_id} {edit_flags} --reason "..."'
    else:
        answer_flags = " ".join(f"--answer {dec.id}=A" for dec in escalation.decisions)
        # Never suggest --accept-chg while open questions/decisions remain unresolved.
        accept_flag = " --accept-chg" if (escalation.change_scope and not escalation.decisions) else ""
        approve_cmd = f"factory approve {escalation.run_id} {answer_flags}{accept_flag}".replace("  ", " ").strip()
    lines += [
        "## How to Respond",
        "",
        "```bash",
        approve_cmd,
        f"factory resume {escalation.run_id}",
        "```",
        "",
    ]
    return "\n".join(lines)


def write_escalation(run_dir: str | Path, escalation: Escalation) -> tuple[Path, Path]:
    """Write both escalation.json (machine-readable) and escalation.md (human-readable)."""
    directory = Path(run_dir)
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / "escalation.json"
    md_path = directory / "escalation.md"
    json_path.write_text(
        json.dumps(escalation.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    md_path.write_text(
        render_escalation_markdown(escalation),
        encoding="utf-8",
        newline="\n",
    )
    return json_path, md_path


def load_escalation(run_dir: str | Path) -> Escalation | None:
    """Load escalation.json from a run directory if present."""
    json_path = Path(run_dir) / "escalation.json"
    if not json_path.is_file():
        return None
    data = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return None
    return Escalation.from_dict(data)


def build_test_conflict_escalation(
    run_id: str,
    *,
    conflict_file: str = "",
    conflict_files: Sequence[str] = (),
    conflict_behavior: str,
    diff_summary: str = "",
    behaviors_summary: Sequence[dict[str, Any]] = (),
    change_scope: dict[str, Any] | None = None,
) -> Escalation:
    """Create a structured `TEST_CONFLICT` Escalation for one or more Tier-2 existing tests."""
    files = tuple(dict.fromkeys(
        p.strip() for p in ([conflict_file] if conflict_file else []) + list(conflict_files) if p and p.strip()
    ))
    primary = files[0] if files else ""
    decisions = tuple(
        DecisionItem(
            id=f"TC-{idx:03d}",
            behavior=conflict_behavior,
            question=f"Allow editing or removing existing Tier-2 test `{cf}`?",
            options=(
                DecisionOption(
                    id="APPROVE",
                    label=f"Approve via --approve-test-edit {cf} --reason '...'",
                ),
                DecisionOption(
                    id="REJECT",
                    label="Keep existing test untouched and fix implementation instead",
                ),
            ),
        )
        for idx, cf in enumerate(files, 1)
    )
    label_files = ", ".join(f"`{cf}`" for cf in files) or "`<unknown>`"
    return Escalation(
        run_id=run_id,
        reason="TEST_CONFLICT",
        summary=f"Existing Tier-2 test {label_files} conflicts with `{conflict_behavior}`",
        decisions=decisions,
        change_scope=change_scope,
        behaviors_summary=tuple(behaviors_summary),
        details={
            "conflict_file": primary,
            "conflict_files": list(files),
            "conflict_behavior": conflict_behavior,
            "diff_summary": diff_summary,
        },
    )


def _infer_pack_metadata_for_chg(
    repo: Path,
    feature_id: str | None = None,
) -> tuple[str, str, list[str]]:
    """Infer `(pack@version, boundary@version, behavior_ids)` from `specs/` for valid CHG schema."""
    candidates: list[Path] = []
    if feature_id and (repo / "specs" / feature_id / "behaviors.yaml").is_file():
        candidates.append(repo / "specs" / feature_id / "behaviors.yaml")
    specs_dir = repo / "specs"
    if specs_dir.is_dir():
        for p in sorted(specs_dir.glob("*/behaviors.yaml")):
            if p not in candidates:
                candidates.append(p)
    for beh_path in candidates:
        try:
            doc = yaml.safe_load(beh_path.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(doc, dict):
            continue
        pack_name = str(doc.get("pack") or "").strip()
        version = str(doc.get("version") or "1").strip()
        boundary = str(doc.get("boundary") or "").strip()
        behs = [
            str(b.get("id")).strip()
            for b in (doc.get("behaviors") or [])
            if isinstance(b, dict) and str(b.get("id") or "").strip()
        ]
        if pack_name and boundary and behs:
            pack_ref = pack_name if "@" in pack_name else f"{pack_name}@{version}"
            return pack_ref, boundary, behs
    return "test-escalation@1", "system@1", []


def record_approved_test_edit(
    repo_root: str | Path,
    change_rel_path: str,
    *,
    test_path: str,
    conflict_behavior: str = "",
    approved_by: str = "",
    reason: str = "",
    approved_at: str | None = None,
    feature_id: str | None = None,
) -> dict[str, Any]:
    """Append an `approved_test_edits` audit entry into a schema-valid `accepted` `changes/CHG-*.yaml`."""
    from factory.models import utc_now_iso

    repo = Path(repo_root).resolve()
    chg_file = repo / change_rel_path
    inferred_pack, inferred_boundary, inferred_behs = _infer_pack_metadata_for_chg(repo, feature_id)
    parsed_conflict_behs = [b.strip() for b in conflict_behavior.split(",") if b.strip()]
    fallback_behs = inferred_behs or parsed_conflict_behs or ["BEH-TEST-ESCALATION"]

    if chg_file.is_file():
        data = yaml.safe_load(chg_file.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ValueError(f"{change_rel_path}: must be a YAML mapping")
        data.setdefault("change", Path(change_rel_path).stem)
        if not data.get("pack"):
            data["pack"] = inferred_pack
        if not data.get("boundary"):
            data["boundary"] = inferred_boundary
        if not isinstance(data.get("behaviors"), list) or not data.get("behaviors"):
            data["behaviors"] = fallback_behs
        data["status"] = "accepted"
    else:
        chg_file.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "change": Path(change_rel_path).stem,
            "kind": "test-escalation",
            "pack": inferred_pack,
            "boundary": inferred_boundary,
            "status": "accepted",
            "behaviors": fallback_behs,
            "reason": reason or f"Approved Tier-2 test edit for {test_path}",
            "owner": approved_by or "unassigned",
            "declared_at": (approved_at or utc_now_iso())[:10],
            "approved_test_edits": [],
        }

    norm_path = test_path.replace("\\", "/").lstrip("./")
    entry: dict[str, Any] = {
        "path": norm_path,
        "conflict_behavior": conflict_behavior,
        "approved_by": approved_by or "unassigned",
        "approved_at": approved_at or utc_now_iso(),
        "reason": reason,
    }
    edits = data.get("approved_test_edits")
    if not isinstance(edits, list):
        edits = []
    if not any(isinstance(e, dict) and e.get("path") == norm_path for e in edits):
        edits.append(entry)
    data["approved_test_edits"] = edits
    chg_file.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
        newline="\n",
    )
    return entry


def parse_answers(raw_answers: Sequence[str]) -> dict[str, str]:
    """Parse `Q-001=A` CLI arguments into a dict."""
    parsed: dict[str, str] = {}
    for entry in raw_answers:
        key, sep, value = entry.partition("=")
        if not sep or not key.strip() or not value.strip():
            raise ValueError(f"invalid --answer format (expected ID=VALUE): {entry!r}")
        parsed[key.strip()] = value.strip()
    return parsed
