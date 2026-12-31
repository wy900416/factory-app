"""Deterministic test inventory and build-environment discovery.

v2 removes static business-surface inference (HTTP routes, CLI commands, Kafka
topics) and keeps only:
  1. `discover_test_inventory(root, source=None)`: enumerates test classes, test
     methods, class/method-level `@Tag` annotations, and build metadata.
  2. Gradle/Maven build-environment helpers used by `contracts.py` and
     `test_adapter.py`.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import Any

_SKIP_DIRS = frozenset({
    ".git", ".factory", "target", "build", "dist", "out",
    "node_modules", ".gradle", "__pycache__", ".venv", "venv",
    "specs", "changes", "ledger", "corpus",
})

_NON_RUNNABLE_JAR_RE = re.compile(r"(?:-(?:plain|sources|javadoc|tests|test)\.[jw]ar$|^original-)", re.I)
_FAT_JAR_RE = re.compile(r"-(?:all|fat|boot|exec)\.[jw]ar$", re.I)
_GRADLE_BUILD_DIR_RE = re.compile(
    r"""(?:\bbuildDir\s*=\s*(?:file\s*\(\s*)?|\bbuildDirectory\.set\s*\(\s*(?:layout\.projectDirectory\.dir\s*\(\s*|file\s*\(\s*)?)['"]([^'"$]+)['"]"""
)
_EXTRA_GRADLE_IT_TASKS = ("integrationTest", "intTest", "functionalTest")

_JAVA_PACKAGE_RE = re.compile(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;", re.M)
_JAVA_CLASS_RE = re.compile(r"\b(?:public\s+|final\s+|abstract\s+)*class\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_JAVA_TAG_RE = re.compile(r'@Tag\s*\(\s*"([^"]+)"\s*\)')
_JAVA_TEST_ANNOT_RE = re.compile(
    r"@(?:Test|ParameterizedTest|RepeatedTest|TestFactory|TestTemplate)\b"
)
_JAVA_METHOD_SIG_RE = re.compile(
    r"\b(?:public\s+|protected\s+|private\s+)?(?:static\s+)?[A-Za-z0-9_<>,\[\]\s?]+\s+([A-Za-z_][A-Za-z0-9_]*)\s*\("
)


def _strip_java_comments(text: str) -> str:
    """Strip `//` and `/* ... */` comments while preserving string literals and line numbers."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text.startswith('"""', i):
            end = text.find('"""', i + 3)
            if end == -1:
                out.append(text[i:])
                break
            out.append(text[i : end + 3])
            i = end + 3
        elif text[i] in ('"', "'"):
            quote = text[i]
            out.append(quote)
            i += 1
            while i < n:
                ch = text[i]
                out.append(ch)
                i += 1
                if ch == "\\" and i < n:
                    out.append(text[i])
                    i += 1
                elif ch == quote:
                    break
        elif text.startswith("//", i):
            nl = text.find("\n", i + 2)
            if nl == -1:
                break
            out.append("\n")
            i = nl + 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            segment = text[i:] if end == -1 else text[i : end + 2]
            out.append("\n" * segment.count("\n"))
            if end == -1:
                break
            i = end + 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _is_test_path(rel_posix: str, filename: str) -> bool:
    parts = rel_posix.split("/")
    if "test" in parts or "tests" in parts:
        return True
    lower = filename.lower()
    return (
        lower.startswith("test_")
        or lower.endswith(("_test.py", "test.java", "tests.java", "it.java", "test.kt"))
    )


def is_runnable_jar_artifact(path: Path) -> bool:
    """Return True if `path` looks like a runnable JAR/WAR (excluding plain/sources/javadoc/original)."""
    return path.suffix.lower() in (".jar", ".war") and not _NON_RUNNABLE_JAR_RE.search(path.name)


def _jar_sort_key(path: Path) -> tuple[int, int, int, str]:
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return (0 if _FAT_JAR_RE.search(path.name) else 1, -size, len(path.name), path.name)


def detect_gradle_build_dir_name(mod_root: Path) -> str:
    """Detect a static custom Gradle `buildDir` / `buildDirectory` name, defaulting to `'build'`."""
    for script_name in ("build.gradle", "build.gradle.kts"):
        script = mod_root / script_name
        if not script.is_file():
            continue
        try:
            text = script.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = _GRADLE_BUILD_DIR_RE.search(text)
        if not match:
            continue
        raw = match.group(1).strip().replace("\\", "/").rstrip("/")
        if not raw or raw.startswith("/") or "$" in raw or ".." in Path(raw).parts:
            continue
        return raw
    return "build"


def discover_runnable_jars(mod_root: Path, build_dir_name: str = "build") -> list[Path]:
    """Find runnable JAR/WAR artifacts under `<build_dir>/libs` and `target`, ranked deterministically."""
    candidates: list[Path] = []
    seen: set[Path] = set()
    for rel_dir in (Path(build_dir_name) / "libs", Path("target")):
        d = mod_root / rel_dir
        if not d.is_dir():
            continue
        for entry in sorted(d.iterdir()):
            if not entry.is_file() or not is_runnable_jar_artifact(entry):
                continue
            resolved = entry.resolve()
            if resolved not in seen:
                seen.add(resolved)
                candidates.append(resolved)
    candidates.sort(key=_jar_sort_key)
    return candidates


def _rel_posix_safe(path: Path, base: Path) -> str:
    try:
        rel = path.resolve().relative_to(base.resolve()).as_posix()
        return rel or "."
    except ValueError:
        return str(path)


def _walk_up_to_workspace(start: Path, ws: Path) -> list[Path]:
    dirs: list[Path] = []
    cur = start.resolve()
    ws_res = ws.resolve()
    while True:
        dirs.append(cur)
        if cur == ws_res or cur.parent == cur:
            break
        try:
            cur.relative_to(ws_res)
        except ValueError:
            break
        cur = cur.parent
    return dirs


def _find_wrapper_dir(mod_root: Path, ws: Path, names: tuple[str, ...]) -> tuple[Path, str] | None:
    for d in _walk_up_to_workspace(mod_root, ws):
        for name in names:
            cand = d / name
            if cand.is_file():
                return d, name
    return None


def _detect_extra_gradle_test_tasks(build_text: str) -> list[str]:
    found: list[str] = []
    for task_name in _EXTRA_GRADLE_IT_TASKS:
        pat = re.compile(
            rf"""(?:\bregister\s*(?:<[^>]+>)?\s*\(\s*['"]{task_name}['"]|\btask\s+{task_name}\b|\bval\s+{task_name}\b|\b{task_name}\s*\(\s*type\s*:\s*Test\b)"""
        )
        if pat.search(build_text):
            found.append(task_name)
    return found


def _infer_module_root(workspace_root: Path, target_path: Path) -> Path:
    """Walk up from a file/artifact path to the enclosing Gradle/Maven/Python module directory."""
    ws = workspace_root.resolve()
    if target_path.is_dir():
        return target_path.resolve()
    cur = target_path.parent
    while not cur.exists() and cur.parent != cur:
        cur = cur.parent
    cur = cur.resolve()
    while True:
        if any((cur / marker).exists() for marker in ("pom.xml", "build.gradle", "build.gradle.kts", "pyproject.toml", "package.json")):
            return cur
        if cur.name in ("target", "build", "dist", "out") and cur.parent != cur:
            return cur.parent
        if cur == ws or cur.parent == cur:
            break
        try:
            cur.relative_to(ws)
        except ValueError:
            break
        cur = cur.parent
    return target_path.parent.resolve() if target_path.parent.exists() else ws


def discover_build_environment(workspace_root: Path, mod_root: Path) -> dict[str, Any]:
    """Deterministically discover build tool, wrapper, tasks, runnable JARs, and JUnit XML dirs."""
    ws = workspace_root.resolve()
    mod = mod_root.resolve()
    if not mod.is_dir():
        return {}

    rel_mod = _rel_posix_safe(mod, ws)
    build_tool: str | None = None
    if (mod / "build.gradle").is_file() or (mod / "build.gradle.kts").is_file():
        build_tool = "gradle"
    elif (mod / "pom.xml").is_file():
        build_tool = "maven"
    else:
        for d in _walk_up_to_workspace(mod, ws)[1:]:
            if (
                (d / "build.gradle").is_file()
                or (d / "build.gradle.kts").is_file()
                or (d / "settings.gradle").is_file()
                or (d / "settings.gradle.kts").is_file()
            ):
                build_tool = "gradle"
                break
            if (d / "pom.xml").is_file():
                build_tool = "maven"
                break

    if build_tool == "gradle":
        build_dir_name = detect_gradle_build_dir_name(mod)
        mod_script_text = ""
        for fname in ("build.gradle", "build.gradle.kts"):
            fpath = mod / fname
            if fpath.is_file():
                try:
                    mod_script_text += "\n" + fpath.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    pass
        root_script_text = ""
        for fname in ("build.gradle", "build.gradle.kts"):
            fpath = ws / fname
            if fpath.is_file() and fpath != mod / fname:
                try:
                    root_script_text += "\n" + fpath.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    pass
        combined_text = mod_script_text + "\n" + root_script_text
        is_spring_boot = "org.springframework.boot" in combined_text or "bootJar" in combined_text
        base_jar_task = "bootJar" if is_spring_boot else "assemble"

        found_wrap = _find_wrapper_dir(mod, ws, ("gradlew", "gradlew.bat"))
        if found_wrap is not None:
            wrapper_dir, wrap_name = found_wrap
            build_cwd = _rel_posix_safe(wrapper_dir, ws)
            wrapper = f"./{wrap_name}"
            gradle_project_path = (
                ":" + ":".join(mod.relative_to(wrapper_dir).parts)
                if mod != wrapper_dir
                and any(
                    (wrapper_dir / f).is_file()
                    for f in ("settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts")
                )
                else ""
            )
        else:
            build_cwd = rel_mod
            wrapper = "gradle"
            gradle_project_path = ""

        jar_task = f"{gradle_project_path}:{base_jar_task}" if gradle_project_path else base_jar_task
        test_task = f"{gradle_project_path}:test" if gradle_project_path else "test"
        suggested_build_cmd = (
            [wrapper, jar_task, "-x", "test"] if base_jar_task == "assemble" else [wrapper, jar_task]
        )
        extra_test_tasks = [
            f"{gradle_project_path}:{t}" if gradle_project_path else t
            for t in _detect_extra_gradle_test_tasks(mod_script_text)
        ]
        jars = [_rel_posix_safe(p, mod) for p in discover_runnable_jars(mod, build_dir_name)]
        suggested_source = jars[0] if jars else f"{build_dir_name}/libs/*.jar"
        results_base = mod / build_dir_name / "test-results"
        junit_report_dirs = (
            [_rel_posix_safe(sub, mod) for sub in sorted(results_base.iterdir()) if sub.is_dir() and any(sub.rglob("*.xml"))]
            if results_base.is_dir()
            else []
        ) or [f"{build_dir_name}/test-results"]
        info: dict[str, Any] = {
            "build_tool": "gradle",
            "wrapper": wrapper,
            "root": rel_mod,
            "build_cwd": build_cwd,
            "test_cwd": build_cwd,
            "gradle_project_path": gradle_project_path,
            "build_dir": build_dir_name,
            "suggested_build_cmd": suggested_build_cmd,
            "suggested_test_cmd": [wrapper, test_task],
            "artifact_candidates": jars,
            "suggested_source": suggested_source,
            "junit_report_dirs": junit_report_dirs,
        }
        if extra_test_tasks:
            info["extra_test_tasks"] = extra_test_tasks
        return info

    if build_tool == "maven":
        found_wrap = _find_wrapper_dir(mod, ws, ("mvnw", "mvnw.cmd"))
        if found_wrap is not None:
            wrapper_dir, wrap_name = found_wrap
            if wrapper_dir == mod:
                wrapper = f"./{wrap_name}"
                build_cwd = rel_mod
                suggested_build_cmd = [wrapper, "-B", "-DskipTests", "package"]
                suggested_test_cmd = [wrapper, "-B", "test"]
            elif (wrapper_dir / "pom.xml").is_file():
                wrapper = f"./{wrap_name}"
                build_cwd = _rel_posix_safe(wrapper_dir, ws)
                sub_rel = mod.relative_to(wrapper_dir).as_posix()
                suggested_build_cmd = [wrapper, "-B", "-pl", sub_rel, "-am", "-DskipTests", "package"]
                suggested_test_cmd = [wrapper, "-B", "-pl", sub_rel, "test"]
            else:
                wrapper = os.path.relpath(wrapper_dir / wrap_name, mod).replace("\\", "/")
                build_cwd = rel_mod
                suggested_build_cmd = [wrapper, "-B", "-DskipTests", "package"]
                suggested_test_cmd = [wrapper, "-B", "test"]
        else:
            wrapper = "mvn"
            if mod != ws and (ws / "pom.xml").is_file():
                build_cwd = "."
                sub_rel = mod.relative_to(ws).as_posix()
                suggested_build_cmd = ["mvn", "-B", "-pl", sub_rel, "-am", "-DskipTests", "package"]
                suggested_test_cmd = ["mvn", "-B", "-pl", sub_rel, "test"]
            else:
                build_cwd = rel_mod
                suggested_build_cmd = ["mvn", "-B", "-DskipTests", "package"]
                suggested_test_cmd = ["mvn", "-B", "test"]

        jars = [_rel_posix_safe(p, mod) for p in discover_runnable_jars(mod, "build")]
        suggested_source = jars[0] if jars else "target/*.jar"
        junit_report_dirs = [
            d for d in ("target/surefire-reports", "target/failsafe-reports") if (mod / d).is_dir()
        ] or ["target/surefire-reports", "target/failsafe-reports"]
        return {
            "build_tool": "maven",
            "wrapper": wrapper,
            "root": rel_mod,
            "build_cwd": build_cwd,
            "test_cwd": build_cwd,
            "build_dir": "target",
            "suggested_build_cmd": suggested_build_cmd,
            "suggested_test_cmd": suggested_test_cmd,
            "artifact_candidates": jars,
            "suggested_source": suggested_source,
            "junit_report_dirs": junit_report_dirs,
        }

    return {}


def _scan_java_test_file(fpath: Path, rel_path: str) -> dict[str, Any] | None:
    try:
        raw = fpath.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    clean = _strip_java_comments(raw)
    pkg_match = _JAVA_PACKAGE_RE.search(clean)
    pkg = pkg_match.group(1) if pkg_match else ""
    cls_match = _JAVA_CLASS_RE.search(clean)
    if not cls_match:
        return None
    cls_name = cls_match.group(1)
    fqcn = f"{pkg}.{cls_name}" if pkg else cls_name

    # Class-level @Tag annotations appear before the class declaration.
    header = clean[: cls_match.start()]
    class_tags = sorted(set(_JAVA_TAG_RE.findall(header)))

    methods: list[dict[str, Any]] = []
    for tm in _JAVA_TEST_ANNOT_RE.finditer(clean):
        window = clean[tm.start() : tm.start() + 500]
        # Only take the method signature after the annotation block.
        sig_m = _JAVA_METHOD_SIG_RE.search(window[tm.end() - tm.start() :])
        if not sig_m:
            continue
        mname = sig_m.group(1)
        mtags = sorted(set(_JAVA_TAG_RE.findall(window[: tm.end() - tm.start() + sig_m.start()])))
        if not any(m["name"] == mname for m in methods):
            methods.append({"name": mname, "tags": mtags})

    if not methods and not class_tags:
        return None
    return {
        "name": fqcn,
        "simple_name": cls_name,
        "path": rel_path,
        "tags": class_tags,
        "methods": methods,
    }


def _scan_python_test_file(fpath: Path, rel_path: str) -> dict[str, Any] | None:
    try:
        raw = fpath.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(raw, filename=str(fpath))
    except (OSError, SyntaxError):
        return None
    methods: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            methods.append({"name": node.name, "tags": []})
    if not methods:
        return None
    return {
        "name": rel_path,
        "simple_name": fpath.stem,
        "path": rel_path,
        "tags": [],
        "methods": methods,
    }


def discover_test_inventory(root: str | Path, source: str | Path | None = None) -> dict[str, Any]:
    """Enumerate test classes, test methods, `@Tag` annotations, and build metadata."""
    ws = Path(root).expanduser().resolve()
    scan_root = ws
    if source:
        cand = Path(source).expanduser()
        cand = cand.resolve() if cand.is_absolute() else (ws / cand).resolve()
        scan_root = _infer_module_root(ws, cand)

    test_classes: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(scan_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        cur_dir = Path(dirpath)
        for fname in sorted(filenames):
            fpath = cur_dir / fname
            rel = _rel_posix_safe(fpath, ws)
            if not _is_test_path(rel, fname):
                continue
            entry: dict[str, Any] | None = None
            if fname.endswith((".java", ".kt")):
                entry = _scan_java_test_file(fpath, rel)
            elif fname.endswith(".py"):
                entry = _scan_python_test_file(fpath, rel)
            if entry is not None:
                test_classes.append(entry)

    test_classes.sort(key=lambda c: (c["path"], c["name"]))
    build_info = discover_build_environment(ws, scan_root)
    return {
        "root": _rel_posix_safe(scan_root, ws),
        "build": build_info,
        "test_classes": test_classes,
    }
