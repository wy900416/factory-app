"""Public API member signature snapshot & monotonic superset check (v2 Phase 2, P2-3).

Uses compiler-provided tools (`javap -public` for Java; `tsc --declaration` hook
for TypeScript added in Phase 3) to enforce `Commit 1 members ⊆ Commit 2 members`.

Constraints (docs/V2_PROPOSAL.md §5.3):
1. Snapshot lives inside Tier-1 (`specs/<feature>/api-signatures.json`).
2. Only classes touched in Commit 1 `src/main` diff (excluding `*$*` inner/anonymous
   and annotation-processor generated classes).
3. Compare ONLY declared field & method signatures (strip class header so adding
   `implements NewInterface` or changing `final`/`abstract` does not false-positive).
4. Filter `synthetic`, `bridge`, Lombok-generated members, and constructors (`<init>`).
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Sequence

_CONSTRUCTOR_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\([^)]*\)\s*(?:throws\s+[^;]+)?;")
_SYNTHETIC_OR_BRIDGE_RE = re.compile(r"\b(?:synthetic|bridge)\b")
_LOMBOK_GENERATED_RE = re.compile(r"^(?:canEqual|equals|hashCode|toString|builder)\(")
_CLASS_HEADER_RE = re.compile(
    r"^\s*(?:public\s+|protected\s+|private\s+|abstract\s+|final\s+|sealed\s+|non-sealed\s+|static\s+)*"
    r"(?:class|interface|enum|record)\s+([A-Za-z_][A-Za-z0-9_$.<>]*)"
)
_TS_EXPORT_RE = re.compile(
    r"^\s*export\s+(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?(function|class|const|let|interface|type)\s+(.+?)\s*;?\s*$"
)


@dataclass(frozen=True)
class SupersetResult:
    ok: bool
    missing_by_class: dict[str, tuple[str, ...]] = field(default_factory=dict)
    added_by_class: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def errors(self) -> list[str]:
        errs: list[str] = []
        for cls_name, missing in sorted(self.missing_by_class.items()):
            for sig in missing:
                errs.append(f"{cls_name}: removed or changed public member signature: {sig}")
        return errs

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "missing": {k: list(v) for k, v in sorted(self.missing_by_class.items())},
            "added": {k: list(v) for k, v in sorted(self.added_by_class.items())},
        }


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _is_java_constructor(sig: str, simple_class_name: str, full_class_name: str = "") -> bool:
    if "<init>" in sig:
        return True
    names = [simple_class_name]
    if full_class_name and full_class_name != simple_class_name:
        names.append(full_class_name)
    for name in names:
        pat = re.compile(rf"^(?:public\s+)?{re.escape(name)}\s*\(")
        if pat.match(sig):
            return True
    return False


def parse_javap_public(output: str, *, class_name: str = "") -> list[str]:
    """Parse `javap -public` output into normalized declared member signatures.

    Strips class header, filters constructors, synthetic/bridge, and Lombok boilerplate.
    """
    lines = output.splitlines()
    members: list[str] = []
    full_name = class_name.split("<", 1)[0].strip()
    simple_name = full_name.rsplit(".", 1)[-1].rsplit("$", 1)[-1]
    in_body = False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("Compiled from ") or line == "}":
            continue
        if not in_body:
            if line.endswith("{"):
                in_body = True
                if not simple_name:
                    m = _CLASS_HEADER_RE.match(line)
                    if m:
                        full_name = m.group(1).split("<", 1)[0]
                        simple_name = full_name.rsplit(".", 1)[-1]
                continue
            continue
        if _SYNTHETIC_OR_BRIDGE_RE.search(line):
            continue
        sig = _normalize_ws(line)
        if not sig or sig.startswith("//"):
            continue
        # Filter constructors (`public Foo(...)`, `public pkg.Foo(...)`, and `<init>`)
        if simple_name and _is_java_constructor(sig, simple_name, full_name):
            continue
        if "<init>" in sig or "<clinit>" in sig:
            continue
        # Filter Lombok-generated boilerplate methods (e.g. `builder()`, `canEqual(Object)`)
        if re.search(r"\b(?:canEqual|builder)\s*\(", sig):
            continue
        members.append(sig)
    return sorted(dict.fromkeys(members))


def extract_class_signatures_javap(
    class_name: str,
    classpath: str | Path | Sequence[str | Path],
    *,
    javap_bin: str = "javap",
) -> list[str]:
    """Invoke `javap -public -cp <classpath> <class_name>` and return normalized members."""
    if isinstance(classpath, (str, Path)):
        cp_str = str(classpath)
    else:
        cp_str = ":".join(str(p) for p in classpath)
    proc = subprocess.run(
        [javap_bin, "-public", "-cp", cp_str, class_name],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"javap failed for {class_name}: {(proc.stderr or proc.stdout).strip()}"
        )
    return parse_javap_public(proc.stdout, class_name=class_name)


def parse_ts_declaration(dts_text: str) -> list[str]:
    """Parse TypeScript `.d.ts` exported declarations (Phase 3 extension)."""
    exports: list[str] = []
    for raw in dts_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("//") or line.startswith("/*") or line.startswith("*"):
            continue
        m = _TS_EXPORT_RE.match(line)
        if m:
            norm = _normalize_ws(line)
            exports.append(norm)
    return sorted(dict.fromkeys(exports))


def extract_ts_signatures_tsc(
    tsconfig_path: str | Path,
    out_dir: str | Path,
    *,
    tsc_bin: str = "tsc",
) -> dict[str, list[str]]:
    """Invoke `tsc --declaration --emitDeclarationOnly` and return exported signatures per `.d.ts`."""
    dest = Path(out_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            tsc_bin,
            "-p", str(Path(tsconfig_path).resolve()),
            "--declaration",
            "--emitDeclarationOnly",
            "--outDir", str(dest),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"tsc declaration emit failed: {(proc.stderr or proc.stdout).strip()}")
    result: dict[str, list[str]] = {}
    for dts in sorted(dest.rglob("*.d.ts")):
        rel = dts.relative_to(dest).as_posix()
        result[rel] = parse_ts_declaration(dts.read_text(encoding="utf-8"))
    return result


def filter_skeleton_java_files(changed_files: Iterable[str]) -> list[str]:
    """Return `src/main/**/*.java` files excluding inner (`$`) and generated classes."""
    selected: list[str] = []
    for raw in changed_files:
        p = str(raw).replace("\\", "/").lstrip("./")
        if not p.endswith(".java"):
            continue
        if "/src/main/" not in f"/{p}":
            continue
        if "$" in Path(p).name:
            continue
        if any(seg in p for seg in ("/generated/", "/generated-sources/", "/annotationProcessor/")):
            continue
        selected.append(p)
    return sorted(dict.fromkeys(selected))


def verify_signature_superset(
    baseline: Mapping[str, Sequence[str]],
    current: Mapping[str, Sequence[str]],
) -> SupersetResult:
    """Assert `baseline[cls] ⊆ current[cls]` for every class in `baseline`."""
    missing_by_class: dict[str, tuple[str, ...]] = {}
    added_by_class: dict[str, tuple[str, ...]] = {}
    for cls_name, base_members in sorted(baseline.items()):
        base_set = {m.strip() for m in base_members if m.strip()}
        cur_set = {m.strip() for m in (current.get(cls_name) or ()) if m.strip()}
        missing = tuple(sorted(base_set - cur_set))
        added = tuple(sorted(cur_set - base_set))
        if missing:
            missing_by_class[cls_name] = missing
        if added:
            added_by_class[cls_name] = added
    return SupersetResult(
        ok=not missing_by_class,
        missing_by_class=missing_by_class,
        added_by_class=added_by_class,
    )


def save_api_snapshot(
    out_path: str | Path,
    signatures: Mapping[str, Sequence[str]],
    *,
    feature: str = "",
    tool: str = "javap",
) -> dict:
    """Persist Tier-1 `specs/<feature>/api-signatures.json` snapshot."""
    doc = {
        "schema_version": 1,
        "feature": feature,
        "tool": tool,
        "classes": {k: sorted(dict.fromkeys(v)) for k, v in sorted(signatures.items())},
    }
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return doc


def load_api_snapshot(path: str | Path) -> dict[str, list[str]]:
    """Load `classes` mapping from `api-signatures.json`."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    classes = data.get("classes")
    if not isinstance(classes, dict):
        raise ValueError(f"{path}: invalid api-signatures.json (missing `classes` mapping)")
    return {str(k): [str(s) for s in v] for k, v in classes.items() if isinstance(v, list)}
