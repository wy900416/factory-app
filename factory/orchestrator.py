"""State-machine orchestrator coordinating workspaces, drivers, trusted bp, and escalations."""

from __future__ import annotations

import json
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from factory.config import FactoryConfig
from factory.drivers import AgentDriver, AgentResult, AgentTask, ToolPolicy, create_driver
from factory.escalation import (
    build_contract_summary,
    load_escalation,
    open_questions_to_decisions,
    write_escalation,
)
from factory.feedback import (
    build_violation_feedback,
    summarize_gate_report,
    summarize_spec_check,
)
from factory.gate import CheckReport, GateExecutionError, GateReport, GateRunner
from factory.holdout import extract_holdout_traces
from factory.models import DecisionItem, Escalation, RunState, utc_now_iso
from factory.probe import run_probe, should_run_probe
from factory.prompts import render_prompt
from factory.spec_review import run_spec_review
from factory.store import RunStore
from factory.workspace import WorkspaceError, WorkspaceManager, compute_contract_digest

CHG_NUM_RE = re.compile(r"^CHG-(\d+)\.ya?ml$")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _next_change_id(root: Path) -> str:
    changes_dir = root / "changes"
    highest = 0
    if changes_dir.is_dir():
        for child in changes_dir.iterdir():
            match = CHG_NUM_RE.match(child.name)
            if match:
                highest = max(highest, int(match.group(1)))
    return f"CHG-{highest + 1}"


def _find_latest_change_path(
    root: Path,
    synced: Sequence[str] = (),
    expected_change_id: str | None = None,
) -> str | None:
    if expected_change_id:
        for ext in (".yaml", ".yml"):
            rel = f"changes/{expected_change_id}{ext}"
            if (root / rel).is_file():
                return rel
    for rel in sorted(synced, reverse=True):
        if rel.startswith("changes/") and rel.endswith((".yaml", ".yml")):
            return rel
    changes_dir = root / "changes"
    if not changes_dir.is_dir():
        return None
    candidates: list[tuple[int, str]] = []
    for child in changes_dir.iterdir():
        if not child.is_file() or child.suffix not in (".yaml", ".yml"):
            continue
        match = CHG_NUM_RE.match(child.name)
        num = int(match.group(1)) if match else 0
        candidates.append((num, f"changes/{child.name}"))
    if not candidates:
        return None
    candidates.sort()
    return candidates[-1][1]


def _behavior_count(root: Path, feature_id: str | None) -> int:
    if not feature_id:
        return 0
    path = root / "specs" / feature_id / "behaviors.yaml"
    if not path.is_file():
        return 0
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return 0
    if isinstance(data, dict) and isinstance(data.get("behaviors"), list):
        return len(data["behaviors"])
    return 0


def _ensure_chg_file_exists(
    root: Path,
    feature_id: str,
    change_id: str,
    owner: str,
    reason: str,
) -> str | None:
    """Ensure changes/<CHG>.yaml exists with status=proposed when behaviors.yaml is present."""
    rel = f"changes/{change_id}.yaml"
    target = root / rel
    if target.is_file():
        return rel
    behaviors_path = root / "specs" / feature_id / "behaviors.yaml"
    if not behaviors_path.is_file():
        return None
    pack = yaml.safe_load(behaviors_path.read_text(encoding="utf-8")) or {}
    if not isinstance(pack, dict):
        return None
    beh_ids = [
        str(b.get("id"))
        for b in (pack.get("behaviors") or [])
        if isinstance(b, dict) and b.get("id")
    ]
    if not beh_ids or not pack.get("pack") or pack.get("version") is None:
        return None
    doc = {
        "change": change_id,
        "pack": f"{pack['pack']}@{pack['version']}",
        "boundary": str(pack.get("boundary") or ""),
        "behaviors": beh_ids,
        "reason": reason,
        "owner": owner,
        "status": "proposed",
        "declared_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
        newline="\n",
    )
    return rel


def _classify_mode(root: Path, explicit_mode: str | None, feature_id: str | None) -> str:
    if explicit_mode:
        return explicit_mode.upper()
    if feature_id and (root / "specs" / feature_id / "behaviors.yaml").is_file():
        return "MODIFY"
    frozen_dir = root / "tests" / "frozen"
    if frozen_dir.is_dir() and any(frozen_dir.iterdir()):
        return "INCREMENT"
    return "GREENFIELD"


