"""Command-line entry point (`factory`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

if __name__ == "__main__" and __package__ in (None, ""):
    _repo_root = str(Path(__file__).resolve().parent.parent)
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from factory import __version__
from factory.config import ConfigError, DELIVER_MODES, init_config_file, load_config
from factory.escalation import load_escalation, parse_answers, record_approved_test_edit
from factory.gate import GateError
from factory.models import MODES, RunState
from factory.orchestrator import Orchestrator
from factory.store import RunStore, StoreError
from factory.workspace import WorkspaceError


def _emit(payload: dict[str, Any], *, as_json: bool, text: str) -> None:
    if as_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(text if text.endswith("\n") else text + "\n")


def _progress_logger(message: str) -> None:
    sys.stderr.write(f"[factory] {message}\n")
    sys.stderr.flush()


def _format_run_state(state: RunState) -> str:
    lines = [
        f"run: {state.run_id}",
        f"mode: {state.mode}",
        f"stage: {state.stage}",
        f"status: {state.status}",
    ]
    if state.feature_id:
        lines.append(f"feature: {state.feature_id}")
    if state.change_path:
        lines.append(f"change: {state.change_path}")
    if state.delivery_ref:
        lines.append(f"delivery: {state.delivery_ref}")
    if state.escalation_reason:
        lines.append(f"escalation: {state.escalation_reason} — {state.escalation_summary or ''}")
    return "\n".join(lines)


def _exit_for_state(state: RunState) -> int:
    return 0 if state.status in ("delivered", "waiting_human") else 1


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.repo).expanduser().resolve()
    path = init_config_file(
        root,
        owner=args.owner,
        bp_home=args.bp_home,
        bp_commit=args.bp_commit,
        deliver=args.deliver,
        integration_branch=args.integration_branch,
        force=args.force,
    )
    _emit({"config": str(path), "repo": str(root)}, as_json=args.json, text=f"initialized {path}")
    return 0


def cmd_adopt(args: argparse.Namespace) -> int:
    root = Path(args.repo).expanduser().resolve()
    cfg = load_config(root, args.config)
    state = Orchestrator(root, cfg, on_progress=_progress_logger).run_adopt(
        source=args.source,
        feature_id=args.feature,
        title=args.title,
        auto_approve=args.auto_approve,
        keep_workspaces=args.keep_workspaces,
    )
    _emit(state.to_dict(), as_json=args.json, text=_format_run_state(state))
    return _exit_for_state(state)


def cmd_run(args: argparse.Namespace) -> int:
    root = Path(args.repo).expanduser().resolve()
    cfg = load_config(root, args.config)
    state = Orchestrator(root, cfg, on_progress=_progress_logger).run_request(
        args.request,
        mode=args.mode,
        feature_id=args.feature,
        title=args.title,
        auto_approve=args.auto_approve,
        keep_workspaces=args.keep_workspaces,
    )
    _emit(state.to_dict(), as_json=args.json, text=_format_run_state(state))
    return _exit_for_state(state)


def cmd_status(args: argparse.Namespace) -> int:
    root = Path(args.repo).expanduser().resolve()
    store = RunStore(root)
    if args.run_id:
        state = store.load_state(args.run_id)
        esc = load_escalation(store.run_dir(args.run_id))
        payload = state.to_dict()
        if esc is not None:
            payload["escalation"] = esc.to_dict()
        _emit(payload, as_json=args.json, text=_format_run_state(state))
        return 0

    runs = store.list_runs()
    if args.json:
        _emit({"runs": [r.to_dict() for r in runs]}, as_json=True, text="")
        return 0
    if not runs:
        sys.stdout.write("no runs found\n")
        return 0
    lines = ["RUN ID           MODE        STAGE          STATUS         FEATURE"]
    for run in runs:
        lines.append(
            f"{run.run_id:<16} {run.mode:<11} {run.stage:<14} {run.status:<14} {run.feature_id or '-'}"
        )
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    root = Path(args.repo).expanduser().resolve()
    cfg = load_config(root, args.config)
    answers = parse_answers(args.answer)
    approve_edits = list(args.approve_test_edit or [])
    if not answers and not args.accept_chg and not approve_edits:
        raise ValueError("pass --accept-chg, --approve-test-edit PATH, and/or at least one --answer ID=VALUE")
    if approve_edits:
        store = RunStore(root)
        st = store.load_state(args.run_id)
        chg_path = st.change_path or f"changes/CHG-{args.run_id}.yaml"
        recorded: list[dict[str, Any]] = []
        for test_path in approve_edits:
            recorded.append(
                record_approved_test_edit(
                    root,
                    chg_path,
                    test_path=test_path,
                    conflict_behavior=str(st.feature_id or ""),
                    approved_by=cfg.owner,
                    reason=args.reason or "",
                )
            )
        st.metadata["approved_test_edits"] = [
            *list(st.metadata.get("approved_test_edits") or []),
            *[e["path"] for e in recorded],
        ]
        st.change_path = chg_path
        st.touch()
        store.save_state(st)
        if not answers and not args.accept_chg:
            _emit(
                {"run": args.run_id, "change": chg_path, "approved_test_edits": recorded},
                as_json=args.json,
                text=f"recorded {len(recorded)} approved test edit(s) in {chg_path}",
            )
            return 0
    state = Orchestrator(root, cfg).approve(
        args.run_id,
        answers=answers,
        accept_chg=args.accept_chg,
    )
    _emit(state.to_dict(), as_json=args.json, text=_format_run_state(state))
    return 0


def cmd_refresh_contract(args: argparse.Namespace) -> int:
    root = Path(args.repo).expanduser().resolve()
    cfg = load_config(root, args.config)
    feature = args.feature
    msg = (
        f"Contract refresh for `{feature}` requires a separate human-confirmed Commit 1 "
        f"(behaviors.yaml and tests/frozen/manifest.json are Tier-1 read-only during Commit 2). "
        f"Run `bp freeze --root {root} --feature {feature}` after updating behaviors.yaml."
    )
    _emit({"feature": feature, "owner": cfg.owner, "message": msg}, as_json=args.json, text=msg)
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    root = Path(args.repo).expanduser().resolve()
    cfg = load_config(root, args.config)
    state = Orchestrator(root, cfg, on_progress=_progress_logger).resume(
        args.run_id,
        retry=args.retry,
        extend_budget=args.extend_budget,
        keep_workspaces=args.keep_workspaces,
    )
    _emit(state.to_dict(), as_json=args.json, text=_format_run_state(state))
    return _exit_for_state(state)


def cmd_cleanup(args: argparse.Namespace) -> int:
    root = Path(args.repo).expanduser().resolve()
    cfg = load_config(root, args.config)
    removed = Orchestrator(root, cfg).cleanup_workspaces(run_id=args.run_id)
    _emit(
        {"removed": removed},
        as_json=args.json,
        text="\n".join(f"removed: {p}" for p in removed) if removed else "no temporary workspaces to remove",
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="factory", description="Slim Software Factory orchestrator over bpack.")
    parser.add_argument("--version", action="version", version=f"factory {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create factory.yaml in a target repository")
    p_init.add_argument("--repo", default=".")
    p_init.add_argument("--owner", required=True)
    p_init.add_argument("--bp-home", help="optional path to an external trusted bpack checkout")
    p_init.add_argument("--bp-commit", help="optional pinned bpack git commit")
    p_init.add_argument("--deliver", choices=DELIVER_MODES, default="branch")
    p_init.add_argument("--integration-branch", default="factory/integration")
    p_init.add_argument("--force", action="store_true")
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_adopt = sub.add_parser("adopt", help="adopt an existing repository seam (ADOPT mode)")
    p_adopt.add_argument("--repo", default=".")
    p_adopt.add_argument("--config")
    p_adopt.add_argument("--source", required=True)
    p_adopt.add_argument("--feature")
    p_adopt.add_argument("--title")
    p_adopt.add_argument("--auto-approve", action="store_true")
    p_adopt.add_argument("--keep-workspaces", action="store_true")
    p_adopt.add_argument("--json", action="store_true")
    p_adopt.set_defaults(func=cmd_adopt)

    p_run = sub.add_parser("run", help="run a requirement Markdown file through the factory")
    p_run.add_argument("request")
    p_run.add_argument("--repo", default=".")
    p_run.add_argument("--config")
    p_run.add_argument("--mode", choices=MODES)
    p_run.add_argument("--feature")
    p_run.add_argument("--title")
    p_run.add_argument("--auto-approve", action="store_true")
    p_run.add_argument("--keep-workspaces", action="store_true")
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_status = sub.add_parser("status", help="list runs or inspect one run")
    p_status.add_argument("run_id", nargs="?")
    p_status.add_argument("--repo", default=".")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_approve = sub.add_parser("approve", help="answer open questions, accept CHG, or approve Tier-2 test edits")
    p_approve.add_argument("run_id")
    p_approve.add_argument("--repo", default=".")
    p_approve.add_argument("--config")
    p_approve.add_argument("--answer", action="append", default=[], metavar="ID=VALUE")
    p_approve.add_argument("--accept-chg", action="store_true")
    p_approve.add_argument("--approve-test-edit", action="append", default=[], metavar="PATH")
    p_approve.add_argument("--reason", default="", help="audit reason for --approve-test-edit")
    p_approve.add_argument("--json", action="store_true")
    p_approve.set_defaults(func=cmd_approve)

    p_ref = sub.add_parser("refresh-contract", help="explicitly promote new tests to contract oracle in a separate commit")
    p_ref.add_argument("--repo", default=".")
    p_ref.add_argument("--config")
    p_ref.add_argument("--feature", required=True)
    p_ref.add_argument("--json", action="store_true")
    p_ref.set_defaults(func=cmd_refresh_contract)

    p_resume = sub.add_parser("resume", help="resume a paused, approved, or escalated run")
    p_resume.add_argument("run_id")
    p_resume.add_argument("--repo", default=".")
    p_resume.add_argument("--config")
    p_resume.add_argument("--retry", action="store_true")
    p_resume.add_argument("--extend-budget", type=int, default=0, metavar="N")
    p_resume.add_argument("--keep-workspaces", action="store_true")
    p_resume.add_argument("--json", action="store_true")
    p_resume.set_defaults(func=cmd_resume)

    p_cleanup = sub.add_parser("cleanup", help="remove temporary external worktrees")
    p_cleanup.add_argument("--repo", default=".")
    p_cleanup.add_argument("--config")
    p_cleanup.add_argument("--run-id")
    p_cleanup.add_argument("--json", action="store_true")
    p_cleanup.set_defaults(func=cmd_cleanup)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return args.func(args)
    except (ConfigError, StoreError, GateError, WorkspaceError, FileNotFoundError, ValueError) as exc:
        sys.stderr.write(f"factory: error: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
