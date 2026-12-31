"""Stateless sharded ADOPT & Pre-Analysis Small-Agent pipeline.

Architecture ("Python 5ms Head -> Read-Only Small Agents -> Python 5ms Grounding"):
1. Head (deterministic Python): fast scan of build/CI scripts, doc headings, and
   exact test class/method whitelist (no fragile AST/route guessing).
2. Small Agent 1 (Repo Recon Agent, 1 call/repo, read-only): reads build scripts &
   `.github/workflows` snippets to emit structured `ReconPlan` (`build_command`,
   `test_command`, `source_artifact`, `modules`, `protocols`).
3. Small Agent 2 (Module Test-Mapper Agents, parallel per module, read-only): maps
   module behaviors strictly to selectors from the closed test whitelist (or `GAP`).
4. Tail (deterministic Python): grounds every path/wrapper/test selector against real
   files on disk, assigns stable `BEH-*` IDs, caches `pre-analysis.json` in
   `$FACTORY_STATE_DIR` so retries never re-run pre-analysis, and renders a verified
   brief for the final Contract Agent.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from typing import Any, Callable, Sequence

from factory.drivers.base import AgentDriver, AgentTask, ToolPolicy, read_result_output

_MARKDOWN_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_JAVA_PKG_RE = re.compile(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;", re.M)
_JAVA_CLASS_RE = re.compile(r"^(\s*)(?:public\s+|final\s+|abstract\s+)*class\s+([A-Za-z_][A-Za-z0-9_]*)\b", re.M)
_JAVA_METHOD_RE = re.compile(r"^(\s*)(?:public\s+|protected\s+)?(?:static\s+)?void\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_JAVA_TEST_BLOCK_RE = re.compile(
    r"@(?:Test|ParameterizedTest|RepeatedTest)\b[\s\S]{0,240}?\bvoid\s+([A-Za-z_][A-Za-z0-9_]*)\s*\("
)
_TAG_LINE_RE = re.compile(r'^\s*@Tag\s*\(\s*"[^"]+"\s*\)\s*$')
_TAG_IMPORT = "import org.junit.jupiter.api.Tag;"
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.I)
_SKIP_DIRS = frozenset({".git", ".gradle", "build", "target", "node_modules", ".factory", "frozen", "__pycache__"})
_BUILD_FILENAMES = (
    "settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts",
    "gradle.properties", "pom.xml", "package.json", "Makefile",
)
_MODULE_MARKERS = ("build.gradle", "build.gradle.kts", "pom.xml", "package.json", "pyproject.toml")
_SETTINGS_PROJECT_DIR_RE = re.compile(
    r"""project\s*\(\s*['"](:?[^'"$]+)['"]\s*\)\s*\.\s*projectDir\s*=\s*"""
    r"""(?:new\s+File\s*\(\s*(?:(?:settingsDir|rootDir|rootProject\.projectDir)\s*,\s*)?|file\s*\(\s*)"""
    r"""['"](?:\$(?:rootDir|settingsDir)/|\$\{(?:rootDir|settingsDir)\}/|\./)?([^'"$]+)['"]"""
)
_GRADLE_EXECUTABLES = frozenset({"gradlew", "gradle", "gradlew.bat", "gradle.bat"})


@dataclass(frozen=True)
class AdoptModule:
    name: str
    root: str
    test_files: tuple[str, ...] = ()
    doc_headings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "root": self.root,
            "test_files": list(self.test_files),
            "doc_headings": list(self.doc_headings),
        }


@dataclass(frozen=True)
class AdoptInventory:
    repo_root: str
    modules: tuple[AdoptModule, ...]
    doc_headings: dict[str, tuple[str, ...]] = field(default_factory=dict)
    test_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "modules": [m.to_dict() for m in self.modules],
            "doc_headings": {k: list(v) for k, v in self.doc_headings.items()},
            "test_files": list(self.test_files),
        }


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "module": self.module,
            "title": self.title,
            "requirements": list(self.requirements),
            "tests": list(self.tests),
            "tag": self.tag,
            "is_gap": self.is_gap,
        }


def extract_json_payload(text: str) -> Any:
    """Extract JSON array/object from fenced markdown or raw LLM stdout."""
    stripped = (text or "").strip()
    if not stripped:
        raise ValueError("empty agent output")
    for match in _FENCED_JSON_RE.finditer(stripped):
        candidate = match.group(1).strip()
        if candidate:
            return json.loads(candidate)
    # Fallback: locate outermost JSON object or array
    starts = [i for i in (stripped.find("{"), stripped.find("[")) if i != -1]
    if starts:
        first = min(starts)
        end_ch = "}" if stripped[first] == "{" else "]"
        last = stripped.rfind(end_ch)
        if last >= first:
            return json.loads(stripped[first : last + 1])
    return json.loads(stripped)


def _is_safe_existing_dir(repo: Path, rel: str) -> str | None:
    cleaned = str(rel or ".").strip().replace("\\", "/")
    if cleaned in ("", "."):
        return "."
    if cleaned.startswith("/") or ".." in PurePosixPath(cleaned).parts:
        return None
    norm = PurePosixPath(cleaned).as_posix().rstrip("/")
    return norm if (repo / norm).is_dir() else None


def _infer_source_module_rel(repo: Path, source: str | None) -> str:
    """Resolve `source` (whether module root, `.../src/main/java`, or a file) to module root relative to `repo`."""
    if not source or str(source).strip() in ("", "."):
        return "."
    repo_res = repo.resolve()
    raw_p = Path(str(source).strip())
    target = raw_p.resolve() if raw_p.is_absolute() else (repo_res / raw_p).resolve()
    try:
        target.relative_to(repo_res)
    except ValueError:
        return "."

    cur = target if (target.exists() and target.is_dir()) else target.parent
    while not cur.exists() and cur != repo_res and cur.parent != cur:
        cur = cur.parent
    if cur == repo_res:
        return "."

    src_parent: Path | None = None
    d = cur
    while True:
        if d != repo_res and d.name in ("src", "target", "build", "dist", "out") and d.parent != d:
            if src_parent is None:
                src_parent = d.parent
        else:
            if any((d / m).is_file() for m in _MODULE_MARKERS):
                if d == repo_res and src_parent is not None and src_parent != repo_res:
                    return src_parent.relative_to(repo_res).as_posix()
                return "." if d == repo_res else d.relative_to(repo_res).as_posix()
            if d != repo_res and ((d / "src" / "main").is_dir() or (d / "src" / "test").is_dir()):
                return d.relative_to(repo_res).as_posix()
        if d == repo_res or d.parent == d:
            break
        d = d.parent

    if src_parent is not None and src_parent != repo_res:
        return src_parent.relative_to(repo_res).as_posix()
    if target.exists() and target.is_dir():
        rel = target.relative_to(repo_res).as_posix()
        return rel or "."
    return "."


def _discover_modules(repo: Path) -> list[tuple[str, str]]:
    modules: list[tuple[str, str]] = []
    proj_to_dir: dict[str, str] = {}
    included_projs: list[str] = []
    for sf_name in ("settings.gradle", "settings.gradle.kts"):
        sf = repo / sf_name
        if not sf.is_file():
            continue
        text = sf.read_text(encoding="utf-8", errors="replace")
        for pm in _SETTINGS_PROJECT_DIR_RE.finditer(text):
            proj_key = pm.group(1).strip().lstrip(":")
            rel_dir = _is_safe_existing_dir(repo, pm.group(2))
            if proj_key and rel_dir and rel_dir != ".":
                proj_to_dir[proj_key] = rel_dir
        for match in re.finditer(r"include\s*\(?([^\n\)]+)\)?", text):
            for tok in re.findall(r"""['"]([^'"]+)['"]""", match.group(1)):
                clean_tok = tok.strip().lstrip(":")
                if clean_tok:
                    included_projs.append(clean_tok)
    for proj_key, rel_dir in proj_to_dir.items():
        modules.append((proj_key.replace(":", "-"), rel_dir))
    for clean_tok in included_projs:
        if clean_tok in proj_to_dir:
            continue
        sub = clean_tok.replace(":", "/")
        if sub and (repo / sub).is_dir():
            modules.append((sub.replace("/", "-"), sub))
    if not modules:
        for dirpath, dirnames, filenames in os.walk(repo, followlinks=False):
            dp = Path(dirpath)
            rel_dp = "." if dp == repo else dp.relative_to(repo).as_posix()
            depth = 0 if rel_dp == "." else len(rel_dp.split("/"))
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in _SKIP_DIRS and not d.startswith(".") and d not in ("src", "specs", "changes", "corpus", "ledger", "tests")
                or (d == "src" and depth == 0)
            )
            if rel_dp != "." and not rel_dp.endswith("/src") and rel_dp != "src":
                if any(f in filenames for f in ("build.gradle", "build.gradle.kts", "pom.xml", "package.json")):
                    modules.append((dp.name, rel_dp))
                    dirnames[:] = []
                    continue
            if depth >= 3:
                dirnames[:] = []
    if not modules:
        modules.append((repo.name or "root", "."))
    seen: set[str] = set()
    return [(n, r) for n, r in modules if not (r in seen or seen.add(r))]  # type: ignore[func-returns-value]


def _index_doc_headings(base: Path, *, max_per_file: int = 25) -> dict[str, tuple[str, ...]]:
    headings: dict[str, tuple[str, ...]] = {}
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and d != "tests")
        for fname in sorted(filenames):
            if not fname.lower().endswith(".md"):
                continue
            fpath = Path(dirpath) / fname
            try:
                lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            found = [f"{m.group(1)} {m.group(2).strip()}" for ln in lines if (m := _MARKDOWN_HEADING_RE.match(ln))][:max_per_file]
            if found:
                headings[fpath.relative_to(base).as_posix()] = tuple(found)
    return headings


def _scan_test_whitelist(base: Path) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """5ms deterministic test file + class + method whitelist & compact SUT hints."""
    files: list[str] = []
    meta: dict[str, dict[str, Any]] = {}
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(base).as_posix()
            parts = rel.split("/")
            if "test" not in parts and "tests" not in parts:
                continue
            is_test = fname.endswith(("Test.java", "Tests.java", "IT.java", ".test.ts", ".spec.ts", ".test.js", ".spec.js")) or (
                fname.startswith("test_") and fname.endswith(".py")
            )
            if not is_test:
                continue
            files.append(rel)
            try:
                raw = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                raw = ""
            if fname.endswith(".java"):
                pkg_m = _JAVA_PKG_RE.search(raw)
                cls_m = _JAVA_CLASS_RE.search(raw)
                cls_simple = cls_m.group(2) if cls_m else Path(fname).stem
                fqcn = f"{pkg_m.group(1)}.{cls_simple}" if pkg_m else cls_simple
                methods = list(dict.fromkeys(m.group(1) for m in _JAVA_TEST_BLOCK_RE.finditer(raw)))
                # Extract compact SUT clues (@Autowired, @InjectMocks, @WebMvcTest, @DisplayName)
                clues = re.findall(
                    r"@(?:WebMvcTest|SpringBootTest|InjectMocks|Autowired|MockBean|DisplayName)\b[^\n;]{0,80}",
                    raw,
                )[:6]
                smoke_only = methods == ["contextLoads"]
                meta[rel] = {
                    "class": fqcn,
                    "simple_class": cls_simple,
                    "methods": methods,
                    "clues": [c.strip() for c in clues],
                    "smoke_only": smoke_only,
                }
            elif fname.endswith(".py"):
                methods = re.findall(r"^\s*def\s+(test_[A-Za-z0-9_]+)\s*\(", raw, flags=re.M)
                meta[rel] = {"class": rel, "simple_class": Path(fname).stem, "methods": methods, "clues": [], "smoke_only": False}
            else:
                meta[rel] = {"class": rel, "simple_class": Path(fname).stem, "methods": [], "clues": [], "smoke_only": False}
    files.sort()
    return files, meta


def build_adopt_inventory(repo_root: str | Path) -> AdoptInventory:
    repo = Path(repo_root).resolve()
    all_tests, _ = _scan_test_whitelist(repo)
    all_headings = _index_doc_headings(repo)
    modules: list[AdoptModule] = []
    for mod_name, mod_rel in _discover_modules(repo):
        if mod_rel == ".":
            mod_tests = tuple(all_tests)
            mod_heads = tuple(h for hs in all_headings.values() for h in hs)
        else:
            prefix = mod_rel.rstrip("/") + "/"
            mod_tests = tuple(t for t in all_tests if t.startswith(prefix))
            mod_heads = tuple(h for p, hs in all_headings.items() if p.startswith(prefix) for h in hs)
        modules.append(AdoptModule(mod_name, mod_rel, mod_tests, mod_heads[:40]))
    return AdoptInventory(str(repo), tuple(modules), all_headings, tuple(all_tests))


def _java_fqcn_from_path(rel_path: str) -> str:
    p = rel_path.replace("\\", "/")
    if "src/test/java/" in p:
        p = p.split("src/test/java/", 1)[1]
    return p.removesuffix(".java").replace("/", ".")


def build_module_extraction_prompt(
    module: AdoptModule,
    *,
    test_meta: dict[str, dict[str, Any]] | None = None,
    main_files: Sequence[str] = (),
    max_chars: int = 8000,
) -> str:
    lines = [
        f"# Module Test-Mapper Sub-Agent (`{module.name}`, root=`{module.root}`)",
        "",
        "Analyze ONLY this module. Output ONLY a JSON array (no prose):",
        '`[{"title": "...", "requirements": ["FR-001"], "tests": ["com.acme.FooTest#method"]}]`',
        "Rules:",
        "1. Select `tests` ONLY from the closed whitelist below (`Class` or `Class#method`). Never invent names.",
        "2. Do NOT map `[smoke-only]` tests (e.g. empty `contextLoads`) to business behaviors.",
        "3. If a documented/implemented behavior has no real test in the whitelist, output `\"tests\": []` (GAP).",
    ]
    if main_files:
        lines.extend(["", "## Main source classes in this module"])
        for mf in list(main_files)[:40]:
            lines.append(f"- `{mf}`")
    lines.extend(["", "## Closed Test Whitelist"])
    for tf in module.test_files:
        info = (test_meta or {}).get(tf)
        if info:
            cls_name = info["class"]
            smoke = " [smoke-only]" if info.get("smoke_only") else ""
            methods = ", ".join(info.get("methods") or []) or "(class-level)"
            clues = f" | clues: {'; '.join(info['clues'])}" if info.get("clues") else ""
            lines.append(f"- `{cls_name}` (`{tf}`){smoke}: methods=[{methods}]{clues}")
        else:
            lines.append(f"- `{_java_fqcn_from_path(tf) if tf.endswith('.java') else tf}` (`{tf}`)")
    if module.doc_headings:
        lines.extend(["", "## Doc headings"])
        for h in module.doc_headings[:25]:
            lines.append(f"- {h}")
    return ("\n".join(lines) + "\n")[:max_chars]


def extract_module_behaviors(
    module: AdoptModule,
    *,
    extractor: Callable[[str], str] | None = None,
    test_meta: dict[str, dict[str, Any]] | None = None,
    main_files: Sequence[str] = (),
    max_chars: int = 8000,
) -> list[BehaviorCandidate]:
    if extractor is None:
        return [
            BehaviorCandidate(
                module=module.name,
                title=f"{Path(tf).stem} behaviors",
                tests=(_java_fqcn_from_path(tf) if tf.endswith(".java") else tf,),
            )
            for tf in module.test_files
        ]
    prompt = build_module_extraction_prompt(module, test_meta=test_meta, main_files=main_files, max_chars=max_chars)
    parsed = extract_json_payload(extractor(prompt))
    if not isinstance(parsed, list):
        raise ValueError(f"module {module.name}: extractor must return a JSON list")
    out: list[BehaviorCandidate] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        reqs = tuple(str(r).strip() for r in (item.get("requirements") or []) if str(r).strip())
        tests = tuple(str(t).strip() for t in (item.get("tests") or []) if str(t).strip())
        out.append(BehaviorCandidate(module.name, title, reqs, tests, is_gap=(len(tests) == 0)))
    return out


def ground_candidates_against_whitelist(
    candidates: Sequence[BehaviorCandidate],
    test_meta: dict[str, dict[str, Any]],
) -> tuple[list[BehaviorCandidate], list[str]]:
    """Mechanically strip hallucinated or `[smoke-only]` test selectors against the scanned whitelist."""
    allowed_classes: set[str] = set()
    allowed_methods: set[str] = set()
    smoke_selectors: set[str] = set()
    for rel, info in test_meta.items():
        fqcn = str(info.get("class") or "")
        simple = str(info.get("simple_class") or "")
        for cname in (fqcn, simple, rel):
            if not cname:
                continue
            if info.get("smoke_only"):
                smoke_selectors.add(cname)
            else:
                allowed_classes.add(cname)
            for m in info.get("methods") or ():
                sep = "::" if cname.endswith(".py") else "#"
                sel = f"{cname}{sep}{m}"
                if info.get("smoke_only") or m == "contextLoads":
                    smoke_selectors.add(sel)
                else:
                    allowed_methods.add(sel)

    grounded: list[BehaviorCandidate] = []
    warnings: list[str] = []
    for cand in candidates:
        if cand.is_gap or not cand.tests:
            grounded.append(cand)
            continue
        valid_tests: list[str] = []
        for sel in cand.tests:
            if sel in smoke_selectors:
                warnings.append(f"{cand.module}: rejected smoke-only selector {sel!r} on {cand.title!r}")
            elif sel in allowed_classes or sel in allowed_methods:
                valid_tests.append(sel)
            else:
                warnings.append(f"{cand.module}: rejected ungrounded/hallucinated selector {sel!r} on {cand.title!r}")
        if valid_tests:
            grounded.append(BehaviorCandidate(cand.module, cand.title, cand.requirements, tuple(valid_tests), cand.tag, False))
        else:
            grounded.append(BehaviorCandidate(cand.module, cand.title, cand.requirements, (), None, True))
    return grounded, warnings


def _collect_build_and_ci_snippets(repo: Path, source: str | None, *, max_total_chars: int = 7000) -> str:
    """Collect bounded build scripts, wrappers, and `.github/workflows` CI commands in <5ms."""
    wrappers = [w for w in ("gradlew", "gradlew.bat", "mvnw", "mvnw.cmd") if (repo / w).is_file()]
    candidate_files: list[Path] = []
    for name in _BUILD_FILENAMES:
        if (repo / name).is_file():
            candidate_files.append(repo / name)
    if source:
        mod_rel = _infer_source_module_rel(repo, source)
        cur = (repo / mod_rel).resolve() if mod_rel != "." else repo
        while cur != repo and cur.parent != cur:
            for name in _BUILD_FILENAMES:
                if (cur / name).is_file() and (cur / name) not in candidate_files:
                    candidate_files.append(cur / name)
            cur = cur.parent
    wf_dir = repo / ".github" / "workflows"
    if wf_dir.is_dir():
        candidate_files.extend(sorted(wf_dir.glob("*.y*ml"))[:4])

    chunks = [f"Detected root wrappers: {wrappers or '(none)'}"]
    budget = max_total_chars
    for fpath in candidate_files:
        if budget <= 200:
            break
        try:
            rel = fpath.relative_to(repo).as_posix()
            snippet = fpath.read_text(encoding="utf-8", errors="replace")[: min(1600, budget)]
        except (OSError, ValueError):
            continue
        block = f"\n--- {rel} ---\n{snippet.strip()}\n"
        chunks.append(block)
        budget -= len(block)
    return "\n".join(chunks)


def _verify_gradle_command_dry_run(
    cwd: Path,
    cmd: list[str],
    *,
    timeout_s: float = 30.0,
) -> tuple[str, str]:
    """Run `<gradle> <tasks> --dry-run` to distinguish verified, invalid, and unverified commands.

    Returns `(status, reason)` where `status` is `'verified' | 'invalid' | 'unverified'`.
    """
    exe_name = Path(cmd[0]).name.lower()
    if exe_name not in _GRADLE_EXECUTABLES:
        return "unverified", f"non-Gradle executable {cmd[0]!r} (wrapper existence checked only)"
    task_args = [arg for arg in cmd[1:] if arg != "--dry-run"]
    if not task_args:
        return "unverified", "no Gradle task specified"

    exe_token = cmd[0]
    if exe_token.startswith("./"):
        script_path = cwd / exe_token[2:]
        if not os.access(script_path, os.X_OK):
            if script_path.suffix.lower() == ".bat":
                return "unverified", f"{exe_token} is not executable on this host"
            argv = ["sh", str(script_path), *task_args, "--dry-run", "--no-daemon", "--console=plain"]
        else:
            argv = [str(script_path), *task_args, "--dry-run", "--no-daemon", "--console=plain"]
    else:
        argv = [exe_token, *task_args, "--dry-run", "--no-daemon", "--console=plain"]

    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "unverified", f"Gradle --dry-run timed out after {timeout_s:.0f}s"
    except OSError as exc:
        return "unverified", f"cannot execute {exe_token}: {exc}"

    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    if proc.returncode == 0:
        if "SKIPPED" in combined or "BUILD SUCCESSFUL" in combined:
            return "verified", ""
        return "unverified", "wrapper exited 0 without Gradle `--dry-run` task output"

    env_markers = (
        "JAVA_HOME",
        "Unable to locate a Java Runtime",
        "java: not found",
        "java: command not found",
        "gradle-wrapper.jar",
        "Permission denied",
        "UnknownHostException",
        "ConnectException",
    )
    tail_lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    tail = "; ".join(tail_lines[-4:])[:240] if tail_lines else f"exit code {proc.returncode}"
    if any(m.lower() in combined.lower() for m in env_markers):
        return "unverified", f"Gradle --dry-run unavailable in current environment ({tail})"
    return "invalid", tail


def validate_recon_plan(
    repo_root: str | Path,
    raw_plan: Any,
    *,
    verify_gradle: bool = True,
    dry_run_timeout_s: float = 30.0,
) -> tuple[dict[str, Any], list[str]]:
    """Mechanically verify directories, `./wrapper` executables, and Gradle `--dry-run` tasks in `ReconPlan`."""
    repo = Path(repo_root).resolve()
    if not isinstance(raw_plan, dict):
        return {}, ["recon output must be a JSON object"]
    warnings: list[str] = []
    out: dict[str, Any] = {}
    verified_commands: dict[str, bool] = {}
    unverified_reasons: dict[str, str] = {}

    for dir_key in ("root", "build_cwd", "test_cwd"):
        if dir_key in raw_plan and raw_plan[dir_key] is not None:
            valid_dir = _is_safe_existing_dir(repo, str(raw_plan[dir_key]))
            if valid_dir is not None:
                out[dir_key] = valid_dir
            else:
                warnings.append(f"recon {dir_key}={raw_plan[dir_key]!r} does not exist; dropped")

    for cmd_key, cwd_key in (("build_command", "build_cwd"), ("test_command", "test_cwd")):
        val = raw_plan.get(cmd_key)
        if isinstance(val, list) and val and all(isinstance(x, str) and x.strip() for x in val):
            cmd = [x.strip() for x in val]
            cwd_rel = out.get(cwd_key) or out.get("root") or "."
            exe = cmd[0]
            if exe.startswith("./") and not (repo / cwd_rel / exe[2:]).is_file():
                warnings.append(f"recon {cmd_key} wrapper {exe!r} missing in {cwd_rel!r}; dropped")
                continue
            if verify_gradle and Path(exe).name.lower() in _GRADLE_EXECUTABLES:
                status, reason = _verify_gradle_command_dry_run(
                    repo / cwd_rel, cmd, timeout_s=dry_run_timeout_s,
                )
                if status == "invalid":
                    warnings.append(f"recon {cmd_key} {cmd!r} failed Gradle --dry-run ({reason}); dropped")
                    continue
                if status == "verified":
                    out[cmd_key] = cmd
                    verified_commands[cmd_key] = True
                else:
                    out[cmd_key] = cmd
                    verified_commands[cmd_key] = False
                    unverified_reasons[cmd_key] = reason
            else:
                out[cmd_key] = cmd
                verified_commands[cmd_key] = False
                unverified_reasons[cmd_key] = (
                    "Gradle --dry-run verification disabled"
                    if Path(exe).name.lower() in _GRADLE_EXECUTABLES
                    else f"non-Gradle command ({exe}); task graph not pre-verified via Gradle"
                )

    if verified_commands:
        out["verified_commands"] = verified_commands
    if unverified_reasons:
        out["unverified_reasons"] = unverified_reasons

    if isinstance(raw_plan.get("build_tool"), str) and raw_plan["build_tool"].strip():
        out["build_tool"] = raw_plan["build_tool"].strip().lower()
    if isinstance(raw_plan.get("source_artifact"), str) and raw_plan["source_artifact"].strip():
        sa = raw_plan["source_artifact"].strip().replace("\\", "/")
        if not sa.startswith("/") and ".." not in PurePosixPath(sa).parts:
            out["source_artifact"] = sa
    if isinstance(raw_plan.get("interpreter"), list) and all(isinstance(x, str) and x.strip() for x in raw_plan["interpreter"]):
        out["interpreter"] = [x.strip() for x in raw_plan["interpreter"]]
    if isinstance(raw_plan.get("protocols"), list):
        out["protocols"] = [
            str(p).strip().lower() for p in raw_plan["protocols"]
            if str(p).strip().lower() in ("cli", "http", "kafka", "tcp")
        ]
    if isinstance(raw_plan.get("modules"), list):
        valid_mods: list[dict[str, str]] = []
        for m in raw_plan["modules"]:
            if isinstance(m, dict) and m.get("root"):
                vdir = _is_safe_existing_dir(repo, str(m["root"]))
                if vdir is not None:
                    valid_mods.append({"name": str(m.get("name") or vdir.replace("/", "-")), "root": vdir})
                else:
                    warnings.append(f"recon module root {m.get('root')!r} does not exist; dropped")
        if valid_mods:
            out["modules"] = valid_mods
    return out, warnings


def _readonly_tool_policy(masked_paths: Sequence[str] = ()) -> ToolPolicy:
    return ToolPolicy(
        allow_write=False,
        allow_shell=False,
        excluded_tools=("write", "edit", "bash", "shell"),
        read_only_paths=(".",),
        masked_paths=tuple(masked_paths),
    )


def run_adopt_pre_analysis(
    repo_root: str | Path,
    driver: AgentDriver,
    *,
    source: str | None = None,
    cache_path: Path | None = None,
    transcript_dir: Path | None = None,
    timeout_s: int = 300,
    max_workers: int = 3,
    masked_paths: Sequence[str] = (),
    env_allowlist: tuple[str, ...] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run (or load cached) read-only Recon + parallel Module Test-Mapper small agents."""
    if cache_path is not None and cache_path.is_file():
        return json.loads(cache_path.read_text(encoding="utf-8"))

    repo = Path(repo_root).resolve()
    all_tests, test_meta = _scan_test_whitelist(repo)
    all_headings = _index_doc_headings(repo)
    snippets = _collect_build_and_ci_snippets(repo, source)
    ro_policy = _readonly_tool_policy(masked_paths)

    # 1. Repo Recon Small Agent (1 call per repo)
    recon_prompt = (
        "# Repo Recon Sub-Agent (Read-Only)\n\n"
        f"Target source: `{source or '.'}`\n"
        "Inspect the build/CI snippets below and output ONLY a JSON object:\n"
        '`{"build_tool": "gradle|maven|node|python", "root": ".", "build_cwd": ".", '
        '"build_command": [...], "source_artifact": "...", "interpreter": [...], '
        '"test_cwd": ".", "test_command": [...], "protocols": ["http", ...], '
        '"modules": [{"name": "...", "root": "..."}]}`\n\n'
        f"{snippets}\n"
    )
    t_recon = (transcript_dir / "recon-build.log") if transcript_dir else (repo / ".factory-recon.log")
    task_kwargs: dict[str, Any] = {
        "role": "recon",
        "workdir": repo,
        "prompt": recon_prompt,
        "timeout_s": min(timeout_s, 300),
        "tool_policy": ro_policy,
        "transcript_path": t_recon,
        "on_progress": on_progress,
    }
    if env_allowlist is not None:
        task_kwargs["env_allowlist"] = env_allowlist

    warnings: list[str] = []
    recon_plan: dict[str, Any] = {}
    res_recon = driver.run(AgentTask(**task_kwargs))
    if res_recon.exit_code == 0:
        try:
            raw_obj = extract_json_payload(read_result_output(res_recon))
            recon_plan, w_recon = validate_recon_plan(repo, raw_obj)
            warnings.extend(w_recon)
        except (ValueError, json.JSONDecodeError) as exc:
            warnings.append(f"recon JSON parse failed: {exc}")
    else:
        warnings.append(f"recon agent exited {res_recon.exit_code}")

    # Scope modules to target source (resolving `.../src/main/java` to its enclosing module root)
    resolved_source_mod = _infer_source_module_rel(repo, source)
    target_rel = str(recon_plan.get("root") or "").strip()
    raw_mods = (
        [(m["name"], m["root"]) for m in recon_plan["modules"]]
        if recon_plan.get("modules")
        else _discover_modules(repo)
    )
    if resolved_source_mod and resolved_source_mod != ".":
        scoped = [
            (n, r) for n, r in raw_mods
            if r != "." and (
                resolved_source_mod == r
                or resolved_source_mod.startswith(r + "/")
                or r.startswith(resolved_source_mod + "/")
            )
        ]
        if scoped:
            raw_mods = scoped
        else:
            raw_mods = [(Path(resolved_source_mod).name, resolved_source_mod)]
    elif source and source != "." and target_rel and target_rel != ".":
        raw_mods = [(target_rel.replace("/", "-"), target_rel)]

    # Build AdoptModules with main source file lists for semantic context
    modules_with_main: list[tuple[AdoptModule, list[str]]] = []
    for mod_name, mod_rel in raw_mods:
        prefix = "" if mod_rel == "." else mod_rel.rstrip("/") + "/"
        mod_tests = tuple(t for t in all_tests if not prefix or t.startswith(prefix))
        if not mod_tests:
            continue
        mod_heads = tuple(
            h for p, hs in all_headings.items() if (not prefix or p.startswith(prefix)) for h in hs
        )[:30]
        mod_dir = repo if mod_rel == "." else (repo / mod_rel)
        main_files: list[str] = []
        src_main = mod_dir / "src" / "main"
        scan_src = src_main if src_main.is_dir() else mod_dir
        for dp, dns, fns in os.walk(scan_src, followlinks=False):
            dns[:] = sorted(d for d in dns if d not in _SKIP_DIRS and d not in ("test", "tests"))
            for fn in sorted(fns):
                if fn.endswith((".java", ".kt", ".py", ".ts", ".js")) and not fn.startswith("test_"):
                    main_files.append((Path(dp) / fn).relative_to(repo).as_posix())
                    if len(main_files) >= 40:
                        break
            if len(main_files) >= 40:
                break
        modules_with_main.append((AdoptModule(mod_name, mod_rel, mod_tests, mod_heads), main_files))

    # 2. Parallel Module Test-Mapper Small Agents
    def _map_one(idx_and_item: tuple[int, tuple[AdoptModule, list[str]]]) -> list[BehaviorCandidate]:
        idx, (mod, mfiles) = idx_and_item
        t_mod = (transcript_dir / f"recon-mapper-{idx}-{mod.name}.log") if transcript_dir else None

        def _call_driver(p: str) -> str:
            kw = dict(task_kwargs, prompt=p, transcript_path=t_mod)
            r = driver.run(AgentTask(**kw))
            if r.exit_code != 0:
                raise ValueError(f"mapper exited {r.exit_code}")
            return read_result_output(r)

        return extract_module_behaviors(mod, extractor=_call_driver, test_meta=test_meta, main_files=mfiles)

    all_candidates: list[BehaviorCandidate] = []
    if modules_with_main:
        workers = max(1, min(max_workers, len(modules_with_main)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_map_one, (i, item)) for i, item in enumerate(modules_with_main, 1)]
            for fut, (mod, _) in zip(futures, modules_with_main):
                try:
                    all_candidates.extend(fut.result())
                except Exception as exc:  # noqa: BLE001
                    warnings.append(f"mapper for {mod.name} failed ({exc}); using deterministic fallback")
                    all_candidates.extend(extract_module_behaviors(mod, extractor=None))

    grounded, w_ground = ground_candidates_against_whitelist(all_candidates, test_meta)
    warnings.extend(w_ground)
    behaviors, gaps = merge_and_assign_ids(grounded)

    payload: dict[str, Any] = {
        "recon_plan": recon_plan,
        "behaviors": behaviors,
        "gaps": gaps,
        "warnings": warnings,
    }
    if cache_path is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return payload


def format_pre_analysis_brief(pre: dict[str, Any]) -> str:
    """Render grounded pre-analysis JSON into a concise Markdown brief for the final Contract Agent.

    Strictly separates Gradle `--dry-run`-verified commands from unverified candidate commands so
    neither initial discovery nor targeted repair prompts falsely label unverified tasks as verified.
    """
    plan = pre.get("recon_plan") or {}
    behaviors = pre.get("behaviors") or []
    gaps = pre.get("gaps") or []
    if not plan and not behaviors and not gaps:
        return ""

    verified_cmds = plan.get("verified_commands") if isinstance(plan.get("verified_commands"), dict) else {}
    unverified_reasons = plan.get("unverified_reasons") if isinstance(plan.get("unverified_reasons"), dict) else {}
    cmd_keys = ("build_command", "test_command")
    meta_keys = ("build_tool", "root", "build_cwd", "source_artifact", "interpreter", "test_cwd", "protocols")
    verified_present = [k for k in cmd_keys if k in plan and verified_cmds.get(k) is True]
    unverified_present = [k for k in cmd_keys if k in plan and verified_cmds.get(k) is not True]
    meta_present = [k for k in meta_keys if k in plan]

    lines = [
        "## Pre-Analysis Brief (Recon & Grounded Test Whitelist)",
        "",
        "Pre-analysis sub-agents inspected build/CI configs and mapped existing tests against the on-disk whitelist.",
    ]
    if verified_present:
        lines.extend([
            "",
            "### Verified Gradle Commands (`--dry-run` Verified)",
            "Only the command(s) below were executed and verified via Gradle `--dry-run`:",
        ])
        for k in verified_present:
            lines.append(f"- `{k}` [VERIFIED]: `{plan[k]}`")
    if meta_present or unverified_present:
        lines.extend([
            "",
            "### Candidate Build & Runner Settings (Unverified — Cross-Check Before Using)",
            "Do NOT blindly trust unverified candidate commands below; cross-check project paths against `settings.gradle(.kts)` / `discover`:",
        ])
        for k in meta_present:
            lines.append(f"- `{k}`: `{plan[k]}`")
        for k in unverified_present:
            reason = unverified_reasons.get(k) or "not verified by Gradle --dry-run"
            lines.append(f"- `{k}` [UNVERIFIED — {reason}]: `{plan[k]}`")
    if behaviors:
        lines.append("")
        lines.append("### Grounded `behavior -> evidence.tests` Candidates")
        for beh in behaviors:
            tests = (beh.get("evidence") or {}).get("tests") or []
            reqs = beh.get("requirements") or []
            lines.append(f"- `{beh['id']}` ({beh['title']}) reqs={reqs} -> tests=`{tests}`")
    if gaps:
        lines.append("")
        lines.append("### Identified Test Gaps (Do NOT fabricate or map smoke tests)")
        for g in gaps:
            lines.append(f"- [GAP] ({g.get('module', '-')}) {g.get('title', '')}")
    return "\n".join(lines) + "\n"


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
            gaps.append({"module": cand.module, "title": cand.title, "requirements": list(cand.requirements), "status": "GAP"})
            continue
        bid = f"{prefix}-{seq:03d}"
        seq += 1
        behaviors.append({
            "id": bid,
            "title": cand.title,
            "requirements": list(cand.requirements) or ["FR-UNMAPPED"],
            "evidence": {"kind": "test", "tests": list(cand.tests), "tag": bid},
        })
    return behaviors, gaps


def inject_junit_tag(
    file_path: str | Path,
    behavior_id: str,
    *,
    target_method: str | None = None,
) -> bool:
    path = Path(file_path)
    text = path.read_text(encoding="utf-8")
    tag_expr = f'@Tag("{behavior_id}")'
    if tag_expr in text:
        return False
    lines = text.splitlines(keepends=True)
    if not lines:
        return False
    eol = "\r\n" if lines[0].endswith("\r\n") else "\n"
    if not any(ln.strip() == _TAG_IMPORT for ln in lines):
        insert_at = 0
        for idx, ln in enumerate(lines):
            s = ln.strip()
            if s.startswith("import "):
                insert_at = idx + 1
            elif s.startswith("package ") and insert_at == 0:
                insert_at = idx + 1
        lines.insert(insert_at, f"{_TAG_IMPORT}{eol}")

    placed = False
    if target_method:
        for idx, ln in enumerate(lines):
            m = _JAVA_METHOD_RE.match(ln)
            if m and m.group(2) == target_method:
                anno_idx = idx
                while anno_idx > 0 and lines[anno_idx - 1].lstrip().startswith("@"):
                    anno_idx -= 1
                lines.insert(anno_idx, f"{m.group(1)}{tag_expr}{eol}")
                placed = True
                break
    if not placed:
        for idx, ln in enumerate(lines):
            m = _JAVA_CLASS_RE.match(ln)
            if m:
                lines.insert(idx, f"{m.group(1)}{tag_expr}{eol}")
                placed = True
                break
    if not placed:
        return False
    path.write_text("".join(lines), encoding="utf-8")
    return True


def verify_tag_only_diff(repo_root: str | Path, base_ref: str = "HEAD") -> tuple[bool, list[str]]:
    repo = Path(repo_root).resolve()
    proc = subprocess.run(
        ["git", "diff", "-U0", base_ref],
        cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if proc.returncode != 0:
        return False, [f"git diff failed: {proc.stderr.strip()}"]
    errors: list[str] = []
    cur_file = ""
    for line in proc.stdout.splitlines():
        if line.startswith("+++ b/"):
            cur_file = line[6:].strip()
            continue
        if line.startswith(("--- ", "+++ ", "@@", "diff --git ", "index ")) or not cur_file.endswith(".java"):
            continue
        if line.startswith("-"):
            errors.append(f"{cur_file}: disallowed deletion/modification in ADOPT: {line[1:].strip()}")
        elif line.startswith("+"):
            added = line[1:].strip()
            if added and added != _TAG_IMPORT and not _TAG_LINE_RE.match(added):
                errors.append(f"{cur_file}: disallowed addition in ADOPT: {added}")
    return (not errors), errors