def _holdout_file_valid(path_str: str | None) -> bool:
    if not path_str:
        return False
    p = Path(path_str)
    if not p.is_file():
        return False
    try:
        lines = [line for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
        if not lines:
            return False
        for line in lines:
            row = json.loads(line)
            if not isinstance(row, dict):
                return False
        return True
    except (OSError, json.JSONDecodeError):
        return False


def _extract_tokens_and_cost(usage: dict[str, Any] | None) -> tuple[int, float]:
    if not isinstance(usage, dict):
        return 0, 0.0
    tokens = 0
    for key in ("total_tokens", "tokens"):
        val = usage.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            tokens = int(val)
            break
    if tokens == 0:
        inp = usage.get("input_tokens") or usage.get("prompt_tokens") or 0
        out = usage.get("output_tokens") or usage.get("completion_tokens") or 0
        if isinstance(inp, (int, float)) or isinstance(out, (int, float)):
            tokens = int(inp or 0) + int(out or 0)
    cost = 0.0
    for key in ("estimated_cost_usd", "cost_usd", "cost"):
        val = usage.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            cost = float(val)
            break
    return tokens, cost


class Orchestrator:
    """Runs the factory-app state machine end-to-end with strict fail-closed invariants."""

    def __init__(
        self,
        repo_root: str | Path,
        config: FactoryConfig,
        *,
        gate: GateRunner | None = None,
        store: RunStore | None = None,
        workspace: WorkspaceManager | None = None,
        contract_driver: AgentDriver | None = None,
        coding_driver: AgentDriver | None = None,
        probe_drivers: Sequence[AgentDriver] | None = None,
        reviewer_driver: AgentDriver | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).expanduser().resolve()
        self.config = config
        self.store = store or RunStore(self.repo_root)
        self.gate = gate or GateRunner(
            config.bp_home,
            bp_commit=config.bp_commit,
            bp_pin_strict=config.bp_pin_strict,
        )
        self.ws = workspace or WorkspaceManager(
            self.repo_root,
            config.protected_paths,
            integration_branch=config.integration_branch,
        )
        self._contract_driver = contract_driver
        self._coding_driver = coding_driver
        self._probe_drivers = list(probe_drivers) if probe_drivers is not None else None
        self._reviewer_driver = reviewer_driver

    def _get_contract_driver(self) -> AgentDriver:
        if self._contract_driver is None:
            self._contract_driver = create_driver(self.config.drivers.contract, self.config)
        return self._contract_driver

    def _get_coding_driver(self) -> AgentDriver:
        if self._coding_driver is None:
            self._coding_driver = create_driver(self.config.drivers.coding, self.config)
        return self._coding_driver

    def _get_probe_drivers(self) -> list[AgentDriver]:
        if self._probe_drivers is None:
            self._probe_drivers = [
                create_driver(name, self.config) for name in self.config.drivers.probe
            ]
        return self._probe_drivers

    def _should_run_spec_review(self) -> bool:
        policy = self.config.policy.spec_review
        if policy == "never":
            return False
        if policy == "always":
            return True
        # "auto": run when an independent reviewer driver is explicitly provided/configured.
        return self._reviewer_driver is not None or bool(self.config.drivers.reviewer)

    def _get_reviewer_driver(self) -> AgentDriver:
        if self._reviewer_driver is not None:
            return self._reviewer_driver
        if self.config.drivers.reviewer:
            self._reviewer_driver = create_driver(self.config.drivers.reviewer, self.config)
            return self._reviewer_driver
        # Prefer a different-vendor probe driver over the contract driver.
        contract_vendor = getattr(self._get_contract_driver(), "vendor", "")
        if self._probe_drivers:
            for drv in self._probe_drivers:
                if getattr(drv, "vendor", "") and getattr(drv, "vendor", "") != contract_vendor:
                    self._reviewer_driver = drv
                    return drv
        return self._get_contract_driver()

    def _log(self, state: RunState, event: str, data: dict[str, Any] | None = None) -> None:
        self.store.append_event(state.run_id, event, stage=state.stage, data=data)

    def _record_usage_and_duration(
        self,
        state: RunState,
        stage: str,
        duration_s: float,
        usage: dict[str, Any] | None = None,
    ) -> None:
        dur = round(max(0.0, float(duration_s)), 3)
        state.stage_durations[stage] = round(state.stage_durations.get(stage, 0.0) + dur, 3)
        tokens, cost = _extract_tokens_and_cost(usage)
        if tokens or cost:
            summary = dict(state.usage_summary or {})
            summary["total_tokens"] = int(summary.get("total_tokens") or 0) + tokens
            summary["estimated_cost_usd"] = round(
                float(summary.get("estimated_cost_usd") or 0.0) + cost, 6
            )
            state.usage_summary = summary

    def _record_bp(self, state: RunState) -> None:
        info = self.gate.verify()
        state.bp_version = info.version
        state.bp_commit = info.commit
        self._log(state, "bp_verified", info.to_dict())

    def _budget_ext(self, state: RunState) -> int:
        val = state.metadata.get("budget_extension") or 0
        try:
            return max(0, int(val))
        except (TypeError, ValueError):
            return 0

    def _escalate(
        self,
        state: RunState,
        reason: str,
        summary: str,
        *,
        decisions: Sequence[DecisionItem] = (),
        waiting_human: bool = False,
        worktree_for_summary: Path | None = None,
        details: dict[str, Any] | None = None,
    ) -> RunState:
        summary_root = worktree_for_summary or self.repo_root
        behaviors_summary: list[dict[str, Any]] = []
        change_scope: dict[str, Any] | None = None
        if state.feature_id and (summary_root / "specs" / state.feature_id).is_dir():
            _, behaviors_summary, change_scope = build_contract_summary(
                summary_root, state.feature_id, state.change_path
            )
        esc = Escalation(
            run_id=state.run_id,
            reason=reason,
            summary=summary,
            decisions=tuple(decisions),
            change_scope=change_scope,
            behaviors_summary=tuple(behaviors_summary),
            details=dict(details or {}),
        )
        write_escalation(self.store.run_dir(state.run_id), esc)
        state.escalation_reason = reason
        state.escalation_summary = summary
        state.pending_decisions = [d.to_dict() for d in decisions]
        if waiting_human:
            state.status = "waiting_human"
            state.stage = "APPROVAL"
            state.waiting_since = utc_now_iso()
        else:
            state.status = "escalated"
            state.stage = "ESCALATED"
            state.last_error = summary
        self._log(
            state,
            "escalation_written",
            {"reason": reason, "summary": summary, "waiting_human": waiting_human},
        )
        self.store.save_state(state)
        return state

    def _contract_worktree_path(self, run_id: str) -> Path:
        return self.store.workspace_path(run_id, "contract-git")

    def _contract_export_path(self, run_id: str) -> Path:
        return self.store.workspace_path(run_id, "contract-ws")

    def _impl_worktree_path(self, run_id: str) -> Path:
        return self.store.workspace_path(run_id, "impl-ws")

    def _ensure_contract_worktree(self, state: RunState) -> Path:
        wt = self._contract_worktree_path(state.run_id)
        if wt.is_dir() and (wt / ".git").exists():
            return wt
        ref = state.base_commit or self.ws.ensure_integration_branch()
        return self.ws.create_worktree(wt, ref)

    def _ensure_impl_worktree(self, state: RunState) -> Path:
        wt = self._impl_worktree_path(state.run_id)
        if wt.is_dir() and (wt / ".git").exists():
            return wt
        if not state.contract_commit:
            raise WorkspaceError(f"run {state.run_id} has no contract_commit yet")
        return self.ws.create_worktree(wt, state.contract_commit)

    def cleanup_workspaces(self, *, run_id: str | None = None) -> list[str]:
        """Remove temporary external worktrees for one run or all delivered runs."""
        removed: list[str] = []
        if run_id:
            targets = [run_id]
        else:
            targets = [
                r.run_id
                for r in self.store.list_runs()
                if r.status == "delivered"
            ]
        for rid in targets:
            ws_root = self.store.workspaces_dir / rid
            if not ws_root.is_dir():
                continue
            for name in ("contract-git", "impl-ws"):
                wt = ws_root / name
                if wt.exists():
                    self.ws.remove_worktree(wt)
                    removed.append(str(wt))
            export_ws = ws_root / "contract-ws"
            if export_ws.exists():
                shutil.rmtree(export_ws, ignore_errors=True)
                removed.append(str(export_ws))
            try:
                if not any(ws_root.iterdir()):
                    ws_root.rmdir()
            except OSError:
                pass
        return removed

    def _wipe_contract_export(self, run_id: str) -> None:
        export_ws = self.store.workspaces_dir / run_id / "contract-ws"
        if export_ws.exists():
            shutil.rmtree(export_ws, ignore_errors=True)

    # ------------------------------------------------------------------
    # Public entry points
    # ------------------------------------------------------------------

    def run_adopt(
        self,
        *,
        source: str,
        feature_id: str | None = None,
        title: str | None = None,
        auto_approve: bool = False,
        keep_workspaces: bool = False,
    ) -> RunState:
        """M0 brownfield adoption: bp adopt + discover + spec check + approval + 3-stage landing."""
        with self.store.lock_repo():
            base_commit = self.ws.ensure_integration_branch()
            state = self.store.create_run(
                "ADOPT",
                feature_id=feature_id,
                source_path=source,
                base_commit=base_commit,
                metadata={"keep_workspaces": keep_workspaces},
            )
            self._record_bp(state)
            state.stage = "CLASSIFY"
            self.store.save_state(state)

            wt = self._ensure_contract_worktree(state)
            adopt_report = self.gate.adopt(wt, self.config.owner)
            self._log(state, "bp_adopt", adopt_report)

            if not state.feature_id:
                feat_title = title or f"Baseline for {Path(source).name}"
                state.feature_id = self.gate.spec_new(wt, feat_title, self.config.owner)
                self._log(state, "feature_created", {"feature_id": state.feature_id})
            state.metadata["change_id"] = _next_change_id(wt)
            state.metadata["auto_approve"] = auto_approve
            state.stage = "CONTRACT"
            self.store.save_state(state)

            state = self._run_adopt_contract_loop(state, wt)
            if state.status != "running":
                return state
            return self._advance_from_approval_or_land(state, wt, keep_workspaces=keep_workspaces)

    def run_request(
        self,
        request_path: str | Path,
        *,
        mode: str | None = None,
        feature_id: str | None = None,
        title: str | None = None,
        auto_approve: bool = False,
        keep_workspaces: bool = False,
    ) -> RunState:
        """Run a Markdown requirement through CONTRACT -> SPEC_REVIEW -> PROBE -> APPROVAL -> LAND -> IMPLEMENT -> VERIFY -> DELIVER."""
        req_file = Path(request_path).expanduser().resolve()
        if not req_file.is_file():
            raise FileNotFoundError(f"request file not found: {req_file}")
        request_text = req_file.read_text(encoding="utf-8")

        with self.store.lock_repo():
            base_commit = self.ws.ensure_integration_branch()
            resolved_mode = _classify_mode(self.repo_root, mode, feature_id)
            state = self.store.create_run(
                resolved_mode,
                request_path=str(req_file),
                feature_id=feature_id,
                base_commit=base_commit,
                metadata={
                    "request_text": request_text,
                    "auto_approve": auto_approve,
                    "keep_workspaces": keep_workspaces,
                },
            )
            self._record_bp(state)
            state.stage = "CLASSIFY"
            self.store.save_state(state)

            wt = self._ensure_contract_worktree(state)
            if not (wt / "specs" / "constitution.md").is_file():
                self.gate.adopt(wt, self.config.owner)

            if not state.feature_id:
                first_heading = next(
                    (line.lstrip("# ").strip() for line in request_text.splitlines() if line.strip()),
                    "New feature",
                )
                feat_title = title or first_heading[:60]
                if re.match(r"^\d+", feat_title):
                    feat_title = f"Feature {feat_title}"
                state.feature_id = self.gate.spec_new(wt, feat_title, self.config.owner)
                self._log(state, "feature_created", {"feature_id": state.feature_id})
            state.metadata["change_id"] = _next_change_id(wt)
            state.stage = "CONTRACT"
            self.store.save_state(state)

            return self._run_pipeline_from_contract(state, wt, keep_workspaces=keep_workspaces)

    def approve(
        self,
        run_id: str,
        *,
        answers: Mapping[str, str] | None = None,
        accept_chg: bool = False,
    ) -> RunState:
        """Record validated human answers and/or CHG approval on a waiting run.

        Strict two-phase Q&A invariant:
          - `--accept-chg` is REJECTED if any pending decision exists OR if
            `bp spec check --json` reports any unresolved open question.
          - `--answer ID=VAL` validates that every `ID` belongs to current
            `pending_decisions` and removes only answered IDs.
        """
        # Validate run existence before acquiring a lockfile so read-only error
        # paths never touch the filesystem.
        self.store.load_state(run_id)
        with self.store.lock_run(run_id):
            state = self.store.load_state(run_id)
            if accept_chg and answers:
                raise ValueError(
                    "cannot pass --accept-chg together with --answer; "
                    "submit answers first, run `factory resume` to converge the contract, "
                    "and only then run `factory approve --accept-chg`"
                )

            pending_ids = {
                str(d.get("id"))
                for d in (state.pending_decisions or [])
                if isinstance(d, dict) and d.get("id")
            }

            if accept_chg:
                if pending_ids:
                    raise ValueError(
                        f"cannot --accept-chg while pending decision(s) remain unanswered: "
                        f"{', '.join(sorted(pending_ids))}; submit --answer first and run resume"
                    )
                if state.feature_id:
                    wt = self._contract_worktree_path(state.run_id)
                    if wt.is_dir() and (wt / "specs" / state.feature_id).is_dir():
                        check = self.gate.spec_check(wt, [state.feature_id], strict=False)
                        if check.open_questions:
                            oq_ids = ", ".join(str(q.get("id") or "?") for q in check.open_questions)
                            raise ValueError(
                                f"cannot --accept-chg while spec.md/behaviors.yaml still has "
                                f"unresolved open question(s) ({oq_ids}); resolve them first"
                            )
                        current_digest = compute_contract_digest(wt, state.feature_id, state.change_path)
                        if state.approved_contract_digest and current_digest != state.approved_contract_digest:
                            raise ValueError(
                                "contract files changed since escalation; refusing to approve stale snapshot"
                            )
                        state.approved_contract_digest = current_digest

            if answers:
                clean_answers = {str(k).strip(): str(v).strip() for k, v in answers.items()}
                if any(not v for v in clean_answers.values()):
                    raise ValueError("answer values must be non-empty")
                if pending_ids:
                    unknown = sorted(set(clean_answers) - pending_ids)
                    if unknown:
                        raise ValueError(
                            f"unknown decision id(s): {', '.join(unknown)} "
                            f"(expected one of: {', '.join(sorted(pending_ids))})"
                        )
                    state.pending_decisions = [
                        d for d in state.pending_decisions
                        if str(d.get("id")) not in clean_answers
                    ]
                state.answers.update(clean_answers)

            if state.waiting_since:
                started = _parse_iso(state.waiting_since)
                if started is not None:
                    elapsed_min = max(0.0, (datetime.now(timezone.utc) - started).total_seconds() / 60.0)
                    state.human_minutes += elapsed_min
                state.waiting_since = None

            if accept_chg:
                state.approved = True
                state.pending_decisions = []

            self._log(
                state,
                "human_approved",
                {
                    "answers": dict(answers or {}),
                    "accept_chg": accept_chg,
                    "remaining_pending": [str(d.get("id")) for d in state.pending_decisions],
                    "approved_contract_digest": state.approved_contract_digest,
                    "human_minutes": round(state.human_minutes, 3),
                },
            )
            self.store.save_state(state)
            return state

    def resume(
        self,
        run_id: str,
        *,
        retry: bool = False,
        extend_budget: int = 0,
        keep_workspaces: bool | None = None,
    ) -> RunState:
        """Resume a run from its persisted stage (with safe --retry/--extend-budget for escalated runs)."""
        if extend_budget < 0:
            raise ValueError(f"--extend-budget must be >= 0, got {extend_budget}")
        # Fast-path read-only checks before creating a lockfile.
        pre_state = self.store.load_state(run_id)
        if pre_state.status == "delivered":
            return pre_state
        if pre_state.status == "escalated" and not retry:
            raise WorkspaceError(
                f"run {run_id} is escalated ({pre_state.escalation_reason}); cannot resume automatically"
            )
        with self.store.lock_run(run_id):
            state = self.store.load_state(run_id)
            if state.status == "delivered":
                return state

            keep_ws = (
                bool(keep_workspaces)
                if keep_workspaces is not None
                else bool(state.metadata.get("keep_workspaces", False))
            )

            if state.status == "waiting_human":
                if state.pending_decisions:
                    rem = ", ".join(str(d.get("id")) for d in state.pending_decisions)
                    raise ValueError(
                        f"cannot resume run {run_id}: unanswered pending decision(s): {rem}"
                    )
                has_answers = bool(state.answers)
                if not state.approved and not has_answers:
                    return state
                state.status = "running"
                self._log(state, "run_resumed", {"from_stage": state.stage})
                self.store.save_state(state)
                wt = self._ensure_contract_worktree(state)
                if not state.approved and has_answers:
                    state.stage = "CONTRACT"
                    state.metadata["probe_done"] = True
                    state.metadata["spec_review_done"] = False
                    self.store.save_state(state)
                    if state.mode == "ADOPT":
                        state = self._run_adopt_contract_loop(state, wt)
                        if state.status != "running":
                            return state
                        return self._advance_from_approval_or_land(state, wt, keep_workspaces=keep_ws)
                    return self._run_pipeline_from_contract(state, wt, keep_workspaces=keep_ws)
                state.stage = "LAND_CONTRACT"
                self.store.save_state(state)

            if state.status == "escalated":
                if not retry:
                    raise WorkspaceError(
                        f"run {run_id} is escalated ({state.escalation_reason}); cannot resume automatically"
                    )
                state.metadata["budget_extension"] = self._budget_ext(state) + extend_budget
                state.status = "running"
                # Choose safest stage to resume from based on committed lineage.
                if state.candidate_commit and state.escalation_reason in ("deliver_failed",):
                    state.stage = "DELIVER"
                elif state.contract_commit:
                    state.stage = "IMPLEMENT"
                elif state.approved:
                    state.stage = "LAND_CONTRACT"
                else:
                    state.stage = "CONTRACT"
                self._log(
                    state,
                    "run_retried",
                    {
                        "previous_reason": state.escalation_reason,
                        "resume_stage": state.stage,
                        "extend_budget": extend_budget,
                    },
                )
                self.store.save_state(state)

            if state.stage == "CONTRACT":
                wt = self._ensure_contract_worktree(state)
                if state.mode == "ADOPT":
                    state = self._run_adopt_contract_loop(state, wt)
                    if state.status != "running":
                        return state
                    return self._advance_from_approval_or_land(state, wt, keep_workspaces=keep_ws)
                return self._run_pipeline_from_contract(state, wt, keep_workspaces=keep_ws)

            if state.stage == "LAND_CONTRACT":
                wt = self._ensure_contract_worktree(state)
                state = self._land_contract(state, wt)
                if state.status != "running":
                    return state
                if state.mode == "ADOPT":
                    return self._deliver_adopt(state, wt, keep_workspaces=keep_ws)
                return self._run_implement_verify_deliver(state, keep_workspaces=keep_ws)

            if state.stage in ("IMPLEMENT", "VERIFY"):
                return self._run_implement_verify_deliver(state, keep_workspaces=keep_ws)

            if state.stage == "DELIVER":
                impl_ws = self._ensure_impl_worktree(state)
                return self._deliver(state, impl_ws, keep_workspaces=keep_ws)

            return state

    # ------------------------------------------------------------------
    # Internal stages
    # ------------------------------------------------------------------

    def _run_adopt_contract_loop(self, state: RunState, wt: Path) -> RunState:
        assert state.feature_id is not None
        assert state.source_path is not None
        change_id = str(state.metadata.get("change_id") or _next_change_id(wt))
        feedback = str(state.metadata.get("contract_feedback") or "")
        driver = self._get_contract_driver()
        max_attempts = self.config.budgets.contract_attempts + self._budget_ext(state)

        while state.contract_attempts < max_attempts:
            state.contract_attempts += 1
            attempt = state.contract_attempts
            discover_prompt = self.gate.discover(wt, state.feature_id, source=state.source_path)
            prompt = render_prompt(
                "adopt.md",
                {
                    "DISCOVER_PROMPT": discover_prompt,
                    "FEATURE_ID": state.feature_id,
                    "CHANGE_ID": change_id,
                    "FEEDBACK": f"\n\n{feedback}" if feedback else "",
                },
            )
            self.store.write_prompt(state.run_id, f"adopt-{attempt}.md", prompt)
            task = AgentTask(
                role="contract",
                workdir=wt,
                prompt=prompt,
                timeout_s=self.config.budgets.agent_timeout_s,
                tool_policy=ToolPolicy(
                    allow_write=True,
                    allow_shell=True,
                    sandbox=self.config.policy.sandbox,
                    masked_paths=self.store.masked_paths_for_agent(),
                ),
                transcript_path=self.store.transcript_path(state.run_id, f"adopt-{attempt}.log"),
                env_allowlist=self.config.env_allowlist,
            )
            result = driver.run(task)
            self._record_usage_and_duration(state, "CONTRACT", result.duration_s, result.usage)
            self._log(
                state,
                "contract_attempt",
                {
                    "attempt": attempt,
                    "driver": driver.name,
                    "exit_code": result.exit_code,
                    "duration_s": result.duration_s,
                    "usage": result.usage,
                },
            )
            reverted = self.ws.check_and_revert_adopt_source(wt, state.base_commit or "HEAD")
            if reverted:
                self._log(state, "adopt_source_reverted", {"paths": reverted})
                feedback = (
                    "## Source Modification Blocked\n\n"
                    "Discovery must NOT modify implementation files. Reverted:\n"
                    + "\n".join(f"- `{p}`" for p in reverted)
                )
                state.metadata["contract_feedback"] = feedback
                self.store.save_state(state)
                continue

            if result.exit_code != 0:
                feedback = f"Previous discovery attempt exited with code {result.exit_code}: {result.summary}"
                state.metadata["contract_feedback"] = feedback
                self.store.save_state(state)
                continue

            check = self.gate.spec_check(wt, [state.feature_id], strict=False)
            self.store.write_gate_report(state.run_id, f"spec-check-adopt-{attempt}.json", check.to_dict())
            if check.ok:
                state.change_path = _ensure_chg_file_exists(
                    wt,
                    state.feature_id,
                    change_id,
                    self.config.owner,
                    reason=f"adopt baseline for {state.feature_id}",
                )
                state.metadata.pop("contract_feedback", None)
                self.store.save_state(state)
                return state
            feedback = summarize_spec_check(check, max_bytes=self.config.budgets.feedback_max_bytes)
            state.metadata["contract_feedback"] = feedback
            self.store.save_state(state)

        return self._escalate(
            state,
            "contract_convergence_failed",
            f"ADOPT contract check did not converge after {state.contract_attempts} attempts",
            worktree_for_summary=wt,
        )

    def _run_pipeline_from_contract(
        self,
        state: RunState,
        wt: Path,
        *,
        keep_workspaces: bool = False,
    ) -> RunState:
        state = self._run_contract_loop(state, wt)
        if state.status != "running":
            return state

        assert state.feature_id is not None

        # P1-1: Independent SPEC_REVIEW stage between CONTRACT and PROBE/APPROVAL.
        if not state.metadata.get("spec_review_done") and self._should_run_spec_review():
            state.stage = "SPEC_REVIEW"
            self.store.save_state(state)
            reviewer = self._get_reviewer_driver()
            review_attempt = state.spec_review_attempts + 1
            state.spec_review_attempts = review_attempt
            outcome = run_spec_review(
                reviewer,
                wt,
                state.feature_id,
                self.store.run_dir(state.run_id),
                request_text=str(state.metadata.get("request_text") or ""),
                answers=state.answers,
                timeout_s=self.config.budgets.agent_timeout_s,
                env_allowlist=self.config.env_allowlist,
                sandbox=self.config.policy.sandbox,
                masked_paths=self.store.masked_paths_for_agent(),
                attempt=review_attempt,
            )
            self._record_usage_and_duration(state, "SPEC_REVIEW", outcome.duration_s, outcome.usage)
            self.store.write_gate_report(
                state.run_id, f"spec-review-{review_attempt}.json", outcome.to_dict()
            )
            self._log(
                state,
                "spec_review_completed",
                {
                    "attempt": review_attempt,
                    "driver": reviewer.name,
                    "ok": outcome.ok,
                    "summary": outcome.summary,
                },
            )
            if outcome.unasked_assumptions:
                return self._escalate(
                    state,
                    "spec_review_assumptions",
                    f"independent spec review found {len(outcome.unasked_assumptions)} unasked assumption(s)",
                    decisions=outcome.unasked_assumptions,
                    waiting_human=True,
                    worktree_for_summary=wt,
                )
            if outcome.missing_requirements or outcome.contradictions:
                max_rev = self.config.budgets.spec_review_attempts + self._budget_ext(state)
                if state.spec_review_attempts < max_rev:
                    state.metadata["contract_feedback"] = outcome.format_feedback()
                    state.metadata["spec_review_done"] = False
                    state.stage = "CONTRACT"
                    self.store.save_state(state)
                    return self._run_pipeline_from_contract(state, wt, keep_workspaces=keep_workspaces)
                return self._escalate(
                    state,
                    "spec_review_failed",
                    f"independent spec review failed after {state.spec_review_attempts} attempt(s): {outcome.summary}",
                    worktree_for_summary=wt,
                )
            state.metadata["spec_review_done"] = True
            self.store.save_state(state)

        # M3 ambiguity probe.
        added_count = _behavior_count(wt, state.feature_id)
        if not state.metadata.get("probe_done") and should_run_probe(
            self.config.policy.probe, state.mode, added_count
        ):
            probe_drivers = self._get_probe_drivers()
            if len(probe_drivers) >= 2:
                state.stage = "PROBE"
                self.store.save_state(state)
                t0 = time.monotonic()
                outcome = run_probe(
                    self.gate,
                    probe_drivers,
                    wt,
                    state.feature_id,
                    self.store.run_dir(state.run_id),
                    timeout_s=self.config.budgets.agent_timeout_s,
                    env_allowlist=self.config.env_allowlist,
                    request_text=str(state.metadata.get("request_text") or ""),
                )
                self._record_usage_and_duration(state, "PROBE", time.monotonic() - t0)
                state.metadata["probe_done"] = True
                if outcome.diff_report is not None:
                    self.store.write_gate_report(state.run_id, "probe-diff.json", outcome.diff_report)
                self._log(
                    state,
                    "probe_completed",
                    {
                        "status": outcome.status,
                        "summary": outcome.summary,
                        "ambiguity_rate": outcome.ambiguity_rate,
                    },
                )
                if outcome.status == "auto_tighten" and state.probe_attempts < self.config.budgets.probe_attempts:
                    state.probe_attempts += 1
                    state.metadata["contract_feedback"] = outcome.tighten_feedback
                    state.metadata["probe_done"] = False
                    state.stage = "CONTRACT"
                    self.store.save_state(state)
                    return self._run_pipeline_from_contract(state, wt, keep_workspaces=keep_workspaces)
                if outcome.status == "escalate":
                    return self._escalate(
                        state,
                        "ambiguity_detected",
                        outcome.summary,
                        decisions=outcome.decisions,
                        waiting_human=True,
                        worktree_for_summary=wt,
                    )

        return self._advance_from_approval_or_land(state, wt, keep_workspaces=keep_workspaces)

    def _run_contract_loop(self, state: RunState, wt: Path) -> RunState:
        assert state.feature_id is not None
        change_id = str(state.metadata.get("change_id") or _next_change_id(wt))
        expected_chg_path = f"changes/{change_id}.yaml"
        request_text = str(state.metadata.get("request_text") or "")
        feedback = str(state.metadata.get("contract_feedback") or "")
        driver = self._get_contract_driver()
        max_attempts = self.config.budgets.contract_attempts + self._budget_ext(state)

        while state.contract_attempts < max_attempts:
            state.contract_attempts += 1
            attempt = state.contract_attempts
            export_ws = self._contract_export_path(state.run_id)
            snapshot = self.ws.export_contract_workspace(wt, export_ws, request_text=request_text)

            bp_prompt = self.gate.spec_prompt(wt, "specify", state.feature_id, full=True)
            answers_block = ""
            if state.answers:
                answers_block = "\n\n## Human Decisions\n\n" + "\n".join(
                    f"- {qid}: {val}" for qid, val in sorted(state.answers.items())
                )
            prompt = render_prompt(
                "contract.md",
                {
                    "MODE": state.mode,
                    "FEATURE_ID": state.feature_id,
                    "CHANGE_ID": change_id,
                    "REQUEST_TEXT": request_text,
                    "BP_PROMPT": bp_prompt,
                    "ANSWERS": answers_block,
                    "FEEDBACK": f"\n\n{feedback}" if feedback else "",
                },
            )
            self.store.write_prompt(state.run_id, f"contract-{attempt}.md", prompt)
            task = AgentTask(
                role="contract",
                workdir=export_ws,
                prompt=prompt,
                timeout_s=self.config.budgets.agent_timeout_s,
                tool_policy=ToolPolicy(
                    allow_write=True,
                    allow_shell=False,
                    sandbox=self.config.policy.sandbox,
                    masked_paths=self.store.masked_paths_for_agent(),
                ),
                transcript_path=self.store.transcript_path(state.run_id, f"contract-{attempt}.log"),
                env_allowlist=self.config.env_allowlist,
            )
            result = driver.run(task)
            self._record_usage_and_duration(state, "CONTRACT", result.duration_s, result.usage)
            sync = self.ws.sync_contract_back(
                export_ws,
                wt,
                snapshot,
                target_feature=state.feature_id,
                allowed_change_path=expected_chg_path,
            )
            # Immediately wipe contract-ws so no raw copy with holdout traces lingers.
            self._wipe_contract_export(state.run_id)
            self._log(
                state,
                "contract_attempt",
                {
                    "attempt": attempt,
                    "driver": driver.name,
                    "exit_code": result.exit_code,
                    "duration_s": result.duration_s,
                    "usage": result.usage,
                    "synced": list(sync.synced),
                    "rejected": list(sync.rejected),
                    "forced_proposed": list(sync.forced_proposed),
                },
            )
            if result.exit_code != 0:
                feedback = f"Contract agent exited with code {result.exit_code}: {result.summary}"
                state.metadata["contract_feedback"] = feedback
                self.store.save_state(state)
                continue

            # M3 holdout extraction into external private directory outside target repo.
            if self.config.policy.holdout:
                extraction = extract_holdout_traces(
                    wt / "specs" / state.feature_id,
                    self.store.holdout_dir(state.run_id),
                )
                if extraction.holdout_path is not None:
                    state.holdout_path = str(extraction.holdout_path)
                    state.holdout_count = extraction.count
                    state.holdout_required = True
                    self._log(
                        state,
                        "holdout_extracted",
                        {"count": extraction.count, "traces": list(extraction.trace_ids)},
                    )
                elif self.config.policy.require_holdout:
                    state.holdout_required = True

            check = self.gate.spec_check(wt, [state.feature_id], strict=False)
            self.store.write_gate_report(state.run_id, f"spec-check-{attempt}.json", check.to_dict())
            if check.ok:
                found_chg = _find_latest_change_path(wt, sync.synced, expected_change_id=change_id)
                state.change_path = found_chg or _ensure_chg_file_exists(
                    wt,
                    state.feature_id,
                    change_id,
                    self.config.owner,
                    reason=f"{state.mode.lower()} contract for {state.feature_id}",
                )
                state.metadata.pop("contract_feedback", None)
                self.store.save_state(state)
                return state
            feedback = summarize_spec_check(check, max_bytes=self.config.budgets.feedback_max_bytes)
            state.metadata["contract_feedback"] = feedback
            self.store.save_state(state)

        return self._escalate(
            state,
            "contract_convergence_failed",
            f"contract spec check did not converge after {state.contract_attempts} attempts",
            worktree_for_summary=wt,
        )

    def _advance_from_approval_or_land(
        self,
        state: RunState,
        wt: Path,
        *,
        keep_workspaces: bool = False,
    ) -> RunState:
        assert state.feature_id is not None
        # Always query bp spec check --json for unresolved open questions in ALL modes.
        check = self.gate.spec_check(wt, [state.feature_id], strict=False)
        if check.open_questions:
            decisions = open_questions_to_decisions(check.open_questions)
            return self._escalate(
                state,
                "open_questions",
                f"spec.md/behaviors.yaml has {len(decisions)} unresolved open question(s)",
                decisions=decisions,
                waiting_human=True,
                worktree_for_summary=wt,
            )

        # Lock deterministic contract digest BEFORE entering APPROVAL or LAND_CONTRACT.
        digest = compute_contract_digest(wt, state.feature_id, state.change_path)
        state.approved_contract_digest = digest
        self.store.save_state(state)

        auto_cli = bool(state.metadata.get("auto_approve"))
        auto_policy = (
            state.mode == "INCREMENT"
            and self.config.policy.auto_approve_additive
        )
        if not state.approved and not auto_cli and not auto_policy:
            summary, _, _ = build_contract_summary(wt, state.feature_id, state.change_path)
            return self._escalate(
                state,
                "chg_approval",
                summary,
                waiting_human=True,
                worktree_for_summary=wt,
            )

        state.approved = True
        state.stage = "LAND_CONTRACT"
        self.store.save_state(state)
        state = self._land_contract(state, wt)
        if state.status != "running":
            return state
        if state.mode == "ADOPT":
            return self._deliver_adopt(state, wt, keep_workspaces=keep_workspaces)
        return self._run_implement_verify_deliver(state, keep_workspaces=keep_workspaces)

    def _land_contract(self, state: RunState, wt: Path) -> RunState:
        """D6 three-stage landing with immutable digest check and transactional rollback."""
        assert state.feature_id is not None
        pre_approval = state.base_commit or self.ws.current_head(wt)
        commit1_done = False
        try:
            # Verify contract digest matches the exact bytes approved by the human.
            if state.approved_contract_digest:
                current_digest = compute_contract_digest(wt, state.feature_id, state.change_path)
                if current_digest != state.approved_contract_digest:
                    return self._escalate(
                        state,
                        "contract_digest_mismatch",
                        "contract files were modified after approval; refusing to land tampered contract",
                        worktree_for_summary=wt,
                        details={
                            "expected_digest": state.approved_contract_digest,
                            "actual_digest": current_digest,
                        },
                    )

            # Stage 1: Commit 1 (accepted CHG + approved ledger deviations in ADOPT).
            extra_paths: list[str] = []
            if state.mode == "ADOPT" and (wt / "ledger" / "known-deviations.yaml").is_file():
                extra_paths.append("ledger/known-deviations.yaml")
            if state.change_path and (wt / state.change_path).is_file():
                state.approval_commit = self.ws.commit_approval(
                    wt,
                    state.change_path,
                    self.config.owner,
                    extra_paths=extra_paths,
                    author=self.config.policy.approval_author,
                )
                commit1_done = True
                self._log(
                    state,
                    "approval_committed",
                    {"commit": state.approval_commit, "change_path": state.change_path},
                )
            else:
                state.approval_commit = pre_approval

            # Stage 2: Freeze contract suite (via bp freeze) and commit Commit 2.
            feature_dir = wt / "specs" / state.feature_id
            if (feature_dir / "behaviors.yaml").is_file() and (feature_dir / "corpus.jsonl").is_file():
                holdout_out = (
                    self.store.holdout_dir(state.run_id) / "holdout.jsonl"
                    if self.config.policy.holdout
                    else None
                )
                freeze_out = self.gate.freeze(
                    wt,
                    state.feature_id,
                    holdout_out=holdout_out,
                    require_holdout=bool(self.config.policy.holdout and self.config.policy.require_holdout),
                    verify_discriminating=bool(self.config.policy.verify_discriminating),
                )
                self._log(state, "suite_frozen", {"output": freeze_out})

            state.contract_commit = self.ws.commit_contract(wt, state.feature_id)
            self._log(state, "contract_committed", {"commit": state.contract_commit})

            # Three-stage bp protect: pre_approval -> approval -> contract.
            protect = self.gate.protect(
                wt,
                pre_approval=pre_approval,
                approval=state.approval_commit,
                head=state.contract_commit,
            )
            self.store.write_gate_report(state.run_id, "protect-contract.json", protect.to_dict())
            if not protect.ok:
                if commit1_done:
                    self.ws.reset_worktree_hard(wt, pre_approval)
                    state.approval_commit = None
                    state.contract_commit = None
                return self._escalate(
                    state,
                    "protect_failed",
                    f"bp protect blocked contract landing: {'; '.join(protect.errors)}",
                    worktree_for_summary=wt,
                )

            if state.mode == "ADOPT":
                gate_rep = self.gate.verify_candidate(
                    wt,
                    base=state.approval_commit,
                    head=state.contract_commit,
                    target_feature=state.feature_id,
                    checkout_head=True,
                )
                self.store.write_gate_report(state.run_id, "gate-adopt.json", gate_rep.to_dict())
                state.last_gate_summary = gate_rep.to_dict().get("summary")
                if not gate_rep.ok or not gate_rep.checks:
                    if commit1_done:
                        self.ws.reset_worktree_hard(wt, pre_approval)
                        state.approval_commit = None
                        state.contract_commit = None
                    bundle = summarize_gate_report(
                        gate_rep, max_bytes=self.config.budgets.feedback_max_bytes
                    )
                    return self._escalate(
                        state,
                        "adopt_gate_failed",
                        f"ADOPT baseline failed gate: {', '.join(bundle.failed_checks) or 'empty gate'}",
                        worktree_for_summary=wt,
                    )
        except Exception as exc:  # noqa: BLE001 - fail-closed transactional rollback
            if commit1_done:
                try:
                    self.ws.reset_worktree_hard(wt, pre_approval)
                except Exception:  # noqa: BLE001
                    pass
                state.approval_commit = None
                state.contract_commit = None
            return self._escalate(state, "land_contract_failed", str(exc), worktree_for_summary=wt)

        state.stage = "DELIVER" if state.mode == "ADOPT" else "IMPLEMENT"
        self.store.save_state(state)
        return state

    def _deliver_adopt(
        self,
        state: RunState,
        wt: Path,
        *,
        keep_workspaces: bool = False,
    ) -> RunState:
        assert state.contract_commit is not None
        delivery = self.ws.deliver_candidate(
            wt,
            state.contract_commit,
            mode=self.config.deliver,
            run_id=state.run_id,
            title=f"chore: adopt baseline for {state.feature_id}",
            body=f"factory-app ADOPT baseline ({state.run_id})",
        )
        if self.config.deliver == "local-commit":
            self.ws.update_branch_ref(self.config.integration_branch, state.contract_commit)
        state.delivery_ref = delivery
        state.candidate_commit = state.contract_commit
        state.stage = "DELIVER"
        state.status = "delivered"
        self._log(state, "delivered", {"ref": delivery, "mode": self.config.deliver})
        self.store.save_state(state)
        if not keep_workspaces:
            self.cleanup_workspaces(run_id=state.run_id)
        return state

    def _collect_check_details(
        self,
        impl_ws: Path,
        report: GateReport,
    ) -> dict[str, CheckReport]:
        details: dict[str, CheckReport] = {}
        for item in report.checks:
            if not item.ok and item.name.startswith("check:"):
                fid = item.name.split(":", 1)[1]
                try:
                    details[item.name] = self.gate.check(impl_ws, feature=fid)
                except GateExecutionError:
                    continue
        return details

    def _run_implement_verify_deliver(
        self,
        state: RunState,
        *,
        keep_workspaces: bool = False,
    ) -> RunState:
        assert state.feature_id is not None
        assert state.contract_commit is not None
        impl_ws = self._ensure_impl_worktree(state)
        driver = self._get_coding_driver()

        summary_text, _, _ = build_contract_summary(impl_ws, state.feature_id, state.change_path)
        tasks_file = impl_ws / "specs" / state.feature_id / "tasks.md"
        tasks_text = tasks_file.read_text(encoding="utf-8") if tasks_file.is_file() else "(no tasks.md)"
        feedback = str(state.metadata.get("coding_feedback") or "")
        max_attempts = self.config.budgets.coding_attempts + self._budget_ext(state)

        while state.coding_attempts < max_attempts:
            state.coding_attempts += 1
            attempt = state.coding_attempts
            state.stage = "IMPLEMENT"
            self.store.save_state(state)

            pre_ref = self.ws.checkpoint_attempt(impl_ws, f"attempt-{attempt}")
            prompt = render_prompt(
                "coding.md",
                {
                    "RUN_ID": state.run_id,
                    "FEATURE_ID": state.feature_id,
                    "CONTRACT_SUMMARY": summary_text,
                    "TASKS_TEXT": tasks_text,
                    "PROTECTED_PATHS": ", ".join(self.config.protected_paths),
                    "FEEDBACK": f"\n\n{feedback}" if feedback else "",
                },
            )
            self.store.write_prompt(state.run_id, f"coding-{attempt}.md", prompt)
            task = AgentTask(
                role="coding",
                workdir=impl_ws,
                prompt=prompt,
                timeout_s=self.config.budgets.agent_timeout_s,
                tool_policy=ToolPolicy(
                    allow_write=True,
                    allow_shell=True,
                    read_only_paths=self.config.protected_paths,
                    masked_paths=self.store.masked_paths_for_agent(),
                    sandbox=self.config.policy.sandbox,
                ),
                transcript_path=self.store.transcript_path(state.run_id, f"coding-{attempt}.log"),
                env_allowlist=self.config.env_allowlist,
            )
            result = driver.run(task)
            self._record_usage_and_duration(state, "IMPLEMENT", result.duration_s, result.usage)
            self._log(
                state,
                "coding_attempt",
                {
                    "attempt": attempt,
                    "driver": driver.name,
                    "exit_code": result.exit_code,
                    "duration_s": result.duration_s,
                    "usage": result.usage,
                },
            )

            # L2 enforcement: protected paths (including gitignored files) relative to contract_commit.
            prot = self.ws.check_protected_paths(impl_ws, state.contract_commit)
            if not prot.ok:
                state.protected_violations += 1
                self.ws.rollback_violating_attempt(impl_ws, pre_ref, state.contract_commit)
                self._log(
                    state,
                    "protected_violation",
                    {
                        "attempt": attempt,
                        "violations": list(prot.violations),
                        "history_rewritten": prot.history_rewritten,
                    },
                )
                feedback = build_violation_feedback(
                    prot.violations, history_rewritten=prot.history_rewritten
                )
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            if result.exit_code != 0:
                feedback = f"Coding agent exited with code {result.exit_code}: {result.summary}"
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            # VERIFY stage: fail-closed commit + 3-stage bp protect + clean checkout bp gate + holdout + mutation.
            state.stage = "VERIFY"
            self.store.save_state(state)
            verify_t0 = time.monotonic()

            try:
                candidate_commit = self.ws.commit_candidate(
                    impl_ws,
                    state.run_id,
                    contract_commit=state.contract_commit,
                    feature_id=state.feature_id,
                )
                state.candidate_commit = candidate_commit
            except WorkspaceError as exc:
                self._record_usage_and_duration(state, "VERIFY", time.monotonic() - verify_t0)
                feedback = f"VERIFY commit rejected: {exc}"
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            # Fail-closed check: required/extracted holdout must exist and be valid JSONL.
            holdout_arg: str | None = None
            if state.holdout_required or state.holdout_count > 0 or state.holdout_path:
                if not _holdout_file_valid(state.holdout_path):
                    self._record_usage_and_duration(state, "VERIFY", time.monotonic() - verify_t0)
                    return self._escalate(
                        state,
                        "holdout_missing",
                        "required private holdout corpus is missing or corrupt; refusing to deliver",
                        worktree_for_summary=impl_ws,
                    )
                holdout_arg = state.holdout_path

            # Three-stage lineage verification via bp protect.
            if state.base_commit and state.approval_commit:
                try:
                    p3 = self.gate.protect(
                        impl_ws,
                        pre_approval=state.base_commit,
                        approval=state.approval_commit,
                        base=state.contract_commit,
                        head=candidate_commit,
                    )
                except Exception as exc:  # noqa: BLE001 - fail-closed
                    self._record_usage_and_duration(state, "VERIFY", time.monotonic() - verify_t0)
                    return self._escalate(
                        state,
                        "protect_error",
                        f"three-stage bp protect raised error: {exc}",
                        worktree_for_summary=impl_ws,
                    )
                self.store.write_gate_report(state.run_id, f"protect-verify-{attempt}.json", p3.to_dict())
                if not p3.ok:
                    self._record_usage_and_duration(state, "VERIFY", time.monotonic() - verify_t0)
                    return self._escalate(
                        state,
                        "protect_failed",
                        f"three-stage bp protect failed: {'; '.join(p3.errors)}",
                        worktree_for_summary=impl_ws,
                    )

            # Unified trusted bp gate with --checkout-head, --feature, --holdout, --auto-mutants.
            try:
                verify_report = self.gate.verify_candidate(
                    impl_ws,
                    base=state.contract_commit,
                    head=candidate_commit,
                    target_feature=state.feature_id,
                    checkout_head=True,
                    holdout=holdout_arg,
                    auto_mutants=self.config.policy.auto_mutants,
                    min_mutation_score=self.config.policy.min_mutation_score,
                )
            except Exception as exc:  # noqa: BLE001 - NEVER fall through to _deliver
                self._record_usage_and_duration(state, "VERIFY", time.monotonic() - verify_t0)
                state.gate_failure_categories["gate_error"] = (
                    state.gate_failure_categories.get("gate_error", 0) + 1
                )
                self._log(state, "verify_error", {"attempt": attempt, "error": str(exc)})
                feedback = f"VERIFY gate execution error: {exc}"
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            self._record_usage_and_duration(state, "VERIFY", time.monotonic() - verify_t0)
            self.store.write_gate_report(state.run_id, f"gate-attempt-{attempt}.json", verify_report.to_dict())
            self.store.write_gate_report(state.run_id, "verify.json", verify_report.to_dict())
            state.last_gate_summary = verify_report.to_dict().get("summary")
            if verify_report.mutation_score is not None:
                state.mutation_score = verify_report.mutation_score

            # Absolute fail-closed invariant: empty check list OR ok=False MUST NOT deliver.
            if not verify_report.checks or not verify_report.ok:
                if not verify_report.checks:
                    state.gate_failure_categories["empty_gate"] = (
                        state.gate_failure_categories.get("empty_gate", 0) + 1
                    )
                    return self._escalate(
                        state,
                        "empty_gate_report",
                        "bp gate returned 0 checks (fail-closed); refusing to deliver",
                        worktree_for_summary=impl_ws,
                    )
                details = self._collect_check_details(impl_ws, verify_report)
                bundle = summarize_gate_report(
                    verify_report,
                    check_details=details,
                    max_bytes=self.config.budgets.feedback_max_bytes,
                    repeat_count=0,
                )
                for cat, cnt in bundle.categories.items():
                    state.gate_failure_categories[cat] = state.gate_failure_categories.get(cat, 0) + cnt
                if any(c.name.startswith("holdout:") and not c.ok for c in verify_report.checks):
                    self._log(
                        state,
                        "holdout_failed",
                        {"attempt": attempt, "summary": verify_report.to_dict().get("summary")},
                    )
                    feedback = (
                        "## Holdout Verification Failed (Possible Overfitting)\n\n"
                        "Your implementation passed the public corpus but failed hidden holdout traces. "
                        "Do not special-case public fixtures; implement the general rule from the contract.\n\n"
                        + bundle.text
                    )
                else:
                    if bundle.signature and bundle.signature == state.last_failure_signature:
                        state.repeat_failure_count += 1
                    else:
                        state.last_failure_signature = bundle.signature
                        state.repeat_failure_count = 1
                    if state.repeat_failure_count >= self.config.budgets.stuck_repeat_limit:
                        return self._escalate(
                            state,
                            "coding_stuck_loop",
                            f"identical gate failure repeated {state.repeat_failure_count} times: "
                            f"{', '.join(bundle.failed_checks)}",
                            worktree_for_summary=impl_ws,
                            details={"failed_checks": list(bundle.failed_checks)},
                        )
                    if state.repeat_failure_count >= 2:
                        bundle = summarize_gate_report(
                            verify_report,
                            check_details=details,
                            max_bytes=self.config.budgets.feedback_max_bytes,
                            repeat_count=state.repeat_failure_count,
                        )
                    feedback = bundle.text
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            # All checks passed — safe to deliver!
            state.metadata.pop("coding_feedback", None)
            state.last_error = None
            return self._deliver(state, impl_ws, keep_workspaces=keep_workspaces)

        return self._escalate(
            state,
            "coding_convergence_failed",
            f"coding loop did not converge after {state.coding_attempts} attempt(s)",
            worktree_for_summary=impl_ws,
        )

    def _deliver(
        self,
        state: RunState,
        impl_ws: Path,
        *,
        keep_workspaces: bool = False,
    ) -> RunState:
        assert state.candidate_commit is not None
        state.stage = "DELIVER"
        self.store.save_state(state)
        try:
            delivery = self.ws.deliver_candidate(
                impl_ws,
                state.candidate_commit,
                mode=self.config.deliver,
                run_id=state.run_id,
                title=f"feat: {state.feature_id or state.run_id}",
                body=(
                    f"Automated factory-app delivery for run `{state.run_id}`.\n\n"
                    f"- Mode: `{state.mode}`\n"
                    f"- Feature: `{state.feature_id or '-'}`\n"
                    f"- Contract commit: `{state.contract_commit or '-'}`\n"
                    f"- Candidate commit: `{state.candidate_commit}`\n"
                ),
            )
            if self.config.deliver == "local-commit":
                self.ws.update_branch_ref(self.config.integration_branch, state.candidate_commit)
        except Exception as exc:  # noqa: BLE001
            return self._escalate(
                state,
                "deliver_failed",
                f"delivery failed: {exc}",
                worktree_for_summary=impl_ws,
            )
        state.delivery_ref = delivery
        state.status = "delivered"
        self._log(state, "delivered", {"ref": delivery, "mode": self.config.deliver})
        self.store.save_state(state)
        if not keep_workspaces:
            self.cleanup_workspaces(run_id=state.run_id)
        return state
