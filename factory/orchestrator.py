"""State-machine orchestrator coordinating workspaces, drivers, trusted bp, and escalations."""

from __future__ import annotations

import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from factory.config import FactoryConfig
from factory.drivers import AgentDriver, AgentTask, ToolPolicy, create_driver
from factory.escalation import (
    build_contract_summary,
    extract_open_questions,
    load_escalation,
    write_escalation,
)
from factory.feedback import (
    build_violation_feedback,
    summarize_gate_report,
    summarize_spec_check,
)
from factory.gate import CheckReport, GateExecutionError, GateReport, GateRunner
from factory.holdout import extract_holdout_traces, verify_holdout
from factory.models import DecisionItem, Escalation, RunState, utc_now_iso
from factory.probe import run_probe, should_run_probe
from factory.prompts import render_prompt
from factory.store import RunStore
from factory.workspace import WorkspaceError, WorkspaceManager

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


def _find_latest_change_path(root: Path, synced: Sequence[str] = ()) -> str | None:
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
    existing = _find_latest_change_path(root)
    if existing:
        existing_data = yaml.safe_load((root / existing).read_text(encoding="utf-8")) or {}
        if isinstance(existing_data, dict) and existing_data.get("status") == "proposed":
            return existing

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


class Orchestrator:
    """Runs the factory-app state machine end-to-end with resume support."""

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

    def _log(self, state: RunState, event: str, data: dict[str, Any] | None = None) -> None:
        self.store.append_event(state.run_id, event, stage=state.stage, data=data)

    def _record_bp(self, state: RunState) -> None:
        info = self.gate.verify()
        state.bp_version = info.version
        state.bp_commit = info.commit
        self._log(state, "bp_verified", info.to_dict())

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
    ) -> RunState:
        """M0 brownfield adoption: bp adopt + discover + spec check + approval + 3-stage landing."""
        base_commit = self.ws.ensure_integration_branch()
        state = self.store.create_run(
            "ADOPT",
            feature_id=feature_id,
            source_path=source,
            base_commit=base_commit,
        )
        self._record_bp(state)
        state.stage = "CLASSIFY"
        self.store.save_state(state)

        wt = self._ensure_contract_worktree(state)
        # Ensure SDD workspace exists in the worktree (additive).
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
        return self._advance_from_approval_or_land(state, wt)

    def run_request(
        self,
        request_path: str | Path,
        *,
        mode: str | None = None,
        feature_id: str | None = None,
        title: str | None = None,
        auto_approve: bool = False,
    ) -> RunState:
        """Run a Markdown requirement through CONTRACT -> PROBE -> APPROVAL -> LAND -> IMPLEMENT -> VERIFY -> DELIVER."""
        req_file = Path(request_path).expanduser().resolve()
        if not req_file.is_file():
            raise FileNotFoundError(f"request file not found: {req_file}")
        request_text = req_file.read_text(encoding="utf-8")

        base_commit = self.ws.ensure_integration_branch()
        resolved_mode = _classify_mode(self.repo_root, mode, feature_id)
        state = self.store.create_run(
            resolved_mode,
            request_path=str(req_file),
            feature_id=feature_id,
            base_commit=base_commit,
            metadata={"request_text": request_text, "auto_approve": auto_approve},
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
            # Avoid numeric prefix rejected by bp spec new.
            if re.match(r"^\d+", feat_title):
                feat_title = f"Feature {feat_title}"
            state.feature_id = self.gate.spec_new(wt, feat_title, self.config.owner)
            self._log(state, "feature_created", {"feature_id": state.feature_id})
        state.metadata["change_id"] = _next_change_id(wt)
        state.stage = "CONTRACT"
        self.store.save_state(state)

        return self._run_pipeline_from_contract(state, wt)

    def approve(
        self,
        run_id: str,
        *,
        answers: Mapping[str, str] | None = None,
        accept_chg: bool = False,
    ) -> RunState:
        """Record human answers and/or CHG approval on a waiting run."""
        state = self.store.load_state(run_id)
        if state.waiting_since:
            started = _parse_iso(state.waiting_since)
            if started is not None:
                elapsed_min = max(0.0, (datetime.now(timezone.utc) - started).total_seconds() / 60.0)
                state.human_minutes += elapsed_min
            state.waiting_since = None
        if answers:
            state.answers.update({str(k): str(v) for k, v in answers.items()})
        if accept_chg:
            state.approved = True
        state.pending_decisions = []
        self._log(
            state,
            "human_approved",
            {
                "answers": dict(answers or {}),
                "accept_chg": accept_chg,
                "human_minutes": round(state.human_minutes, 3),
            },
        )
        self.store.save_state(state)
        return state

    def resume(self, run_id: str) -> RunState:
        """Resume a run from its persisted stage."""
        state = self.store.load_state(run_id)
        if state.status in ("delivered",):
            return state
        if state.status == "waiting_human":
            has_answers = bool(state.answers)
            if not state.approved and not has_answers:
                return state
            state.status = "running"
            self._log(state, "run_resumed", {"from_stage": state.stage})
            self.store.save_state(state)
            wt = self._ensure_contract_worktree(state)
            if not state.approved and has_answers:
                # Answers provided for ambiguity / open questions: refine contract.
                state.stage = "CONTRACT"
                state.metadata["probe_done"] = True
                self.store.save_state(state)
                if state.mode == "ADOPT":
                    state = self._run_adopt_contract_loop(state, wt)
                    if state.status != "running":
                        return state
                    return self._advance_from_approval_or_land(state, wt)
                return self._run_pipeline_from_contract(state, wt)
            state.stage = "LAND_CONTRACT"
            self.store.save_state(state)

        if state.status == "escalated":
            raise WorkspaceError(f"run {run_id} is escalated ({state.escalation_reason}); cannot resume automatically")

        if state.stage == "CONTRACT":
            wt = self._ensure_contract_worktree(state)
            if state.mode == "ADOPT":
                state = self._run_adopt_contract_loop(state, wt)
                if state.status != "running":
                    return state
                return self._advance_from_approval_or_land(state, wt)
            return self._run_pipeline_from_contract(state, wt)

        if state.stage == "LAND_CONTRACT":
            wt = self._ensure_contract_worktree(state)
            state = self._land_contract(state, wt)
            if state.status != "running":
                return state
            if state.mode == "ADOPT":
                return self._deliver_adopt(state, wt)
            return self._run_implement_verify_deliver(state)

        if state.stage in ("IMPLEMENT", "VERIFY"):
            return self._run_implement_verify_deliver(state)

        if state.stage == "DELIVER":
            impl_ws = self._ensure_impl_worktree(state)
            return self._deliver(state, impl_ws)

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

        while state.contract_attempts < self.config.budgets.contract_attempts:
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
                tool_policy=ToolPolicy(allow_write=True, allow_shell=True, sandbox=self.config.policy.sandbox),
                transcript_path=self.store.transcript_path(state.run_id, f"adopt-{attempt}.log"),
                env_allowlist=self.config.env_allowlist,
            )
            result = driver.run(task)
            self._log(
                state,
                "contract_attempt",
                {
                    "attempt": attempt,
                    "driver": driver.name,
                    "exit_code": result.exit_code,
                    "duration_s": result.duration_s,
                },
            )
            # Ensure discovery did not alter implementation code.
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

    def _run_pipeline_from_contract(self, state: RunState, wt: Path) -> RunState:
        state = self._run_contract_loop(state, wt)
        if state.status != "running":
            return state

        # Optional M3 ambiguity probe.
        assert state.feature_id is not None
        added_count = _behavior_count(wt, state.feature_id)
        if not state.metadata.get("probe_done") and should_run_probe(
            self.config.policy.probe, state.mode, added_count
        ):
            probe_drivers = self._get_probe_drivers()
            if len(probe_drivers) >= 2:
                state.stage = "PROBE"
                self.store.save_state(state)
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
                    return self._run_pipeline_from_contract(state, wt)
                if outcome.status == "escalate":
                    return self._escalate(
                        state,
                        "ambiguity_detected",
                        outcome.summary,
                        decisions=outcome.decisions,
                        waiting_human=True,
                        worktree_for_summary=wt,
                    )

        return self._advance_from_approval_or_land(state, wt)

    def _run_contract_loop(self, state: RunState, wt: Path) -> RunState:
        assert state.feature_id is not None
        change_id = str(state.metadata.get("change_id") or _next_change_id(wt))
        request_text = str(state.metadata.get("request_text") or "")
        feedback = str(state.metadata.get("contract_feedback") or "")
        driver = self._get_contract_driver()

        while state.contract_attempts < self.config.budgets.contract_attempts:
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
                tool_policy=ToolPolicy(allow_write=True, allow_shell=False, sandbox=self.config.policy.sandbox),
                transcript_path=self.store.transcript_path(state.run_id, f"contract-{attempt}.log"),
                env_allowlist=self.config.env_allowlist,
            )
            result = driver.run(task)
            sync = self.ws.sync_contract_back(
                export_ws,
                wt,
                snapshot,
                target_feature=state.feature_id,
            )
            self._log(
                state,
                "contract_attempt",
                {
                    "attempt": attempt,
                    "driver": driver.name,
                    "exit_code": result.exit_code,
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

            # M3 holdout extraction: move holdout traces out of public corpus before commit/coding.
            if self.config.policy.holdout:
                extraction = extract_holdout_traces(
                    wt / "specs" / state.feature_id,
                    self.store.holdout_dir(state.run_id),
                )
                if extraction.holdout_path is not None:
                    state.holdout_path = str(extraction.holdout_path)
                    self._log(
                        state,
                        "holdout_extracted",
                        {"count": extraction.count, "traces": list(extraction.trace_ids)},
                    )

            check = self.gate.spec_check(wt, [state.feature_id], strict=False)
            self.store.write_gate_report(state.run_id, f"spec-check-{attempt}.json", check.to_dict())
            if check.ok:
                found_chg = _find_latest_change_path(wt, sync.synced)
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

    def _advance_from_approval_or_land(self, state: RunState, wt: Path) -> RunState:
        assert state.feature_id is not None
        open_qs = extract_open_questions(wt / "specs" / state.feature_id / "spec.md")
        if open_qs and not state.answers:
            return self._escalate(
                state,
                "open_questions",
                f"spec.md has {len(open_qs)} unresolved open question(s)",
                decisions=open_qs,
                waiting_human=True,
                worktree_for_summary=wt,
            )

        auto_cli = bool(state.metadata.get("auto_approve"))
        auto_policy = (
            state.mode == "INCREMENT"
            and self.config.policy.auto_approve_additive
            and not open_qs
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
            return self._deliver_adopt(state, wt)
        return self._run_implement_verify_deliver(state)

    def _land_contract(self, state: RunState, wt: Path) -> RunState:
        """D6 three-stage landing: Commit 1 (approval) -> Commit 2 (contract + frozen suite)."""
        assert state.feature_id is not None
        try:
            # Stage 1: Commit 1 (accepted CHG + approved ledger deviations if modified in ADOPT).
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
                self._log(
                    state,
                    "approval_committed",
                    {"commit": state.approval_commit, "change_path": state.change_path},
                )
            else:
                state.approval_commit = self.ws.current_head(wt)

            # Stage 2: Freeze contract suite and commit Commit 2 on top of Commit 1.
            feature_dir = wt / "specs" / state.feature_id
            if (feature_dir / "behaviors.yaml").is_file() and (feature_dir / "corpus.jsonl").is_file():
                freeze_out = self.gate.freeze(wt, state.feature_id)
                self._log(state, "suite_frozen", {"output": freeze_out})

            state.contract_commit = self.ws.commit_contract(wt, state.feature_id)
            self._log(state, "contract_committed", {"commit": state.contract_commit})

            # Verify bp protect --base Commit1 --head Commit2.
            protect = self.gate.protect(wt, base=state.approval_commit, head=state.contract_commit)
            self.store.write_gate_report(state.run_id, "protect-contract.json", protect.to_dict())
            if not protect.ok:
                return self._escalate(
                    state,
                    "protect_failed",
                    f"bp protect blocked contract landing: {'; '.join(protect.errors)}",
                    worktree_for_summary=wt,
                )

            if state.mode == "ADOPT":
                # In ADOPT mode, verify baseline passes full bp gate.
                gate_rep = self.gate.verify_candidate(
                    wt,
                    base=state.approval_commit,
                    head=state.contract_commit,
                    target_feature=state.feature_id,
                )
                self.store.write_gate_report(state.run_id, "gate-adopt.json", gate_rep.to_dict())
                state.last_gate_summary = gate_rep.to_dict().get("summary")
                if not gate_rep.ok:
                    bundle = summarize_gate_report(
                        gate_rep, max_bytes=self.config.budgets.feedback_max_bytes
                    )
                    return self._escalate(
                        state,
                        "adopt_gate_failed",
                        f"ADOPT baseline failed gate: {', '.join(bundle.failed_checks)}",
                        worktree_for_summary=wt,
                    )
        except (WorkspaceError, GateExecutionError) as exc:
            return self._escalate(state, "land_contract_failed", str(exc), worktree_for_summary=wt)

        state.stage = "DELIVER" if state.mode == "ADOPT" else "IMPLEMENT"
        self.store.save_state(state)
        return state

    def _deliver_adopt(self, state: RunState, wt: Path) -> RunState:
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

    def _run_implement_verify_deliver(self, state: RunState) -> RunState:
        assert state.feature_id is not None
        assert state.contract_commit is not None
        impl_ws = self._ensure_impl_worktree(state)
        driver = self._get_coding_driver()

        summary_text, _, _ = build_contract_summary(impl_ws, state.feature_id, state.change_path)
        tasks_file = impl_ws / "specs" / state.feature_id / "tasks.md"
        tasks_text = tasks_file.read_text(encoding="utf-8") if tasks_file.is_file() else "(no tasks.md)"
        feedback = str(state.metadata.get("coding_feedback") or "")

        while state.coding_attempts < self.config.budgets.coding_attempts:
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
                    sandbox=self.config.policy.sandbox,
                ),
                transcript_path=self.store.transcript_path(state.run_id, f"coding-{attempt}.log"),
                env_allowlist=self.config.env_allowlist,
            )
            result = driver.run(task)
            self._log(
                state,
                "coding_attempt",
                {
                    "attempt": attempt,
                    "driver": driver.name,
                    "exit_code": result.exit_code,
                    "duration_s": result.duration_s,
                },
            )

            # L2 enforcement: protected paths relative to contract_commit must be empty.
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

            # Local gate check.
            try:
                report = self.gate.verify_candidate(impl_ws, target_feature=state.feature_id)
            except GateExecutionError as exc:
                feedback = f"Gate execution error: {exc}"
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            self.store.write_gate_report(state.run_id, f"gate-attempt-{attempt}.json", report.to_dict())
            state.last_gate_summary = report.to_dict().get("summary")
            if not report.ok:
                details = self._collect_check_details(impl_ws, report)
                bundle = summarize_gate_report(
                    report,
                    check_details=details,
                    max_bytes=self.config.budgets.feedback_max_bytes,
                    repeat_count=0,
                )
                for cat, cnt in bundle.categories.items():
                    state.gate_failure_categories[cat] = state.gate_failure_categories.get(cat, 0) + cnt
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
                        report,
                        check_details=details,
                        max_bytes=self.config.budgets.feedback_max_bytes,
                        repeat_count=state.repeat_failure_count,
                    )
                feedback = bundle.text
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            # VERIFY stage: Commit 3 + L3 trusted bp gate --base Commit2 --head Commit3 + holdout.
            state.stage = "VERIFY"
            self.store.save_state(state)
            try:
                candidate_commit = self.ws.commit_candidate(
                    impl_ws,
                    state.run_id,
                    contract_commit=state.contract_commit,
                    feature_id=state.feature_id,
                )
                state.candidate_commit = candidate_commit
                verify_report = self.gate.verify_candidate(
                    impl_ws,
                    base=state.contract_commit,
                    head=candidate_commit,
                    target_feature=state.feature_id,
                )
            except (WorkspaceError, GateExecutionError) as exc:
                feedback = f"VERIFY failed: {exc}"
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            self.store.write_gate_report(state.run_id, "verify.json", verify_report.to_dict())
            state.last_gate_summary = verify_report.to_dict().get("summary")
            if not verify_report.ok:
                bundle = summarize_gate_report(
                    verify_report, max_bytes=self.config.budgets.feedback_max_bytes
                )
                feedback = bundle.text
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            # M3 holdout verification (anti-overfitting).
            if state.holdout_path and Path(state.holdout_path).is_file():
                try:
                    holdout_rep = verify_holdout(
                        self.gate, impl_ws, state.feature_id, state.holdout_path
                    )
                    self.store.write_gate_report(
                        state.run_id, f"holdout-attempt-{attempt}.json", holdout_rep.to_dict()
                    )
                except (GateExecutionError, FileNotFoundError, ValueError) as exc:
                    holdout_rep = None
                    feedback = f"Holdout verification error: {exc}"
                    self._log(state, "holdout_error", {"error": str(exc)})
                if holdout_rep is not None and not holdout_rep.ok:
                    state.gate_failure_categories["holdout"] = (
                        state.gate_failure_categories.get("holdout", 0) + 1
                    )
                    self._log(state, "holdout_failed", {"attempt": attempt, "summary": holdout_rep.summary})
                    feedback = (
                        "## Holdout Verification Failed (Possible Overfitting)\n\n"
                        "Your implementation passed the public corpus but failed hidden holdout traces. "
                        "Do not special-case public fixtures; implement the general rule from the contract."
                    )
                    state.metadata["coding_feedback"] = feedback
                    self.store.save_state(state)
                    continue

            # Advisory mutation metrics (if runner.yaml declares `mutants:`).
            self._maybe_record_mutation_score(state, impl_ws)
            state.metadata.pop("coding_feedback", None)
            state.last_error = None
            return self._deliver(state, impl_ws)

        return self._escalate(
            state,
            "coding_convergence_failed",
            f"coding loop did not converge after {state.coding_attempts} attempt(s)",
            worktree_for_summary=impl_ws,
        )

    def _maybe_record_mutation_score(self, state: RunState, impl_ws: Path) -> None:
        if not state.feature_id:
            return
        runner_path = impl_ws / "specs" / state.feature_id / "runner.yaml"
        if not runner_path.is_file():
            return
        try:
            runner = yaml.safe_load(runner_path.read_text(encoding="utf-8")) or {}
            mutants_rel = runner.get("mutants") if isinstance(runner, dict) else None
            if not mutants_rel:
                return
            mutants_path = impl_ws / str(mutants_rel)
            if not mutants_path.is_file():
                return
            metrics = self.gate.metrics(impl_ws, feature=state.feature_id, mutants=mutants_path)
            score = metrics.get("mutation_score")
            if isinstance(score, (int, float)):
                state.mutation_score = float(score)
                self._log(state, "mutation_measured", {"score": state.mutation_score})
        except (GateExecutionError, OSError, yaml.YAMLError):
            return

    def _deliver(self, state: RunState, impl_ws: Path) -> RunState:
        assert state.candidate_commit is not None
        state.stage = "DELIVER"
        self.store.save_state(state)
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
        state.delivery_ref = delivery
        state.status = "delivered"
        self._log(state, "delivered", {"ref": delivery, "mode": self.config.deliver})
        self.store.save_state(state)
        return state
