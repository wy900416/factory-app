"""Existing integration-test adapter & genuine-assertion auditor (JUnit XML / Maven / Gradle / pytest).

Supports `verifier: test-adapter` on `behaviors.yaml` behaviors as an explicit
first-class verification mechanism:
  1. Static audit (`audit_mapped_tests`): verifies every mapped `ClassName#methodName`
     (or `path::test_fn`) exists in test source files, is not `@Disabled`/skipped,
     contains genuine non-tautological assertions (rejecting `contextLoads()` or
     assertion-free smoke tests), and contains concrete evidence anchoring it to the
     behavior's declared upstream operation(s).
  2. Dynamic execution (`run_test_adapter`): runs `test_command` inside managed
     `services:` lifecycle, requires fresh JUnit XML reports generated during that
     run, and verifies every mapped `ClassName#methodName` executed and passed.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bpack.discovery import (
    _iter_spring_property_files,
    _load_spring_properties,
    _strip_java_comments,
    detect_gradle_build_dir_name,
)
from bpack.services import ExternalServicesContext

_AUDIT_MEM_CACHE_MAX = 128
_AUDIT_MEM_CACHE: dict[str, tuple[str, ...]] = {}
_AUDIT_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def clear_audit_cache() -> None:
    """Clear in-memory static audit cache and reset hit/miss stats."""
    _AUDIT_MEM_CACHE.clear()
    _AUDIT_CACHE_STATS["hits"] = 0
    _AUDIT_CACHE_STATS["misses"] = 0


def audit_cache_stats() -> dict[str, int]:
    """Return a copy of in-process static audit cache statistics."""
    return dict(_AUDIT_CACHE_STATS)


def _compute_audit_cache_key(
    adapter_behs: list[dict[str, Any]],
    scan_root: Path,
    ws: Path,
    source_files: Sequence[Path],
) -> str:
    h = hashlib.sha256()
    h.update(b"bpack-audit-v1\0")
    h.update(json.dumps(adapter_behs, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    h.update(b"\0")
    try:
        rel_scan = scan_root.resolve().relative_to(ws.resolve()).as_posix() or "."
    except ValueError:
        rel_scan = str(scan_root.resolve())
    h.update(rel_scan.encode("utf-8"))
    h.update(b"\0")
    seen: set[Path] = set()
    for fpath in sorted({f.resolve() for f in source_files}):
        if fpath in seen:
            continue
        seen.add(fpath)
        try:
            data = fpath.read_bytes()
        except OSError:
            continue
        try:
            rel = fpath.relative_to(ws.resolve()).as_posix()
        except ValueError:
            rel = str(fpath)
        h.update(f"{rel}:{len(data)}:".encode("utf-8"))
        h.update(hashlib.sha256(data).digest())
        h.update(b"\0")
    return h.hexdigest()


def _store_mem_cache(key: str, errors: tuple[str, ...]) -> None:
    if len(_AUDIT_MEM_CACHE) >= _AUDIT_MEM_CACHE_MAX and key not in _AUDIT_MEM_CACHE:
        oldest = next(iter(_AUDIT_MEM_CACHE))
        _AUDIT_MEM_CACHE.pop(oldest, None)
    _AUDIT_MEM_CACHE[key] = errors


def _read_disk_audit_cache(key: str) -> tuple[str, ...] | None:
    raw_dir = os.environ.get("BP_AUDIT_CACHE_DIR", "").strip()
    if not raw_dir:
        return None
    cache_file = Path(raw_dir) / f"{key}.json"
    if not cache_file.is_file():
        return None
    try:
        doc = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(doc, dict) and isinstance(doc.get("errors"), list):
        return tuple(str(x) for x in doc["errors"])
    return None


def _write_disk_audit_cache(key: str, errors: Sequence[str]) -> None:
    raw_dir = os.environ.get("BP_AUDIT_CACHE_DIR", "").strip()
    if not raw_dir:
        return
    cache_dir = Path(raw_dir)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"version": 1, "errors": list(errors)}, ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(prefix=".audit-", suffix=".tmp", dir=str(cache_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, cache_dir / f"{key}.json")
        except OSError:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    except OSError:
        pass

_SKIP_SCAN_DIRS = frozenset({
    ".git", ".factory", "target", "build", "dist", "out",
    "node_modules", ".gradle", "__pycache__", ".venv", "venv",
    "specs", "changes", "ledger", "corpus",
})

_JAVA_TAUTOLOGY_RE = re.compile(
    r"\b(?:assertTrue\s*\(\s*true\s*\)|assertFalse\s*\(\s*false\s*\)|"
    r"assertEquals\s*\(\s*(?:true\s*,\s*true|false\s*,\s*false|1\s*,\s*1|\"([^\"]*)\"\s*,\s*\"\1\")\s*\))"
)

_JAVA_ASSERTION_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p)
    for p in (
        r"\bassert(?:Equals|NotEquals|True|False|NotNull|Null|Throws|DoesNotThrow|All|Same|NotSame|ArrayEquals|IterableEquals|LinesMatch|Timeout|That)\s*\(",
        r"\bAssertions\.[A-Za-z_][A-Za-z0-9_]*\s*\(",
        r"\.andExpect\s*\(",
        r"\.expect(?:Status|Body|Header|Cookie)[A-Za-z0-9_]*\s*\(",
        r"\bverify\s*\(",
        r"\bStepVerifier\.[A-Za-z_][A-Za-z0-9_]*\s*\(",
        r"\.statusCode\s*\(",
        r"\b(?:Awaitility|await)\s*\(",
    )
)

_GENERIC_HTTP_PREFIX_SEGMENTS = frozenset({"api", "rest", "v1", "v2", "v3", "public", "internal"})


def behavior_verifier(behavior: dict[str, Any]) -> str:
    return str(behavior.get("verifier") or "trace").strip().lower()


def is_test_adapter_behavior(behavior: dict[str, Any]) -> bool:
    return isinstance(behavior, dict) and behavior_verifier(behavior) == "test-adapter"


def mapped_test_behaviors(pack: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(pack, dict):
        return []
    return [b for b in (pack.get("behaviors") or []) if isinstance(b, dict) and is_test_adapter_behavior(b)]


def trace_verified_behaviors(pack: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(pack, dict):
        return []
    return [b for b in (pack.get("behaviors") or []) if isinstance(b, dict) and not is_test_adapter_behavior(b)]


def behavior_declared_operations(behavior: dict[str, Any]) -> list[str]:
    ops: list[str] = []
    single = behavior.get("operation")
    if isinstance(single, str) and single.strip():
        ops.append(single.strip())
    multi = behavior.get("operations")
    if isinstance(multi, list):
        for item in multi:
            if isinstance(item, str) and item.strip() and item.strip() not in ops:
                ops.append(item.strip())
    return ops


def parse_test_selector(selector: str) -> tuple[str, str] | None:
    """Parse `ClassName#methodName` or `path/to/test.py::test_fn` into `(container, method)`."""
    if not isinstance(selector, str):
        return None
    text = selector.strip()
    for sep in ("#", "::"):
        if sep in text:
            left, right = text.rsplit(sep, 1)
            left, right = left.strip(), right.strip()
            if left and right and not any(c.isspace() for c in right):
                return left, right
    return None


@dataclass(frozen=True)
class TestCaseResult:
    classname: str
    name: str
    status: str  # passed | failed | error | skipped
    detail: str = ""
    behaviors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "classname": self.classname,
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "behaviors": list(self.behaviors),
        }


@dataclass(frozen=True)
class TestAdapterReport:
    ok: bool
    adapter: str
    command: tuple[str, ...]
    exit_code: int
    total: int = 0
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    cases: tuple[TestCaseResult, ...] = field(default_factory=tuple)
    verified_behaviors: tuple[str, ...] = ()
    audit_errors: tuple[str, ...] = ()
    missing_mapped_tests: tuple[str, ...] = ()
    output_tail: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "adapter": self.adapter,
            "command": list(self.command),
            "exit_code": self.exit_code,
            "summary": {
                "total": self.total,
                "passed": self.passed,
                "failed": self.failed,
                "errors": self.errors,
                "skipped": self.skipped,
                "verified_behaviors": len(self.verified_behaviors),
                "audit_errors": len(self.audit_errors),
            },
            "verified_behaviors": list(self.verified_behaviors),
            "audit_errors": list(self.audit_errors),
            "missing_mapped_tests": list(self.missing_mapped_tests),
            "detail": self.detail,
            "output_tail": self.output_tail,
            "cases": [c.to_dict() for c in self.cases],
        }


# ---------------------------------------------------------------------------
# Static Genuine-Assertion & Behavioral-Anchor Auditor
# ---------------------------------------------------------------------------

def _iter_source_files(root: Path, ws: Path, *, tests_only: bool) -> list[Path]:
    import os

    frozen_root = (ws / "tests" / "frozen").resolve()
    found: list[Path] = []
    if not root.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath).resolve()
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _SKIP_SCAN_DIRS and (cur / d).resolve() != frozen_root
        )
        for fname in sorted(filenames):
            fpath = cur / fname
            if fpath.suffix.lower() not in (".java", ".kt", ".py"):
                continue
            rel = fpath.relative_to(root).as_posix()
            parts = rel.split("/")
            lower = fname.lower()
            is_test = (
                "test" in parts
                or "tests" in parts
                or lower.startswith("test_")
                or lower.endswith(("_test.py", "test.java", "tests.java", "it.java", "test.kt", "it.kt"))
            )
            if tests_only and is_test:
                found.append(fpath)
            elif not tests_only and not is_test:
                found.append(fpath)
    return found


def _extract_balanced_block(text: str, open_brace_idx: int) -> str:
    depth = 1
    i = open_brace_idx + 1
    n = len(text)
    while i < n and depth > 0:
        ch = text[i]
        if ch in ('"', "'"):
            q = ch
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if text[i] == q:
                    i += 1
                    break
                i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    return text[open_brace_idx + 1 : i - 1]


def _extract_java_methods(clean_text: str) -> dict[str, tuple[str, str]]:
    """Return `{method_name: (header_prefix, body_text)}` for methods in a Java/Kotlin file."""
    methods: dict[str, tuple[str, str]] = {}
    # Match method declarations followed by `{`
    pattern = re.compile(
        r"((?:@[A-Za-z_][A-Za-z0-9_.]*(?:\s*\([^)]*\))?\s*)*"
        r"(?:(?:public|protected|private|static|final|synchronized|suspend|internal|open)\s+)*"
        r"(?:[A-Za-z_][A-Za-z0-9_<>,.?\[\]\s]*\s+)?"
        r"(?:fun\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\([^;{)]*\)\s*(?:throws\s+[A-Za-z0-9_.,\s]+)?)\{"
    )
    reserved = {"if", "for", "while", "switch", "catch", "synchronized", "class", "interface"}
    for m in pattern.finditer(clean_text):
        m_name = m.group(2)
        if m_name in reserved:
            continue
        brace_idx = m.end() - 1
        body = _extract_balanced_block(clean_text, brace_idx)
        # Only inspect annotations between the previous `}` / `;` / `{` and this method signature!
        prev_boundary = max(
            clean_text.rfind("}", 0, m.start()),
            clean_text.rfind(";", 0, m.start()),
            clean_text.rfind("{", 0, m.start()),
        )
        header = clean_text[prev_boundary + 1 : m.end()]
        methods[m_name] = (header, body)
    return methods


def _java_file_matches_class(fpath: Path, clean_text: str, class_selector: str) -> bool:
    simple = class_selector.rsplit(".", 1)[-1].rsplit("$", 1)[-1]
    pkg_match = re.search(r"\bpackage\s+([A-Za-z0-9_.]+)\s*;", clean_text)
    pkg = pkg_match.group(1) if pkg_match else ""
    if "." in class_selector and pkg:
        expected_pkg = class_selector.rsplit(".", 1)[0]
        if pkg != expected_pkg:
            return False
    if fpath.stem == simple:
        return True
    return bool(re.search(rf"\b(?:class|interface)\s+{re.escape(simple)}\b", clean_text))


def _expand_java_helper_bodies(method_name: str, methods: dict[str, tuple[str, str]]) -> str:
    visited = {method_name}
    _, root_body = methods[method_name]
    chunks = [root_body]
    frontier = [root_body]
    for _ in range(2):
        next_frontier: list[str] = []
        for body in frontier:
            for cand_name, (_, cand_body) in methods.items():
                if cand_name in visited:
                    continue
                if re.search(rf"\b{re.escape(cand_name)}\s*\(", body):
                    visited.add(cand_name)
                    chunks.append(cand_body)
                    next_frontier.append(cand_body)
        frontier = next_frontier
    return "\n".join(chunks)


def _java_has_genuine_assertion(combined_body: str) -> bool:
    scrubbed = _JAVA_TAUTOLOGY_RE.sub("", combined_body)
    return any(p.search(scrubbed) for p in _JAVA_ASSERTION_PATTERNS)


def _python_inspect_test(
    fpath: Path,
    container_sel: str,
    method_name: str,
    ws: Path,
) -> tuple[bool, bool, bool, str]:
    """Return `(found, is_skipped, has_genuine_assert, combined_source)`."""
    rel = fpath.relative_to(ws).as_posix()
    stem = fpath.stem
    container_norm = container_sel.replace("\\", "/").lstrip("./")
    try:
        text = fpath.read_text(encoding="utf-8")
        tree = ast.parse(text)
    except (OSError, SyntaxError):
        return False, False, False, ""

    funcs_by_name: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    target_fn: ast.FunctionDef | ast.AsyncFunctionDef | None = None

    file_matches = (
        container_norm == rel
        or rel.endswith("/" + container_norm)
        or container_norm == stem
        or container_norm.rsplit(".", 1)[-1] == stem
    )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs_by_name[node.name] = node
            if file_matches and node.name == method_name:
                target_fn = node
        elif isinstance(node, ast.ClassDef):
            cls_matches = file_matches or node.name == container_sel.rsplit(".", 1)[-1].rsplit("::", 1)[-1]
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    funcs_by_name[item.name] = item
                    if cls_matches and item.name == method_name:
                        target_fn = item

    if target_fn is None:
        return False, False, False, ""

    for dec in target_fn.decorator_list:
        dec_src = ast.get_source_segment(text, dec) or ""
        if re.search(r"\bskip\b", dec_src) and "skipIf(False" not in dec_src and "skipif(False" not in dec_src:
            return True, True, False, ""

    # Gather target function + called local helpers (up to 2 hops)
    collected_nodes = [target_fn]
    seen_names = {target_fn.name}
    for _ in range(2):
        added: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
        for fn_node in list(collected_nodes):
            for sub in ast.walk(fn_node):
                if isinstance(sub, ast.Call):
                    callee = ""
                    if isinstance(sub.func, ast.Name):
                        callee = sub.func.id
                    elif isinstance(sub.func, ast.Attribute):
                        callee = sub.func.attr
                    if callee in funcs_by_name and callee not in seen_names:
                        seen_names.add(callee)
                        added.append(funcs_by_name[callee])
        collected_nodes.extend(added)

    has_assert = False
    src_segments: list[str] = []
    for fn_node in collected_nodes:
        seg = ast.get_source_segment(text, fn_node) or ""
        src_segments.append(seg)
        for sub in ast.walk(fn_node):
            if isinstance(sub, ast.Assert):
                if not (isinstance(sub.test, ast.Constant) and sub.test.value is True):
                    has_assert = True
            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                attr = sub.func.attr
                if attr.startswith("assert") or attr == "raises":
                    has_assert = True
    return True, False, has_assert, "\n".join(src_segments)


def _find_main_handler_identifiers(main_files: list[Path], op: str) -> set[str]:
    """Find controller/listener method names in main source handling `op` (for direct-invocation ITs)."""
    identifiers: set[str] = set()
    parts = op.strip().split(maxsplit=1)
    needle = parts[1].strip() if len(parts) == 2 and parts[0].upper() in {"GET", "POST", "PUT", "DELETE", "PATCH"} else op.strip()
    leaf = [seg for seg in needle.split("/") if seg and not seg.startswith("{")]
    key_token = leaf[-1] if leaf else needle
    if not key_token:
        return identifiers

    for fpath in main_files:
        try:
            raw = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if fpath.suffix.lower() in (".java", ".kt"):
            clean = _strip_java_comments(raw)
            for m_name, (header, _body) in _extract_java_methods(clean).items():
                if key_token in header:
                    identifiers.add(m_name)
    return identifiers


def _operation_anchor_satisfied(
    op: str,
    *,
    method_and_helpers_text: str,
    full_file_text: str,
    props_reverse: dict[str, set[str]],
    main_handlers: set[str],
) -> bool:
    """Verify the test method/class contains concrete anchor evidence for `op`."""
    parts = op.strip().split(maxsplit=1)
    is_http = len(parts) == 2 and parts[1].startswith("/")
    if is_http:
        path = parts[1].split("?", 1)[0]
        raw_segments = [s for s in path.split("/") if s and not (s.startswith("{") and s.endswith("}"))]
        specific_segments = [s for s in raw_segments if s.lower() not in _GENERIC_HTTP_PREFIX_SEGMENTS]
        candidates = specific_segments or raw_segments
        if not candidates:
            # Root `/` path: check "/" or HTTP verb in method
            return "/" in method_and_helpers_text or parts[0].upper() in method_and_helpers_text.upper()
        # Most distinguishing segment (e.g. `cancel` in `/api/v1/orders/{id}/cancel`, or `orders` in `/api/v1/orders`)
        must_token = candidates[-1]
        if must_token in method_and_helpers_text:
            return True
        # Allow class-level base path constant (e.g. `BASE = "/api/v1/orders"`) ONLY when method has no sub-action segment
        if len(candidates) == 1 and must_token in full_file_text:
            return True
        if any(re.search(rf"\b{re.escape(h)}\s*\(", method_and_helpers_text) for h in main_handlers):
            return True
        return False

    # Kafka topic or CLI command
    token = parts[1].strip() if (len(parts) == 2 and parts[0].lower() in ("consume", "topic", "subscribe")) else op.strip()
    if token in method_and_helpers_text or token in full_file_text:
        return True
    # Check Spring property keys resolving to this topic (e.g. `app.kafka.inbound-topic` -> `orders.inbound`)
    for prop_key in props_reverse.get(token, ()):
        if prop_key in method_and_helpers_text or prop_key in full_file_text:
            return True
    if any(re.search(rf"\b{re.escape(h)}\s*\(", method_and_helpers_text) for h in main_handlers):
        return True
    return False


def _run_audit_on_files(
    adapter_behs: list[dict[str, Any]],
    test_files: Sequence[Path],
    main_files: Sequence[Path],
    props_reverse: dict[str, set[str]],
    ws: Path,
) -> tuple[list[str], bool]:
    # Pre-parse Java/Kotlin test files once
    java_cache: list[tuple[Path, str, dict[str, tuple[str, str]]]] = []
    py_files: list[Path] = []
    for tf in test_files:
        if tf.suffix.lower() in (".java", ".kt"):
            try:
                clean = _strip_java_comments(tf.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            java_cache.append((tf, clean, _extract_java_methods(clean)))
        elif tf.suffix.lower() == ".py":
            py_files.append(tf)

    errors: list[str] = []
    any_unfound_selector = False
    seen_test_op_signatures: dict[tuple[tuple[str, ...], tuple[str, ...]], str] = {}

    for beh in adapter_behs:
        bid = str(beh.get("id") or "?")
        selectors = beh.get("tests") or []
        if not isinstance(selectors, list) or not selectors:
            errors.append(f"{bid}: `verifier: test-adapter` requires a non-empty `tests` list")
            continue

        declared_ops = behavior_declared_operations(beh)
        sig = (tuple(sorted(str(s).strip() for s in selectors)), tuple(sorted(declared_ops)))
        if sig in seen_test_op_signatures:
            errors.append(
                f"{bid}: duplicate mapped test + operation signature already claimed by "
                f"{seen_test_op_signatures[sig]!r}; map each behavior to distinct test verification"
            )
        else:
            seen_test_op_signatures[sig] = bid

        op_satisfied = {op: False for op in declared_ops}
        op_handlers = {op: _find_main_handler_identifiers(main_files, op) for op in declared_ops}

        for raw_sel in selectors:
            parsed = parse_test_selector(str(raw_sel))
            if parsed is None:
                errors.append(
                    f"{bid}: invalid test selector {raw_sel!r}; must specify method as "
                    "`ClassName#methodName` or `path/test_file.py::test_name`"
                )
                continue
            container_sel, method_name = parsed

            found = False
            is_skipped = False
            has_assert = False
            combined_method_text = ""
            full_file_text = ""

            # Search Java/Kotlin test classes
            for tf, clean, methods in java_cache:
                if not _java_file_matches_class(tf, clean, container_sel):
                    continue
                if method_name not in methods:
                    continue
                found = True
                header, _ = methods[method_name]
                class_prefix = clean.split("class ", 1)[0] if "class " in clean else ""
                if re.search(r"@(?:Disabled|Ignore)\b", header) or re.search(r"@(?:Disabled|Ignore)\b", class_prefix):
                    is_skipped = True
                    break
                combined_method_text = _expand_java_helper_bodies(method_name, methods)
                full_file_text = clean
                has_assert = _java_has_genuine_assertion(combined_method_text)
                break

            # Search Python test files if not found in Java/Kotlin
            if not found:
                for pf in py_files:
                    p_found, p_skip, p_assert, p_src = _python_inspect_test(pf, container_sel, method_name, ws)
                    if p_found:
                        found = True
                        is_skipped = p_skip
                        has_assert = p_assert
                        combined_method_text = p_src
                        try:
                            full_file_text = pf.read_text(encoding="utf-8", errors="replace")
                        except OSError:
                            full_file_text = p_src
                        break

            if not found:
                any_unfound_selector = True
                errors.append(f"{bid}: mapped test {raw_sel!r} not found in test source files")
                continue
            if is_skipped:
                errors.append(f"{bid}: mapped test {raw_sel!r} is disabled/skipped in source")
                continue
            if not has_assert:
                errors.append(
                    f"{bid}: mapped test {raw_sel!r} contains no genuine assertions "
                    "(vacuous or smoke-only test cannot verify business behavior)"
                )
                continue

            for op in declared_ops:
                if _operation_anchor_satisfied(
                    op,
                    method_and_helpers_text=combined_method_text,
                    full_file_text=full_file_text,
                    props_reverse=props_reverse,
                    main_handlers=op_handlers[op],
                ):
                    op_satisfied[op] = True

        for op, ok in op_satisfied.items():
            if not ok:
                errors.append(
                    f"{bid}: mapped test(s) {selectors!r} show no evidence of exercising "
                    f"declared operation {op!r}"
                )

    return errors, any_unfound_selector


def audit_mapped_tests(contract, workspace_root: str | Path) -> list[str]:
    """Audit every `verifier: test-adapter` behavior for genuine assertions & operation anchors."""
    ws = Path(workspace_root).resolve()
    adapter_behs = mapped_test_behaviors(contract.pack)
    if not adapter_behs:
        return []

    run_root = contract.resolve_run_root(ws)
    scan_root = run_root if run_root.is_dir() else ws
    local_test_files = _iter_source_files(scan_root, ws, tests_only=True)
    main_files = _iter_source_files(scan_root, ws, tests_only=False)
    prop_files = _iter_spring_property_files(scan_root)

    primary_key = _compute_audit_cache_key(
        adapter_behs, scan_root, ws, [*local_test_files, *main_files, *prop_files]
    )
    cached = _AUDIT_MEM_CACHE.get(primary_key)
    if cached is not None:
        _AUDIT_CACHE_STATS["hits"] += 1
        return list(cached)
    disk_cached = _read_disk_audit_cache(primary_key)
    if disk_cached is not None:
        _store_mem_cache(primary_key, disk_cached)
        _AUDIT_CACHE_STATS["hits"] += 1
        return list(disk_cached)

    props = _load_spring_properties(scan_root)
    props_reverse: dict[str, set[str]] = {}
    for k, v in props.items():
        if v:
            props_reverse.setdefault(v.strip(), set()).add(k)

    errors, any_unfound_selector = _run_audit_on_files(
        adapter_behs, local_test_files, main_files, props_reverse, ws
    )

    if any_unfound_selector and scan_root != ws:
        extra_ws_test_files = [
            extra for extra in _iter_source_files(ws, ws, tests_only=True)
            if extra not in local_test_files
        ]
        if extra_ws_test_files:
            all_test_files = [*local_test_files, *extra_ws_test_files]
            fallback_key = _compute_audit_cache_key(
                adapter_behs, scan_root, ws, [*all_test_files, *main_files, *prop_files]
            )
            fb_cached = _AUDIT_MEM_CACHE.get(fallback_key)
            if fb_cached is not None:
                _AUDIT_CACHE_STATS["hits"] += 1
                return list(fb_cached)
            fb_disk = _read_disk_audit_cache(fallback_key)
            if fb_disk is not None:
                _store_mem_cache(fallback_key, fb_disk)
                _AUDIT_CACHE_STATS["hits"] += 1
                return list(fb_disk)
            fb_errors, _ = _run_audit_on_files(
                adapter_behs, all_test_files, main_files, props_reverse, ws
            )
            _AUDIT_CACHE_STATS["misses"] += 1
            fb_tuple = tuple(fb_errors)
            _store_mem_cache(fallback_key, fb_tuple)
            _write_disk_audit_cache(fallback_key, fb_tuple)
            return fb_errors

    _AUDIT_CACHE_STATS["misses"] += 1
    err_tuple = tuple(errors)
    _store_mem_cache(primary_key, err_tuple)
    _write_disk_audit_cache(primary_key, err_tuple)
    return errors


# ---------------------------------------------------------------------------
# JUnit XML Report Parsing & Dynamic Adapter Execution
# ---------------------------------------------------------------------------

def _snapshot_xml_files(report_dirs: list[Path]) -> dict[Path, tuple[int, str]]:
    snap: dict[Path, tuple[int, str]] = {}
    for d in report_dirs:
        if d.is_file() and d.suffix.lower() == ".xml":
            try:
                snap[d.resolve()] = (d.stat().st_mtime_ns, hashlib.sha256(d.read_bytes()).hexdigest())
            except OSError:
                pass
        elif d.is_dir():
            for f in sorted(d.rglob("*.xml")):
                if f.is_file():
                    try:
                        snap[f.resolve()] = (f.stat().st_mtime_ns, hashlib.sha256(f.read_bytes()).hexdigest())
                    except OSError:
                        pass
    return snap


def _selector_matches_testcase(selector: str, tc: TestCaseResult) -> bool:
    parsed = parse_test_selector(selector)
    if parsed is None:
        return False
    container, method = parsed
    simple_cls = container.replace("/", ".").removesuffix(".py").rsplit(".", 1)[-1]
    tc_cls = tc.classname
    cls_ok = (
        tc_cls == container
        or tc_cls == simple_cls
        or tc_cls.endswith("." + simple_cls)
        or tc_cls.endswith("$" + simple_cls)
        or tc_cls.endswith("." + container.replace("/", ".").removesuffix(".py"))
    )
    if not cls_ok:
        return False
    tc_name = tc.name
    return (
        tc_name == method
        or tc_name.startswith(method + "(")
        or tc_name.startswith(method + "[")
    )


def discover_junit_report_paths(
    test_cwd: Path,
    run_root: Path,
    workspace_root: Path,
    report_path_raw: Any = None,
) -> list[Path]:
    """Discover all candidate JUnit XML report files/directories without stopping at the first match."""
    del workspace_root  # kept for explicit caller clarity; paths stay scoped to test_cwd/run_root
    paths: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            paths.append(rp)

    bases = [test_cwd] if run_root.resolve() == test_cwd.resolve() else [test_cwd, run_root]
    if report_path_raw is not None:
        if isinstance(report_path_raw, str):
            raw_items = [report_path_raw.strip()] if report_path_raw.strip() else []
        elif isinstance(report_path_raw, list):
            raw_items = [str(x).strip() for x in report_path_raw if isinstance(x, str) and x.strip()]
        else:
            raw_items = []
        if raw_items:
            for item in raw_items:
                if any(ch in item for ch in ("*", "?", "[")):
                    parts = Path(item).parts
                    prefix_parts: list[str] = []
                    for part in parts:
                        if any(ch in part for ch in ("*", "?", "[")):
                            break
                        prefix_parts.append(part)
                    for base in bases:
                        if prefix_parts:
                            _add(base / Path(*prefix_parts))
                        for matched in sorted(base.glob(item)):
                            _add(matched)
                else:
                    if Path(item).is_absolute():
                        _add(Path(item))
                    elif run_root.resolve() == test_cwd.resolve():
                        _add(test_cwd / item)
                    else:
                        if (test_cwd / item).exists():
                            _add(test_cwd / item)
                        _add(run_root / item)
            return paths

    search_roots = [run_root] if run_root.resolve() == test_cwd.resolve() else [run_root, test_cwd]
    for sroot in search_roots:
        g_build = detect_gradle_build_dir_name(sroot)
        _add(sroot / "target" / "surefire-reports")
        _add(sroot / "target" / "failsafe-reports")
        _add(sroot / "target" / "test-results")
        _add(sroot / "build" / "test-results")
        if g_build != "build":
            _add(sroot / g_build / "test-results")
        _add(sroot / "test-reports")
        _add(sroot / "reports" / "junit")
    return paths


def parse_junit_xml_report_paths(
    report_paths: Sequence[Path],
    *,
    test_behaviors: dict[str, Any] | None = None,
    only_fresh_against: dict[Path, tuple[int, str]] | None = None,
) -> list[TestCaseResult]:
    """Parse all unique `*.xml` JUnit report files across every path in `report_paths`."""
    xml_files: list[Path] = []
    seen_xml: set[Path] = set()
    for report_path in report_paths:
        if report_path.is_file():
            rp = report_path.resolve()
            if rp not in seen_xml:
                seen_xml.add(rp)
                xml_files.append(rp)
        elif report_path.is_dir():
            for f in sorted(report_path.rglob("*.xml")):
                if f.is_file():
                    rp = f.resolve()
                    if rp not in seen_xml:
                        seen_xml.add(rp)
                        xml_files.append(rp)
    if only_fresh_against is not None:
        fresh: list[Path] = []
        for f in xml_files:
            prev = only_fresh_against.get(f)
            if prev is None:
                fresh.append(f)
                continue
            try:
                cur_sig = (f.stat().st_mtime_ns, hashlib.sha256(f.read_bytes()).hexdigest())
            except OSError:
                continue
            if cur_sig != prev:
                fresh.append(f)
        xml_files = fresh
    if not xml_files:
        return []

    mapping = test_behaviors or {}
    cases: list[TestCaseResult] = []
    for xml_file in xml_files:
        try:
            tree = ET.parse(xml_file)
        except ET.ParseError:
            continue
        root = tree.getroot()
        for tc in root.iter("testcase"):
            classname = str(tc.attrib.get("classname") or "")
            name = str(tc.attrib.get("name") or "")
            failure = tc.find("failure")
            error = tc.find("error")
            skipped = tc.find("skipped")
            if failure is not None:
                status = "failed"
                detail = (failure.attrib.get("message") or (failure.text or "")).strip()[:300]
            elif error is not None:
                status = "error"
                detail = (error.attrib.get("message") or (error.text or "")).strip()[:300]
            elif skipped is not None:
                status = "skipped"
                detail = (skipped.attrib.get("message") or "").strip()[:200]
            else:
                status = "passed"
                detail = ""

            matched_behs: list[str] = []
            full_id = f"{classname}.{name}" if classname else name
            for pattern, beh_val in mapping.items():
                if pattern and (str(pattern) in full_id or "#" in str(pattern)):
                    if "#" in str(pattern) or "::" in str(pattern):
                        dummy_tc = TestCaseResult(classname=classname, name=name, status=status)
                        if not _selector_matches_testcase(str(pattern), dummy_tc):
                            continue
                    elif str(pattern) not in full_id:
                        continue
                    if isinstance(beh_val, list):
                        matched_behs.extend(str(b) for b in beh_val)
                    else:
                        matched_behs.append(str(beh_val))
            cases.append(TestCaseResult(
                classname=classname,
                name=name,
                status=status,
                detail=detail,
                behaviors=tuple(dict.fromkeys(matched_behs)),
            ))
    return cases


def parse_junit_xml_reports(
    report_path: Path,
    *,
    test_behaviors: dict[str, Any] | None = None,
    only_fresh_against: dict[Path, tuple[int, str]] | None = None,
) -> list[TestCaseResult]:
    """Parse one JUnit XML file or all `*.xml` files under a report directory."""
    return parse_junit_xml_report_paths(
        [report_path],
        test_behaviors=test_behaviors,
        only_fresh_against=only_fresh_against,
    )


def _normalize_test_command(raw_cmd: Any) -> list[str]:
    if isinstance(raw_cmd, str):
        return shlex.split(raw_cmd)
    if isinstance(raw_cmd, list):
        return [str(x) for x in raw_cmd if str(x) != ""]
    return []


def run_test_adapter(
    contract,
    workspace_root: str | Path,
) -> TestAdapterReport:
    """Execute the `runner.yaml` integration-test adapter + genuine-assertion audit."""
    from bpack.runner import apply_gradle_settings, build_env

    ws = Path(workspace_root).resolve()
    runner = contract.runner or {}
    adapter = str(runner.get("adapter") or "junit-xml").strip().lower()
    raw_cmd = runner.get("test_command")
    cmd = _normalize_test_command(raw_cmd)
    if not cmd:
        return TestAdapterReport(
            ok=False,
            adapter=adapter,
            command=(),
            exit_code=2,
            detail="runner.yaml missing non-empty `test_command`",
        )
    cmd = apply_gradle_settings(cmd, runner)

    raw_cwd = runner.get("test_cwd") or contract.run_root
    test_cwd = Path(raw_cwd).expanduser()
    test_cwd = test_cwd.resolve() if test_cwd.is_absolute() else (ws / test_cwd).resolve()
    try:
        test_cwd.relative_to(ws)
    except ValueError:
        return TestAdapterReport(
            ok=False,
            adapter=adapter,
            command=tuple(cmd),
            exit_code=2,
            detail=f"test_cwd {raw_cwd!r} escapes workspace {ws}",
        )
    if not test_cwd.is_dir():
        return TestAdapterReport(
            ok=False,
            adapter=adapter,
            command=tuple(cmd),
            exit_code=2,
            detail=f"test_cwd does not exist: {test_cwd}",
        )

    # 1. Static source audit of mapped behaviors (assertions + operation anchors)
    audit_errs = audit_mapped_tests(contract, ws)

    run_root = contract.resolve_run_root(ws)
    report_path_raw = runner.get("report_path")
    pre_report_paths = discover_junit_report_paths(test_cwd, run_root, ws, report_path_raw)
    before_xml = _snapshot_xml_files(pre_report_paths)

    timeout = float(runner.get("test_timeout") or 300.0)
    extra_env = {str(k): str(v) for k, v in (runner.get("env") or {}).items()} if isinstance(runner.get("env"), dict) else {}
    env = build_env(extra_env)
    services = runner.get("services") if isinstance(runner.get("services"), list) else ()

    try:
        with ExternalServicesContext(services, root=test_cwd, base_env=env, trace_id="test-adapter") as svc_env:
            env.update(svc_env)
            proc = subprocess.run(
                cmd,
                cwd=str(test_cwd),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
    except subprocess.TimeoutExpired:
        return TestAdapterReport(
            ok=False,
            adapter=adapter,
            command=tuple(cmd),
            exit_code=124,
            audit_errors=tuple(audit_errs),
            detail=f"test_command timed out after {timeout:g}s",
        )
    except (OSError, ValueError) as exc:
        return TestAdapterReport(
            ok=False,
            adapter=adapter,
            command=tuple(cmd),
            exit_code=2,
            audit_errors=tuple(audit_errs),
            detail=f"failed to run test_command: {exc}",
        )

    raw_out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    output_tail = raw_out[-1200:] if len(raw_out) > 1200 else raw_out

    # Combine `runner.yaml` `test_behaviors` with `behaviors.yaml` `verifier: test-adapter` `tests`
    combined_beh_map: dict[str, list[str]] = {}
    if isinstance(runner.get("test_behaviors"), dict):
        for k, v in runner["test_behaviors"].items():
            combined_beh_map.setdefault(str(k), []).extend(
                [str(x) for x in v] if isinstance(v, list) else [str(v)]
            )
    adapter_behs = mapped_test_behaviors(contract.pack)
    for beh in adapter_behs:
        bid = str(beh.get("id") or "")
        for sel in beh.get("tests") or []:
            if bid and isinstance(sel, str):
                combined_beh_map.setdefault(sel, []).append(bid)

    cases: list[TestCaseResult] = []
    if adapter == "junit-xml" or report_path_raw or adapter_behs:
        post_report_paths = discover_junit_report_paths(test_cwd, run_root, ws, report_path_raw)
        cases = parse_junit_xml_report_paths(
            post_report_paths,
            test_behaviors=combined_beh_map,
            only_fresh_against=before_xml,
        )

    total = len(cases)
    passed = sum(1 for c in cases if c.status == "passed")
    failed = sum(1 for c in cases if c.status == "failed")
    errored = sum(1 for c in cases if c.status == "error")
    skipped = sum(1 for c in cases if c.status == "skipped")

    # Verify every `verifier: test-adapter` behavior's mapped selectors executed and passed!
    verified_behs: list[str] = []
    missing_mapped: list[str] = []
    for beh in adapter_behs:
        bid = str(beh.get("id") or "")
        selectors = [str(s) for s in (beh.get("tests") or []) if isinstance(s, str)]
        beh_ok = bool(selectors)
        for sel in selectors:
            matching_cases = [tc for tc in cases if _selector_matches_testcase(sel, tc)]
            if not matching_cases:
                beh_ok = False
                missing_mapped.append(f"{bid}: mapped test {sel!r} did not appear in fresh JUnit XML report")
            elif any(tc.status != "passed" for tc in matching_cases):
                beh_ok = False
                bad_st = ", ".join(sorted({tc.status for tc in matching_cases if tc.status != "passed"}))
                missing_mapped.append(f"{bid}: mapped test {sel!r} did not pass (status: {bad_st})")
        if beh_ok and not any(err.startswith(f"{bid}:") for err in audit_errs):
            verified_behs.append(bid)

    all_audit_and_mapping_errors = tuple([*audit_errs, *missing_mapped])

    if adapter == "junit-xml" or adapter_behs:
        ok = (
            proc.returncode == 0
            and total > 0
            and failed == 0
            and errored == 0
            and not all_audit_and_mapping_errors
        )
        if all_audit_and_mapping_errors:
            detail = f"{len(all_audit_and_mapping_errors)} mapped-test verification error(s): {all_audit_and_mapping_errors[0]}"
        elif proc.returncode != 0:
            detail = f"test_command exited {proc.returncode}"
        elif total == 0:
            detail = "no JUnit XML test cases found in fresh reports (fail-closed)"
        else:
            beh_note = f", {len(verified_behs)} mapped behavior(s) verified" if adapter_behs else ""
            detail = f"{passed}/{total} passed, {failed} failed, {errored} error(s), {skipped} skipped{beh_note}"
    else:
        ok = proc.returncode == 0 and not all_audit_and_mapping_errors
        detail = f"exit {proc.returncode}" + (f" ({passed}/{total} passed)" if total else "")

    return TestAdapterReport(
        ok=ok,
        adapter=adapter,
        command=tuple(cmd),
        exit_code=proc.returncode,
        total=total,
        passed=passed,
        failed=failed,
        errors=errored,
        skipped=skipped,
        cases=tuple(cases),
        verified_behaviors=tuple(verified_behs),
        audit_errors=all_audit_and_mapping_errors,
        missing_mapped_tests=tuple(missing_mapped),
        output_tail=output_tail,
        detail=detail,
    )
