"""Pure file-level repository index (`RepoIndex`) and JVM runnable JAR artifact helpers.

Semantic project structure recognition (modules, commands, protocols) belongs exclusively to the
read-only Recon Agent validated by `ReconPlanValidator`. This module deliberately performs zero
build-script semantic parsing or language-specific test-method regex extraction.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

_SKIP_DIRS = frozenset({
    ".git", ".factory", ".serena", "target", "build", "dist", "out",
    "node_modules", ".gradle", "__pycache__", ".venv", "venv",
    "specs", "changes", "ledger", "corpus",
})
_BUILD_FILENAMES = frozenset({
    "settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts",
    "gradle.properties", "pom.xml", "package.json", "pnpm-workspace.yaml",
    "tsconfig.json", "pyproject.toml", "setup.py", "setup.cfg", "Cargo.toml",
    "go.mod", "Makefile",
})
_WRAPPER_FILENAMES = frozenset({"gradlew", "gradlew.bat", "mvnw", "mvnw.cmd"})
_CI_EXACT_PATHS = frozenset({
    ".gitlab-ci.yml", "Jenkinsfile", ".circleci/config.yml", "azure-pipelines.yml",
})
_CODE_EXTS = (
    ".java", ".kt", ".groovy", ".scala", ".py",
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".go", ".rs",
)
_TEST_DIR_SEGMENTS = frozenset({"test", "tests", "__tests__", "spec"})
_TEST_FILE_SUFFIXES = (
    "test.java", "tests.java", "it.java", "spec.java",
    "test.kt", "tests.kt", "it.kt", "spec.kt",
    "_test.py", "_test.go",
    ".test.ts", ".spec.ts", ".test.tsx", ".spec.tsx",
    ".test.js", ".spec.js", ".test.jsx", ".spec.jsx",
    ".test.mjs", ".spec.mjs",
)
_NON_RUNNABLE_JAR_RE = re.compile(r"(?:-(?:plain|sources|javadoc|tests|test)\.[jw]ar$|^original-)", re.I)
_FAT_JAR_RE = re.compile(r"-(?:all|fat|boot|exec)\.[jw]ar$", re.I)
_GRADLE_BUILD_DIR_RE = re.compile(
    r"""(?:\bbuildDir\s*=\s*(?:file\s*\(\s*)?|\bbuildDirectory\.set\s*\(\s*(?:layout\.projectDirectory\.dir\s*\(\s*|file\s*\(\s*)?)['"]([^'"$]+)['"]"""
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


def is_candidate_test_path(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    if len(parts) >= 2 and parts[0] == "tests" and parts[1] == "frozen":
        return False
    fn = parts[-1]
    lower = fn.lower()
    if not lower.endswith(_CODE_EXTS):
        return False
    if any(seg.lower() in _TEST_DIR_SEGMENTS for seg in parts[:-1]):
        return True
    return lower.startswith("test_") or lower.endswith(_TEST_FILE_SUFFIXES)


def _normalize_target_source(ws: Path, source: str | Path | None) -> str:
    if source is None:
        return "."
    raw = str(source).strip().replace("\\", "/")
    if not raw or raw == ".":
        return "."
    p = Path(raw)
    cand = p.resolve() if p.is_absolute() else (ws / raw).resolve()
    try:
        return cand.relative_to(ws).as_posix() or "."
    except ValueError:
        clean = PurePosixPath(raw).as_posix().lstrip("./")
        return "." if (not clean or ".." in PurePosixPath(clean).parts) else clean


@dataclass(frozen=True)
class RepoIndex:
    schema_version: int
    target_source: str
    build_files: tuple[str, ...]
    wrappers: tuple[str, ...]
    ci_files: tuple[str, ...]
    doc_files: tuple[str, ...]
    candidate_test_files: tuple[str, ...]
    source_files: tuple[str, ...]
    index_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "target_source": self.target_source,
            "build_files": list(self.build_files),
            "wrappers": list(self.wrappers),
            "ci_files": list(self.ci_files),
            "doc_files": list(self.doc_files),
            "candidate_test_files": list(self.candidate_test_files),
            "source_files": list(self.source_files),
            "index_sha256": self.index_sha256,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RepoIndex:
        if not isinstance(raw, dict) or raw.get("schema_version") != 2:
            raise ValueError(f"invalid RepoIndex payload (expected schema_version=2)")
        return cls(
            schema_version=2,
            target_source=str(raw.get("target_source") or "."),
            build_files=tuple(str(x) for x in (raw.get("build_files") or ())),
            wrappers=tuple(str(x) for x in (raw.get("wrappers") or ())),
            ci_files=tuple(str(x) for x in (raw.get("ci_files") or ())),
            doc_files=tuple(str(x) for x in (raw.get("doc_files") or ())),
            candidate_test_files=tuple(str(x) for x in (raw.get("candidate_test_files") or ())),
            source_files=tuple(str(x) for x in (raw.get("source_files") or ())),
            index_sha256=str(raw.get("index_sha256") or ""),
        )


def build_repo_index(root: str | Path, source: str | Path | None = None) -> RepoIndex:
    """Enumerate repository files deterministically with zero semantic guessing."""
    ws = Path(root).resolve()
    target_source = _normalize_target_source(ws, source)
    build_files: list[str] = []
    wrappers: list[str] = []
    ci_files: list[str] = []
    doc_files: list[str] = []
    candidate_tests: list[str] = []
    source_files: list[str] = []

    for dirpath, dirnames, filenames in os.walk(ws, followlinks=False):
        dp = Path(dirpath)
        rel_dp = "." if dp == ws else dp.relative_to(ws).as_posix()
        filtered_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in _SKIP_DIRS:
                continue
            if rel_dp == "tests" and d == "frozen":
                continue
            if d.startswith(".") and d not in (".github", ".circleci"):
                continue
            if (dp / d).is_symlink():
                continue
            filtered_dirs.append(d)
        dirnames[:] = filtered_dirs

        for fn in sorted(filenames):
            fp = dp / fn
            if fp.is_symlink():
                continue
            rel = fp.relative_to(ws).as_posix()
            if fn in _WRAPPER_FILENAMES:
                wrappers.append(rel)
            if fn in _BUILD_FILENAMES:
                build_files.append(rel)
            if rel in _CI_EXACT_PATHS or (
                rel.startswith(".github/workflows/") and fn.endswith((".yml", ".yaml"))
            ):
                ci_files.append(rel)
            if (
                fn.lower().endswith(".md")
                and not rel.startswith(".github/")
                and fn not in ("AGENTS.md", "CLAUDE.md")
            ):
                doc_files.append(rel)
            if is_candidate_test_path(rel):
                candidate_tests.append(rel)
            elif fn.lower().endswith(_CODE_EXTS) and not rel.startswith(".github/"):
                source_files.append(rel)

    hasher = hashlib.sha256()
    for label, items in (
        ("build", build_files),
        ("wrappers", wrappers),
        ("ci", ci_files),
        ("docs", doc_files),
        ("tests", candidate_tests),
        ("sources", source_files),
    ):
        hasher.update(f"=={label}==\n".encode("utf-8"))
        for item in items:
            hasher.update(f"{item}\n".encode("utf-8"))
    for cfg_rel in (*build_files, *wrappers, *ci_files):
        try:
            data = (ws / cfg_rel).read_bytes()
        except OSError:
            data = b""
        file_digest = hashlib.sha256(data).hexdigest()
        hasher.update(f"content:{cfg_rel}:{file_digest}\n".encode("utf-8"))

    return RepoIndex(
        schema_version=2,
        target_source=target_source,
        build_files=tuple(build_files),
        wrappers=tuple(wrappers),
        ci_files=tuple(ci_files),
        doc_files=tuple(doc_files),
        candidate_test_files=tuple(candidate_tests),
        source_files=tuple(source_files),
        index_sha256=hasher.hexdigest(),
    )
