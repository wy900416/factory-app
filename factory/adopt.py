"""Stateless sharded ADOPT pipeline (v2 Phase 1, P1-9).

Flow:
1. Deterministic inventory: module list, doc heading index, and test class/method inventory.
2. Sharded per-module extraction with bounded context (no cross-module memory / context rot).
3. Deterministic merge, deduplication, and stable `BEH-*` ID assignment.
4. Minimal `@Tag("BEH-...")` annotation injection into mapped Java test files.
5. Strict `git diff` verifier confirming test-file changes contain ONLY `@Tag` + import.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

_MARKDOWN_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_JAVA_CLASS_RE = re.compile(r"^(\s*)(?:public\s+|final\s+|abstract\s+)*class\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_JAVA_METHOD_RE = re.compile(r"^(\s*)(?:public\s+|protected\s+)?(?:static\s+)?void\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_JAVA_TEST_ANNO_RE = re.compile(r"^\s*@(?:Test|ParameterizedTest|RepeatedTest)\b")
_TAG_LINE_RE = re.compile(r'^\s*@Tag\s*\(\s*"[^"]+"\s*\)\s*$')
_TAG_IMPORT = "import org.junit.jupiter.api.Tag;"


@dataclass(frozen=True)
class AdoptModule:
    name: str
    root: str  # relative posix path ('.' for single-module root)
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
    tests: tuple[str, ...] = ()  # empty means GAP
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


def _discover_modules(repo: Path) -> list[tuple[str, str]]:
    """Discover Gradle subprojects or fall back to single root module."""
    modules: list[tuple[str, str]] = []
    settings_files = [repo / "settings.gradle", repo / "settings.gradle.kts"]
    for sf in settings_files:
        if not sf.is_file():
            continue
        text = sf.read_text(encoding="utf-8", errors="replace")
        for match in re.finditer(r"include\s*\(?([^\n\)]+)\)?", text):
            for tok in re.findall(r"""['"]([^'"]+)['"]""", match.group(1)):
                sub = tok.strip().lstrip(":").replace(":", "/")
                if sub and (repo / sub).is_dir():
                    modules.append((sub.replace("/", "-"), sub))
    if not modules:
        # Check immediate subdirs with build.gradle* or pom.xml
        for child in sorted(repo.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if any((child / marker).is_file() for marker in ("build.gradle", "build.gradle.kts", "pom.xml")):
                modules.append((child.name, child.name))
    if not modules:
        modules.append((repo.name or "root", "."))
    # Deduplicate preserving order
    seen: set[str] = set()
    unique: list[tuple[str, str]] = []
    for name, rel in modules:
        if rel not in seen:
            seen.add(rel)
            unique.append((name, rel))
    return unique


def _index_doc_headings(base: Path, *, max_per_file: int = 30) -> dict[str, tuple[str, ...]]:
    headings: dict[str, tuple[str, ...]] = {}
    skip_dirs = {".git", ".gradle", "build", "target", "node_modules", ".factory", "tests"}
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        for fname in sorted(filenames):
            if not fname.lower().endswith(".md"):
                continue
            fpath = Path(dirpath) / fname
            try:
                lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            found: list[str] = []
            for line in lines:
                m = _MARKDOWN_HEADING_RE.match(line)
                if m:
                    found.append(f"{m.group(1)} {m.group(2).strip()}")
                    if len(found) >= max_per_file:
                        break
            if found:
                headings[fpath.relative_to(base).as_posix()] = tuple(found)
    return headings


def _find_test_files(base: Path) -> list[str]:
    found: list[str] = []
    skip_dirs = {".git", ".gradle", "build", "target", "node_modules", ".factory", "frozen"}
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(base).as_posix()
            parts = rel.split("/")
            in_test_tree = "test" in parts or "tests" in parts
            if not in_test_tree:
                continue
            if fname.endswith(("Test.java", "Tests.java", "IT.java", ".test.ts", ".spec.ts", ".test.js", ".spec.js")) or (
                fname.startswith("test_") and fname.endswith(".py")
            ):
                found.append(rel)
    return sorted(found)


def build_adopt_inventory(repo_root: str | Path) -> AdoptInventory:
    """Deterministically build module boundaries, doc heading index, and test file list."""
    repo = Path(repo_root).resolve()
    all_tests = tuple(_find_test_files(repo))
    all_headings = _index_doc_headings(repo)
    raw_modules = _discover_modules(repo)

    modules: list[AdoptModule] = []
    for mod_name, mod_rel in raw_modules:
        if mod_rel == ".":
            mod_tests = all_tests
            mod_heads = tuple(h for hs in all_headings.values() for h in hs)
        else:
            prefix = mod_rel.rstrip("/") + "/"
            mod_tests = tuple(t for t in all_tests if t.startswith(prefix))
            mod_heads = tuple(
                h for path, hs in all_headings.items()
                if path.startswith(prefix)
                for h in hs
            )
        modules.append(AdoptModule(
            name=mod_name,
            root=mod_rel,
            test_files=mod_tests,
            doc_headings=mod_heads[:50],
        ))
    return AdoptInventory(
        repo_root=str(repo),
        modules=tuple(modules),
        doc_headings=all_headings,
        test_files=all_tests,
    )


def _java_fqcn_from_path(rel_path: str) -> str:
    """Infer Java FQCN from a `.../src/test/java/<pkg>/<Class>.java` path."""
    p = rel_path.replace("\\", "/")
    marker = "src/test/java/"
    if marker in p:
        p = p.split(marker, 1)[1]
    return p.removesuffix(".java").replace("/", ".")


def build_module_extraction_prompt(module: AdoptModule, *, max_chars: int = 8000) -> str:
    """Build a bounded, stateless extraction prompt for a single module."""
    lines = [
        f"# ADOPT Behavior Extraction (Module: `{module.name}`)",
        "",
        "Extract behaviors ONLY for this module. Output strict JSON array:",
        '`[{"title": "...", "requirements": ["FR-..."], "tests": ["com.acme.FooTest"]}]`',
        "If a behavior has no existing test, set `tests: []` (recorded as GAP).",
        "",
        "## Test files in this module",
    ]
    for tf in module.test_files:
        lines.append(f"- `{tf}` ({_java_fqcn_from_path(tf) if tf.endswith('.java') else tf})")
    if module.doc_headings:
        lines.extend(["", "## Doc headings in this module"])
        for h in module.doc_headings:
            lines.append(f"- {h}")
    text = "\n".join(lines) + "\n"
    return text[:max_chars]


def extract_module_behaviors(
    module: AdoptModule,
    *,
    extractor: Callable[[str], str] | None = None,
    max_chars: int = 8000,
) -> list[BehaviorCandidate]:
    """Run stateless extraction for one module (uses deterministic fallback when extractor is None)."""
    if extractor is None:
        # Deterministic test-class-based candidate extraction (no LLM required).
        candidates: list[BehaviorCandidate] = []
        for tf in module.test_files:
            cls_ref = _java_fqcn_from_path(tf) if tf.endswith(".java") else tf
            simple = Path(tf).stem
            title = f"{simple} behaviors"
            candidates.append(BehaviorCandidate(
                module=module.name,
                title=title,
                requirements=(),
                tests=(cls_ref,),
                is_gap=False,
            ))
        return candidates

    prompt = build_module_extraction_prompt(module, max_chars=max_chars)
    raw = extractor(prompt)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"module {module.name}: extractor returned invalid JSON ({exc})") from exc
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
        out.append(BehaviorCandidate(
            module=module.name,
            title=title,
            requirements=reqs,
            tests=tests,
            is_gap=(len(tests) == 0),
        ))
    return out


def merge_and_assign_ids(
    candidates: Sequence[BehaviorCandidate],
    *,
    prefix: str = "BEH",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministically deduplicate, sort, and assign stable `BEH-NNN` IDs.

    Returns `(mapped_behaviors, gaps)`.
    """
    deduped: dict[tuple[str, ...], BehaviorCandidate] = {}
    for cand in candidates:
        key = cand.dedup_key()
        if key not in deduped:
            deduped[key] = cand
        else:
            existing = deduped[key]
            merged_reqs = tuple(sorted(set(existing.requirements) | set(cand.requirements)))
            deduped[key] = BehaviorCandidate(
                module=existing.module,
                title=existing.title,
                requirements=merged_reqs,
                tests=existing.tests,
                tag=existing.tag,
                is_gap=existing.is_gap,
            )

    ordered = sorted(deduped.values(), key=lambda c: (c.is_gap, c.module, c.tests, c.title))
    behaviors: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    seq = 1
    for cand in ordered:
        if cand.is_gap:
            gaps.append({
                "module": cand.module,
                "title": cand.title,
                "requirements": list(cand.requirements),
                "status": "GAP",
            })
            continue
        bid = f"{prefix}-{seq:03d}"
        seq += 1
        behaviors.append({
            "id": bid,
            "title": cand.title,
            "requirements": list(cand.requirements) or ["FR-UNMAPPED"],
            "evidence": {
                "kind": "test",
                "tests": list(cand.tests),
                "tag": bid,
            },
        })
    return behaviors, gaps


