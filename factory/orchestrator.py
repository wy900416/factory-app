"""Slim 5-stage Software Factory orchestrator (CONTRACT -> APPROVAL -> IMPLEMENT -> VERIFY -> DELIVER)."""

from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import yaml

from factory.config import FactoryConfig
from factory.drivers import AgentDriver, AgentTask, ToolPolicy, create_driver
from factory.escalation import (
    build_contract_summary,
    open_questions_to_decisions,
    write_escalation,
)
from factory.feedback import (
    build_violation_feedback,
    contract_check_issues,
    contract_check_signature,
    summarize_adopt_replay_failure,
    summarize_contract_check,
    summarize_coverage_failure,
    summarize_gate_report,
)
from factory.gate import CheckReport, CoverageCheckReport, GateExecutionError, GateReport, GateRunner
from factory.models import DecisionItem, Escalation, RunState, utc_now_iso
from factory.prompts import render_prompt
from factory.store import RunStore
from factory.workspace import WorkspaceError, WorkspaceManager, compute_contract_digest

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


def _holdout_file_valid(path_str: str | None) -> bool:
    if not path_str:
        return False
    p = Path(path_str)
    if not p.is_file():
        return False
    try:
        lines = [line for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
        return bool(lines) and all(isinstance(json.loads(line), dict) for line in lines)
    except (OSError, json.JSONDecodeError):
        return False


def _extract_fr_ids(text: str) -> list[str]:
    seen: list[str] = []
    for match in FR_ID_RE.finditer(text or ""):
        fid = match.group(1)
        if fid not in seen:
            seen.append(fid)
    return seen


def _has_human_exclusion_authorization(state: RunState) -> bool:
    if state.metadata.get("allow_exclusions"):
        return True
    for ans in (state.answers or {}).values():
        val = str(ans).strip()
        if val.upper() == "B" or _EXCLUSION_ANSWER_RE.search(val):
            return True
    return False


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
                if str(beh.get("verifier") or "trace").strip().lower() == "test-adapter":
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


def _inspect_contract_scope(wt: Path, feature_id: str) -> dict[str, Any] | None:
    beh_path = wt / "specs" / feature_id / "behaviors.yaml"
    if not beh_path.is_file():
        return None
    try:
        pack = yaml.safe_load(beh_path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(pack, dict):
        return None
    behaviors = [b for b in (pack.get("behaviors") or []) if isinstance(b, dict) and b.get("id")]
    reqs: set[str] = set()
    for beh in behaviors:
        raw_r = beh.get("requirements") or []
        if isinstance(raw_r, str):
            raw_r = [raw_r]
        for item in raw_r:
            if str(item).strip():
                reqs.add(str(item).strip())

    boundary_ref = str(pack.get("boundary") or "").strip()
    protocols: set[str] = set()
    operations: set[str] = set()
    systems_dir = wt / "specs" / "systems"
    if boundary_ref and systems_dir.is_dir():
        for b_file in sorted(systems_dir.glob("*.yaml")):
            try:
                b_doc = yaml.safe_load(b_file.read_text(encoding="utf-8")) or {}
            except Exception:  # noqa: BLE001
                continue
            if isinstance(b_doc, dict) and f"{b_doc.get('system')}@{b_doc.get('version')}" == boundary_ref:
                for face in (b_doc.get("faces") or {}).get("upstream") or []:
                    if not isinstance(face, dict):
                        continue
                    proto = str(face.get("protocol") or "").strip().lower()
                    if proto:
                        protocols.add(proto)
                    for op in face.get("operations") or []:
                        op_s = str(op).strip()
                        if op_s:
                            operations.add(f"{proto}:{op_s}")
                break

    return {
        "protocols": sorted(protocols),
        "operations": sorted(operations),
        "requirements": sorted(reqs),
        "behavior_count": len(behaviors),
    }


_VALID_UPSTREAM_PROTOCOLS = frozenset({"cli", "http", "kafka"})


def _has_existing_contract_draft(wt: Path, feature_id: str) -> bool:
    fdir = wt / "specs" / feature_id
    if (fdir / "behaviors.yaml").is_file() or (fdir / "runner.yaml").is_file():
        return True
    systems_dir = wt / "specs" / "systems"
    return systems_dir.is_dir() and any(systems_dir.glob("*.yaml"))


def _read_draft_inventory(wt: Path, feature_id: str) -> dict[str, Any]:
    fdir = wt / "specs" / feature_id
    existing_files: list[str] = []
    boundary_files: list[str] = []
    draft_protos: set[str] = set()
    draft_ops_by_proto: dict[str, set[str]] = {}
    draft_downstream: list[dict[str, str]] = []
    seen_down: set[tuple[str, str]] = set()
    draft_behaviors: list[dict[str, str]] = []
    trace_count = 0
    runner_summary: dict[str, Any] = {}

    beh_path = fdir / "behaviors.yaml"
    boundary_ref = ""
    if beh_path.is_file():
        existing_files.append(f"specs/{feature_id}/behaviors.yaml")
        try:
            pack = yaml.safe_load(beh_path.read_text(encoding="utf-8")) or {}
            if isinstance(pack, dict):
                boundary_ref = str(pack.get("boundary") or "").strip()
                for beh in pack.get("behaviors") or []:
                    if isinstance(beh, dict) and beh.get("id"):
                        draft_behaviors.append({
                            "id": str(beh["id"]),
                            "title": str(beh.get("title") or "").strip(),
                            "verifier": str(beh.get("verifier") or "trace").strip().lower(),
                        })
        except Exception:  # noqa: BLE001
            pass

    systems_dir = wt / "specs" / "systems"
    if systems_dir.is_dir():
        parsed_boundaries: list[tuple[str, dict[str, Any]]] = []
        matched_boundaries: list[tuple[str, dict[str, Any]]] = []
        for b_file in sorted(systems_dir.glob("*.yaml")):
            rel_b = f"specs/systems/{b_file.name}"
            boundary_files.append(rel_b)
            existing_files.append(rel_b)
            try:
                b_doc = yaml.safe_load(b_file.read_text(encoding="utf-8")) or {}
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(b_doc, dict):
                continue
            parsed_boundaries.append((rel_b, b_doc))
            if boundary_ref and f"{b_doc.get('system')}@{b_doc.get('version')}" == boundary_ref:
                matched_boundaries.append((rel_b, b_doc))

        active_boundaries = matched_boundaries or parsed_boundaries
        for _, b_doc in active_boundaries:
            faces = b_doc.get("faces") or {}
            if not isinstance(faces, dict):
                continue
            for face in faces.get("upstream") or []:
                if not isinstance(face, dict):
                    continue
                proto = str(face.get("protocol") or "").strip().lower()
                if proto:
                    draft_protos.add(proto)
                for op in face.get("operations") or []:
                    op_s = str(op).strip()
                    if proto and op_s:
                        draft_ops_by_proto.setdefault(proto, set()).add(op_s)
            for ds in faces.get("downstream") or []:
                if not isinstance(ds, dict):
                    continue
                d_name = str(ds.get("name") or "").strip()
                d_kind = str(ds.get("kind") or "").strip()
                if d_name and (d_name, d_kind) not in seen_down:
                    seen_down.add((d_name, d_kind))
                    draft_downstream.append({"name": d_name, "kind": d_kind})

    corpus_path = fdir / "corpus.jsonl"
    if corpus_path.is_file():
        existing_files.append(f"specs/{feature_id}/corpus.jsonl")
        try:
            trace_count = sum(
                1 for line in corpus_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip()
            )
        except OSError:
            trace_count = 0

    runner_path = fdir / "runner.yaml"
    if runner_path.is_file():
        existing_files.append(f"specs/{feature_id}/runner.yaml")
        try:
            rdoc = yaml.safe_load(runner_path.read_text(encoding="utf-8")) or {}
            if isinstance(rdoc, dict):
                for key in ("source", "root", "build_cwd", "build", "test_cwd", "test_command", "protocol"):
                    if key in rdoc and rdoc[key] is not None:
                        runner_summary[key] = rdoc[key]
        except Exception:  # noqa: BLE001
            pass

    if (fdir / "spec.md").is_file():
        existing_files.append(f"specs/{feature_id}/spec.md")

    changes_dir = wt / "changes"
    if changes_dir.is_dir():
        for cf in sorted(p for p in changes_dir.iterdir() if p.is_file() and p.suffix.lower() in (".yaml", ".yml")):
            existing_files.append(f"changes/{cf.name}")

    return {
        "existing_files": existing_files,
        "boundary_files": boundary_files,
        "draft_protos": draft_protos,
        "draft_ops_by_proto": draft_ops_by_proto,
        "draft_downstream": draft_downstream,
        "draft_behaviors": draft_behaviors,
        "trace_count": trace_count,
        "runner_summary": runner_summary,
    }


def _capture_preserved_interfaces(state: RunState, wt: Path) -> dict[str, Any]:
    """Capture and lock verified discovered interfaces immediately after each driver run."""
    assert state.feature_id is not None
    disc = state.metadata.get("discovered_surface")
    disc = disc if isinstance(disc, dict) else {}
    known_real_protos = {str(p).strip().lower() for p in (disc.get("protocols") or ()) if str(p).strip()}
    known_real_ops_by_proto: dict[str, set[str]] = {}
    for proto, ops in (disc.get("operations_by_protocol") or {}).items():
        p_key = str(proto).strip().lower()
        clean_ops = {str(op).strip() for op in (ops or ()) if str(op).strip()}
        if p_key and clean_ops:
            known_real_ops_by_proto[p_key] = clean_ops
    known_real_ops = {
        f"{proto}:{op}"
        for proto, ops in known_real_ops_by_proto.items()
        for op in ops
    }

    inv = _read_draft_inventory(wt, state.feature_id)
    prev = state.metadata.get("preserved_interfaces")
    prev = prev if isinstance(prev, dict) else {}

    draft_protos: set[str] = inv["draft_protos"]
    draft_ops_by_proto: dict[str, set[str]] = inv["draft_ops_by_proto"]
    draft_ops_flat = {
        f"{proto}:{op}"
        for proto, ops in draft_ops_by_proto.items()
        for op in ops
    }

    if known_real_protos:
        verified_draft_protos = draft_protos & known_real_protos
    else:
        verified_draft_protos = draft_protos & _VALID_UPSTREAM_PROTOCOLS

    prev_locked_protos = {str(p).strip().lower() for p in (prev.get("locked_protocols") or ()) if str(p).strip()}
    locked_protos = sorted(known_real_protos | prev_locked_protos | verified_draft_protos)

    established_ops_by_proto: dict[str, list[str]] = {}
    prev_est_ops = prev.get("established_operations_by_protocol") or {}
    all_proto_keys = sorted(
        set(known_real_ops_by_proto) | set(prev_est_ops) | set(verified_draft_protos)
    )
    for proto in all_proto_keys:
        merged_ops = set(known_real_ops_by_proto.get(proto) or ())
        merged_ops.update(str(op).strip() for op in (prev_est_ops.get(proto) or ()) if str(op).strip())
        if known_real_ops_by_proto:
            merged_ops.update(draft_ops_by_proto.get(proto, set()) & known_real_ops_by_proto.get(proto, set()))
        if merged_ops:
            established_ops_by_proto[proto] = sorted(merged_ops)

    draft_extra_ops: list[str] = []
    for proto in sorted(draft_ops_by_proto):
        real_for_proto = known_real_ops_by_proto.get(proto, set())
        for op in sorted(draft_ops_by_proto[proto]):
            if op not in real_for_proto:
                draft_extra_ops.append(f"{proto}:{op}")

    # Merge downstream faces across prior preserved inventory and current draft.
    merged_downstream: list[dict[str, str]] = []
    seen_ds: set[tuple[str, str]] = set()
    for src_list in (prev.get("downstream") or (), inv["draft_downstream"]):
        for item in src_list:
            if not isinstance(item, dict):
                continue
            d_name = str(item.get("name") or "").strip()
            d_kind = str(item.get("kind") or "").strip()
            if d_name and (d_name, d_kind) not in seen_ds:
                seen_ds.add((d_name, d_kind))
                merged_downstream.append({"name": d_name, "kind": d_kind})

    # Early verified scope ratchet lock: lock only verified protocols/operations so typos remain fixable.
    prev_ratchet = state.metadata.get("scope_ratchet")
    prev_ratchet = prev_ratchet if isinstance(prev_ratchet, dict) else {}
    ratchet_protos = sorted(
        set(prev_ratchet.get("protocols") or ()) | verified_draft_protos
    )
    ratchet_ops = sorted(
        set(prev_ratchet.get("operations") or ()) | (draft_ops_flat & known_real_ops)
    )
    if ratchet_protos or ratchet_ops or prev_ratchet:
        state.metadata["scope_ratchet"] = {
            "protocols": ratchet_protos,
            "operations": ratchet_ops,
            "requirements": list(prev_ratchet.get("requirements") or ()),
            "behavior_count": int(prev_ratchet.get("behavior_count") or 0),
        }

    preserved = {
        "locked_protocols": locked_protos,
        "established_operations_by_protocol": established_ops_by_proto,
        "draft_extra_operations": draft_extra_ops,
        "downstream": merged_downstream,
        "boundary_files": inv["boundary_files"],
        "existing_files": inv["existing_files"],
        "draft_behaviors": inv["draft_behaviors"],
        "trace_count": inv["trace_count"],
        "runner_summary": inv["runner_summary"],
    }
    state.metadata["preserved_interfaces"] = preserved
    return preserved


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
        )
        self.ws = workspace or WorkspaceManager(
            self.repo_root,
            config.protected_paths,
            integration_branch=config.integration_branch,
        )
        self._contract_driver = contract_driver
        self._coding_driver = coding_driver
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
            # Snapshot trusted source-tree business surface BEFORE Attempt 1 so the agent cannot shrink it.
            try:
                surface = self.gate.discover_surface(wt, source=source)
                state.metadata["discovered_surface"] = surface
                disc_protos = surface.get("protocols") or []
                if disc_protos:
                    self._emit_progress(
                        f"discovered baseline surface: protocols={disc_protos}, "
                        f"business_ops={surface.get('business_operations_by_protocol', {})}"
                    )
            except GateExecutionError:
                pass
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
    ) -> RunState:
        """Record human answers or CHG acceptance (strictly blocks --accept-chg if open questions remain)."""
        self.store.load_state(run_id)
        with self.store.lock_run(run_id):
            state = self.store.load_state(run_id)
            if accept_chg and answers:
                raise ValueError(
                    "cannot pass --accept-chg together with --answer; "
                    "submit answers first, run `factory resume`, then approve"
                )

            pending_ids = {
                str(d.get("id"))
                for d in (state.pending_decisions or [])
                if isinstance(d, dict) and d.get("id")
            }

            if allow_exclusions:
                state.metadata["allow_exclusions"] = True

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
                        cov = self._evaluate_feature_coverage(state, wt)
                        if cov is not None and not cov.coverage_complete and not (
                            allow_exclusions or state.metadata.get("allow_exclusions")
                        ):
                            items = "; ".join(cov.exclusions_requiring_signoff[:5]) or cov.status
                            raise ValueError(
                                f"contract has partial business coverage ({items}); "
                                "pass --allow-exclusions together with --accept-chg to explicitly sign off"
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

            self._log(state, "human_approved", {"answers": dict(answers or {}), "accept_chg": accept_chg})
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
                state.metadata["budget_extension"] = self._budget_ext(state) + extend_budget
                state.status = "running"
                if state.candidate_commit and state.escalation_reason == "deliver_failed":
                    state.stage = "DELIVER"
                elif state.contract_commit:
                    state.stage = "IMPLEMENT"
                else:
                    state.stage = "CONTRACT"
                self._log(state, "run_retried", {"resume_stage": state.stage, "extend_budget": extend_budget})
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
        preserved = state.metadata.get("preserved_interfaces")
        if not isinstance(preserved, dict):
            preserved = _capture_preserved_interfaces(state, wt)
        inv = _read_draft_inventory(wt, feature_id)
        disc = state.metadata.get("discovered_surface")
        disc = disc if isinstance(disc, dict) else {}

        lines = ["## Established Interface & Contract Inventory (Must Be Preserved)", ""]
        existing_files = inv["existing_files"] or list(preserved.get("existing_files") or ())
        if existing_files:
            lines.append(
                f"- **Existing contract files on disk** (behaviors={len(inv['draft_behaviors'])}, "
                f"traces={inv['trace_count']}): " + ", ".join(f"`{p}`" for p in existing_files)
            )

        locked_protos = list(preserved.get("locked_protocols") or ())
        if locked_protos:
            lines.append("- **Locked upstream protocols (MUST keep)**: " + ", ".join(f"`{p}`" for p in locked_protos))

        est_ops = preserved.get("established_operations_by_protocol") or {}
        for proto in ("http", "kafka", "cli"):
            ops = est_ops.get(proto) or []
            if ops:
                lines.append(
                    f"- **Locked `{proto}` operations ({len(ops)})**: "
                    + ", ".join(f"`{op}`" for op in ops)
                )

        extra_ops = preserved.get("draft_extra_operations") or []
        if extra_ops:
            lines.append(
                "- **Additional drafted operations (fix typos if unrecognized, preserve real ones)**: "
                + ", ".join(f"`{op}`" for op in extra_ops[:12])
            )

        downstream_items = list(preserved.get("downstream") or ())
        disc_down = disc.get("downstream_hints") or ()
        if downstream_items or disc_down:
            ds_labels = [f"`{d['name']}` ({d.get('kind', '')})" for d in downstream_items]
            if not ds_labels:
                ds_labels = [f"`{d.get('kind', '')}`: {d.get('detail', '')}" for d in disc_down[:8]]
            lines.append("- **Established downstream dependencies**: " + ", ".join(ds_labels))

        build_info = disc.get("build_info") or {}
        if isinstance(build_info, dict) and build_info:
            lines += [
                "",
                "### Auto-Discovered Build, Wrapper & Report Settings",
                f"- `root`: `{build_info.get('root', '.')}`, `build_cwd`: `{build_info.get('build_cwd', '.')}`, `test_cwd`: `{build_info.get('test_cwd', '.')}`",
                f"- `build`: `{build_info.get('suggested_build_cmd', [])}`, `source`: `{build_info.get('suggested_source', '')}`",
                f"- `test_command`: `{build_info.get('suggested_test_cmd', [])}`",
                f"- JUnit XML report directories: `{build_info.get('junit_report_dirs', [])}`",
            ]
            if self.config.policy.gradle_max_workers is not None:
                lines.append(f"- Configured `gradle_max_workers`: `{self.config.policy.gradle_max_workers}`")

        draft_behs = inv["draft_behaviors"] or list(preserved.get("draft_behaviors") or ())
        if draft_behs:
            lines += ["", "### Current Drafted Behaviors"]
            for beh in draft_behs[:25]:
                verifier = beh.get("verifier") or "trace"
                title = f" — {beh['title']}" if beh.get("title") else ""
                lines.append(f"- `{beh['id']}` (`{verifier}`){title}")
            if len(draft_behs) > 25:
                lines.append(f"- ... and {len(draft_behs) - 25} more behavior(s)")

        return "\n".join(lines)

    def _run_adopt_contract_loop(self, state: RunState, wt: Path) -> RunState:
        assert state.feature_id is not None and state.source_path is not None
        change_id = str(state.metadata.get("change_id") or _next_change_id(wt))
        feedback = str(state.metadata.get("contract_feedback") or "")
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
                discover_prompt = self.gate.discover(wt, state.feature_id, source=state.source_path)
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

            # Preserve verified discovered interfaces immediately, even if check-contract fails.
            _capture_preserved_interfaces(state, wt)
            self.store.save_state(state)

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
            # If genuine open questions remain, hand off to approval to collect human decisions first;
            # on resume, the loop re-runs and still enforces full live baseline replay before CHG approval.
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

            # Mandatory pre-approval baseline replay: check -> reconcile -> discriminating.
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

    def _evaluate_feature_coverage(self, state: RunState, wt: Path) -> CoverageCheckReport | None:
        if not state.feature_id:
            return None
        # Before IMPLEMENT, non-ADOPT modes have not written new source code yet; check FR completeness & exclusions only.
        disc_surface = (
            state.metadata.get("discovered_surface")
            if state.mode == "ADOPT"
            else {"target": ".", "operations_by_protocol": {}}
        )
        try:
            rep = self.gate.coverage(
                wt,
                feature=state.feature_id,
                source=state.source_path,
                required_frs=tuple(state.metadata.get("required_frs") or ()),
                discovered_surface=disc_surface,
            )
            state.metadata["coverage_summary"] = {
                "gate_ok": rep.ok,
                "coverage_complete": rep.coverage_complete,
                "status": rep.status,
                "summary": rep.summary,
                "exclusions_requiring_signoff": list(rep.exclusions_requiring_signoff),
            }
            return rep
        except GateExecutionError:
            return None

    def _check_and_update_scope_ratchet(self, state: RunState, wt: Path) -> list[str]:
        """Prevent the contract agent from shrinking protocols, operations, FRs, or behavior count across retries."""
        if not state.feature_id:
            return []
        current = _inspect_contract_scope(wt, state.feature_id)
        if current is None:
            return []
        prev = state.metadata.get("scope_ratchet")
        human_excl = _has_human_exclusion_authorization(state)

        disc = state.metadata.get("discovered_surface")
        known_real_ops: set[str] | None = None
        if isinstance(disc, dict) and disc.get("operations_by_protocol"):
            known_real_ops = {
                f"{proto}:{op}"
                for proto, ops in (disc.get("operations_by_protocol") or {}).items()
                for op in (ops or ())
            }

        violations: list[str] = []
        if isinstance(prev, dict) and not human_excl:
            dropped_protos = sorted(set(prev.get("protocols") or ()) - set(current["protocols"]))
            if dropped_protos:
                violations.append(f"dropped upstream protocol(s) from previous attempt: {', '.join(dropped_protos)}")
            if known_real_ops is not None:
                dropped_ops = sorted(set(prev.get("operations") or ()) - set(current["operations"]))
                if dropped_ops:
                    violations.append(
                        f"dropped discovered upstream operation(s) from previous attempt: {', '.join(dropped_ops[:10])}"
                    )
            dropped_reqs = sorted(set(prev.get("requirements") or ()) - set(current["requirements"]))
            if dropped_reqs:
                violations.append(f"dropped requirement(s) from previous attempt: {', '.join(dropped_reqs)}")
            prev_count = int(prev.get("behavior_count") or 0)
            if current["behavior_count"] < prev_count:
                violations.append(
                    f"reduced behavior count from {prev_count} to {current['behavior_count']}"
                )
        if violations:
            return violations

        # Ratchet monotonic high-water mark upward (locking only verified real operations so typos remain fixable)
        ratchet_ops = (
            {op for op in current["operations"] if op in known_real_ops}
            if known_real_ops is not None
            else set()
        )
        merged_protos = sorted(set((prev or {}).get("protocols") or ()) | set(current["protocols"]))
        merged_ops = sorted(set((prev or {}).get("operations") or ()) | ratchet_ops)
        merged_reqs = sorted(set((prev or {}).get("requirements") or ()) | set(current["requirements"]))
        max_beh = max(int((prev or {}).get("behavior_count") or 0), int(current["behavior_count"]))
        state.metadata["scope_ratchet"] = {
            "protocols": merged_protos,
            "operations": merged_ops,
            "requirements": merged_reqs,
            "behavior_count": max_beh,
        }
        return []

    def _run_adopt_baseline_replay(self, state: RunState, wt: Path, attempt: int):
        """Run scope ratchet + coverage completeness + live baseline replay (`check` -> `reconcile` -> `discriminating`).

        Returns `(stage_name, FeedbackBundle)` on failure, or `None` when all stages pass.
        """
        assert state.feature_id is not None
        max_bytes = self.config.budgets.feedback_max_bytes
        repeat_hint = state.repeat_failure_count + 1 if state.repeat_failure_count >= 1 else 0

        # 0a. Anti-scope-shrinking ratchet across retries.
        shrink_errors = self._check_and_update_scope_ratchet(state, wt)
        if shrink_errors:
            self._emit_progress(f"scope shrinking blocked ({len(shrink_errors)} violation(s))")
            return (
                "scope_shrinking",
                summarize_coverage_failure(
                    "scope_shrinking", errors=shrink_errors, max_bytes=max_bytes, repeat_count=repeat_hint,
                ),
            )

        # 0b. Business Coverage Completeness Gate (against trusted pre-attempt discovered surface).
        cov_rep = self._evaluate_feature_coverage(state, wt)
        if cov_rep is not None:
            self.store.write_gate_report(state.run_id, f"adopt-coverage-{attempt}.json", cov_rep.to_dict())
            if not cov_rep.ok:
                self._emit_progress(f"business coverage check failed ({len(cov_rep.errors)} gap(s))")
                return (
                    "coverage",
                    summarize_coverage_failure(
                        "coverage",
                        errors=cov_rep.errors,
                        warnings=cov_rep.warnings,
                        max_bytes=max_bytes,
                        repeat_count=repeat_hint,
                    ),
                )
            if not cov_rep.coverage_complete and not _has_human_exclusion_authorization(state):
                self._emit_progress(
                    f"unauthorized business exclusion/deviation blocked ({len(cov_rep.exclusions_requiring_signoff)} item(s))"
                )
                return (
                    "unilateral_exclusion",
                    summarize_coverage_failure(
                        "unilateral_exclusion",
                        exclusions=cov_rep.exclusions_requiring_signoff,
                        warnings=cov_rep.warnings,
                        max_bytes=max_bytes,
                        repeat_count=repeat_hint,
                    ),
                )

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

        # 2. Surface reconciliation (`bp reconcile`).
        self._emit_progress(f"reconciling baseline surface for {state.feature_id}...")
        try:
            rec_rep = self.gate.reconcile(wt, feature=state.feature_id)
        except GateExecutionError as exc:
            self._emit_progress(f"baseline reconcile error: {exc}")
            return (
                "reconcile",
                summarize_adopt_replay_failure(
                    "reconcile", errors=(str(exc),), max_bytes=max_bytes, repeat_count=repeat_hint,
                ),
            )
        self.store.write_gate_report(state.run_id, f"adopt-reconcile-{attempt}.json", rec_rep.to_dict())
        if not rec_rep.ok:
            self._emit_progress(f"baseline reconcile failed ({len(rec_rep.errors)} error(s))")
            return (
                "reconcile",
                summarize_adopt_replay_failure(
                    "reconcile", errors=rec_rep.errors, max_bytes=max_bytes, repeat_count=repeat_hint,
                ),
            )
        self._emit_progress(
            f"baseline reconcile passed ({rec_rep.traces} traces, {len(rec_rep.warnings)} warnings)"
        )

        # 3. Anti-triviality check (`bp check-discriminating`) when policy requires it.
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
                    sandbox=self.config.policy.sandbox,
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
            sync = self.ws.sync_contract_back(
                export_ws, wt, snapshot,
                target_feature=state.feature_id,
                allowed_change_path=expected_chg_path,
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
                if not check.open_questions:
                    shrink_errors = self._check_and_update_scope_ratchet(state, wt)
                    cov_rep = self._evaluate_feature_coverage(state, wt)
                    cov_errors = list(shrink_errors) + (list(cov_rep.errors) if cov_rep and not cov_rep.ok else [])
                    if cov_errors:
                        kind = "scope_shrinking" if shrink_errors else "coverage"
                        bundle = summarize_coverage_failure(
                            kind,
                            errors=cov_errors,
                            max_bytes=self.config.budgets.feedback_max_bytes,
                            repeat_count=state.repeat_failure_count + 1 if state.repeat_failure_count >= 1 else 0,
                        )
                        if bundle.signature and bundle.signature == state.last_failure_signature:
                            state.repeat_failure_count += 1
                        else:
                            state.last_failure_signature = bundle.signature
                            state.repeat_failure_count = 1
                        if state.repeat_failure_count >= self.config.budgets.stuck_repeat_limit:
                            return self._escalate(
                                state, "contract_stuck_loop",
                                f"identical {kind} failure repeated {state.repeat_failure_count} times",
                                worktree_for_summary=wt,
                            )
                        feedback = bundle.text
                        state.metadata["contract_feedback"] = feedback
                        self.store.save_state(state)
                        continue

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

        cov_rep = self._evaluate_feature_coverage(state, wt)
        coverage_complete = True if cov_rep is None else cov_rep.coverage_complete
        state.approved_contract_digest = compute_contract_digest(wt, state.feature_id, state.change_path)
        self.store.save_state(state)

        if not coverage_complete and not (state.approved and state.metadata.get("allow_exclusions")):
            summary, _, _ = build_contract_summary(wt, state.feature_id, state.change_path)
            excl_note = "; ".join((cov_rep.exclusions_requiring_signoff if cov_rep else ())[:5])
            return self._escalate(
                state,
                "partial_coverage_approval",
                f"{summary} [PARTIAL BUSINESS COVERAGE — explicit `--allow-exclusions` sign-off required: {excl_note}]",
                waiting_human=True,
                worktree_for_summary=wt,
                details={"coverage": cov_rep.to_dict() if cov_rep else {}},
            )

        auto_cli = bool(state.metadata.get("auto_approve"))
        auto_policy = state.mode == "INCREMENT" and self.config.policy.auto_approve_additive
        if not state.approved and not auto_cli and not auto_policy:
            summary, _, _ = build_contract_summary(wt, state.feature_id, state.change_path)
            return self._escalate(
                state,
                "chg_approval",
                summary,
                waiting_human=True,
                worktree_for_summary=wt,
                details={"coverage": cov_rep.to_dict() if cov_rep else {}},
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

            holdout_file = self.store.holdout_dir(state.run_id) / "holdout.jsonl" if self.config.policy.holdout else None
            self._emit_progress(f"freezing suite for {state.feature_id}...")
            freeze_out = self.gate.freeze(
                wt,
                state.feature_id,
                holdout_out=holdout_file,
                require_holdout=bool(self.config.policy.holdout and self.config.policy.require_holdout),
                verify_discriminating=bool(self.config.policy.verify_discriminating),
            )
            self._log(state, "suite_frozen", {"output": freeze_out})
            if holdout_file is not None and holdout_file.is_file():
                state.holdout_path = str(holdout_file)
                state.holdout_required = True
                state.holdout_count = sum(1 for l in holdout_file.read_text(encoding="utf-8").splitlines() if l.strip())
            elif self.config.policy.holdout and self.config.policy.require_holdout:
                state.holdout_required = True

            self._emit_progress("committing contract...")
            state.contract_commit = self.ws.commit_contract_single_stage(
                wt,
                state.feature_id,
                change_rel_path=state.change_path,
                owner=self.config.owner,
                include_ledger=(state.mode == "ADOPT"),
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
                )
                self.store.write_gate_report(state.run_id, "gate-adopt.json", gate_rep.to_dict())
                state.last_gate_summary = gate_rep.to_dict().get("summary")
                if not gate_rep.ok or not gate_rep.checks:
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
                    sandbox=self.config.policy.sandbox,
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

            # L2 enforcement: protected paths relative to contract_commit.
            prot = self.ws.check_protected_paths(impl_ws, state.contract_commit)
            if not prot.ok:
                state.protected_violations += 1
                self.ws.rollback_violating_attempt(impl_ws, pre_ref, state.contract_commit)
                self._log(state, "protected_violation", {"attempt": attempt, "violations": list(prot.violations)})
                feedback = build_violation_feedback(prot.violations, history_rewritten=prot.history_rewritten)
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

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

            holdout_arg: str | None = None
            if state.holdout_required or state.holdout_count > 0 or state.holdout_path:
                if not _holdout_file_valid(state.holdout_path):
                    return self._escalate(
                        state, "holdout_missing",
                        "required private holdout corpus is missing or corrupt; refusing to deliver",
                        worktree_for_summary=impl_ws,
                    )
                holdout_arg = state.holdout_path

            try:
                covered_features = [
                    d.name
                    for d in sorted((impl_ws / "specs").iterdir())
                    if d.is_dir() and (d / "behaviors.yaml").is_file()
                ] if (impl_ws / "specs").is_dir() else [state.feature_id]
                if holdout_arg is None or len(covered_features) <= 1:
                    # Single `bp gate` pass covers all features (and private holdout when single-feature).
                    verify_report = self.gate.gate(
                        impl_ws,
                        base=state.contract_commit,
                        head=candidate_commit,
                        allow_inline_chg=False,
                        features=(state.feature_id,) if holdout_arg is not None else (),
                        checkout_head=True,
                        holdout=holdout_arg,
                    )
                else:
                    # Multi-feature + holdout: run whole-repo regression gate plus target-feature holdout.
                    repo_report = self.gate.gate(
                        impl_ws,
                        base=state.contract_commit,
                        head=candidate_commit,
                        allow_inline_chg=False,
                        features=(),
                        checkout_head=True,
                    )
                    holdout_report = self.gate.gate(
                        impl_ws,
                        base=None,
                        head=candidate_commit,
                        allow_inline_chg=False,
                        features=(state.feature_id,),
                        checkout_head=True,
                        holdout=holdout_arg,
                    )
                    holdout_checks = tuple(c for c in holdout_report.checks if c.name.startswith("holdout"))
                    verify_report = GateReport(
                        root=repo_report.root,
                        base=repo_report.base,
                        head=repo_report.head,
                        features=repo_report.features,
                        checks=repo_report.checks + holdout_checks,
                    )
            except Exception as exc:  # noqa: BLE001
                self._log(state, "verify_error", {"attempt": attempt, "error": str(exc)})
                feedback = f"VERIFY gate execution error: {exc}"
                state.metadata["coding_feedback"] = feedback
                self.store.save_state(state)
                continue

            self.store.write_gate_report(state.run_id, f"gate-attempt-{attempt}.json", verify_report.to_dict())
            self.store.write_gate_report(state.run_id, "verify.json", verify_report.to_dict())
            state.last_gate_summary = verify_report.to_dict().get("summary")

            if not verify_report.checks or not verify_report.ok:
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
                if any(c.name.startswith("holdout:") and not c.ok for c in verify_report.checks):
                    feedback = (
                        "## Holdout Verification Failed (Possible Overfitting)\n\n"
                        "Your implementation passed the public corpus but failed hidden holdout traces.\n\n"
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
