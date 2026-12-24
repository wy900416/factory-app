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
from factory.escalation import load_escalation, parse_answers
from factory.gate import GateError
from factory.models import MODES, RunState
from factory.orchestrator import Orchestrator
from factory.report import format_report_markdown, summarize_runs
from factory.store import RunStore, StoreError
from factory.workspace import WorkspaceError


def _emit(payload: dict[str, Any], *, as_json: bool, text: str) -> None:
    if as_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(text if text.endswith("\n") else text + "\n")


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
    if state.status in ("delivered", "waiting_human"):
        return 0
    return 1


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
    _emit(
        {"config": str(path), "repo": str(root)},
        as_json=args.json,
        text=f"initialized {path}",
    )
    return 0


def cmd_adopt(args: argparse.Namespace) -> int:
    root = Path(args.repo).expanduser().resolve()
    cfg = load_config(root, args.config)
    orch = Orchestrator(root, cfg)
    state = orch.run_adopt(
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
    orch = Orchestrator(root, cfg)
    state = orch.run_request(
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
    if not answers and not args.accept_chg:
        raise ValueError("pass --accept-chg and/or at least one --answer ID=VALUE")
    orch = Orchestrator(root, cfg)
    state = orch.approve(args.run_id, answers=answers, accept_chg=args.accept_chg)
    _emit(state.to_dict(), as_json=args.json, text=_format_run_state(state))
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    root = Path(args.repo).expanduser().resolve()
    cfg = load_config(root, args.config)
    orch = Orchestrator(root, cfg)
    state = orch.resume(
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
    orch = Orchestrator(root, cfg)
    removed = orch.cleanup_workspaces(run_id=args.run_id)
    _emit(
        {"removed": removed},
        as_json=args.json,
        text=(
            "\n".join(f"removed: {p}" for p in removed)
            if removed
            else "no temporary workspaces to remove"
        ),
    )
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    root = Path(args.repo).expanduser().resolve()
    store = RunStore(root)
    summary = summarize_runs(store.list_runs(), last_n=args.last)
    _emit(summary, as_json=args.json, text=format_report_markdown(summary))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="factory",
        description="Software Factory orchestrator over behavior-pack.",
    )
    parser.add_argument("--version", action="version", version=f"factory {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create factory.yaml in a target repository")
    p_init.add_argument("--repo", default=".", help="target repository root")
    p_init.add_argument("--owner", required=True, help="human owner recorded in factory.yaml")
    p_init.add_argument("--bp-home", required=True, help="path to trusted behavior-pack checkout")
    p_init.add_argument("--bp-commit", help="optional pinned behavior-pack git commit")
    p_init.add_argument("--deliver", choices=DELIVER_MODES, default="branch")
    p_init.add_argument("--integration-branch", default="factory/integration")
    p_init.add_argument("--force", action="store_true")
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_adopt = sub.add_parser("adopt", help="adopt an existing repository seam (ADOPT mode)")
    p_adopt.add_argument("--repo", default=".", help="target repository root")
    p_adopt.add_argument("--config", help="optional path to factory.yaml")
    p_adopt.add_argument("--source", required=True, help="existing implementation entrypoint")
    p_adopt.add_argument("--feature", help="optional existing feature id")
    p_adopt.add_argument("--title", help="optional feature title")
    p_adopt.add_argument("--auto-approve", action="store_true")
    p_adopt.add_argument("--keep-workspaces", action="store_true")
    p_adopt.add_argument("--json", action="store_true")
    p_adopt.set_defaults(func=cmd_adopt)

    p_run = sub.add_parser("run", help="run a requirement Markdown file through the factory")
    p_run.add_argument("request", help="path to request.md")
    p_run.add_argument("--repo", default=".", help="target repository root")
    p_run.add_argument("--config", help="optional path to factory.yaml")
    p_run.add_argument("--mode", choices=MODES)
    p_run.add_argument("--feature", help="optional target feature id")
    p_run.add_argument("--title", help="optional feature title")
    p_run.add_argument("--auto-approve", action="store_true")
    p_run.add_argument("--keep-workspaces", action="store_true")
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_status = sub.add_parser("status", help="list runs or inspect one run")
    p_status.add_argument("run_id", nargs="?")
    p_status.add_argument("--repo", default=".", help="target repository root")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_approve = sub.add_parser("approve", help="answer escalation questions and/or accept CHG")
    p_approve.add_argument("run_id")
    p_approve.add_argument("--repo", default=".", help="target repository root")
    p_approve.add_argument("--config", help="optional path to factory.yaml")
    p_approve.add_argument("--answer", action="append", default=[], metavar="ID=VALUE")
    p_approve.add_argument("--accept-chg", action="store_true")
    p_approve.add_argument("--json", action="store_true")
    p_approve.set_defaults(func=cmd_approve)

    p_resume = sub.add_parser("resume", help="resume a paused, approved, or escalated run")
    p_resume.add_argument("run_id")
    p_resume.add_argument("--repo", default=".", help="target repository root")
    p_resume.add_argument("--config", help="optional path to factory.yaml")
    p_resume.add_argument("--retry", action="store_true", help="allow resuming an escalated run")
    p_resume.add_argument("--extend-budget", type=int, default=0, metavar="N", help="extend retry budget by N")
    p_resume.add_argument("--keep-workspaces", action="store_true")
    p_resume.add_argument("--json", action="store_true")
    p_resume.set_defaults(func=cmd_resume)

    p_cleanup = sub.add_parser("cleanup", help="remove temporary external worktrees for delivered/old runs")
    p_cleanup.add_argument("--repo", default=".", help="target repository root")
    p_cleanup.add_argument("--config", help="optional path to factory.yaml")
    p_cleanup.add_argument("--run-id", help="clean only this run id")
    p_cleanup.add_argument("--json", action="store_true")
    p_cleanup.set_defaults(func=cmd_cleanup)

    p_report = sub.add_parser("report", help="show M5 metrics across recent runs")
    p_report.add_argument("--repo", default=".", help="target repository root")
    p_report.add_argument("--last", type=int, help="limit to the latest N runs")
    p_report.add_argument("--json", action="store_true")
    p_report.set_defaults(func=cmd_report)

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