def inject_junit_tag(
    file_path: str | Path,
    behavior_id: str,
    *,
    target_method: str | None = None,
) -> bool:
    """Inject `@Tag("<behavior_id>")` and `import org.junit.jupiter.api.Tag;` into a Java test file.

    Returns True if the file was modified, False if the tag was already present.
    Never modifies assertions or test method bodies.
    """
    path = Path(file_path)
    text = path.read_text(encoding="utf-8")
    tag_expr = f'@Tag("{behavior_id}")'
    if tag_expr in text:
        return False

    lines = text.splitlines(keepends=True)
    if not lines:
        return False
    eol = "\r\n" if lines[0].endswith("\r\n") else "\n"

    # Insert import if missing.
    has_import = any(ln.strip() == _TAG_IMPORT for ln in lines)
    if not has_import:
        insert_at = 0
        for idx, ln in enumerate(lines):
            stripped = ln.strip()
            if stripped.startswith("import "):
                insert_at = idx + 1
            elif stripped.startswith("package ") and insert_at == 0:
                insert_at = idx + 1
        lines.insert(insert_at, f"{_TAG_IMPORT}{eol}")

    # Insert @Tag annotation before target method or test class declaration.
    placed = False
    if target_method:
        for idx, ln in enumerate(lines):
            m = _JAVA_METHOD_RE.match(ln)
            if m and m.group(2) == target_method:
                indent = m.group(1)
                anno_idx = idx
                while anno_idx > 0 and lines[anno_idx - 1].lstrip().startswith("@"):
                    anno_idx -= 1
                lines.insert(anno_idx, f"{indent}{tag_expr}{eol}")
                placed = True
                break
    if not placed:
        for idx, ln in enumerate(lines):
            m = _JAVA_CLASS_RE.match(ln)
            if m:
                indent = m.group(1)
                lines.insert(idx, f"{indent}{tag_expr}{eol}")
                placed = True
                break
    if not placed:
        return False

    path.write_text("".join(lines), encoding="utf-8")
    return True


def verify_tag_only_diff(repo_root: str | Path, base_ref: str = "HEAD") -> tuple[bool, list[str]]:
    """Verify via `git diff` that changes to test files ONLY add `@Tag(...)` or its JUnit import."""
    repo = Path(repo_root).resolve()
    proc = subprocess.run(
        ["git", "diff", "-U0", base_ref],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return False, [f"git diff failed: {proc.stderr.strip()}"]

    errors: list[str] = []
    cur_file = ""
    for line in proc.stdout.splitlines():
        if line.startswith("+++ b/"):
            cur_file = line[6:].strip()
            continue
        if line.startswith(("--- ", "+++ ", "@@", "diff --git ", "index ")):
            continue
        if not cur_file or not cur_file.endswith(".java"):
            continue
        if line.startswith("-"):
            errors.append(f"{cur_file}: disallowed deletion/modification in ADOPT: {line[1:].strip()}")
        elif line.startswith("+"):
            added = line[1:].strip()
            if not added:
                continue
            if added == _TAG_IMPORT or _TAG_LINE_RE.match(added):
                continue
            errors.append(f"{cur_file}: disallowed addition in ADOPT: {added}")
    return (not errors), errors
