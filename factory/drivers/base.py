"""Unified AgentDriver interface, environment allowlisting, and optional bwrap L1 wrapper."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Protocol, Sequence

from factory.config import DEFAULT_ENV_ALLOWLIST

Role = Literal["contract", "coding"]


class SandboxError(RuntimeError):
    """Raised when sandboxed execution is required but unavailable or fails to launch."""


@dataclass(frozen=True)
class ToolPolicy:
    """Best-effort tool policy hints passed to drivers (never a security boundary)."""

    allow_write: bool = True
    allow_shell: bool = True
    available_tools: tuple[str, ...] = ()
    excluded_tools: tuple[str, ...] = ()
    read_only_paths: tuple[str, ...] = ()
    masked_paths: tuple[str, ...] = ()
    sandbox: str = "none"


@dataclass(frozen=True)
class AgentTask:
    role: Role
    workdir: Path
    prompt: str
    timeout_s: int
    tool_policy: ToolPolicy = field(default_factory=ToolPolicy)
    env: dict[str, str] = field(default_factory=dict)
    transcript_path: Path | None = None
    env_allowlist: tuple[str, ...] = DEFAULT_ENV_ALLOWLIST
    on_progress: Callable[[str], None] | None = None


@dataclass(frozen=True)
class AgentResult:
    exit_code: int
    transcript_path: Path
    summary: str
    duration_s: float
    usage: dict[str, Any] | None = None


class AgentDriver(Protocol):
    name: str
    vendor: str

    def run(self, task: AgentTask) -> AgentResult: ...


def filter_env(
    extra_env: dict[str, str] | None = None,
    *,
    allowlist: Sequence[str] = DEFAULT_ENV_ALLOWLIST,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return a clean environment containing only allowlisted host variables plus explicit extras."""
    source = os.environ if base_env is None else base_env
    allowed = set(allowlist)
    filtered = {key: value for key, value in source.items() if key in allowed}
    if extra_env:
        filtered.update(extra_env)
    return filtered


def wrap_with_bwrap(
    cmd: Sequence[str],
    workdir: Path,
    read_only_paths: Sequence[str] = (),
    *,
    masked_paths: Sequence[str] = (),
    bwrap_binary: str | None = None,
) -> list[str]:
    """Wrap command in bubblewrap (L1 isolation) — FAIL-CLOSED.

    Raises SandboxError when `bwrap` is not installed. Never falls back to
    un-sandboxed execution. Masks all existing `masked_paths` (such as
    `FACTORY_STATE_DIR/runs` containing private holdout/transcripts) with
    `--tmpfs` before binding `workdir`.
    """
    bwrap = bwrap_binary or shutil.which("bwrap")
    if not bwrap:
        raise SandboxError(
            "policy.sandbox='bwrap' requested, but `bwrap` is not installed; "
            "refusing to fall back to unsandboxed execution"
        )
    wd = workdir.resolve()
    wrapped: list[str] = [
        bwrap,
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
    ]
    for raw_mask in masked_paths:
        if not raw_mask:
            continue
        mask_path = Path(raw_mask).expanduser().resolve()
        if not mask_path.exists():
            continue
        # Never mask workdir itself or any of its ancestors.
        if mask_path == wd or mask_path in wd.parents:
            continue
        wrapped += ["--tmpfs", str(mask_path)]
    wrapped += ["--bind", str(wd), str(wd)]
    for rel in read_only_paths:
        target = (wd / rel).resolve()
        try:
            target.relative_to(wd)
        except ValueError:
            continue
        if target.exists():
            wrapped += ["--ro-bind", str(target), str(target)]
    wrapped += ["--chdir", str(wd), "--die-with-parent", "--", *cmd]
    return wrapped


def _default_transcript_path(task: AgentTask) -> Path:
    if task.transcript_path is not None:
        task.transcript_path.parent.mkdir(parents=True, exist_ok=True)
        return task.transcript_path
    fallback = task.workdir / f".factory-transcript-{task.role}.log"
    return fallback


