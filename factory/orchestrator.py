"""Slim 5-stage Software Factory orchestrator (CONTRACT -> APPROVAL -> IMPLEMENT -> VERIFY -> DELIVER)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import yaml

from bpack.discovery import RepoIndex
from factory.adopt import (
    ContractLockViolation,
    compute_recon_cache_key,
    format_pre_analysis_brief,
    materialize_adopt_contract_draft,
    run_adopt_pre_analysis,
    verify_locked_adopt_fields,
)
from factory.config import ConfigError, FactoryConfig
from factory.drivers import AgentDriver, AgentTask, ToolPolicy, create_driver
from factory.escalation import (
    build_contract_summary,
    build_test_conflict_escalation,
    open_questions_to_decisions,
    record_approved_test_edit,
    write_escalation,
)
from factory.feedback import (
    build_violation_feedback,
    contract_check_issues,
    contract_check_signature,
    summarize_adopt_replay_failure,
    summarize_contract_check,
    summarize_gate_report,
)
from factory.gate import CheckReport, GateExecutionError, GateReport, GateRunner
from factory.models import DecisionItem, DecisionOption, Escalation, RunState, utc_now_iso
from factory.prompts import render_prompt
from factory.store import RunStore
from factory.workspace import (
    WorkspaceError,
    WorkspaceManager,
    compute_contract_digest,
    is_tier1_path,
    is_tier2_path,
)

CHG_NUM_RE = re.compile(r"^CHG-(\d+)\.ya?ml$")
FR_ID_RE = re.compile(r"\b(FR-(?:[A-Za-z0-9]+-)*\d+[A-Za-z0-9_-]*)\b")
_EXCLUSION_ANSWER_RE = re.compile(r"\b(?:exclude|defer|skip|omit|waive|allow[-_ ]exclusions?)\b", re.I)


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
        if child.is_file() and child.suffix in (".yaml", ".yml"):
            match = CHG_NUM_RE.match(child.name)
            candidates.append((int(match.group(1)) if match else 0, f"changes/{child.name}"))
    if not candidates:
        return None
    candidates.sort()
    return candidates[-1][1]


def _ensure_chg_file_exists(
    root: Path,
    feature_id: str,
    change_id: str,
    owner: str,
    reason: str,
) -> str | None:
    for ext in (".yaml", ".yml"):
        existing_rel = f"changes/{change_id}{ext}"
        if (root / existing_rel).is_file():
            return existing_rel
    rel = f"changes/{change_id}.yaml"
    target = root / rel
    behaviors_path = root / "specs" / feature_id / "behaviors.yaml"
    if not behaviors_path.is_file():
        return None
    pack = yaml.safe_load(behaviors_path.read_text(encoding="utf-8")) or {}
    if not isinstance(pack, dict):
        return None
    beh_ids = [str(b["id"]) for b in (pack.get("behaviors") or []) if isinstance(b, dict) and b.get("id")]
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
    target.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")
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


def _extract_fr_ids(text: str) -> list[str]:
    seen: list[str] = []
    for match in FR_ID_RE.finditer(text or ""):
        fid = match.group(1)
        if fid not in seen:
            seen.append(fid)
    return seen


def detect_affected_gradle_modules(repo_root: str | Path, changed_files: Sequence[str]) -> list[str]:
    """Map changed relative file paths to affected Gradle module test tasks (e.g. `:order:test`)."""
    repo = Path(repo_root).resolve()
    tasks: set[str] = set()
    for rel in changed_files:
        parts = Path(str(rel).replace("\\", "/")).parts
        matched_mod: str | None = None
        for depth in range(len(parts) - 1, 0, -1):
            candidate = repo.joinpath(*parts[:depth])
            if (candidate / "build.gradle").is_file() or (candidate / "build.gradle.kts").is_file():
                matched_mod = ":".join(parts[:depth])
                break
        if matched_mod:
            tasks.add(f":{matched_mod}:test")
        else:
            tasks.add(":test")
    return sorted(tasks)


def _has_existing_contract_draft(wt: Path, feature_id: str) -> bool:
    fdir = wt / "specs" / feature_id
    if (fdir / "behaviors.yaml").is_file() or (fdir / "runner.yaml").is_file():
        return True
    systems_dir = wt / "specs" / "systems"
    return systems_dir.is_dir() and any(systems_dir.glob("*.yaml"))


def _feature_uses_test_adapter(wt: Path, feature_id: str) -> tuple[bool, bool]:
    """Return `(has_trace_behaviors, needs_test_adapter)` for `specs/<feature_id>`."""
    fdir = wt / "specs" / feature_id
    beh_path = fdir / "behaviors.yaml"
    runner_path = fdir / "runner.yaml"
    has_trace = False
    has_adapter_beh = False
    if beh_path.is_file():
        try:
            pack = yaml.safe_load(beh_path.read_text(encoding="utf-8")) or {}
            for beh in (pack.get("behaviors") or []) if isinstance(pack, dict) else []:
                if not isinstance(beh, dict):
                    continue
                ev = beh.get("evidence")
                if isinstance(ev, dict):
                    if str(ev.get("kind") or "").strip().lower() == "test":
                        has_adapter_beh = True
                    else:
                        has_trace = True
                elif str(beh.get("verifier") or "trace").strip().lower() == "test-adapter":
                    has_adapter_beh = True
                else:
                    has_trace = True
        except Exception:  # noqa: BLE001
            has_trace = True
    has_test_cmd = False
    if runner_path.is_file():
        try:
            rdoc = yaml.safe_load(runner_path.read_text(encoding="utf-8")) or {}
            if isinstance(rdoc, dict) and rdoc.get("test_command"):
                has_test_cmd = True
        except Exception:  # noqa: BLE001
            pass
    return has_trace, (has_adapter_beh or has_test_cmd)


def _pack_has_mapped_test_behaviors(beh_path: Path) -> bool:
    """Return True if `behaviors.yaml` declares at least one `evidence.kind == 'test'` behavior."""
    if not beh_path.is_file():
        return False
    try:
        pack = yaml.safe_load(beh_path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return False
    for beh in (pack.get("behaviors") or []) if isinstance(pack, dict) else []:
        if not isinstance(beh, dict):
            continue
        ev = beh.get("evidence")
        if isinstance(ev, dict) and str(ev.get("kind") or "").strip().lower() == "test":
            return True
        if str(beh.get("verifier") or "").strip().lower() == "test-adapter":
            return True
    return False


class Orchestrator:
    """Slim fail-closed state machine with single-stage contract landing."""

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
        recon_driver: AgentDriver | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).expanduser().resolve()
        self.config = config
        self.store = store or RunStore(self.repo_root)
        self.gate = gate or GateRunner(
            config.bp_home,
            bp_commit=config.bp_commit,
            bp_pin_strict=config.bp_pin_strict,
            gradle_max_workers=config.policy.gradle_max_workers,
            gradle_no_daemon=config.policy.gradle_no_daemon,
            runner_max_workers=config.policy.runner_max_workers,
            audit_cache_dir=self.store.state_base / "cache" / "audit",
            sandbox_runner=config.policy.sandbox_runner,
        )
        self.ws = workspace or WorkspaceManager(
            self.repo_root,
            config.protected_paths,
            integration_branch=config.integration_branch,
        )
        self._contract_driver = contract_driver
        self._injected_contract_driver = contract_driver is not None
        self._coding_driver = coding_driver
        self._recon_driver = recon_driver
        self._on_progress = on_progress

    def _emit_progress(self, message: str) -> None:
        if self._on_progress is not None:
            self._on_progress(message)

    def _get_contract_driver(self) -> AgentDriver:
        if self._contract_driver is None:
            self._contract_driver = create_driver(self.config.drivers.contract, self.config)
        return self._contract_driver

    def _get_coding_driver(self) -> AgentDriver:
        if self._coding_driver is None:
            self._coding_driver = create_driver(self.config.drivers.coding, self.config)
        return self._coding_driver

    def _get_recon_driver(self) -> AgentDriver | None:
        if not self.config.policy.pre_analyze:
            raise ConfigError("policy.pre_analyze=False is not allowed in ADOPT; Recon Agent is mandatory")
        if self._recon_driver is not None:
            return self._recon_driver
        if self.config.drivers.recon:
            self._recon_driver = create_driver(self.config.drivers.recon, self.config)
            return self._recon_driver
        if not self._injected_contract_driver:
            return self._get_contract_driver()
        return None

    def _log(self, state: RunState, event: str, data: dict[str, Any] | None = None) -> None:
        self.store.append_event(state.run_id, event, stage=state.stage, data=data)

    def _record_bp(self, state: RunState) -> None:
        self._emit_progress("verifying bpack...")
        info = self.gate.verify()
        state.bp_version = info.version
        state.bp_commit = info.commit
        commit_short = f" ({info.commit[:12]})" if info.commit else ""
        self._emit_progress(f"bpack verified: {info.version}{commit_short}")
        self._log(state, "bp_verified", info.to_dict())

    def _budget_ext(self, state: RunState) -> int:
        try:
            return max(0, int(state.metadata.get("budget_extension") or 0))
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
        self._log(state, "escalation_written", {"reason": reason, "summary": summary, "waiting_human": waiting_human})
        kind = "waiting for human" if waiting_human else "escalated"
        self._emit_progress(f"{kind}: {reason} — {summary}")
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
        removed: list[str] = []
        targets = [run_id] if run_id else [r.run_id for r in self.store.list_runs() if r.status == "delivered"]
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
        if not self.config.policy.pre_analyze:
            raise ConfigError("policy.pre_analyze=False is not allowed in ADOPT; Recon Agent is mandatory")
        with self.store.lock_repo():
            base_commit = self.ws.ensure_integration_branch()
            state = self.store.create_run(
                "ADOPT",
                feature_id=feature_id,
                source_path=source,
                base_commit=base_commit,
                metadata={"keep_workspaces": keep_workspaces, "auto_approve": auto_approve},
            )
            self._emit_progress(
                f"run {state.run_id} created (mode=ADOPT, source={source}, run_dir={self.store.run_dir(state.run_id)})"
            )
            self._record_bp(state)
            self._emit_progress("creating contract worktree...")
            wt = self._ensure_contract_worktree(state)
            self._emit_progress(f"initializing bpack workspace in {wt}...")
            self.gate.init_workspace(wt, self.config.owner)

            if not state.feature_id:
                feat_title = title or f"Baseline for {Path(source).name}"
                state.feature_id = self.gate.new_feature(wt, feat_title, self.config.owner)
                self._log(state, "feature_created", {"feature_id": state.feature_id})
                self._emit_progress(f"created feature {state.feature_id}")
            else:
                self._emit_progress(f"using feature {state.feature_id}")
            state.metadata["change_id"] = _next_change_id(wt)
            state.stage = "CONTRACT"
            self.store.save_state(state)

            state = self._run_adopt_contract_loop(state, wt)
            if state.status != "running":
                return state
            return self._advance_from_approval(state, wt, keep_workspaces=keep_workspaces)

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
                    "required_frs": _extract_fr_ids(request_text),
                    "auto_approve": auto_approve,
                    "keep_workspaces": keep_workspaces,
                },
            )
            self._emit_progress(
                f"run {state.run_id} created (mode={resolved_mode}, run_dir={self.store.run_dir(state.run_id)})"
            )
            self._record_bp(state)
            self._emit_progress("creating contract worktree...")
            wt = self._ensure_contract_worktree(state)
            self._emit_progress(f"initializing bpack workspace in {wt}...")
            self.gate.init_workspace(wt, self.config.owner)

            if not state.feature_id:
                first_heading = next(
                    (line.lstrip("# ").strip() for line in request_text.splitlines() if line.strip()),
                    "New feature",
                )
                feat_title = title or first_heading[:60]
                if re.match(r"^\d+", feat_title):
                    feat_title = f"Feature {feat_title}"
                state.feature_id = self.gate.new_feature(wt, feat_title, self.config.owner)
                self._log(state, "feature_created", {"feature_id": state.feature_id})
                self._emit_progress(f"created feature {state.feature_id}")
            else:
                self._emit_progress(f"using feature {state.feature_id}")
            state.metadata["change_id"] = _next_change_id(wt)
            state.stage = "CONTRACT"
            self.store.save_state(state)

            state = self._run_contract_loop(state, wt)
            if state.status != "running":
                return state
            return self._advance_from_approval(state, wt, keep_workspaces=keep_workspaces)

    def approve(
        self,
        run_id: str,
        *,
        answers: Mapping[str, str] | None = None,
        accept_chg: bool = False,
        allow_exclusions: bool = False,
        approve_test_edits: Sequence[str] = (),
        reason: str = "",
    ) -> RunState:
        """Record human answers, CHG acceptance, or Tier-2 test edit approvals."""
        del allow_exclusions
        self.store.load_state(run_id)
        with self.store.lock_run(run_id):
            state = self.store.load_state(run_id)
            if accept_chg and answers:
                raise ValueError(
                    "cannot pass --accept-chg together with --answer; "
                    "submit answers first, run `factory resume`, then approve"
                )

            recorded_edits: list[dict[str, Any]] = []
            if approve_test_edits:
                target_ws = (
                    self._ensure_impl_worktree(state)
                    if state.contract_commit
                    else (
                        self._contract_worktree_path(state.run_id)
                        if self._contract_worktree_path(state.run_id).is_dir()
                        else self.repo_root
                    )
                )
                mf_files = self.ws._load_manifest_tier1_files(target_ws) if target_ws.is_dir() else []
                chg_rel = state.change_path or f"changes/CHG-{state.run_id}.yaml"
                assoc_beh = ""
                for d in state.pending_decisions or []:
                    if isinstance(d, dict) and d.get("behavior"):
                        assoc_beh = str(d["behavior"])
                        break
                if not assoc_beh and state.feature_id:
                    _, behs_sum, _ = build_contract_summary(target_ws, state.feature_id, state.change_path)
                    assoc_beh = ", ".join(b["id"] for b in behs_sum if b.get("id")) or state.feature_id

                approved_norm_set: set[str] = set()
                for raw_tp in approve_test_edits:
                    norm_tp = str(raw_tp or "").strip().replace("\\", "/").lstrip("./")
                    if not norm_tp or str(raw_tp).strip().startswith("/") or ".." in Path(norm_tp).parts:
                        raise ValueError(f"invalid test edit path: {raw_tp!r}")
                    if is_tier1_path(
                        norm_tp,
                        tier1_extra=self.config.policy.tier1_extra,
                        manifest_tier1_files=mf_files,
                    ):
                        raise ValueError(f"cannot approve Tier-1 read-only path: {norm_tp}")
                    if not is_tier2_path(
                        norm_tp,
                        tier1_extra=self.config.policy.tier1_extra,
                        manifest_tier1_files=mf_files,
                        tier2_patterns=self.config.policy.tier2_paths,
                    ):
                        raise ValueError(f"path is not a Tier-2 test path: {norm_tp}")
                    approved_norm_set.add(norm_tp)

                # Write accepted CHG entry on `target_ws` (and mirror to `repo_root` only if no contract_commit yet)
                if state.contract_commit and self.ws.current_head(target_ws) != state.contract_commit:
                    self.ws.reset_worktree_hard(target_ws, state.contract_commit)
                for norm_tp in sorted(approved_norm_set):
                    recorded_edits.append(
                        record_approved_test_edit(
                            target_ws,
                            chg_rel,
                            test_path=norm_tp,
                            conflict_behavior=assoc_beh,
                            approved_by=self.config.owner,
                            reason=reason,
                            feature_id=state.feature_id,
                        )
                    )
                if state.contract_commit:
                    state.contract_commit = self.ws.commit_approved_test_edit_chg(
                        target_ws,
                        chg_rel,
                        contract_commit=state.contract_commit,
                    )
                state.change_path = chg_rel
                existing_meta = [str(p) for p in (state.metadata.get("approved_test_edits") or ())]
                state.metadata["approved_test_edits"] = list(
                    dict.fromkeys([*existing_meta, *[e["path"] for e in recorded_edits]])
                )
                state.metadata["approved_test_edit_records"] = [
                    *list(state.metadata.get("approved_test_edit_records") or []),
                    *recorded_edits,
                ]
                # Clear matching `TC-*` pending decisions for the approved path(s)
                remaining_decs: list[dict[str, Any]] = []
                for d in state.pending_decisions or []:
                    if not isinstance(d, dict):
                        continue
                    did = str(d.get("id") or "")
                    q_txt = str(d.get("question") or "")
                    if did.startswith("TC-") and any(f"`{ap}`" in q_txt for ap in approved_norm_set):
                        continue
                    remaining_decs.append(d)
                state.pending_decisions = remaining_decs
                state.metadata["coding_feedback"] = (
                    "## Human Approved Tier-2 Test Edit(s)\n"
                    "You are authorized to modify ONLY the following approved Tier-2 test path(s):\n"
                    + "\n".join(f"- `{p}`" for p in sorted(approved_norm_set))
                    + "\nAll other existing Tier-2 tests and all Tier-1 files remain strictly read-only."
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
                        f"{', '.join(sorted(pending_ids))}"
                    )
                if state.feature_id:
                    wt = self._contract_worktree_path(state.run_id)
                    if wt.is_dir() and (wt / "specs" / state.feature_id).is_dir():
                        check = self.gate.check_contract(wt, [state.feature_id])
                        if not check.ok:
                            issues = contract_check_issues(check, max_items=5)
                            raise ValueError(
                                f"cannot --accept-chg while contract validation fails ({check.errors} error(s)): "
                                + "; ".join(issues)
                            )
                        if check.open_questions:
                            oq_ids = ", ".join(str(q.get("id") or "?") for q in check.open_questions)
                            raise ValueError(
                                f"cannot --accept-chg while unresolved open question(s) remain ({oq_ids})"
                            )
                        current_digest = compute_contract_digest(wt, state.feature_id, state.change_path)
                        if state.approved_contract_digest and current_digest != state.approved_contract_digest:
                            raise ValueError("contract files changed since escalation; refusing stale approval")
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
                        d for d in state.pending_decisions if str(d.get("id")) not in clean_answers
                    ]
                state.answers.update(clean_answers)

            if state.waiting_since:
                started = _parse_iso(state.waiting_since)
                if started is not None:
                    state.human_minutes += max(0.0, (datetime.now(timezone.utc) - started).total_seconds() / 60.0)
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
                    "approved_test_edits": [e["path"] for e in recorded_edits],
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
        if extend_budget < 0:
            raise ValueError(f"--extend-budget must be >= 0, got {extend_budget}")
        pre_state = self.store.load_state(run_id)
        if pre_state.status == "delivered":
            return pre_state
        if pre_state.status == "escalated" and not retry:
            raise WorkspaceError(
                f"run {run_id} is escalated ({pre_state.escalation_reason}); pass --retry to resume"
            )

        with self.store.lock_run(run_id):
            state = self.store.load_state(run_id)
            if state.status == "delivered":
                return state
            keep_ws = bool(keep_workspaces) if keep_workspaces is not None else bool(state.metadata.get("keep_workspaces", False))

            if state.status == "waiting_human":
                if state.pending_decisions:
                    rem = ", ".join(str(d.get("id")) for d in state.pending_decisions)
                    raise ValueError(f"cannot resume run {run_id}: unanswered decision(s): {rem}")
                if state.stage == "IMPLEMENT" and state.contract_commit:
                    state.status = "running"
                    self._log(state, "run_resumed", {"from_stage": state.stage})
                    self.store.save_state(state)
                    return self._run_implement_verify_deliver(state, keep_workspaces=keep_ws)
                if not state.approved and not state.answers:
                    return state
                state.status = "running"
                self._log(state, "run_resumed", {"from_stage": state.stage})
                wt = self._ensure_contract_worktree(state)
                if not state.approved and state.answers:
                    state.stage = "CONTRACT"
                    self.store.save_state(state)
                    state = (
                        self._run_adopt_contract_loop(state, wt)
                        if state.mode == "ADOPT"
                        else self._run_contract_loop(state, wt)
                    )
                    if state.status != "running":
                        return state
                    return self._advance_from_approval(state, wt, keep_workspaces=keep_ws)
                self.store.save_state(state)
                return self._land_and_continue(state, wt, keep_workspaces=keep_ws)

            if state.status == "escalated":
                if state.last_failure_kind == "frozen_test_failed":
                    raise WorkspaceError(
                        f"run {run_id} failed on frozen test(s) (last_failure_kind='frozen_test_failed'); "
                        "direct --retry on the same commit is forbidden. "
                        "Remove confirmed flaky tests via an accepted CHG or produce a new candidate commit."
                    )
                if state.last_failure_kind == "infra_error":
                    state.retry_count += 1
                state.metadata["budget_extension"] = self._budget_ext(state) + extend_budget
                state.status = "running"
                if state.candidate_commit and state.escalation_reason == "deliver_failed":
                    state.stage = "DELIVER"
                elif state.contract_commit:
                    state.stage = "IMPLEMENT"
                else:
                    state.stage = "CONTRACT"
                self._log(
                    state,
                    "run_retried",
                    {
                        "resume_stage": state.stage,
                        "extend_budget": extend_budget,
                        "retry_count": state.retry_count,
                        "last_failure_kind": state.last_failure_kind,
                    },
                )
                self.store.save_state(state)

            if state.stage == "CONTRACT":
                wt = self._ensure_contract_worktree(state)
                state = (
                    self._run_adopt_contract_loop(state, wt)
                    if state.mode == "ADOPT"
                    else self._run_contract_loop(state, wt)
                )
                if state.status != "running":
                    return state
                return self._advance_from_approval(state, wt, keep_workspaces=keep_ws)

            if state.stage in ("IMPLEMENT", "VERIFY"):
                return self._run_implement_verify_deliver(state, keep_workspaces=keep_ws)

            if state.stage == "DELIVER":
                impl_ws = self._ensure_impl_worktree(state)
                return self._deliver(state, impl_ws, keep_workspaces=keep_ws)

            return state

    # ------------------------------------------------------------------
    # Internal stages
    # ------------------------------------------------------------------

    def _format_established_scope_markdown(self, wt: Path, feature_id: str, state: RunState) -> str:
        del state
        lines = ["## Established Interface & Contract Inventory", ""]
        systems_dir = wt / "specs" / "systems"
        if systems_dir.is_dir():
            for b_file in sorted(systems_dir.glob("*.yaml")):
                try:
                    b_doc = yaml.safe_load(b_file.read_text(encoding="utf-8")) or {}
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(b_doc, dict):
                    continue
                faces = b_doc.get("faces") or {}
                if not isinstance(faces, dict):
                    continue
                for face in faces.get("upstream") or []:
                    if not isinstance(face, dict):
                        continue
                    proto = str(face.get("protocol") or "").strip().lower()
                    ops = [str(o).strip() for o in (face.get("operations") or []) if str(o).strip()]
                    if proto:
                        lines.append(f"- Protocol `{proto}`: {', '.join(ops) if ops else '(none)'}")
        beh_path = wt / "specs" / feature_id / "behaviors.yaml"
        if beh_path.is_file():
            try:
                pack = yaml.safe_load(beh_path.read_text(encoding="utf-8")) or {}
                for beh in (pack.get("behaviors") or []) if isinstance(pack, dict) else []:
                    if isinstance(beh, dict) and beh.get("id"):
                        lines.append(f"- Behavior `{beh['id']}`: {beh.get('title', '')}")
            except Exception:  # noqa: BLE001
                pass
        return "\n".join(lines) + "\n"

    def _worktree_dirty_sha256(self, wt: Path) -> str:
        st = self.ws._git(wt, "status", "--porcelain", "-z", check=False).stdout
        if not st:
            return ""
        diff = self.ws._git(wt, "diff", "HEAD", check=False).stdout
        h = hashlib.sha256()
        h.update(st.encode("utf-8", errors="replace"))
        h.update(b"\0")
        h.update(diff.encode("utf-8", errors="replace"))
        return h.hexdigest()

    def _run_verified_adopt_recon(
        self,
        state: RunState,
        wt: Path,
        change_id: str,
    ) -> tuple[dict[str, Any] | None, str]:
        assert state.feature_id is not None
        recon_drv = self._get_recon_driver()
        if recon_drv is None:
            return None, ""

        raw_idx = self.gate.discover_index(wt, source=state.source_path)
        repo_idx = RepoIndex.from_dict(raw_idx)
        head_sha = self.ws.current_head(wt)
        dirty_sha = self._worktree_dirty_sha256(wt)
        drv_model = getattr(recon_drv, "model", None) or ""
        cache_key = compute_recon_cache_key(
            repo_index=repo_idx,
            git_head_sha=head_sha,
            dirty_status_sha256=dirty_sha,
            target_source=repo_idx.target_source,
            driver_signature=f"{recon_drv.name}:{drv_model}",
        )
        shared_cache = self.store.state_base / "cache" / "recon" / f"{cache_key}.json"
        run_cache = self.store.run_dir(state.run_id) / "pre-analysis.json"

        self._emit_progress(f"running read-only Recon & Mapper agents (driver='{recon_drv.name}')...")
        pre = run_adopt_pre_analysis(
            wt,
            recon_drv,
            source=state.source_path,
            repo_index=repo_idx,
            cache_path=shared_cache,
            scratch_root=self.store.state_base / "scratch",
            transcript_dir=self.store.run_dir(state.run_id) / "transcripts",
            timeout_s=min(self.config.budgets.agent_timeout_s, 300),
            max_workers=self.config.policy.recon_max_workers,
            masked_paths=self.store.masked_paths_for_agent(),
            sandbox_runner=self.config.policy.sandbox_runner,
            env_allowlist=self.config.env_allowlist,
            on_progress=self._emit_progress if self._on_progress is not None else None,
        )
        run_cache.parent.mkdir(parents=True, exist_ok=True)
        run_cache.write_text(json.dumps(pre, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

        locked = materialize_adopt_contract_draft(
            wt, state.feature_id, change_id, owner=self.config.owner, pre=pre,
        )
        state.change_path = locked["change_path"]
        state.metadata["locked_adopt_fields"] = locked
        state.metadata["recon_cache_key"] = cache_key
        state.metadata["adopt_review"] = {
            "recon_plan": pre.get("recon_plan"),
            "runner_mapping": pre.get("runner_mapping"),
            "gaps": pre.get("gaps"),
            "warnings": pre.get("warnings"),
        }
        self.store.save_state(state)
        self._log(
            state,
            "adopt_pre_analysis",
            {
                "driver": recon_drv.name,
                "cache_key": cache_key,
                "behaviors": len(pre.get("behaviors") or ()),
                "gaps": len(pre.get("gaps") or ()),
                "warnings": list(pre.get("warnings") or ()),
            },
        )
        return pre, format_pre_analysis_brief(pre)

    def _run_adopt_contract_loop(self, state: RunState, wt: Path) -> RunState:
        assert state.feature_id is not None and state.source_path is not None
        change_id = str(state.metadata.get("change_id") or _next_change_id(wt))
        feedback = str(state.metadata.get("contract_feedback") or "")
        pre, pre_brief = self._run_verified_adopt_recon(state, wt, change_id)
        locked_fields = state.metadata.get("locked_adopt_fields")
        pre_approved_exec = bool(state.approved or state.metadata.get("auto_approve"))

        if (
            pre is not None
            and pre.get("behaviors")
            and not self._injected_contract_driver
            and not feedback
        ):
            check = self.gate.check_contract(wt, [state.feature_id])
            self.store.write_gate_report(state.run_id, "contract-check-adopt-materialized.json", check.to_dict())
            if check.ok and not check.open_questions:
                if pre_approved_exec:
                    replay_failure = self._run_adopt_baseline_replay(state, wt, 0)
                    if replay_failure is None:
                        return state
                    _, bundle = replay_failure
                    feedback = bundle.text
                    state.metadata["contract_feedback"] = feedback
                    self.store.save_state(state)
                else:
                    return state

        driver = self._get_contract_driver()
        max_attempts = self.config.budgets.contract_attempts + self._budget_ext(state)

        while state.contract_attempts < max_attempts:
            state.contract_attempts += 1
            attempt = state.contract_attempts
            answers_block = (
                "\n\n## Human Decisions\n\n" + "\n".join(f"- {k}: {v}" for k, v in sorted(state.answers.items()))
                if state.answers
                else ""
            )
            combined_feedback = f"{feedback}{answers_block}"
            if attempt >= 2 and _has_existing_contract_draft(wt, state.feature_id):
                established_scope = self._format_established_scope_markdown(wt, state.feature_id, state)
                if pre_brief:
                    established_scope = f"{established_scope}\n{pre_brief}"
                prompt = render_prompt(
                    "adopt_repair.md",
                    {
                        "ATTEMPT": str(attempt),
                        "SOURCE_PATH": state.source_path,
                        "FEATURE_ID": state.feature_id,
                        "CHANGE_ID": change_id,
                        "ESTABLISHED_SCOPE": established_scope,
                        "FEEDBACK": f"\n\n{combined_feedback}" if combined_feedback else "",
                    },
                )
            else:
                discover_prompt = self.gate.discover(
                    wt,
                    state.feature_id,
                    source=state.source_path,
                    include_repo_index=(pre is None),
                )
                if pre_brief:
                    discover_prompt = f"{pre_brief}\n{discover_prompt}"
                prompt = render_prompt(
                    "adopt.md",
                    {
                        "DISCOVER_PROMPT": discover_prompt,
                        "FEATURE_ID": state.feature_id,
                        "CHANGE_ID": change_id,
                        "FEEDBACK": f"\n\n{combined_feedback}" if combined_feedback else "",
                    },
                )
            self.store.write_prompt(state.run_id, f"adopt-{attempt}.md", prompt)
            transcript = self.store.transcript_path(state.run_id, f"adopt-{attempt}.log")

            if locked_fields is not None:
                export_ws = self._contract_export_path(state.run_id)
                export_snap = self.ws.export_contract_workspace(wt, export_ws)
                task = AgentTask(
                    role="contract",
                    workdir=export_ws,
                    prompt=prompt,
                    timeout_s=self.config.budgets.agent_timeout_s,
                    tool_policy=ToolPolicy(
                        allow_write=True,
                        allow_shell=False,
                        masked_paths=self.store.masked_paths_for_agent(),
                        sandbox_runner=self.config.policy.sandbox_runner,
                    ),
                    transcript_path=transcript,
                    env_allowlist=self.config.env_allowlist,
                    on_progress=self._emit_progress if self._on_progress is not None else None,
                )
            else:
                export_ws = None
                export_snap = {}
                task = AgentTask(
                    role="contract",
                    workdir=wt,
                    prompt=prompt,
                    timeout_s=self.config.budgets.agent_timeout_s,
                    tool_policy=ToolPolicy(
                        allow_write=True,
                        allow_shell=False,
                        masked_paths=self.store.masked_paths_for_agent(),
                        sandbox_runner=self.config.policy.sandbox_runner,
                    ),
                    transcript_path=transcript,
                    env_allowlist=self.config.env_allowlist,
                    on_progress=self._emit_progress if self._on_progress is not None else None,
                )

            self._emit_progress(
                f"adopt attempt {attempt}/{max_attempts}: running driver '{driver.name}' "
                f"(timeout={task.timeout_s}s, transcript={transcript})"
            )
            result = driver.run(task)
            self._emit_progress(
                f"adopt attempt {attempt}/{max_attempts} finished (exit={result.exit_code}, duration={result.duration_s}s)"
            )
            self._log(state, "contract_attempt", {"attempt": attempt, "driver": driver.name, "exit_code": result.exit_code})

            if export_ws is not None and locked_fields is not None:
                try:
                    self.ws.sync_contract_back(export_ws, wt, export_snap, target_feature=state.feature_id, allowed_change_path=f"changes/{change_id}.yaml")
                finally:
                    self._wipe_contract_export(state.run_id)
                try:
                    verify_locked_adopt_fields(wt, state.feature_id, locked_fields)
                except ContractLockViolation:
                    if pre is not None:
                        materialize_adopt_contract_draft(
                            wt, state.feature_id, change_id, owner=self.config.owner, pre=pre,
                        )
                    raise
            else:
                reverted = self.ws.check_and_revert_adopt_source(wt, state.base_commit or "HEAD")
                if reverted:
                    self._emit_progress(f"reverted {len(reverted)} unauthorized source edit(s): {', '.join(reverted)}")
                    feedback = "## Source Modification Blocked\nReverted:\n" + "\n".join(f"- `{p}`" for p in reverted)
                    state.metadata["contract_feedback"] = feedback
                    self.store.save_state(state)
                    continue

            if result.exit_code != 0:
                self._emit_progress(f"driver failed: {result.summary[:200]}")
                feedback = f"Discovery exited with code {result.exit_code}: {result.summary}"
                state.metadata["contract_feedback"] = feedback
                self.store.save_state(state)
                continue

            self._emit_progress(f"checking contract for {state.feature_id}...")
            check = self.gate.check_contract(wt, [state.feature_id])
            self.store.write_gate_report(state.run_id, f"contract-check-adopt-{attempt}.json", check.to_dict())
            if not check.ok:
                issues = contract_check_issues(check, max_items=10)
                self._emit_progress(
                    f"contract check failed ({check.errors} errors, {check.warnings} warnings):"
                )
                for item in issues:
                    self._emit_progress(f"  - {item}")
                sig = contract_check_signature(check)
                if sig and sig == state.last_failure_signature:
                    state.repeat_failure_count += 1
                else:
                    state.last_failure_signature = sig
                    state.repeat_failure_count = 1
                if state.repeat_failure_count >= self.config.budgets.stuck_repeat_limit:
                    return self._escalate(
                        state, "contract_stuck_loop",
                        f"identical contract validation failure repeated {state.repeat_failure_count} times: {'; '.join(issues[:3])}",
                        worktree_for_summary=wt,
                    )
                feedback = summarize_contract_check(
                    check,
                    max_bytes=self.config.budgets.feedback_max_bytes,
                    repeat_count=state.repeat_failure_count,
                )
                state.metadata["contract_feedback"] = feedback
                self.store.save_state(state)
                continue

            self._emit_progress(
                f"contract check passed ({check.errors} errors, {check.warnings} warnings)"
            )
            if check.open_questions:
                state.change_path = _ensure_chg_file_exists(
                    wt, state.feature_id, change_id, self.config.owner,
                    reason=f"adopt baseline for {state.feature_id}",
                )
                state.metadata.pop("contract_feedback", None)
                state.last_failure_signature = None
                state.repeat_failure_count = 0
                self.store.save_state(state)
                return state

            if pre_approved_exec:
                replay_failure = self._run_adopt_baseline_replay(state, wt, attempt)
                if replay_failure is not None:
                    stage_name, bundle = replay_failure
                    if bundle.signature and bundle.signature == state.last_failure_signature:
                        state.repeat_failure_count += 1
                    else:
                        state.last_failure_signature = bundle.signature
                        state.repeat_failure_count = 1
                    if state.repeat_failure_count >= self.config.budgets.stuck_repeat_limit:
                        return self._escalate(
                            state, "contract_stuck_loop",
                            f"identical baseline {stage_name} failure repeated {state.repeat_failure_count} times",
                            worktree_for_summary=wt,
                        )
                    state.metadata["contract_feedback"] = bundle.text
                    feedback = bundle.text
                    self.store.save_state(state)
                    continue

            state.change_path = _ensure_chg_file_exists(
                wt, state.feature_id, change_id, self.config.owner,
                reason=f"adopt baseline for {state.feature_id}",
            )
            state.metadata.pop("contract_feedback", None)
            state.last_failure_signature = None
            state.repeat_failure_count = 0
            self.store.save_state(state)
            return state

        return self._escalate(
            state, "contract_convergence_failed",
            f"ADOPT contract check did not converge after {state.contract_attempts} attempts",
            worktree_for_summary=wt,
        )

    def _run_adopt_baseline_replay(self, state: RunState, wt: Path, attempt: int):
        """Run live baseline replay (`check` -> `reconcile` -> `discriminating`).

        Returns `(stage_name, FeedbackBundle)` on failure, or `None` when all stages pass.
        """
        assert state.feature_id is not None
        max_bytes = self.config.budgets.feedback_max_bytes
        repeat_hint = state.repeat_failure_count + 1 if state.repeat_failure_count >= 1 else 0
        has_trace_behs, needs_test_adapter = _feature_uses_test_adapter(wt, state.feature_id)

        # 1. Live corpus replay (`bp check`) when trace-verified behaviors exist.
        if has_trace_behs:
            self._emit_progress(f"replaying baseline traces for {state.feature_id}...")
            try:
                chk_rep = self.gate.check(wt, feature=state.feature_id)
            except GateExecutionError as exc:
                self._emit_progress(f"baseline replay error: {exc}")
                return (
                    "check",
                    summarize_adopt_replay_failure(
                        "check", errors=(str(exc),), max_bytes=max_bytes, repeat_count=repeat_hint,
                    ),
                )
            self.store.write_gate_report(state.run_id, f"adopt-replay-check-{attempt}.json", chk_rep.to_dict())
            if not chk_rep.ok:
                summary = chk_rep.summary
                self._emit_progress(
                    f"baseline replay failed (clean={summary.get('clean', 0)}, "
                    f"regression={summary.get('regression', 0)}, "
                    f"known_deviation={summary.get('known deviation', 0)})"
                )
                return (
                    "check",
                    summarize_adopt_replay_failure(
                        "check", check_report=chk_rep, max_bytes=max_bytes, repeat_count=repeat_hint,
                    ),
                )
            self._emit_progress(f"baseline replay passed for {state.feature_id}")

        # 1b. Integration-test adapter verification (`bp test-adapter`) + genuine-assertion audit.
        if needs_test_adapter:
            self._emit_progress(f"running integration-test adapter for {state.feature_id}...")
            try:
                ta_raw = self.gate.test_adapter(wt, feature=state.feature_id)
            except GateExecutionError as exc:
                self._emit_progress(f"baseline test-adapter error: {exc}")
                return (
                    "test-adapter",
                    summarize_adopt_replay_failure(
                        "test-adapter", errors=(str(exc),), max_bytes=max_bytes, repeat_count=repeat_hint,
                    ),
                )
            self.store.write_gate_report(state.run_id, f"adopt-test-adapter-{attempt}.json", ta_raw)
            if not ta_raw.get("ok"):
                ta_errs: list[str] = list(ta_raw.get("audit_errors") or ())
                for tc in ta_raw.get("cases") or ():
                    if isinstance(tc, dict) and tc.get("status") in ("failed", "error"):
                        ta_errs.append(f"{tc.get('classname', '')}.{tc.get('name', '')}: {tc.get('detail', 'failed')}")
                if not ta_errs:
                    ta_errs.append(str(ta_raw.get("detail") or "test-adapter failed"))
                if ta_raw.get("output_tail"):
                    ta_errs.append(f"output: {str(ta_raw['output_tail'])[-400:]}")
                self._emit_progress(f"baseline test-adapter failed ({ta_raw.get('detail', '')})")
                return (
                    "test-adapter",
                    summarize_adopt_replay_failure(
                        "test-adapter", errors=ta_errs, max_bytes=max_bytes, repeat_count=repeat_hint,
                    ),
                )
            self._emit_progress(f"baseline test-adapter passed ({ta_raw.get('detail', '')})")

        # Anti-triviality check (`bp check-discriminating`) when policy requires it.
        if self.config.policy.verify_discriminating:
            self._emit_progress(f"checking discriminating traces for {state.feature_id}...")
            try:
                disc_rep = self.gate.check_discriminating(wt, feature=state.feature_id)
            except GateExecutionError as exc:
                self._emit_progress(f"baseline discriminating error: {exc}")
                return (
                    "discriminating",
                    summarize_adopt_replay_failure(
                        "discriminating", errors=(str(exc),), max_bytes=max_bytes, repeat_count=repeat_hint,
                    ),
                )
            self.store.write_gate_report(state.run_id, f"adopt-discriminating-{attempt}.json", disc_rep.to_dict())
            if not disc_rep.ok:
                self._emit_progress(f"baseline discriminating failed ({len(disc_rep.errors)} error(s))")
                return (
                    "discriminating",
                    summarize_adopt_replay_failure(
                        "discriminating", errors=disc_rep.errors, max_bytes=max_bytes, repeat_count=repeat_hint,
                    ),
                )
            self._emit_progress(f"baseline discriminating passed for {state.feature_id}")

        return None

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

            bp_prompt = self.gate.contract_prompt(wt, state.feature_id)
            answers_block = (
                "\n\n## Human Decisions\n\n" + "\n".join(f"- {k}: {v}" for k, v in sorted(state.answers.items()))
                if state.answers
                else ""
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
            transcript = self.store.transcript_path(state.run_id, f"contract-{attempt}.log")
            task = AgentTask(
                role="contract",
                workdir=export_ws,
                prompt=prompt,
                timeout_s=self.config.budgets.agent_timeout_s,
                tool_policy=ToolPolicy(
                    allow_write=True,
                    allow_shell=False,
                    masked_paths=self.store.masked_paths_for_agent(),
                ),
                transcript_path=transcript,
                env_allowlist=self.config.env_allowlist,
                on_progress=self._emit_progress if self._on_progress is not None else None,
            )
            self._emit_progress(
                f"contract attempt {attempt}/{max_attempts}: running driver '{driver.name}' "
                f"(timeout={task.timeout_s}s, transcript={transcript})"
            )
            result = driver.run(task)
            self._emit_progress(
                f"contract attempt {attempt}/{max_attempts} finished (exit={result.exit_code}, duration={result.duration_s}s)"
            )
            allow_test_sync = _pack_has_mapped_test_behaviors(
                export_ws / "specs" / state.feature_id / "behaviors.yaml"
            )
            sync = self.ws.sync_contract_back(
                export_ws, wt, snapshot,
                target_feature=state.feature_id,
                allowed_change_path=expected_chg_path,
                allow_test_and_skeleton=allow_test_sync,
            )
            self._wipe_contract_export(state.run_id)
            self._log(
                state, "contract_attempt",
                {
                    "attempt": attempt, "driver": driver.name, "exit_code": result.exit_code,
                    "synced": list(sync.synced), "rejected": list(sync.rejected),
                    "forced_proposed": list(sync.forced_proposed),
                },
            )
            if result.exit_code != 0:
                self._emit_progress(f"driver failed: {result.summary[:200]}")
                feedback = f"Contract agent exited with code {result.exit_code}: {result.summary}"
                state.metadata["contract_feedback"] = feedback
                self.store.save_state(state)
                continue

            self._emit_progress(f"checking contract for {state.feature_id}...")
            check = self.gate.check_contract(wt, [state.feature_id])
            self.store.write_gate_report(state.run_id, f"contract-check-{attempt}.json", check.to_dict())
            if check.ok:
                self._emit_progress(
                    f"contract check passed ({check.errors} errors, {check.warnings} warnings)"
                )
                found_chg = _find_latest_change_path(wt, sync.synced, expected_change_id=change_id)
                state.change_path = found_chg or _ensure_chg_file_exists(
                    wt, state.feature_id, change_id, self.config.owner,
                    reason=f"{state.mode.lower()} contract for {state.feature_id}",
                )
                state.metadata.pop("contract_feedback", None)
                state.last_failure_signature = None
                state.repeat_failure_count = 0
                self.store.save_state(state)
                return state
            issues = contract_check_issues(check, max_items=10)
            self._emit_progress(
                f"contract check failed ({check.errors} errors, {check.warnings} warnings):"
            )
            for item in issues:
                self._emit_progress(f"  - {item}")
            sig = contract_check_signature(check)
            if sig and sig == state.last_failure_signature:
                state.repeat_failure_count += 1
            else:
                state.last_failure_signature = sig
                state.repeat_failure_count = 1
            if state.repeat_failure_count >= self.config.budgets.stuck_repeat_limit:
                return self._escalate(
                    state, "contract_stuck_loop",
                    f"identical contract validation failure repeated {state.repeat_failure_count} times: {'; '.join(issues[:3])}",
                    worktree_for_summary=wt,
                )
            feedback = summarize_contract_check(
                check,
                max_bytes=self.config.budgets.feedback_max_bytes,
                repeat_count=state.repeat_failure_count,
            )
            state.metadata["contract_feedback"] = feedback
            self.store.save_state(state)

        return self._escalate(
            state, "contract_convergence_failed",
            f"contract check did not converge after {state.contract_attempts} attempts",
            worktree_for_summary=wt,
        )

    def _advance_from_approval(self, state: RunState, wt: Path, *, keep_workspaces: bool = False) -> RunState:
        assert state.feature_id is not None
        check = self.gate.check_contract(wt, [state.feature_id])
        if not check.ok:
            issues = contract_check_issues(check, max_items=5)
            return self._escalate(
                state, "contract_invalid",
                f"contract validation failed before approval ({check.errors} error(s)): {'; '.join(issues)}",
                worktree_for_summary=wt,
            )
        if check.open_questions:
            decisions = open_questions_to_decisions(check.open_questions)
            return self._escalate(
                state, "open_questions",
                f"contract has {len(decisions)} unresolved open question(s)",
                decisions=decisions, waiting_human=True, worktree_for_summary=wt,
            )

        state.approved_contract_digest = compute_contract_digest(wt, state.feature_id, state.change_path)
        self.store.save_state(state)

        auto_cli = bool(state.metadata.get("auto_approve"))
        if not state.approved and not auto_cli:
            summary, _, _ = build_contract_summary(wt, state.feature_id, state.change_path)
            esc_details: dict[str, Any] = {}
            if state.metadata.get("adopt_review"):
                esc_details["adopt_review"] = state.metadata["adopt_review"]
            return self._escalate(
                state,
                "chg_approval",
                summary,
                waiting_human=True,
                worktree_for_summary=wt,
                details=esc_details or None,
            )

        state.approved = True
        self.store.save_state(state)
        return self._land_and_continue(state, wt, keep_workspaces=keep_workspaces)

    def _rollback_failed_contract_landing(
        self,
        state: RunState,
        wt: Path,
        base_ref: str,
    ) -> dict[str, Any]:
        preserve_target = self.store.run_dir(state.run_id) / "preserved-contract"
        preserved = self.ws.rollback_contract_landing(
            wt,
            base_ref,
            change_rel_path=state.change_path,
            preserve_dir=preserve_target,
        )
        state.contract_commit = None
        state.approved = False
        state.approved_contract_digest = None
        details: dict[str, Any] = {"contract_worktree": str(wt)}
        if preserved is not None:
            state.metadata["preserved_artifacts_dir"] = str(preserved)
            details["preserved_artifacts_dir"] = str(preserved)
        state.metadata["contract_worktree"] = str(wt)
        return details

    def _land_and_continue(self, state: RunState, wt: Path, *, keep_workspaces: bool = False) -> RunState:
        """Single-stage contract commit (accept CHG + freeze + commit + protect)."""
        assert state.feature_id is not None
        base_ref = state.base_commit or self.ws.current_head(wt)
        try:
            if state.approved_contract_digest:
                current_digest = compute_contract_digest(wt, state.feature_id, state.change_path)
                if current_digest != state.approved_contract_digest:
                    return self._escalate(
                        state, "contract_digest_mismatch",
                        "contract files were modified after approval; refusing to land tampered contract",
                        worktree_for_summary=wt,
                    )

            self._emit_progress(f"freezing suite for {state.feature_id}...")
            freeze_out = self.gate.freeze(
                wt,
                state.feature_id,
                verify_discriminating=bool(self.config.policy.verify_discriminating),
            )
            self._log(state, "suite_frozen", {"output": freeze_out})

            is_incremental_test_contract = (
                state.mode != "ADOPT"
                and _pack_has_mapped_test_behaviors(wt / "specs" / state.feature_id / "behaviors.yaml")
            )
            self._emit_progress("committing contract...")
            state.contract_commit = self.ws.commit_contract_single_stage(
                wt,
                state.feature_id,
                change_rel_path=state.change_path,
                owner=self.config.owner,
                include_ledger=(state.mode == "ADOPT"),
                include_tests_and_skeleton=is_incremental_test_contract,
            )
            self._log(state, "contract_committed", {"commit": state.contract_commit})

            self._emit_progress(f"running bp protect on contract commit {state.contract_commit[:12]}...")
            protect = self.gate.protect(
                wt, base=base_ref, head=state.contract_commit, allow_inline_chg=True,
            )
            self.store.write_gate_report(state.run_id, "protect-contract.json", protect.to_dict())
            if not protect.ok:
                preserved_details = self._rollback_failed_contract_landing(state, wt, base_ref)
                return self._escalate(
                    state, "protect_failed",
                    f"bp protect blocked contract landing: {'; '.join(protect.errors)} "
                    f"(generated artifacts preserved in {preserved_details.get('preserved_artifacts_dir', wt)})",
                    worktree_for_summary=wt,
                    details=preserved_details,
                )

            if state.mode == "ADOPT":
                self._emit_progress(f"running bp gate for ADOPT baseline {state.feature_id}...")
                gate_rep = self.gate.gate(
                    wt,
                    base=base_ref,
                    head=state.contract_commit,
                    allow_inline_chg=True,
                    features=(state.feature_id,),
                    checkout_head=True,
                    mode="merge",
                    retry_count=state.retry_count,
                )
                self.store.write_gate_report(state.run_id, "gate-adopt.json", gate_rep.to_dict())
                state.last_gate_summary = gate_rep.to_dict().get("summary")
                if not gate_rep.ok or not gate_rep.checks:
                    failed_test_check = any(
                        not c.ok and c.name.startswith(("frozen:", "test-adapter:"))
                        for c in gate_rep.checks
                    )
                    state.last_failure_kind = "frozen_test_failed" if failed_test_check else "gate_failed"
                    preserved_details = self._rollback_failed_contract_landing(state, wt, base_ref)
                    bundle = summarize_gate_report(gate_rep, max_bytes=self.config.budgets.feedback_max_bytes)
                    return self._escalate(
                        state, "adopt_gate_failed",
                        f"ADOPT baseline failed gate: {', '.join(bundle.failed_checks) or 'empty gate'} "
                        f"(generated artifacts preserved in {preserved_details.get('preserved_artifacts_dir', wt)})",
                        worktree_for_summary=wt,
                        details=preserved_details,
                    )
                state.candidate_commit = state.contract_commit
                return self._deliver(state, wt, keep_workspaces=keep_workspaces)

            if is_incremental_test_contract:
                self._emit_progress(f"running bp gate --mode contract-red for {state.feature_id}...")
                red_rep = self.gate.gate(
                    wt,
                    base=base_ref,
                    head=state.contract_commit,
                    allow_inline_chg=True,
                    features=(state.feature_id,),
                    checkout_head=True,
                    mode="contract-red",
                    retry_count=state.retry_count,
                )
                self.store.write_gate_report(state.run_id, "gate-contract-red.json", red_rep.to_dict())
                state.last_gate_summary = red_rep.to_dict().get("summary")
                if not red_rep.ok or not red_rep.checks:
                    state.last_failure_kind = "contract_red_failed"
                    preserved_details = self._rollback_failed_contract_landing(state, wt, base_ref)
                    bundle = summarize_gate_report(red_rep, max_bytes=self.config.budgets.feedback_max_bytes)
                    state.metadata["contract_feedback"] = bundle.text
                    red_decision = DecisionItem(
                        id="CR-001",
                        question=(
                            "Incremental mapped test contract did not fail as expected under `contract-red` "
                            "(e.g. unexpected green / skipped / disallowed exception). Revise contract test?"
                        ),
                        options=(
                            DecisionOption(
                                id="REVISE",
                                label="Revise contract test so it fails cleanly before implementation",
                            ),
                        ),
                    )
                    return self._escalate(
                        state,
                        "contract_red_failed",
                        f"Incremental test contract failed contract-red pre-implementation check: "
                        f"{', '.join(bundle.failed_checks) or 'empty gate'}",
                        decisions=(red_decision,),
                        waiting_human=True,
                        worktree_for_summary=wt,
                        details={**preserved_details, "gate_summary": bundle.text},
                    )
        except Exception as exc:  # noqa: BLE001
            preserved_details: dict[str, Any] = {}
            try:
                preserved_details = self._rollback_failed_contract_landing(state, wt, base_ref)
            except Exception:  # noqa: BLE001
                state.contract_commit = None
            return self._escalate(
                state,
                "land_contract_failed",
                str(exc),
                worktree_for_summary=wt,
                details=preserved_details,
            )

        state.stage = "IMPLEMENT"
        self.store.save_state(state)
        return self._run_implement_verify_deliver(state, keep_workspaces=keep_workspaces)

    def _collect_check_details(self, impl_ws: Path, report: GateReport) -> dict[str, CheckReport]:
        details: dict[str, CheckReport] = {}
        for item in report.checks:
            if not item.ok and item.name.startswith("check:"):
                fid = item.name.split(":", 1)[1]
                try:
                    details[item.name] = self.gate.check(impl_ws, feature=fid)
                except GateExecutionError:
                    continue
        return details

    def _run_implement_verify_deliver(self, state: RunState, *, keep_workspaces: bool = False) -> RunState:
        assert state.feature_id is not None and state.contract_commit is not None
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

            pre_ref = self.ws.checkpoint_attempt(impl_ws)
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
            transcript = self.store.transcript_path(state.run_id, f"coding-{attempt}.log")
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
                ),
                transcript_path=transcript,
                env_allowlist=self.config.env_allowlist,
                on_progress=self._emit_progress if self._on_progress is not None else None,
            )
            self._emit_progress(
                f"coding attempt {attempt}/{max_attempts}: running driver '{driver.name}' "
                f"(timeout={task.timeout_s}s, transcript={transcript})"
            )
            result = driver.run(task)
            self._emit_progress(
                f"coding attempt {attempt}/{max_attempts} finished (exit={result.exit_code}, duration={result.duration_s}s)"
            )
            self._log(state, "coding_attempt", {"attempt": attempt, "driver": driver.name, "exit_code": result.exit_code})

            # L2 enforcement: protected paths + Tier-1 read-only files relative to contract_commit.
            prot = self.ws.check_protected_paths(impl_ws, state.contract_commit)
            t1_violations = (
                ()
                if prot.history_rewritten
                else self.ws.check_tier1_paths(
                    impl_ws,
                    state.contract_commit,
                    tier1_extra=self.config.policy.tier1_extra,
                )
            )
            if not prot.ok or t1_violations:
                combined_v = tuple(dict.fromkeys([*prot.violations, *t1_violations]))
                state.protected_violations += 1
                self.ws.rollback_violating_attempt(impl_ws, pre_ref, state.contract_commit)
                self._log(state, "protected_violation", {"attempt": attempt, "violations": list(combined_v)})
                feedback = build_violation_feedback(combined_v, history_rewritten=prot.history_rewritten)
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            # Tier-2 enforcement: existing unmapped tests pause for TEST_CONFLICT unless explicitly approved.
            approved_edits = tuple(str(p) for p in (state.metadata.get("approved_test_edits") or ()))
            t2_violations = self.ws.check_tier2_paths(
                impl_ws,
                state.contract_commit,
                tier1_extra=self.config.policy.tier1_extra,
                approved_test_edits=approved_edits,
                tier2_patterns=self.config.policy.tier2_paths,
            )
            if t2_violations:
                diff_summary = self.ws.diff_paths(impl_ws, state.contract_commit, t2_violations)
                _, behs_sum, chg_scope = build_contract_summary(impl_ws, state.feature_id, state.change_path)
                assoc_beh = ", ".join(b["id"] for b in behs_sum if b.get("id")) or state.feature_id
                self.ws.rollback_violating_attempt(impl_ws, pre_ref, state.contract_commit)
                esc = build_test_conflict_escalation(
                    state.run_id,
                    conflict_files=t2_violations,
                    conflict_behavior=assoc_beh,
                    diff_summary=diff_summary,
                    behaviors_summary=behs_sum,
                    change_scope=chg_scope,
                )
                write_escalation(self.store.run_dir(state.run_id), esc)
                state.escalation_reason = esc.reason
                state.escalation_summary = esc.summary
                state.pending_decisions = [d.to_dict() for d in esc.decisions]
                state.status = "waiting_human"
                state.stage = "IMPLEMENT"
                state.waiting_since = utc_now_iso()
                self._log(
                    state,
                    "test_conflict_paused",
                    {
                        "attempt": attempt,
                        "conflict_files": list(t2_violations),
                        "conflict_behavior": assoc_beh,
                    },
                )
                self._emit_progress(f"waiting for human: TEST_CONFLICT — {esc.summary}")
                self.store.save_state(state)
                return state

            if result.exit_code != 0:
                feedback = f"Coding agent exited with code {result.exit_code}: {result.summary}"
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            # VERIFY stage: squash candidate + fail-closed isolated bpack gate.
            state.stage = "VERIFY"
            self.store.save_state(state)
            try:
                candidate_commit = self.ws.commit_candidate(
                    impl_ws, state.run_id, contract_commit=state.contract_commit, feature_id=state.feature_id,
                )
                state.candidate_commit = candidate_commit
            except WorkspaceError as exc:
                feedback = f"VERIFY commit rejected: {exc}"
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            try:
                verify_report = self.gate.gate(
                    impl_ws,
                    base=state.contract_commit,
                    head=candidate_commit,
                    allow_inline_chg=False,
                    features=(),
                    checkout_head=True,
                    mode="merge",
                    retry_count=state.retry_count,
                )
            except Exception as exc:  # noqa: BLE001
                state.last_failure_kind = "infra_error"
                self._log(state, "verify_error", {"attempt": attempt, "error": str(exc)})
                feedback = f"VERIFY gate execution error: {exc}"
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            self.store.write_gate_report(state.run_id, f"gate-attempt-{attempt}.json", verify_report.to_dict())
            self.store.write_gate_report(state.run_id, "verify.json", verify_report.to_dict())
            state.last_gate_summary = verify_report.to_dict().get("summary")

            if not verify_report.checks or not verify_report.ok:
                failed_test_check = any(
                    not c.ok and c.name.startswith(("frozen:", "test-adapter:"))
                    for c in verify_report.checks
                )
                state.last_failure_kind = "frozen_test_failed" if failed_test_check else "gate_failed"
                if not verify_report.checks:
                    return self._escalate(
                        state, "empty_gate_report",
                        "bp gate returned 0 checks (fail-closed); refusing to deliver",
                        worktree_for_summary=impl_ws,
                    )
                details = self._collect_check_details(impl_ws, verify_report)
                bundle = summarize_gate_report(
                    verify_report, check_details=details, max_bytes=self.config.budgets.feedback_max_bytes,
                )
                if bundle.signature and bundle.signature == state.last_failure_signature:
                    state.repeat_failure_count += 1
                else:
                    state.last_failure_signature = bundle.signature
                    state.repeat_failure_count = 1
                if state.repeat_failure_count >= self.config.budgets.stuck_repeat_limit:
                    return self._escalate(
                        state, "coding_stuck_loop",
                        f"identical gate failure repeated {state.repeat_failure_count} times: {', '.join(bundle.failed_checks)}",
                        worktree_for_summary=impl_ws,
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

            state.metadata.pop("coding_feedback", None)
            state.last_error = None
            return self._deliver(state, impl_ws, keep_workspaces=keep_workspaces)

        return self._escalate(
            state, "coding_convergence_failed",
            f"coding loop did not converge after {state.coding_attempts} attempt(s)",
            worktree_for_summary=impl_ws,
        )

    def _deliver(self, state: RunState, worktree: Path, *, keep_workspaces: bool = False) -> RunState:
        assert state.candidate_commit is not None
        state.stage = "DELIVER"
        self.store.save_state(state)
        try:
            delivery = self.ws.deliver_candidate(
                worktree,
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
            return self._escalate(state, "deliver_failed", f"delivery failed: {exc}", worktree_for_summary=worktree)
        state.delivery_ref = delivery
        state.status = "delivered"
        self._emit_progress(f"delivered ({self.config.deliver}): {delivery}")
        self._log(state, "delivered", {"ref": delivery, "mode": self.config.deliver})
        self.store.save_state(state)
        if not keep_workspaces:
            self.cleanup_workspaces(run_id=state.run_id)
        return state
