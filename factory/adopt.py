"""Agent-proposed, deterministically-verified ADOPT structure & test-mapping pipeline.

Flow:
1. `RepoIndex` (pure file enumeration from `bpack.discovery`, zero semantic guessing).
2. Read-only Recon Agent (runs inside `0444`/`0555` `.git`-free snapshot workspace) -> `ReconPlan` v2.
3. `validate_recon_plan` (pure static validation: schema, path safety, CLI flags allowlist,
   `test_roots ⊕ excluded_test_paths` orphan-test conservation; zero subprocess execution).
4. Parallel read-only Mapper Agents (file/class-level grounding only, zero method regexes).
5. `resolve_runner_mapping` + `materialize_adopt_contract_draft` + `verify_locked_adopt_fields`.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tempfile
from typing import Any, Callable, Sequence

import yaml

from bpack.discovery import RepoIndex, build_repo_index
from factory.drivers.base import AgentDriver, AgentTask, ToolPolicy, read_result_output
from factory.workspace import WorkspaceManager

RECON_SCHEMA_VERSION = 2
RECON_PROMPT_VERSION = "v2.1"
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.I)
_JAVA_PKG_RE = re.compile(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;", re.M)
_MARKDOWN_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_SHELL_META_RE = re.compile(r"[`$;|&\r\n]")
_SHELL_WRAPPERS = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "csh", "cmd", "cmd.exe",
    "powershell", "pwsh", "env", "eval", "exec", "sudo", "xargs", "nohup", "timeout",
})
_ALLOWED_BUILD_TOOLS = frozenset({"gradle", "maven", "node", "python", "cargo", "go"})
_ALLOWED_WRAPPERS = frozenset({"gradlew", "gradlew.bat", "mvnw", "mvnw.cmd"})
_ALLOWED_BARE_EXES = frozenset({"gradle", "mvn", "npm", "pnpm", "yarn", "pytest", "python", "python3", "uv", "cargo", "go"})
_GRADLE_EXES = frozenset({"gradlew", "gradlew.bat", "gradle"})
_MAVEN_EXES = frozenset({"mvnw", "mvnw.cmd", "mvn"})
_SAFE_GRADLE_FLAGS = frozenset({
    "--no-daemon", "--no-build-cache", "--console=plain", "--info",
    "--stacktrace", "--rerun", "--continue", "-q", "--quiet", "-i",
})
_SAFE_MAVEN_FLAGS = frozenset({
    "-B", "--batch-mode", "-ntp", "--no-transfer-progress",
    "-am", "--also-make", "-q", "--quiet", "-X", "-e", "--errors", "-fn", "-fae",
})
_INLINE_CODE_FLAGS = frozenset({"-c", "-e", "--eval", "--import", "--require", "-r"})
_TASK_SELECTOR_RE = re.compile(r"^:?[A-Za-z0-9_.-]+(:[A-Za-z0-9_.-]+)*$")
_MAVEN_GOAL_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_MAVEN_PL_RE = re.compile(r"^[A-Za-z0-9_./,:-]+$")


class ReconValidationError(ValueError):
    """Raised when `ReconPlan` fails static schema, path, command-flag, or orphan-test checks."""


class MultiModuleScopeError(ReconValidationError):
    """Raised when multiple heterogeneous or trace-bearing target modules cannot map to one runner.yaml."""


class ContractLockViolation(ValueError):
    """Raised when a constrained downstream agent modifies locked runner.yaml or test-mapping fields."""


@dataclass(frozen=True)
class AdoptModule:
    name: str
    root: str
    test_files: tuple[str, ...] = ()
    doc_headings: tuple[str, ...] = ()


@dataclass(frozen=True)
class BehaviorCandidate:
    module: str
    title: str
    requirements: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    tag: str | None = None
    is_gap: bool = False

    def dedup_key(self) -> tuple[str, ...]:
        if self.tests:
            return tuple(sorted(self.tests))
        return (f"gap:{self.module.lower()}:{self.title.strip().lower()}",)


@dataclass(frozen=True)
class ReconModule:
    name: str
    root: str
    build_file: str
    build_tool: str
    source_roots: tuple[str, ...]
    test_roots: tuple[str, ...]
    build_command: tuple[str, ...] = ()
    build_cwd: str = "."
    test_command: tuple[str, ...] = ()
    test_cwd: str = "."
    source_artifact: str | None = None
    interpreter: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name, "root": self.root, "build_file": self.build_file,
            "build_tool": self.build_tool, "source_roots": list(self.source_roots),
            "test_roots": list(self.test_roots), "build_command": list(self.build_command),
            "build_cwd": self.build_cwd, "test_command": list(self.test_command),
            "test_cwd": self.test_cwd,
        }
        if self.source_artifact:
            out["source_artifact"] = self.source_artifact
        if self.interpreter:
            out["interpreter"] = list(self.interpreter)
        return out


@dataclass(frozen=True)
class ExcludedTestPath:
    path: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "reason": self.reason}


@dataclass(frozen=True)
class ReconEvidence:
    path: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "reason": self.reason}


@dataclass(frozen=True)
class ReconPlan:
    schema_version: int
    build_tool: str
    target_modules: tuple[str, ...]
    modules: tuple[ReconModule, ...]
    excluded_test_paths: tuple[ExcludedTestPath, ...]
    docs: tuple[str, ...]
    protocols: tuple[str, ...]
    evidence: tuple[ReconEvidence, ...]
    command_status: str = "structurally_valid"
    out_of_target_scope_tests: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "build_tool": self.build_tool,
            "target_modules": list(self.target_modules),
            "modules": [m.to_dict() for m in self.modules],
            "excluded_test_paths": [e.to_dict() for e in self.excluded_test_paths],
            "docs": list(self.docs),
            "protocols": list(self.protocols),
            "evidence": [e.to_dict() for e in self.evidence],
            "command_status": self.command_status,
            "out_of_target_scope_tests": self.out_of_target_scope_tests,
        }


def extract_json_payload(text: str) -> Any:
    stripped = (text or "").strip()
    if not stripped:
        raise ValueError("empty agent output")
    for candidate in ([m.group(1).strip() for m in _FENCED_JSON_RE.finditer(stripped)] + [stripped]):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        s, e = stripped.find(open_ch), stripped.rfind(close_ch)
        if 0 <= s < e:
            try:
                return json.loads(stripped[s : e + 1])
            except json.JSONDecodeError:
                pass
    raise ValueError("no valid JSON payload found in agent output")


def _require_safe_rel(repo: Path, raw: Any, *, field: str, kind: str = "any") -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ReconValidationError(f"{field}: expected non-empty relative path, got {raw!r}")
    norm = raw.strip().replace("\\", "/")
    if norm.startswith("/"):
        raise ReconValidationError(f"{field}: absolute path forbidden: {raw!r}")
    parts = PurePosixPath(norm).parts
    if ".." in parts:
        raise ReconValidationError(f"{field}: path traversal forbidden: {raw!r}")
    rel = "." if norm in (".", "./") else PurePosixPath(norm).as_posix().lstrip("./") or "."
    cand = repo if rel == "." else (repo / rel)
    if cand.is_symlink():
        raise ReconValidationError(f"{field}: symlink forbidden: {raw!r}")
    try:
        resolved = cand.resolve()
        resolved.relative_to(repo.resolve())
    except ValueError as exc:
        raise ReconValidationError(f"{field}: path escapes repository root: {raw!r}") from exc
    if kind == "dir" and not resolved.is_dir():
        raise ReconValidationError(f"{field}: directory does not exist: {rel!r}")
    if kind == "file" and not resolved.is_file():
        raise ReconValidationError(f"{field}: file does not exist: {rel!r}")
    if kind == "exists" and not resolved.exists():
        raise ReconValidationError(f"{field}: path does not exist: {rel!r}")
    return rel


def _is_under(path_rel: str, prefix_rel: str) -> bool:
    if prefix_rel == ".":
        return True
    p = prefix_rel.rstrip("/")
    return path_rel == p or path_rel.startswith(p + "/")


def validate_command_static(repo: Path, raw_cmd: Any, *, cwd_rel: str, field: str) -> tuple[str, ...]:
    """Statically validate command tokens and CLI flags without executing any subprocess."""
    if not isinstance(raw_cmd, list) or not raw_cmd or not all(isinstance(x, str) and x.strip() for x in raw_cmd):
        raise ReconValidationError(f"{field}: must be a non-empty list of non-empty strings")
    tokens = [x.strip() for x in raw_cmd]
    for tok in tokens:
        if _SHELL_META_RE.search(tok):
            raise ReconValidationError(f"{field}: shell metacharacter forbidden in token {tok!r}")
    exe = tokens[0]
    exe_name = PurePosixPath(exe.replace("\\", "/")).name.lower()
    if exe_name in _SHELL_WRAPPERS:
        raise ReconValidationError(f"{field}: shell/wrapper binary {exe!r} is forbidden")
    if "/" in exe or "\\" in exe or exe.startswith("."):
        norm_exe = exe.replace("\\", "/")
        if norm_exe.startswith("/") or ".." in PurePosixPath(norm_exe).parts:
            raise ReconValidationError(f"{field}: unsafe executable path {exe!r}")
        if exe_name not in _ALLOWED_WRAPPERS:
            raise ReconValidationError(f"{field}: relative executable {exe!r} is not an allowed build wrapper")
        cwd_dir = repo if cwd_rel == "." else (repo / cwd_rel)
        wrapper_path = cwd_dir / norm_exe.lstrip("./")
        if wrapper_path.is_symlink() or not wrapper_path.is_file():
            raise ReconValidationError(f"{field}: wrapper {exe!r} missing or symlink in cwd {cwd_rel!r}")
        try:
            wrapper_path.resolve().relative_to(repo.resolve())
        except ValueError as exc:
            raise ReconValidationError(f"{field}: wrapper {exe!r} escapes repository") from exc
    elif exe_name not in _ALLOWED_BARE_EXES:
        raise ReconValidationError(f"{field}: executable {exe!r} is not in static allowlist")

    args = tokens[1:]
    if not args:
        raise ReconValidationError(f"{field}: command must include explicit task/subcommand arguments")
    if exe_name in _GRADLE_EXES:
        tasks = 0
        for arg in args:
            if arg.startswith("-"):
                if arg not in _SAFE_GRADLE_FLAGS:
                    raise ReconValidationError(f"{field}: disallowed Gradle flag {arg!r}")
            elif _TASK_SELECTOR_RE.match(arg):
                tasks += 1
            else:
                raise ReconValidationError(f"{field}: invalid Gradle task selector {arg!r}")
        if tasks == 0:
            raise ReconValidationError(f"{field}: Gradle command must specify at least one task")
    elif exe_name in _MAVEN_EXES:
        goals = 0
        idx = 0
        while idx < len(args):
            arg = args[idx]
            if arg in ("-pl", "--projects"):
                if idx + 1 >= len(args) or ".." in args[idx + 1] or not _MAVEN_PL_RE.match(args[idx + 1]):
                    raise ReconValidationError(f"{field}: invalid Maven -pl module list")
                idx += 2
                continue
            if arg.startswith("-"):
                if arg not in _SAFE_MAVEN_FLAGS:
                    raise ReconValidationError(f"{field}: disallowed Maven flag {arg!r}")
            elif _MAVEN_GOAL_RE.match(arg):
                goals += 1
            else:
                raise ReconValidationError(f"{field}: invalid Maven goal {arg!r}")
            idx += 1
        if goals == 0:
            raise ReconValidationError(f"{field}: Maven command must specify at least one phase/goal")
    else:
        for arg in args:
            if arg in _INLINE_CODE_FLAGS or arg.startswith(("--eval=", "--import=", "--require=")):
                raise ReconValidationError(f"{field}: inline code execution flag {arg!r} forbidden")
            if ".." in PurePosixPath(arg.replace("\\", "/")).parts:
                raise ReconValidationError(f"{field}: path traversal in argument {arg!r} forbidden")
    return tuple(tokens)


def validate_recon_plan(
    repo_root: str | Path,
    raw_plan: Any,
    *,
    repo_index: RepoIndex | None = None,
    source: str | None = None,
) -> ReconPlan:
    """Fail-closed static validation of `ReconPlan` v2 against `RepoIndex` and filesystem facts."""
    repo = Path(repo_root).resolve()
    if not isinstance(raw_plan, dict):
        raise ReconValidationError("ReconPlan output must be a JSON object")
    if raw_plan.get("schema_version") != RECON_SCHEMA_VERSION:
        raise ReconValidationError(
            f"ReconPlan schema_version must be {RECON_SCHEMA_VERSION}, got {raw_plan.get('schema_version')!r}"
        )
    idx = repo_index or build_repo_index(repo, source)
    top_tool = str(raw_plan.get("build_tool") or "").strip().lower()
    if top_tool not in _ALLOWED_BUILD_TOOLS:
        raise ReconValidationError(f"unsupported build_tool {top_tool!r}")

    raw_mods = raw_plan.get("modules")
    if not isinstance(raw_mods, list) or not raw_mods:
        raise ReconValidationError("ReconPlan `modules` must be a non-empty list")

    modules: list[ReconModule] = []
    seen_names: set[str] = set()
    seen_roots: set[str] = set()
    all_src_roots: list[str] = []
    all_test_roots: list[str] = []
    for i, m in enumerate(raw_mods):
        loc = f"modules[{i}]"
        if not isinstance(m, dict):
            raise ReconValidationError(f"{loc}: must be an object")
        name = str(m.get("name") or "").strip()
        if not name or name in seen_names:
            raise ReconValidationError(f"{loc}.name: invalid or duplicate module name {name!r}")
        seen_names.add(name)
        m_root = _require_safe_rel(repo, m.get("root"), field=f"{loc}.root", kind="dir")
        if m_root in seen_roots:
            raise ReconValidationError(f"{loc}.root: duplicate module root {m_root!r}")
        seen_roots.add(m_root)
        b_file = ""
        if m.get("build_file"):
            b_file = _require_safe_rel(repo, m.get("build_file"), field=f"{loc}.build_file", kind="file")
            if not _is_under(b_file, m_root):
                raise ReconValidationError(f"{loc}.build_file {b_file!r} is not under module root {m_root!r}")
        m_tool = str(m.get("build_tool") or top_tool).strip().lower()
        if m_tool not in _ALLOWED_BUILD_TOOLS:
            raise ReconValidationError(f"{loc}.build_tool: unsupported {m_tool!r}")

        raw_sr = m.get("source_roots")
        raw_tr = m.get("test_roots")
        if not isinstance(raw_sr, list) or not isinstance(raw_tr, list):
            raise ReconValidationError(f"{loc}: `source_roots` and `test_roots` must be lists")
        s_roots = tuple(_require_safe_rel(repo, p, field=f"{loc}.source_roots", kind="dir") for p in raw_sr)
        t_roots = tuple(_require_safe_rel(repo, p, field=f"{loc}.test_roots", kind="dir") for p in raw_tr)
        for sr in s_roots:
            if any(_is_under(sr, prev) or _is_under(prev, sr) for prev in all_src_roots):
                raise ReconValidationError(f"{loc}.source_roots: overlapping source root {sr!r}")
            all_src_roots.append(sr)
        for tr in t_roots:
            if any(_is_under(tr, prev) or _is_under(prev, tr) for prev in all_test_roots):
                raise ReconValidationError(f"{loc}.test_roots: overlapping test root {tr!r}")
            all_test_roots.append(tr)

        b_cwd = _require_safe_rel(repo, m.get("build_cwd", "."), field=f"{loc}.build_cwd", kind="dir")
        t_cwd = _require_safe_rel(repo, m.get("test_cwd", "."), field=f"{loc}.test_cwd", kind="dir")
        b_cmd = (
            validate_command_static(repo, m["build_command"], cwd_rel=b_cwd, field=f"{loc}.build_command")
            if m.get("build_command")
            else ()
        )
        t_cmd = (
            validate_command_static(repo, m["test_command"], cwd_rel=t_cwd, field=f"{loc}.test_command")
            if m.get("test_command")
            else ()
        )
        sa: str | None = None
        if m.get("source_artifact"):
            sa = _require_safe_rel(repo, m["source_artifact"], field=f"{loc}.source_artifact", kind="any")
        interp: tuple[str, ...] = ()
        if m.get("interpreter"):
            raw_interp = m["interpreter"]
            if not isinstance(raw_interp, list) or not all(isinstance(x, str) and x.strip() for x in raw_interp):
                raise ReconValidationError(f"{loc}.interpreter: must be a list of non-empty strings")
            for tok in raw_interp:
                if tok.strip() in _INLINE_CODE_FLAGS or _SHELL_META_RE.search(tok):
                    raise ReconValidationError(f"{loc}.interpreter: unsafe token {tok!r}")
            interp = tuple(x.strip() for x in raw_interp)
        modules.append(ReconModule(
            name=name, root=m_root, build_file=b_file, build_tool=m_tool,
            source_roots=s_roots, test_roots=t_roots,
            build_command=b_cmd, build_cwd=b_cwd, test_command=t_cmd, test_cwd=t_cwd,
            source_artifact=sa, interpreter=interp,
        ))

    raw_targets = raw_plan.get("target_modules")
    if not isinstance(raw_targets, list) or not raw_targets or not all(isinstance(x, str) for x in raw_targets):
        raise ReconValidationError("ReconPlan `target_modules` must be a non-empty list of module names")
    target_modules = tuple(dict.fromkeys(x.strip() for x in raw_targets if x.strip()))
    unknown_targets = [t for t in target_modules if t not in seen_names]
    if not target_modules or unknown_targets:
        raise ReconValidationError(f"ReconPlan `target_modules` references unknown module(s): {unknown_targets}")

    norm_src = idx.target_source
    if norm_src != ".":
        mod_by_name = {m.name: m for m in modules}
        matching_targets = [
            t for t in target_modules
            if _is_under(norm_src, mod_by_name[t].root) or _is_under(mod_by_name[t].root, norm_src)
        ]
        if not matching_targets:
            raise ReconValidationError(
                f"target_modules {list(target_modules)} do not cover requested --source {norm_src!r}"
            )

    raw_excl = raw_plan.get("excluded_test_paths") or []
    if not isinstance(raw_excl, list):
        raise ReconValidationError("`excluded_test_paths` must be a list")
    excluded: list[ExcludedTestPath] = []
    for i, item in enumerate(raw_excl):
        if not isinstance(item, dict):
            raise ReconValidationError(f"excluded_test_paths[{i}] must be an object")
        ep = _require_safe_rel(repo, item.get("path"), field=f"excluded_test_paths[{i}].path", kind="exists")
        reason = str(item.get("reason") or "").strip()
        if not reason:
            raise ReconValidationError(f"excluded_test_paths[{i}].reason must be non-empty")
        excluded.append(ExcludedTestPath(path=ep, reason=reason))

    docs = tuple(_require_safe_rel(repo, d, field="docs", kind="file") for d in (raw_plan.get("docs") or []))
    raw_protos = raw_plan.get("protocols") or []
    if not isinstance(raw_protos, list):
        raise ReconValidationError("`protocols` must be a list")
    protocols: list[str] = []
    for p in raw_protos:
        ps = str(p).strip().lower()
        if ps not in ("cli", "http", "kafka", "tcp"):
            raise ReconValidationError(f"unsupported protocol {p!r}")
        if ps not in protocols:
            protocols.append(ps)

    raw_ev = raw_plan.get("evidence")
    if not isinstance(raw_ev, list) or not raw_ev:
        raise ReconValidationError("ReconPlan `evidence` must be a non-empty list")
    evidence: list[ReconEvidence] = []
    for i, ev in enumerate(raw_ev):
        if not isinstance(ev, dict) or not str(ev.get("reason") or "").strip():
            raise ReconValidationError(f"evidence[{i}] must include existing `path` and non-empty `reason`")
        ev_path = _require_safe_rel(repo, ev.get("path"), field=f"evidence[{i}].path", kind="file")
        evidence.append(ReconEvidence(path=ev_path, reason=str(ev["reason"]).strip()))

    # Orphan test conservation: every in-scope RepoIndex candidate test file must be in (test_roots XOR excluded)
    mod_by_name = {m.name: m for m in modules}
    target_roots = [mod_by_name[t].root for t in target_modules]
    orphans: list[str] = []
    overlaps: list[str] = []
    out_of_scope_count = 0
    for tf in idx.candidate_test_files:
        in_target_scope = norm_src == "." or any(_is_under(tf, tr) for tr in target_roots) or _is_under(tf, norm_src)
        if not in_target_scope:
            out_of_scope_count += 1
            continue
        in_test_root = any(_is_under(tf, tr) for m in modules for tr in m.test_roots)
        in_excluded = any(_is_under(tf, ex.path) for ex in excluded)
        if in_test_root and in_excluded:
            overlaps.append(tf)
        elif not in_test_root and not in_excluded:
            orphans.append(tf)
    if overlaps:
        raise ReconValidationError(f"test file(s) simultaneously in test_roots and excluded_test_paths: {overlaps[:10]}")
    if orphans:
        raise ReconValidationError(
            f"orphan test file(s) omitted from both test_roots and excluded_test_paths: {orphans[:10]}"
        )

    return ReconPlan(
        schema_version=RECON_SCHEMA_VERSION,
        build_tool=top_tool,
        target_modules=target_modules,
        modules=tuple(modules),
        excluded_test_paths=tuple(excluded),
        docs=docs,
        protocols=tuple(protocols),
        evidence=tuple(evidence),
        command_status="structurally_valid",
        out_of_target_scope_tests=out_of_scope_count,
    )


def resolve_runner_mapping(plan: ReconPlan, *, has_trace_candidates: bool = False) -> dict[str, Any]:
    """Deterministically map `ReconPlan.modules[]` to a single-feature `runner.yaml` dict."""
    mod_by_name = {m.name: m for m in plan.modules}
    targets = [mod_by_name[name] for name in plan.target_modules]
    if len(targets) == 1:
        m = targets[0]
        runner: dict[str, Any] = {"root": m.root}
        if m.build_command:
            runner["build"] = list(m.build_command)
            runner["build_cwd"] = m.build_cwd
        if m.test_command:
            runner["test_command"] = list(m.test_command)
            runner["test_cwd"] = m.test_cwd
        if m.source_artifact:
            prefix = "" if m.root == "." else m.root.rstrip("/") + "/"
            runner["source"] = (
                m.source_artifact[len(prefix) :]
                if prefix and m.source_artifact.startswith(prefix)
                else m.source_artifact
            )
        if m.interpreter:
            runner["interpreter"] = list(m.interpreter)
        return runner

    guidance = ", ".join(f"`factory adopt --source {m.root}`" for m in targets)
    tools = {m.build_tool for m in targets}
    if has_trace_candidates:
        raise MultiModuleScopeError(
            f"cannot map {len(targets)} modules with `kind: trace` artifacts into one runner.yaml; "
            f"adopt per module: {guidance}"
        )
    if len(tools) > 1 or next(iter(tools)) not in ("gradle", "maven"):
        raise MultiModuleScopeError(
            f"heterogeneous or non-aggregatable multi-module target ({sorted(tools)}); "
            f"adopt per module: {guidance}"
        )
    if any(not m.test_command for m in targets):
        raise MultiModuleScopeError(f"all target modules must declare test_command for aggregation; use {guidance}")
    exe_cwd_pairs = {(m.test_cwd, m.test_command[0]) for m in targets}
    if len(exe_cwd_pairs) > 1:
        raise MultiModuleScopeError(
            f"target modules do not share a single wrapper and test_cwd ({sorted(exe_cwd_pairs)}); use {guidance}"
        )
    test_cwd, exe = next(iter(exe_cwd_pairs))
    tool = next(iter(tools))
    if tool == "gradle":
        tasks = list(dict.fromkeys(arg for m in targets for arg in m.test_command[1:] if not arg.startswith("-")))
        flags = list(dict.fromkeys(arg for m in targets for arg in m.test_command[1:] if arg.startswith("-")))
        agg_test = [exe, *tasks, *flags]
    else:
        proj_roots = list(dict.fromkeys(m.root for m in targets if m.root != "."))
        goals: list[str] = []
        flags = []
        for m in targets:
            it = iter(m.test_command[1:])
            for tok in it:
                if tok in ("-pl", "--projects"):
                    proj_roots.extend(p for p in next(it, "").split(",") if p)
                elif tok.startswith("-"):
                    flags.append(tok)
                else:
                    goals.append(tok)
        pl_args = ["-pl", ",".join(dict.fromkeys(proj_roots))] if proj_roots else []
        agg_test = [exe, *pl_args, *dict.fromkeys(goals), *dict.fromkeys(flags)]
    agg_runner: dict[str, Any] = {"root": ".", "test_cwd": test_cwd, "test_command": agg_test}
    sub_roots = [m.root for m in targets if m.root != "."]
    if sub_roots:
        if tool == "gradle":
            agg_runner["report_path"] = [f"{r}/build/test-results" for r in sub_roots]
        else:
            agg_runner["report_path"] = [
                p for r in sub_roots for p in (f"{r}/target/surefire-reports", f"{r}/target/failsafe-reports")
            ]
    return agg_runner


def compute_recon_cache_key(
    *,
    repo_index: RepoIndex,
    git_head_sha: str,
    dirty_status_sha256: str,
    target_source: str,
    driver_signature: str,
) -> str:
    payload = "|".join([
        f"schema={RECON_SCHEMA_VERSION}",
        f"prompt={RECON_PROMPT_VERSION}",
        f"head={git_head_sha}",
        f"dirty={dirty_status_sha256}",
        f"index={repo_index.index_sha256}",
        f"source={target_source}",
        f"driver={driver_signature}",
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _class_aliases_for_test_file(repo: Path, rel_path: str) -> tuple[str, ...]:
    aliases = [rel_path]
    if rel_path.endswith((".java", ".kt")):
        stem = PurePosixPath(rel_path).stem
        fqcn = ""
        for marker in ("src/test/java/", "src/test/kotlin/", "test/java/", "test/kotlin/"):
            pos = rel_path.find(marker)
            if pos >= 0:
                pkg_rel = PurePosixPath(rel_path[pos + len(marker) :]).parent.as_posix()
                fqcn = f"{pkg_rel.replace('/', '.')}.{stem}" if pkg_rel != "." else stem
                break
        if not fqcn:
            try:
                head = (repo / rel_path).read_text(encoding="utf-8", errors="replace")[:2048]
            except OSError:
                head = ""
            m = _JAVA_PKG_RE.search(head)
            fqcn = f"{m.group(1)}.{stem}" if m else stem
        if fqcn not in aliases:
            aliases.append(fqcn)
        if stem not in aliases:
            aliases.append(stem)
    return tuple(aliases)


def ground_candidates_to_test_files(
    repo: Path,
    candidates: Sequence[BehaviorCandidate],
    allowed_test_files: Sequence[str],
) -> tuple[list[BehaviorCandidate], list[str]]:
    """Ground Mapper selectors strictly to real file/class identifiers (zero method-level regex)."""
    alias_to_canonical: dict[str, str] = {}
    ambiguous_simple: set[str] = set()
    for rel in sorted(dict.fromkeys(allowed_test_files)):
        aliases = _class_aliases_for_test_file(repo, rel)
        canonical = aliases[1] if len(aliases) >= 2 and rel.endswith((".java", ".kt")) else rel
        for al in aliases:
            if al in alias_to_canonical and alias_to_canonical[al] != canonical:
                ambiguous_simple.add(al)
            else:
                alias_to_canonical[al] = canonical
    for amb in ambiguous_simple:
        alias_to_canonical.pop(amb, None)

    grounded: list[BehaviorCandidate] = []
    warnings: list[str] = []
    for cand in candidates:
        if cand.is_gap or not cand.tests:
            grounded.append(BehaviorCandidate(cand.module, cand.title, cand.requirements, (), cand.tag, True))
            continue
        valid: list[str] = []
        for sel in cand.tests:
            s = str(sel).strip()
            if s in alias_to_canonical:
                canon = alias_to_canonical[s]
                if canon not in valid:
                    valid.append(canon)
            else:
                warnings.append(f"{cand.module}: rejected ungrounded selector {s!r} on {cand.title!r}")
        if valid:
            grounded.append(BehaviorCandidate(cand.module, cand.title, cand.requirements, tuple(valid), cand.tag, False))
        else:
            grounded.append(BehaviorCandidate(cand.module, cand.title, cand.requirements, (), None, True))
    return grounded, warnings


def merge_and_assign_ids(
    candidates: Sequence[BehaviorCandidate],
    *,
    prefix: str = "BEH",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    deduped: dict[tuple[str, ...], BehaviorCandidate] = {}
    for cand in candidates:
        key = cand.dedup_key()
        if key not in deduped:
            deduped[key] = cand
        else:
            ex = deduped[key]
            merged_reqs = tuple(sorted(set(ex.requirements) | set(cand.requirements)))
            deduped[key] = BehaviorCandidate(ex.module, ex.title, merged_reqs, ex.tests, ex.tag, ex.is_gap)

    ordered = sorted(deduped.values(), key=lambda c: (c.is_gap, c.module, c.tests, c.title))
    behaviors: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    seq = 1
    for cand in ordered:
        if cand.is_gap:
            gaps.append({
                "module": cand.module, "title": cand.title,
                "requirements": list(cand.requirements), "status": "GAP",
            })
            continue
        bid = f"{prefix}-{seq:03d}"
        seq += 1
        ev: dict[str, Any] = {"kind": "test", "tests": list(cand.tests)}
        if cand.tag:
            ev["tag"] = cand.tag
        behaviors.append({
            "id": bid,
            "title": cand.title,
            "requirements": list(cand.requirements) or [f"FR-{seq - 1:03d}"],
            "evidence": ev,
        })
    return behaviors, gaps


def extract_module_behaviors(
    module: AdoptModule,
    *,
    repo_root: Path | None = None,
    extractor: Callable[[str], str] | None = None,
    main_files: Sequence[str] = (),
) -> list[BehaviorCandidate]:
    if extractor is None:
        return [
            BehaviorCandidate(
                module=module.name,
                title=f"Baseline behavior covered by {PurePosixPath(tf).stem}",
                requirements=(f"FR-{idx:03d}",),
                tests=(tf,),
            )
            for idx, tf in enumerate(module.test_files, 1)
        ]
    allowed_lines: list[str] = []
    for tf in module.test_files[:100]:
        aliases = _class_aliases_for_test_file(repo_root, tf) if repo_root else (tf,)
        selector = aliases[1] if len(aliases) >= 2 and tf.endswith((".java", ".kt")) else tf
        allowed_lines.append(f"- `{selector}` (file: `{tf}`)")
    prompt = (
        f"# Module Test-Mapper Sub-Agent (`{module.name}`, Read-Only)\n\n"
        f"Module root: `{module.root}`\n"
        "Map business behaviors ONLY to class/file selectors from the allowed list below (do NOT append `#method`). "
        "Output ONLY a JSON array of objects: "
        '`[{"title": "...", "requirements": ["FR-001"], "tests": ["..."], "tag": null, "is_gap": false}]`\n\n'
        "## Main Source Files\n" + ("\n".join(f"- `{p}`" for p in main_files[:40]) or "- (none)") + "\n\n"
        "## Allowed Test Selectors (Closed Set)\n" + ("\n".join(allowed_lines) or "- (none)") + "\n"
    )
    raw = extract_json_payload(extractor(prompt))
    items = raw.get("behaviors", []) if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("mapper output must be a JSON array")
    out: list[BehaviorCandidate] = []
    for item in items:
        if not isinstance(item, dict) or not str(item.get("title") or "").strip():
            continue
        tests = tuple(str(t).strip() for t in (item.get("tests") or ()) if str(t).strip())
        reqs = tuple(str(r).strip() for r in (item.get("requirements") or ()) if str(r).strip())
        is_gap = bool(item.get("is_gap")) or not tests
        tag = str(item["tag"]).strip() if item.get("tag") else None
        out.append(BehaviorCandidate(module.name, str(item["title"]).strip(), reqs, () if is_gap else tests, tag, is_gap))
    return out


def _build_recon_prompt(repo: Path, idx: RepoIndex) -> str:
    snippets: list[str] = []
    budget = 14000
    for rel in (*idx.build_files[:20], *idx.ci_files[:6]):
        try:
            body = (repo / rel).read_text(encoding="utf-8", errors="replace")[:2000]
        except OSError:
            continue
        chunk = f"### `{rel}`\n```\n{body.strip()}\n```"
        if sum(len(x) for x in snippets) + len(chunk) > budget:
            break
        snippets.append(chunk)
    return (
        "# Repo Recon Sub-Agent (Read-Only, Schema v2)\n\n"
        f"Target `--source`: `{idx.target_source}`\n"
        "Inspect the repository index and build/CI files, then output ONLY a JSON object matching `ReconPlan` v2:\n"
        "```json\n"
        "{\n"
        '  "schema_version": 2,\n'
        '  "build_tool": "gradle|maven|node|python|cargo|go",\n'
        '  "target_modules": ["<module-name>"],\n'
        '  "modules": [{\n'
        '    "name": "...", "root": ".", "build_file": "...", "build_tool": "...",\n'
        '    "source_roots": ["..."], "test_roots": ["..."],\n'
        '    "build_command": [...], "build_cwd": ".", "test_command": [...], "test_cwd": ".",\n'
        '    "source_artifact": null, "interpreter": []\n'
        "  }],\n"
        '  "excluded_test_paths": [{"path": "...", "reason": "..."}],\n'
        '  "docs": [...], "protocols": ["cli"|"http"|"kafka"|"tcp"],\n'
        '  "evidence": [{"path": "...", "reason": "..."}]\n'
        "}\n"
        "```\n"
        "Every file in `Candidate Test Files` for target module(s) MUST be covered by either a module's "
        "`test_roots` OR `excluded_test_paths` (with non-empty `reason`). Do NOT use shell wrappers.\n\n"
        f"## RepoIndex Summary\n- Wrappers: `{list(idx.wrappers)}`\n- Build files: `{list(idx.build_files)}`\n"
        f"- CI files: `{list(idx.ci_files)}`\n- Docs: `{list(idx.doc_files[:30])}`\n"
        f"- Candidate Test Files ({len(idx.candidate_test_files)}): `{list(idx.candidate_test_files[:120])}`\n\n"
        + "\n\n".join(snippets)
    )


def run_adopt_pre_analysis(
    repo_root: str | Path,
    driver: AgentDriver,
    *,
    source: str | None = None,
    repo_index: RepoIndex | None = None,
    cache_path: Path | None = None,
    scratch_root: Path | None = None,
    transcript_dir: Path | None = None,
    timeout_s: int = 300,
    max_workers: int = 3,
    masked_paths: Sequence[str] = (),
    sandbox_runner: Sequence[str] = (),
    env_allowlist: tuple[str, ...] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run read-only Recon + Mapper agents inside an isolated `0444`/`0555` snapshot workspace."""
    if cache_path is not None and cache_path.is_file():
        return json.loads(cache_path.read_text(encoding="utf-8"))

    repo = Path(repo_root).resolve()
    idx = repo_index or build_repo_index(repo, source)
    ws = WorkspaceManager(repo, ("specs",))
    tmp_parent = scratch_root or Path(tempfile.gettempdir())
    tmp_parent.mkdir(parents=True, exist_ok=True)
    snap_ctx = tempfile.TemporaryDirectory(prefix="factory-ro-recon-", dir=str(tmp_parent))
    t_ctx = tempfile.TemporaryDirectory(prefix="factory-ro-logs-") if transcript_dir is None else None
    log_dir = transcript_dir if transcript_dir is not None else Path(t_ctx.name)  # type: ignore[union-attr]
    log_dir.mkdir(parents=True, exist_ok=True)

    ro_files = (*idx.build_files, *idx.wrappers, *idx.ci_files, *idx.doc_files, *idx.candidate_test_files, *idx.source_files)
    ro_policy = ToolPolicy(
        allow_write=False,
        allow_shell=False,
        available_tools=("view", "grep", "glob"),
        excluded_tools=("write", "edit", "bash", "shell"),
        read_only_paths=(".",),
        masked_paths=tuple(masked_paths),
        sandbox_runner=tuple(sandbox_runner),
    )

    snap_dir = Path(snap_ctx.name) / "snapshot"
    try:
        baseline_fp = ws.export_readonly_recon_workspace(repo, snap_dir, ro_files)
        task_base: dict[str, Any] = {
            "role": "recon",
            "workdir": snap_dir,
            "timeout_s": min(timeout_s, 300),
            "tool_policy": ro_policy,
            "on_progress": on_progress,
        }
        if env_allowlist is not None:
            task_base["env_allowlist"] = env_allowlist

        res_recon = driver.run(AgentTask(
            prompt=_build_recon_prompt(repo, idx),
            transcript_path=log_dir / "recon-build.log",
            **task_base,
        ))
        ws.verify_readonly_recon_workspace(snap_dir, baseline_fp)
        if res_recon.exit_code != 0:
            raise ReconValidationError(f"Recon Agent exited {res_recon.exit_code}: {res_recon.summary[:240]}")
        raw_obj = extract_json_payload(read_result_output(res_recon))
        plan = validate_recon_plan(repo, raw_obj, repo_index=idx, source=source)
        runner_mapping = resolve_runner_mapping(plan)

        mod_by_name = {m.name: m for m in plan.modules}
        target_mods = [mod_by_name[n] for n in plan.target_modules]
        modules_to_map: list[tuple[AdoptModule, list[str]]] = []
        for rm in target_mods:
            m_tests = tuple(tf for tf in idx.candidate_test_files if any(_is_under(tf, tr) for tr in rm.test_roots))
            if not m_tests:
                continue
            m_sources = [sf for sf in idx.source_files if any(_is_under(sf, sr) for sr in rm.source_roots)][:40]
            modules_to_map.append((AdoptModule(rm.name, rm.root, m_tests), m_sources))

        def _map_one(i_and_item: tuple[int, tuple[AdoptModule, list[str]]]) -> tuple[list[BehaviorCandidate], list[str]]:
            i, (amod, mfiles) = i_and_item
            t_mod = log_dir / f"recon-mapper-{i}-{amod.name}.log"

            def _call(p: str) -> str:
                r = driver.run(AgentTask(prompt=p, transcript_path=t_mod, **task_base))
                if r.exit_code != 0:
                    raise ReconValidationError(f"Mapper Agent for {amod.name!r} exited {r.exit_code}")
                return read_result_output(r)

            raw_cands = extract_module_behaviors(amod, repo_root=repo, extractor=_call, main_files=mfiles)
            return ground_candidates_to_test_files(repo, raw_cands, amod.test_files)

        all_grounded: list[BehaviorCandidate] = []
        warnings: list[str] = []
        if modules_to_map:
            workers = max(1, min(max_workers, len(modules_to_map)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [pool.submit(_map_one, (i, item)) for i, item in enumerate(modules_to_map, 1)]
                for fut in futs:
                    cands_i, warns_i = fut.result()
                    all_grounded.extend(cands_i)
                    warnings.extend(warns_i)
            ws.verify_readonly_recon_workspace(snap_dir, baseline_fp)

        behaviors, gaps = merge_and_assign_ids(all_grounded)
        payload: dict[str, Any] = {
            "schema_version": RECON_SCHEMA_VERSION,
            "recon_plan": plan.to_dict(),
            "runner_mapping": runner_mapping,
            "behaviors": behaviors,
            "gaps": gaps,
            "warnings": warnings,
        }
        if cache_path is not None:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        return payload
    finally:
        ws.cleanup_readonly_recon_workspace(snap_dir)
        snap_ctx.cleanup()
        if t_ctx is not None:
            t_ctx.cleanup()


def materialize_adopt_contract_draft(
    worktree: str | Path,
    feature_id: str,
    change_id: str,
    *,
    owner: str,
    pre: dict[str, Any],
) -> dict[str, Any]:
    """Deterministically materialize `boundary.yaml`, `spec.md`, `behaviors.yaml`, `runner.yaml`, and `CHG`."""
    wt = Path(worktree).resolve()
    plan = pre["recon_plan"]
    runner_map = dict(pre["runner_mapping"])
    behaviors = list(pre.get("behaviors") or ())
    gaps = list(pre.get("gaps") or ())
    slug = re.sub(r"[^a-z0-9]+", "-", feature_id.lower()).strip("-") or "app"
    sys_name = re.sub(r"^\d+-", "", slug) or "app"

    sys_dir = wt / "specs" / "systems"
    sys_dir.mkdir(parents=True, exist_ok=True)
    existing_boundaries = sorted(sys_dir.glob("*.boundary.yaml"))
    if existing_boundaries:
        b_doc = yaml.safe_load(existing_boundaries[0].read_text(encoding="utf-8")) or {}
        boundary_ref = f"{b_doc.get('system', sys_name)}@{b_doc.get('version', 1)}"
    else:
        protos = [p for p in (plan.get("protocols") or ()) if p in ("cli", "http", "kafka")] or ["cli"]
        upstream = []
        comparators = []
        for p in protos:
            if p == "http":
                upstream.append({"protocol": "http", "operations": ["GET /health"], "auth": "none"})
                comparators.append({"path": "status", "mode": "exact"})
            elif p == "kafka":
                upstream.append({"protocol": "kafka", "operations": ["events"], "auth": "none"})
                comparators.append({"path": "published", "mode": "exact"})
            else:
                upstream.append({"protocol": "cli", "operations": ["run"], "auth": "none"})
                comparators.append({"path": "exit_code", "mode": "exact"})
        boundary_doc = {
            "system": sys_name, "version": 1, "owner": owner, "declared_at": "2026-12-31",
            "faces": {
                "upstream": upstream,
                "user": [{"surface": "test-suite", "observables": [c["path"] for c in comparators]}],
                "downstream": [],
            },
            "outcomes": {"ok": "verified by mapped regression tests"},
            "state": {"files": {"mode": "read-only", "paths": "per trace"}},
            "env": {"clock": "fixed"},
            "comparators": comparators,
            "unknowns": [],
        }
        (sys_dir / f"{sys_name}.boundary.yaml").write_text(
            yaml.safe_dump(boundary_doc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n"
        )
        boundary_ref = f"{sys_name}@1"

    fdir = wt / "specs" / feature_id
    fdir.mkdir(parents=True, exist_ok=True)
    pack_name = f"{sys_name}/baseline"
    pack_doc = {
        "pack": pack_name,
        "version": 1,
        "boundary": boundary_ref,
        "owner": owner,
        "updated_at": "2026-12-31",
        "known_deviations": [],
        "behaviors": behaviors,
    }
    (fdir / "behaviors.yaml").write_text(
        yaml.safe_dump(pack_doc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n"
    )
    (fdir / "runner.yaml").write_text(
        yaml.safe_dump(runner_map, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n"
    )
    if not (fdir / "corpus.jsonl").is_file():
        (fdir / "corpus.jsonl").write_text("", encoding="utf-8", newline="\n")

    req_lines = []
    seen_reqs: set[str] = set()
    for b in behaviors:
        for r in b.get("requirements") or ():
            if r not in seen_reqs:
                seen_reqs.add(r)
                req_lines.append(f"- **{r}**: {b['title']}")
    gap_lines = [f"- GAP ({g.get('module', '-')}): {g.get('title', '')}" for g in gaps]
    spec_md = (
        f"---\nfeature: {feature_id}\nowner: {owner}\nstatus: draft\n---\n"
        f"# {feature_id} Baseline Specification\n\n"
        "## Functional requirements\n\n" + ("\n".join(req_lines) or "- **FR-001**: Baseline behavior") + "\n\n"
        + ("## Recorded test gaps\n\n" + "\n".join(gap_lines) + "\n\n" if gap_lines else "")
        + "## Open questions\n\n- [x] None.\n"
    )
    (fdir / "spec.md").write_text(spec_md, encoding="utf-8", newline="\n")

    chg_dir = wt / "changes"
    chg_dir.mkdir(parents=True, exist_ok=True)
    chg_rel = f"changes/{change_id}.yaml"
    chg_doc = {
        "change": change_id,
        "pack": f"{pack_name}@1",
        "boundary": boundary_ref,
        "behaviors": [b["id"] for b in behaviors],
        "reason": f"adopt baseline for {feature_id}",
        "owner": owner,
        "status": "proposed",
        "declared_at": "2026-12-31",
    }
    (wt / chg_rel).write_text(
        yaml.safe_dump(chg_doc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n"
    )
    return {
        "change_path": chg_rel,
        "runner_locked": runner_map,
        "test_behaviors_locked": {
            b["id"]: list((b.get("evidence") or {}).get("tests") or ())
            for b in behaviors
        },
    }


def verify_locked_adopt_fields(worktree: str | Path, feature_id: str, locked: dict[str, Any]) -> None:
    """Fail-closed if a downstream agent altered verified `runner.yaml` commands or `kind: test` selectors."""
    wt = Path(worktree).resolve()
    fdir = wt / "specs" / feature_id
    runner_path = fdir / "runner.yaml"
    beh_path = fdir / "behaviors.yaml"
    if not runner_path.is_file() or not beh_path.is_file():
        raise ContractLockViolation("locked contract files runner.yaml or behaviors.yaml were deleted")
    cur_runner = yaml.safe_load(runner_path.read_text(encoding="utf-8")) or {}
    expected_runner = locked.get("runner_locked") or {}
    for key in ("root", "build", "build_cwd", "test_command", "test_cwd", "source", "interpreter"):
        if key in expected_runner and cur_runner.get(key) != expected_runner[key]:
            raise ContractLockViolation(
                f"runner.yaml locked field {key!r} tampered: expected {expected_runner[key]!r}, got {cur_runner.get(key)!r}"
            )
        if key not in expected_runner and key in ("build", "test_command") and cur_runner.get(key):
            raise ContractLockViolation(f"runner.yaml unauthorized unverified command added under {key!r}")

    cur_pack = yaml.safe_load(beh_path.read_text(encoding="utf-8")) or {}
    cur_behs = {
        str(b.get("id")): list(((b.get("evidence") or {}).get("tests")) or ())
        for b in (cur_pack.get("behaviors") or ())
        if isinstance(b, dict) and (b.get("evidence") or {}).get("kind") == "test"
    }
    expected_behs = locked.get("test_behaviors_locked") or {}
    for bid, exp_tests in expected_behs.items():
        if cur_behs.get(bid) != exp_tests:
            raise ContractLockViolation(
                f"behaviors.yaml locked test mapping for {bid!r} tampered: expected {exp_tests!r}, got {cur_behs.get(bid)!r}"
            )


def format_pre_analysis_brief(pre: dict[str, Any]) -> str:
    """Render validated `ReconPlan` v2 + grounded mappings for human review & constrained trace drafting."""
    plan = pre.get("recon_plan") or {}
    runner_map = pre.get("runner_mapping") or {}
    behaviors = pre.get("behaviors") or []
    gaps = pre.get("gaps") or []
    if not plan and not behaviors and not gaps:
        return ""
    lines = [
        "## Verified ReconPlan v2 (Statically Validated — Pending Human/CI Execution Approval)",
        "",
        f"- `build_tool`: `{plan.get('build_tool', '-')}` | `target_modules`: `{plan.get('target_modules', [])}` "
        f"| `command_status`: `{plan.get('command_status', 'structurally_valid')}`",
    ]
    for k in ("build", "build_cwd", "test_command", "test_cwd", "source", "interpreter"):
        if k in runner_map:
            lines.append(f"- `runner.{k}` [LOCKED, PENDING APPROVAL]: `{runner_map[k]}`")
    excl = plan.get("excluded_test_paths") or []
    if excl:
        lines.append("")
        lines.append("### Excluded Test Paths (Requires Human Review)")
        for item in excl:
            lines.append(f"- `{item.get('path')}` — {item.get('reason')}")
    if plan.get("out_of_target_scope_tests"):
        lines.append(f"- Out-of-target-scope tests in repo: `{plan['out_of_target_scope_tests']}` file(s)")
    if behaviors:
        lines.append("")
        lines.append("### Grounded `behavior -> evidence.tests` (Locked Class/File Selectors)")
        for beh in behaviors:
            tests = (beh.get("evidence") or {}).get("tests") or []
            lines.append(f"- `{beh['id']}` ({beh['title']}) reqs={beh.get('requirements', [])} -> tests=`{tests}`")
    if gaps:
        lines.append("")
        lines.append("### Identified Test Gaps")
        for g in gaps:
            lines.append(f"- [GAP] ({g.get('module', '-')}) {g.get('title', '')}")
    return "\n".join(lines) + "\n"