def _format_cmd_for_log(cmd: Sequence[str], prompt: str) -> str:
    """Format a command line for debug logs without dumping huge prompts."""
    display: list[str] = []
    for arg in cmd:
        if prompt and arg == prompt:
            display.append(f"<prompt:{len(prompt)} chars>")
        elif prompt and prompt in arg:
            display.append(arg.replace(prompt, f"<prompt:{len(prompt)} chars>"))
        else:
            display.append(arg)
    return shlex.join(display)


def run_subprocess_driver(
    cmd: Sequence[str],
    task: AgentTask,
    *,
    driver_name: str,
    input_text: str | None = None,
    summary_parser=None,
    debug: bool = False,
) -> AgentResult:
    """Execute a driver subprocess, capture full transcript, and handle timeouts cleanly."""
    transcript_path = _default_transcript_path(task)
    final_cmd = list(cmd)
    if task.tool_policy.sandbox == "bwrap":
        final_cmd = wrap_with_bwrap(
            final_cmd,
            task.workdir,
            task.tool_policy.read_only_paths,
            masked_paths=task.tool_policy.masked_paths,
        )
    env = filter_env(task.env, allowlist=task.env_allowlist)
    cmd_display = _format_cmd_for_log(final_cmd, task.prompt)
    env_keys = ", ".join(sorted(env.keys())) or "(none)"

    if task.on_progress is not None:
        task.on_progress(f"[{driver_name}] workdir: {task.workdir}")
        task.on_progress(f"[{driver_name}] command: {cmd_display}")
        task.on_progress(
            f"[{driver_name}] sandbox: {task.tool_policy.sandbox} | env_keys: {env_keys}"
        )
        if task.prompt:
            task.on_progress(f"[{driver_name}] prompt ({len(task.prompt)} chars):\n{task.prompt}")

    started = time.monotonic()
    exit_code = 1
    stdout = ""
    stderr = ""
    try:
        proc = subprocess.run(
            final_cmd,
            cwd=str(task.workdir),
            env=env,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=task.timeout_s,
            check=False,
        )
        exit_code = proc.returncode
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
    except FileNotFoundError as exc:
        exit_code = 127
        stderr = f"{driver_name}: executable not found: {exc}"
    except subprocess.TimeoutExpired as exc:
        exit_code = 124
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = f"{driver_name}: timed out after {task.timeout_s}s"
    except OSError as exc:
        exit_code = 1
        stderr = f"{driver_name}: failed to execute: {exc}"

    if task.tool_policy.sandbox == "bwrap" and exit_code != 0 and "bwrap:" in stderr:
        raise SandboxError(f"bwrap sandbox failed to launch: {stderr.strip()}")

    duration_s = round(time.monotonic() - started, 3)
    transcript = "\n".join(
        [
            f"# driver: {driver_name}",
            f"# role: {task.role}",
            f"# workdir: {task.workdir}",
            f"# command: {cmd_display}",
            f"# sandbox: {task.tool_policy.sandbox}",
            f"# env_keys: {env_keys}",
            f"# prompt_chars: {len(task.prompt)}",
            f"# input_via_stdin: {input_text is not None}",
            f"# exit_code: {exit_code}",
            f"# duration_s: {duration_s}",
            "",
            "## stdout",
            stdout,
            "",
            "## stderr",
            stderr,
            "",
        ]
    )
    transcript_path.write_text(transcript, encoding="utf-8", newline="\n")

    if task.on_progress is not None and (debug or exit_code != 0):
        if stderr.strip():
            tail_err = stderr.strip()[-1000:]
            task.on_progress(f"[{driver_name}] stderr (tail):\n{tail_err}")
        if stdout.strip():
            tail_out = stdout.strip()[-1000:]
            task.on_progress(f"[{driver_name}] stdout (tail):\n{tail_out}")
        task.on_progress(f"[{driver_name}] full transcript: {transcript_path}")

    usage: dict[str, Any] | None = None
    if summary_parser is not None:
        summary, usage = summary_parser(stdout, stderr)
    else:
        raw = stdout.strip() or stderr.strip()
        summary = raw[-1000:] if len(raw) > 1000 else raw

    return AgentResult(
        exit_code=exit_code,
        transcript_path=transcript_path,
        summary=summary,
        duration_s=duration_s,
        usage=usage,
    )
