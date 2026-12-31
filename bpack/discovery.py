"""Deterministic test inventory and build-environment discovery."""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path, PurePosixPath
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
_JAVA_STR_OR_COMMENT_RE = re.compile(r'"""[\s\S]*?"""|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*[\s\S]*?\*/')
_JAVA_PACKAGE_RE = re.compile(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;", re.M)
_JAVA_CLASS_RE = re.compile(r"\b(?:public\s+|final\s+|abstract\s+)*class\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_JAVA_TAG_RE = re.compile(r'@Tag\s*\(\s*"([^"]+)"\s*\)')
_JAVA_TEST_ANNOT_RE = re.compile(r"@(?:Test|ParameterizedTest|RepeatedTest|TestFactory|TestTemplate)\b")
_JAVA_METHOD_SIG_RE = re.compile(
    r"\b(?:public\s+|protected\s+|private\s+)?(?:static\s+)?[A-Za-z0-9_<>,\[\]\s?]+\s+([A-Za-z_][A-Za-z0-9_]*)\s*\("
)


def _strip_java_comments(text: str) -> str:
    return _JAVA_STR_OR_COMMENT_RE.sub(
        lambda m: ("\n" * m.group(0).count("\n")) if m.group(0).startswith(("//", "/*")) else m.group(0),
        text,
    )


def _is_test_path(rel_posix: str, filename: str) -> bool:
    parts = rel_posix.split("/")
    lower = filename.lower()
    return "test" in parts or "tests" in parts or lower.startswith("test_") or lower.endswith(
        ("_test.py", "test.java", "tests.java", "it.java", "test.kt")
    )


def is_runnable_jar_artifact(path: Path) -> bool:
    return path.suffix.lower() in (".jar", ".war") and not _NON_RUNNABLE_JAR_RE.search(path.name)


def detect_gradle_build_dir_name(mod_root: Path) -> str:
    for script_name in ("build.gradle", "build.gradle.kts"):
        script = mod_root / script_name
        if script.is_file():
            try:
                m = _GRADLE_BUILD_DIR_RE.search(script.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if m:
                raw = m.group(1).strip().replace("\\", "/").rstrip("/")
                if raw and not raw.startswith("/") and "$" not in raw and ".." not in Path(raw).parts:
                    return raw
    return "build"


def _jar_sort_key(path: Path) -> tuple[int, int, int, str]:
    size = path.stat().st_size if path.exists() else 0
    return (0 if _FAT_JAR_RE.search(path.name) else 1, -size, len(path.name), path.name)


def discover_runnable_jars(mod_root: Path, build_dir_name: str = "build") -> list[Path]:
    seen: dict[Path, Path] = {}
    for rel_dir in (Path(build_dir_name) / "libs", Path("target")):
        d = mod_root / rel_dir
        if d.is_dir():
            for entry in sorted(d.iterdir()):
                if entry.is_file() and is_runnable_jar_artifact(entry):
                    seen.setdefault(entry.resolve(), entry.resolve())
    return sorted(seen.values(), key=_jar_sort_key)


def _rel_posix_safe(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix() or "."
    except ValueError:
        return str(path)


def _ancestors_up_to(start: Path, ws: Path) -> list[Path]:
    dirs: list[Path] = []
    cur, ws_res = start.resolve(), ws.resolve()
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


def _find_wrapper(mod_root: Path, ws: Path, names: tuple[str, ...]) -> tuple[Path, str] | None:
    for d in _ancestors_up_to(mod_root, ws):
        for name in names:
            if (d / name).is_file():
                return d, name
    return None


_MODULE_BUILD_MARKERS = ("pom.xml", "build.gradle", "build.gradle.kts", "pyproject.toml", "package.json")
_GRADLE_PROJECT_DIR_RE = re.compile(
    r"""project\s*\(\s*['"](:?[^'"$]+)['"]\s*\)\s*\.\s*projectDir\s*=\s*"""
    r"""(?:new\s+File\s*\(\s*(?:(?:settingsDir|rootDir|rootProject\.projectDir)\s*,\s*)?|file\s*\(\s*)"""
    r"""['"](?:\$(?:rootDir|settingsDir)/|\$\{(?:rootDir|settingsDir)\}/|\./)?([^'"$]+)['"]"""
)
_GRADLE_APPLY_FROM_RE = re.compile(
    r"""apply\s*\(?\s*from\s*[:=]\s*(?:['"](?:\$(?:rootDir|settingsDir)/|\$\{(?:rootDir|settingsDir)\}/)?([^'"$]+)['"])"""
)
_GRADLE_INCLUDE_CALL_RE = re.compile(r"""\binclude(?:Flat)?\s*\(([^)]*)\)""", re.S)
_GRADLE_STRING_LIT_RE = re.compile(r"""['"]([^'"$\r\n]+)['"]""")


def _normalize_rel_dir(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/").strip("/")
    if not cleaned or cleaned == ".":
        return ""
    if ".." in PurePosixPath(cleaned).parts:
        return ""
    return PurePosixPath(cleaned).as_posix()


def parse_gradle_settings_projects(wdir: Path) -> tuple[dict[str, str], set[str], set[str], bool]:
    """Parse `settings.gradle(.kts)` under `wdir`.

    Returns `(rel_dir_to_project_path, declared_project_paths, string_literals, has_project_dir_remap)`.
    """
    texts: list[str] = []
    visited: set[Path] = set()
    queue: list[Path] = [wdir / f for f in ("settings.gradle", "settings.gradle.kts") if (wdir / f).is_file()]
    while queue:
        sf = queue.pop(0).resolve()
        if sf in visited or not sf.is_file():
            continue
        visited.add(sf)
        try:
            clean = _strip_java_comments(sf.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        texts.append(clean)
        for m in _GRADLE_APPLY_FROM_RE.finditer(clean):
            rel_inc = _normalize_rel_dir(m.group(1))
            if rel_inc:
                inc_path = (wdir / rel_inc).resolve()
                try:
                    inc_path.relative_to(wdir.resolve())
                except ValueError:
                    continue
                if inc_path.is_file():
                    queue.append(inc_path)

    if not texts:
        return {}, set(), set(), False

    combined = "\n".join(texts)
    has_remap = ".projectDir" in combined
    dir_to_proj: dict[str, str] = {}
    declared: set[str] = set()
    literals: set[str] = set()

    for m in _GRADLE_STRING_LIT_RE.finditer(combined):
        lit = m.group(1).strip()
        if lit:
            literals.add(lit)

    # 1. Explicit `project(':foo').projectDir = file('src/application/foo')`
    for m in _GRADLE_PROJECT_DIR_RE.finditer(combined):
        proj = ":" + m.group(1).strip().lstrip(":")
        rel_dir = _normalize_rel_dir(m.group(2))
        if proj != ":" and rel_dir:
            dir_to_proj[rel_dir] = proj
            declared.add(proj)

    # 2. Parenthesized `include(":a", ":b")` (single or multi-line)
    for m in _GRADLE_INCLUDE_CALL_RE.finditer(combined):
        for tok in _GRADLE_STRING_LIT_RE.findall(m.group(1)):
            clean_tok = tok.strip().lstrip(":")
            if clean_tok and "/" not in clean_tok and "\\" not in clean_tok:
                declared.add(f":{clean_tok}")

    # 3. Unparenthesized Groovy `include ':a', ':b'` (with optional trailing-comma continuation)
    lines = combined.splitlines()
    idx = 0
    while idx < len(lines):
        ln = lines[idx].strip()
        m = re.match(r"^include(Flat)?\b(?!\s*\()(.*)$", ln)
        if m:
            is_flat = bool(m.group(1))
            chunk = m.group(2)
            while chunk.rstrip().endswith(",") and idx + 1 < len(lines):
                idx += 1
                chunk += " " + lines[idx].strip()
            for tok in _GRADLE_STRING_LIT_RE.findall(chunk):
                clean_tok = tok.strip().lstrip(":")
                if clean_tok and "/" not in clean_tok and "\\" not in clean_tok:
                    proj = f":{clean_tok}"
                    declared.add(proj)
                    if is_flat:
                        dir_to_proj.setdefault(clean_tok, proj)
        idx += 1

    # 4. Helper calls pairing a project identifier with an existing relative directory on one line
    #    e.g. `includeModule(':pt-taiwan-reportSubmissionService', 'src/application/pt-taiwan-reportSubmissionService')`
    for ln in lines:
        if "include" not in ln and "module" not in ln.lower() and "project" not in ln.lower():
            continue
        lits = [s.strip() for s in _GRADLE_STRING_LIT_RE.findall(ln) if s.strip()]
        if len(lits) == 2:
            a, b = lits
            if ("/" in b and "/" not in a) or ("/" in a and "/" not in b):
                proj_raw, dir_raw = (a, b) if "/" in b else (b, a)
                rel_dir = _normalize_rel_dir(dir_raw)
                proj_clean = proj_raw.lstrip(":")
                if rel_dir and proj_clean and " " not in proj_clean and (wdir / rel_dir).is_dir():
                    proj = f":{proj_clean}"
                    dir_to_proj.setdefault(rel_dir, proj)
                    declared.add(proj)

    return dir_to_proj, declared, literals, has_remap


def resolve_gradle_project_path(wdir: Path, mod: Path) -> str:
    """Resolve the logical Gradle project path (e.g. `:pt-taiwan-reportSubmissionService`) for `mod`."""
    wdir_res, mod_res = wdir.resolve(), mod.resolve()
    if mod_res == wdir_res:
        return ""
    if not any((wdir_res / f).is_file() for f in ("settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts")):
        return ""
    rel_parts = mod_res.relative_to(wdir_res).parts
    rel_posix = "/".join(rel_parts)
    colon_rel = ":" + ":".join(rel_parts)

    dir_to_proj, declared, literals, has_remap = parse_gradle_settings_projects(wdir_res)
    if rel_posix in dir_to_proj:
        return dir_to_proj[rel_posix]
    if colon_rel in declared:
        return colon_rel
    leaf_proj = f":{mod_res.name}"
    if leaf_proj in declared:
        return leaf_proj
    suffix_matches = sorted(p for p in declared if p.endswith(f":{mod_res.name}"))
    if len(suffix_matches) == 1:
        return suffix_matches[0]
    if has_remap and len(rel_parts) >= 2:
        parent_rel = "/".join(rel_parts[:-1])
        norm_lits = {_normalize_rel_dir(x) for x in literals}
        if parent_rel in norm_lits:
            return leaf_proj
    return colon_rel


def infer_module_root(ws: Path, target_path: Path) -> Path:
    """Resolve a module root directory whether `target_path` points to `<module>`, `<module>/src/main/java`, or a file."""
    ws_res = ws.resolve()
    cur = target_path if (target_path.exists() and target_path.is_dir()) else target_path.parent
    while not cur.exists() and cur.parent != cur:
        cur = cur.parent
    cur_res = cur.resolve()
    if cur_res == ws_res:
        return ws_res

    settings_dirs: set[str] = set()
    for anc in reversed(_ancestors_up_to(cur_res, ws_res)):
        if any((anc / f).is_file() for f in ("settings.gradle", "settings.gradle.kts")):
            d2p, _, _, _ = parse_gradle_settings_projects(anc)
            for rel_dir in d2p:
                cand = (anc / rel_dir).resolve()
                settings_dirs.add(str(cand))
            break

    src_or_build_parent: Path | None = None
    for d in _ancestors_up_to(cur_res, ws_res):
        if d != ws_res and d.name in ("src", "target", "build", "dist", "out") and d.parent != d:
            if src_or_build_parent is None:
                src_or_build_parent = d.parent
            continue
        if str(d) in settings_dirs:
            return d
        if any((d / m).is_file() for m in _MODULE_BUILD_MARKERS):
            if d == ws_res and src_or_build_parent is not None and src_or_build_parent != ws_res:
                return src_or_build_parent
            return d
        if d != ws_res and ((d / "src" / "main").is_dir() or (d / "src" / "test").is_dir()):
            return d

    if src_or_build_parent is not None:
        return src_or_build_parent
    if target_path.exists() and target_path.is_dir():
        return target_path.resolve()
    return target_path.parent.resolve() if target_path.parent.exists() else ws_res


def _infer_module_root(ws: Path, target_path: Path) -> Path:
    return infer_module_root(ws, target_path)


def discover_build_environment(workspace_root: Path, mod_root: Path) -> dict[str, Any]:
    ws, mod = workspace_root.resolve(), mod_root.resolve()
    if not mod.is_dir():
        return {}
    rel_mod = _rel_posix_safe(mod, ws)
    build_tool: str | None = None
    for idx, d in enumerate(_ancestors_up_to(mod, ws)):
        g_files = ("build.gradle", "build.gradle.kts") if idx == 0 else ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")
        if any((d / f).is_file() for f in g_files):
            build_tool = "gradle"
            break
        if (d / "pom.xml").is_file():
            build_tool = "maven"
            break

    if build_tool == "gradle":
        bdir = detect_gradle_build_dir_name(mod)
        mod_txt = "\n".join((mod / f).read_text(encoding="utf-8", errors="replace") for f in ("build.gradle", "build.gradle.kts") if (mod / f).is_file())
        root_txt = "\n".join((ws / f).read_text(encoding="utf-8", errors="replace") for f in ("build.gradle", "build.gradle.kts") if (ws / f).is_file() and (ws / f) != (mod / f))
        base_jar = "bootJar" if ("org.springframework.boot" in (mod_txt + root_txt) or "bootJar" in (mod_txt + root_txt)) else "assemble"
        wrap = _find_wrapper(mod, ws, ("gradlew", "gradlew.bat"))
        if wrap:
            wdir, wname = wrap
            build_cwd, wrapper = _rel_posix_safe(wdir, ws), f"./{wname}"
            gpath = resolve_gradle_project_path(wdir, mod)
        else:
            build_cwd, wrapper, gpath = rel_mod, "gradle", ""
        jtask = f"{gpath}:{base_jar}" if gpath else base_jar
        ttask = f"{gpath}:test" if gpath else "test"
        extra = [
            f"{gpath}:{t}" if gpath else t
            for t in _EXTRA_GRADLE_IT_TASKS
            if re.search(rf"""(?:\bregister\s*(?:<[^>]+>)?\s*\(\s*['"]{t}['"]|\btask\s+{t}\b|\bval\s+{t}\b|\b{t}\s*\(\s*type\s*:\s*Test\b)""", mod_txt)
        ]
        jars = [_rel_posix_safe(p, mod) for p in discover_runnable_jars(mod, bdir)]
        rbase = mod / bdir / "test-results"
        rdirs = ([_rel_posix_safe(s, mod) for s in sorted(rbase.iterdir()) if s.is_dir() and any(s.rglob("*.xml"))] if rbase.is_dir() else []) or [f"{bdir}/test-results"]
        info: dict[str, Any] = {
            "build_tool": "gradle", "wrapper": wrapper, "root": rel_mod,
            "build_cwd": build_cwd, "test_cwd": build_cwd, "gradle_project_path": gpath, "build_dir": bdir,
            "suggested_build_cmd": [wrapper, jtask, "-x", "test"] if base_jar == "assemble" else [wrapper, jtask],
            "suggested_test_cmd": [wrapper, ttask], "artifact_candidates": jars,
            "suggested_source": jars[0] if jars else f"{bdir}/libs/*.jar", "junit_report_dirs": rdirs,
        }
        if extra:
            info["extra_test_tasks"] = extra
        return info

    if build_tool == "maven":
        wrap = _find_wrapper(mod, ws, ("mvnw", "mvnw.cmd"))
        parent_root = wrap[0] if (wrap and wrap[0] != mod and (wrap[0] / "pom.xml").is_file()) else (ws if (not wrap and mod != ws and (ws / "pom.xml").is_file()) else None)
        wrapper = f"./{wrap[1]}" if (wrap and (wrap[0] == mod or parent_root is not None)) else (os.path.relpath(wrap[0] / wrap[1], mod).replace("\\", "/") if wrap else "mvn")
        if parent_root is not None:
            build_cwd, sub_rel = _rel_posix_safe(parent_root, ws), mod.relative_to(parent_root).as_posix()
            bcmd, tcmd = [wrapper, "-B", "-pl", sub_rel, "-am", "-DskipTests", "package"], [wrapper, "-B", "-pl", sub_rel, "test"]
        else:
            build_cwd = rel_mod
            bcmd, tcmd = [wrapper, "-B", "-DskipTests", "package"], [wrapper, "-B", "test"]
        jars = [_rel_posix_safe(p, mod) for p in discover_runnable_jars(mod, "build")]
        rdirs = [d for d in ("target/surefire-reports", "target/failsafe-reports") if (mod / d).is_dir()] or ["target/surefire-reports", "target/failsafe-reports"]
        return {
            "build_tool": "maven", "wrapper": wrapper, "root": rel_mod,
            "build_cwd": build_cwd, "test_cwd": build_cwd, "build_dir": "target",
            "suggested_build_cmd": bcmd, "suggested_test_cmd": tcmd,
            "artifact_candidates": jars, "suggested_source": jars[0] if jars else "target/*.jar", "junit_report_dirs": rdirs,
        }
    return {}


def _scan_java_test_file(fpath: Path, rel_path: str) -> dict[str, Any] | None:
    try:
        clean = _strip_java_comments(fpath.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    cls_m = _JAVA_CLASS_RE.search(clean)
    if not cls_m:
        return None
    pkg_m = _JAVA_PACKAGE_RE.search(clean)
    fqcn = f"{pkg_m.group(1)}.{cls_m.group(1)}" if pkg_m else cls_m.group(1)
    class_tags = sorted(set(_JAVA_TAG_RE.findall(clean[: cls_m.start()])))
    methods: list[dict[str, Any]] = []
    for tm in _JAVA_TEST_ANNOT_RE.finditer(clean):
        window = clean[tm.start() : tm.start() + 500]
        sig_m = _JAVA_METHOD_SIG_RE.search(window[tm.end() - tm.start() :])
        if sig_m and not any(m["name"] == sig_m.group(1) for m in methods):
            mtags = sorted(set(_JAVA_TAG_RE.findall(window[: tm.end() - tm.start() + sig_m.start()])))
            methods.append({"name": sig_m.group(1), "tags": mtags})
    if not methods and not class_tags:
        return None
    return {"name": fqcn, "simple_name": cls_m.group(1), "path": rel_path, "tags": class_tags, "methods": methods}


def _scan_python_test_file(fpath: Path, rel_path: str) -> dict[str, Any] | None:
    try:
        tree = ast.parse(fpath.read_text(encoding="utf-8", errors="replace"), filename=str(fpath))
    except (OSError, SyntaxError):
        return None
    methods = [{"name": n.name, "tags": []} for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_")]
    return {"name": rel_path, "simple_name": fpath.stem, "path": rel_path, "tags": [], "methods": methods} if methods else None


def discover_test_inventory(root: str | Path, source: str | Path | None = None) -> dict[str, Any]:
    ws = Path(root).expanduser().resolve()
    scan_root = _infer_module_root(ws, (Path(source).expanduser().resolve() if Path(source).expanduser().is_absolute() else (ws / Path(source).expanduser()).resolve())) if source else ws
    test_classes: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(scan_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            rel = _rel_posix_safe(fpath, ws)
            if not _is_test_path(rel, fname):
                continue
            entry = _scan_java_test_file(fpath, rel) if fname.endswith((".java", ".kt")) else (_scan_python_test_file(fpath, rel) if fname.endswith(".py") else None)
            if entry is not None:
                test_classes.append(entry)
    test_classes.sort(key=lambda c: (c["path"], c["name"]))
    return {"root": _rel_posix_safe(scan_root, ws), "build": discover_build_environment(ws, scan_root), "test_classes": test_classes}
