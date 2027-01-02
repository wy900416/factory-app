"""Simplified Git-level oracle protection (`bp protect`).

Enforces four core invariants between `base` and `head`:
1. Existing frozen suites (`tests/frozen/<suite>/`) are immutable and cannot be deleted.
2. Any new frozen suite must be authorized by an `accepted` `changes/CHG-*.yaml`
   and pass `audit_suite_change` against the previous suite version (no case
   removal, no comparator loosening, no uncovered behavior changes).
   - Default strict candidate mode (`allow_inline_chg=False`): the accepted CHG
     must already exist on `base`; a candidate cannot accept its own CHG or edit
     existing `changes/`.
   - Single-stage contract-landing mode (`allow_inline_chg=True`): an accepted CHG
     added in `head` (after human approval) is allowed to authorize the new suite
     in the same contract commit.
3. `ledger/known-deviations.yaml` cannot be widened in a candidate commit.
"""

from __future__ import annotations

import fnmatch
import io
import json
import subprocess
import tarfile
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath

import yaml

from bpack.classify import Change, ChangeError, change_from_dict
from bpack.frozen import SuiteError, audit_suite_change
from bpack.validate import safe_load_yaml

# Tier-1: strictly read-only relative to contract_commit (forbids A/M/D/R and untracked).
DEFAULT_TIER1_PATTERNS: tuple[str, ...] = (
    "specs/**", "changes/**", "tests/frozen/**", "corpus/**", "factory.yaml", "AGENTS.md", ".github/**",
    "build.gradle*", "**/build.gradle*", "settings.gradle*", "**/settings.gradle*",
    "gradle.properties", "**/gradle.properties", "*init.gradle*", "**/*init.gradle*",
    "gradle.lockfile", "**/gradle.lockfile", "gradle/**", "**/gradle/**", "gradlew*", "**/gradlew*",
    "pom.xml", "**/pom.xml", ".mvn/**", "**/.mvn/**", "mvnw*", "**/mvnw*",
    "package.json", "**/package.json", "package-lock.json", "**/package-lock.json",
    "pnpm-lock.yaml", "**/pnpm-lock.yaml", "yarn.lock", "**/yarn.lock",
    "tsconfig*.json", "**/tsconfig*.json", "jest.config.*", "**/jest.config.*", "vitest.config.*", "**/vitest.config.*",
    "src/test/resources/junit-platform.properties", "**/src/test/resources/junit-platform.properties",
    "src/test/resources/application*.yml", "**/src/test/resources/application*.yml",
    "src/test/resources/application*.yaml", "**/src/test/resources/application*.yaml",
    "src/test/resources/application*.properties", "**/src/test/resources/application*.properties",
    "src/test/resources/META-INF/**", "**/src/test/resources/META-INF/**",
)

# Tier-2: existing files read-only (forbids M/D/C/R), new files allowed (A).
DEFAULT_TIER2_PATTERNS: tuple[str, ...] = ("src/test/**", "**/src/test/**", "test/**", "tests/**")


def _match_glob(rel_path: str, pattern: str) -> bool:
    p = rel_path.replace("\\", "/").lstrip("./")
    pat = pattern.replace("\\", "/").lstrip("./")
    if pat.endswith("/**"):
        prefix = pat[:-3]
        if p == prefix or p.startswith(prefix + "/"):
            return True
    if fnmatch.fnmatch(p, pat):
        return True
    if pat.startswith("**/") and fnmatch.fnmatch(p, pat[3:]):
        return True
    return False


def is_tier1_path(
    rel_path: str,
    *,
    tier1_extra: Sequence[str] = (),
    manifest_tier1_files: Sequence[str] = (),
) -> bool:
    p = rel_path.replace("\\", "/").lstrip("./")
    if p in {m.replace("\\", "/").lstrip("./") for m in manifest_tier1_files}:
        return True
    for pat in (*DEFAULT_TIER1_PATTERNS, *tier1_extra):
        if _match_glob(p, pat):
            return True
    return False


def _expand_dir_glob_patterns(patterns: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    for raw in patterns:
        pat = raw.strip().replace("\\", "/").lstrip("./").rstrip("/")
        if not pat:
            continue
        out.append(pat)
        if not any(ch in pat for ch in ("*", "?", "[")):
            out.append(f"{pat}/**")
            if "/" in pat or pat in ("test", "tests"):
                out.append(f"**/{pat}/**")
    return tuple(dict.fromkeys(out))


def is_tier2_path(
    rel_path: str,
    *,
    tier1_extra: Sequence[str] = (),
    manifest_tier1_files: Sequence[str] = (),
    tier2_patterns: Sequence[str] = DEFAULT_TIER2_PATTERNS,
) -> bool:
    p = rel_path.replace("\\", "/").lstrip("./")
    if is_tier1_path(p, tier1_extra=tier1_extra, manifest_tier1_files=manifest_tier1_files):
        return False
    expanded = _expand_dir_glob_patterns(tier2_patterns)
    return any(_match_glob(p, pat) for pat in expanded)


def load_manifest_tier1_files(root: Path, ref: str | None = None) -> list[str]:
    tier1_files: set[str] = set()
    docs: list[Any] = []
    if ref:
        cand_paths = [
            p for p in _paths_at_ref(root, ref, "tests/frozen")
            if p == "tests/frozen/manifest.json"
            or (p.startswith("tests/frozen/") and p.count("/") == 2 and p.endswith(".manifest.json"))
        ]
        for rel in cand_paths:
            raw = _file_at_ref(root, ref, rel)
            if raw is None:
                continue
            try:
                docs.append(json.loads(raw.decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
    else:
        frozen_dir = root / "tests" / "frozen"
        if frozen_dir.is_dir():
            for mf in sorted(frozen_dir.iterdir()):
                if not mf.is_file():
                    continue
                if mf.name == "manifest.json" or mf.name.endswith(".manifest.json"):
                    try:
                        docs.append(json.loads(mf.read_text(encoding="utf-8")))
                    except (OSError, json.JSONDecodeError):
                        continue
    for data in docs:
        if isinstance(data, dict) and data.get("schema_version") == 2:
            digests = data.get("tier1_digests")
            if isinstance(digests, dict):
                tier1_files.update(str(k).replace("\\", "/") for k in digests)
    return sorted(tier1_files)


def _normalize_approved_edit_path(
    raw_path: object,
    *,
    tier1_extra: Sequence[str] = (),
    manifest_tier1_files: Sequence[str] = (),
) -> str | None:
    if not isinstance(raw_path, str):
        return None
    stripped = raw_path.strip().replace("\\", "/")
    if not stripped or stripped.startswith("/"):
        return None
    if ".." in PurePosixPath(stripped).parts:
        return None
    norm = PurePosixPath(stripped).as_posix().lstrip("./")
    if not norm or norm == ".":
        return None
    if is_tier1_path(norm, tier1_extra=tier1_extra, manifest_tier1_files=manifest_tier1_files):
        return None
    return norm


def _extract_valid_approved_edits_from_chg(
    data: object,
    source_chg: str,
    *,
    tier1_extra: Sequence[str] = (),
    manifest_tier1_files: Sequence[str] = (),
) -> list[dict]:
    """Validate CHG schema + `status == 'accepted'` before trusting `approved_test_edits`."""
    if not isinstance(data, dict):
        return []
    try:
        change = change_from_dict(data)
    except ChangeError:
        return []
    if change.status != "accepted":
        return []
    raw_edits = data.get("approved_test_edits")
    if raw_edits is None:
        return []
    if not isinstance(raw_edits, list):
        return []
    out: list[dict] = []
    for item in raw_edits:
        if not isinstance(item, dict):
            continue
        norm_path = _normalize_approved_edit_path(
            item.get("path"),
            tier1_extra=tier1_extra,
            manifest_tier1_files=manifest_tier1_files,
        )
        if norm_path is None:
            continue
        out.append({
            **item,
            "path": norm_path,
            "source_chg": source_chg,
        })
    return out


def load_approved_test_edits(
    root: Path,
    ref: str | None = None,
    *,
    tier1_extra: Sequence[str] = (),
    manifest_tier1_files: Sequence[str] | None = None,
) -> list[dict]:
    """Load `approved_test_edits` strictly from valid, `accepted` `changes/CHG-*.yaml` on `ref` (or working tree)."""
    mf_files = (
        list(manifest_tier1_files)
        if manifest_tier1_files is not None
        else load_manifest_tier1_files(root, ref)
    )
    entries: list[dict] = []
    if ref:
        paths = [
            p for p in _paths_at_ref(root, ref, "changes")
            if p.endswith((".yaml", ".yml")) and PurePosixPath(p).name.startswith("CHG-")
        ]
        for path in sorted(paths):
            raw = _file_at_ref(root, ref, path)
            if raw is None:
                continue
            try:
                data = safe_load_yaml(raw.decode("utf-8"))
            except (UnicodeDecodeError, yaml.YAMLError):
                continue
            entries.extend(
                _extract_valid_approved_edits_from_chg(
                    data,
                    path,
                    tier1_extra=tier1_extra,
                    manifest_tier1_files=mf_files,
                )
            )
    else:
        changes_dir = root / "changes"
        if changes_dir.is_dir():
            for f in sorted(changes_dir.glob("CHG-*.y*ml")):
                try:
                    data = safe_load_yaml(f.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, yaml.YAMLError):
                    continue
                rel_chg = f.relative_to(root).as_posix()
                entries.extend(
                    _extract_valid_approved_edits_from_chg(
                        data,
                        rel_chg,
                        tier1_extra=tier1_extra,
                        manifest_tier1_files=mf_files,
                    )
                )
    return entries


def _untracked_paths(root: Path) -> list[str]:
    proc = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if proc.returncode != 0:
        return []
    return [item.decode("utf-8", "replace") for item in proc.stdout.split(b"\0") if item]


def check_tier1_paths(
    root: str | Path,
    base: str,
    head: str | None = None,
    *,
    tier1_extra: Sequence[str] = (),
    manifest_tier1_files: Sequence[str] | None = None,
    include_untracked: bool = True,
) -> list[str]:
    """Return sorted Tier-1 path violations (A/M/D/R and untracked)."""
    repo = Path(root).resolve()
    mf_files = (
        list(manifest_tier1_files)
        if manifest_tier1_files is not None
        else load_manifest_tier1_files(repo, base)
    )
    if head is not None:
        changed = _changed_paths(repo, base, head)
        candidates = [p for _, p in changed]
    else:
        proc = _git(repo, "diff", "--name-only", "-z", base)
        candidates = [item.decode("utf-8", "replace") for item in proc.stdout.split(b"\0") if item]
        if include_untracked:
            candidates.extend(_untracked_paths(repo))
    violations = {
        p for p in candidates
        if not p.startswith(".factory/runs/")
        and is_tier1_path(p, tier1_extra=tier1_extra, manifest_tier1_files=mf_files)
    }
    return sorted(violations)


def check_tier2_paths(
    root: str | Path,
    base: str,
    head: str | None = None,
    *,
    tier1_extra: Sequence[str] = (),
    manifest_tier1_files: Sequence[str] | None = None,
    approved_test_edits: Sequence[str] = (),
) -> list[str]:
    """Return sorted unapproved Tier-2 existing-file modifications (M/D/C/R). New files (A) are allowed."""
    repo = Path(root).resolve()
    mf_files = (
        list(manifest_tier1_files)
        if manifest_tier1_files is not None
        else load_manifest_tier1_files(repo, base)
    )
    approved_set = {p.replace("\\", "/").lstrip("./") for p in approved_test_edits}
    diff_args = ["diff", "--name-only", "--diff-filter=MDCR", "-z", base]
    if head is not None:
        diff_args.append(head)
    proc = _git(repo, *diff_args)
    if proc.returncode != 0:
        return []
    candidates = [item.decode("utf-8", "replace") for item in proc.stdout.split(b"\0") if item]
    violations = {
        p for p in candidates
        if not p.startswith(".factory/runs/")
        and is_tier2_path(p, tier1_extra=tier1_extra, manifest_tier1_files=mf_files)
        and p.replace("\\", "/").lstrip("./") not in approved_set
    }
    return sorted(violations)


def build_change_partition_report(
    root: str | Path,
    base: str | None,
    head: str | None = None,
    *,
    tier1_extra: Sequence[str] = (),
    allow_inline_chg: bool = False,
) -> dict:
    """Build the four-partition test & mapping change summary (docs/V2_PLAN.md §6.4)."""
    repo = Path(root).resolve()
    if not base:
        return {
            "tier1_violations": [],
            "tier2_unapproved_modifications": [],
            "approved_test_edits": [],
            "added_test_files": [],
        }
    mf_files = load_manifest_tier1_files(repo, base)
    chg_ref = (head if head is not None else None) if allow_inline_chg else base
    approved_entries = load_approved_test_edits(
        repo,
        chg_ref,
        tier1_extra=tier1_extra,
        manifest_tier1_files=mf_files,
    )
    approved_paths = [e["path"] for e in approved_entries]
    t1 = check_tier1_paths(
        repo, base, head,
        tier1_extra=tier1_extra,
        manifest_tier1_files=mf_files,
        include_untracked=(head is None),
    )
    t2 = check_tier2_paths(
        repo, base, head,
        tier1_extra=tier1_extra,
        manifest_tier1_files=mf_files,
        approved_test_edits=approved_paths,
    )
    diff_args = ["diff", "--name-only", "--diff-filter=A", "-z", base]
    if head is not None:
        diff_args.append(head)
    proc = _git(repo, *diff_args)
    added_raw = [item.decode("utf-8", "replace") for item in proc.stdout.split(b"\0") if item]
    if head is None:
        added_raw.extend(_untracked_paths(repo))
    added_tests = sorted({
        p for p in added_raw
        if not p.startswith(".factory/runs/")
        and is_tier2_path(p, tier1_extra=tier1_extra, manifest_tier1_files=mf_files)
    })
    return {
        "tier1_violations": t1,
        "tier2_unapproved_modifications": t2,
        "approved_test_edits": approved_entries,
        "added_test_files": added_tests,
    }


@dataclass
class ProtectionReport:
    base: str
    head: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    suites: list[dict] = field(default_factory=list)
    known_deviations: list[dict] = field(default_factory=list)
    accepted_change_sources: list[str] = field(default_factory=list)
    tier1_violations: list[str] = field(default_factory=list)
    tier2_violations: list[str] = field(default_factory=list)
    partitions: dict = field(default_factory=dict)

    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict:
        return {
            "base": self.base,
            "head": self.head,
            "ok": self.ok(),
            "errors": self.errors,
            "warnings": self.warnings,
            "suites": self.suites,
            "known_deviations": self.known_deviations,
            "accepted_change_sources": self.accepted_change_sources,
            "tier1_violations": self.tier1_violations,
            "tier2_violations": self.tier2_violations,
            "partitions": self.partitions,
        }


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, check=False)


def _verify_ref(root: Path, ref: str) -> str:
    proc = _git(root, "rev-parse", "--verify", ref)
    if proc.returncode != 0:
        raise ValueError(f"unknown git revision {ref!r}")
    return proc.stdout.decode("utf-8").strip()


def _changed_paths(root: Path, base: str, head: str) -> list[tuple[str, str]]:
    proc = _git(root, "diff", "--name-status", "-z", base, head)
    if proc.returncode != 0:
        raise ValueError(proc.stderr.decode("utf-8", "replace").strip())
    tokens = [item for item in proc.stdout.split(b"\0") if item]
    changed: list[tuple[str, str]] = []
    index = 0
    while index < len(tokens):
        status = tokens[index].decode("utf-8", "replace")
        index += 1
        if index >= len(tokens):
            break
        if status[:1] in {"R", "C"} and index < len(tokens):
            path = (
                tokens[index + 1].decode("utf-8", "replace")
                if index + 1 < len(tokens)
                else tokens[index].decode("utf-8", "replace")
            )
            index += 2
        else:
            path = tokens[index].decode("utf-8", "replace")
            index += 1
        changed.append((status, path))
    return changed


def _file_at_ref(root: Path, ref: str, path: str) -> bytes | None:
    proc = _git(root, "show", f"{ref}:{path}")
    return proc.stdout if proc.returncode == 0 else None


def _paths_at_ref(root: Path, ref: str, prefix: str) -> list[str]:
    proc = _git(root, "ls-tree", "-r", "--name-only", "-z", ref, "--", prefix)
    if proc.returncode != 0:
        return []
    return [item.decode("utf-8", "replace") for item in proc.stdout.split(b"\0") if item]


def _materialize_tree(root: Path, ref: str, prefix: str, destination: Path) -> bool:
    proc = _git(root, "archive", "--format=tar", ref, "--", prefix)
    if proc.returncode != 0 or not proc.stdout:
        return False
    prefix_path = PurePosixPath(prefix.rstrip("/"))
    dest_resolved = destination.resolve()
    extracted = False
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            member_path = PurePosixPath(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"unsafe archive member path: {member.name!r}")
            try:
                relative = member_path.relative_to(prefix_path)
            except ValueError:
                continue
            target = (destination / Path(*relative.parts)).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError as exc:
                raise ValueError(f"archive member escapes destination: {member.name!r}") from exc
            handle = archive.extractfile(member)
            if handle is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(handle.read())
            extracted = True
    return extracted


def _suite_dirs_from_paths(paths: list[str]) -> set[str]:
    suites: set[str] = set()
    for path in paths:
        parts = Path(path).parts
        if len(parts) >= 4 and parts[0] == "tests" and parts[1] == "frozen":
            suites.add("/".join(parts[:3]))
    return suites


def _suite_pack_from_ref(root: Path, ref: str, suite_dir: str) -> str | None:
    raw = _file_at_ref(root, ref, f"{suite_dir}/manifest.json")
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return str(data.get("pack") or "")


def _pack_id(pack_ref: str) -> str:
    pack, sep, _ = pack_ref.rpartition("@")
    return pack if sep else ""


def _suite_sort_key(suite_id: str) -> tuple:
    _, sep, version = suite_id.rpartition("@")
    if not sep:
        return (0, suite_id)
    try:
        return (1, int(version), suite_id)
    except ValueError:
        return (0, version, suite_id)


def _accepted_changes_on_ref(root: Path, ref: str) -> tuple[list[Change], list[str], list[str]]:
    changes: list[Change] = []
    sources: list[str] = []
    warnings: list[str] = []
    for path in _paths_at_ref(root, ref, "changes"):
        if not path.endswith((".yaml", ".yml")):
            continue
        raw = _file_at_ref(root, ref, path)
        if raw is None:
            continue
        try:
            data = safe_load_yaml(raw.decode("utf-8"))
            change = change_from_dict(data)
        except (UnicodeDecodeError, yaml.YAMLError, ChangeError) as exc:
            warnings.append(f"{path}: ignoring invalid change scope ({exc})")
            continue
        if change.status == "accepted":
            changes.append(change)
            sources.append(path)
    return changes, sources, warnings


def _load_raw_deviations(root: Path, ref: str) -> dict[str, dict]:
    raw = _file_at_ref(root, ref, "ledger/known-deviations.yaml")
    if raw is None:
        return {}
    try:
        rows = safe_load_yaml(raw.decode("utf-8")) or []
    except (UnicodeDecodeError, yaml.YAMLError):
        return {}
    return {
        str(row.get("id")): row
        for row in rows
        if isinstance(row, dict) and row.get("id")
    }


def _as_date(value) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _widening_reasons(old: dict, new: dict) -> list[str]:
    reasons: list[str] = []
    old_b = set(old.get("behaviors") or [])
    new_b = set(new.get("behaviors") or [])
    if new_b - old_b:
        reasons.append("adds behaviors " + ", ".join(sorted(new_b - old_b)))
    old_t = set(old.get("traces") or [])
    new_t = set(new.get("traces") or [])
    if old_t and (not new_t or old_t - new_t):
        reasons.append("removes trace narrowing")
    if old.get("match") is not None and new.get("match") != old.get("match"):
        reasons.append("changes or removes symptom match")
    old_r, new_r = _as_date(old.get("review_by")), _as_date(new.get("review_by"))
    if old_r and new_r and new_r > old_r:
        reasons.append(f"extends review_by from {old_r} to {new_r}")
    if old.get("status") == "closed" and new.get("status", "open") == "open":
        reasons.append("reopens a closed deviation")
    return reasons


def _audit_new_suite(
    root: Path,
    base: str,
    head: str,
    suite_dir: str,
    base_suites: set[str],
    accepted: list[Change],
) -> tuple[list[str], dict]:
    detail = {"path": suite_dir, "action": "add", "audit": "blocked"}
    head_manifest = _file_at_ref(root, head, f"{suite_dir}/manifest.json")
    if head_manifest is None:
        return [f"{suite_dir}: new suite has no manifest"], detail
    try:
        head_doc = json.loads(head_manifest.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [f"{suite_dir}: invalid candidate manifest ({exc})"], detail
    new_pack = str(head_doc.get("pack") or "")
    matching = [change for change in accepted if change.pack == new_pack]
    if not matching:
        return [f"{suite_dir}: new suite requires an accepted change scope for {new_pack!r}"], detail

    same_pack = [
        candidate for candidate in sorted(base_suites, key=_suite_sort_key)
        if _pack_id(_suite_pack_from_ref(root, base, candidate) or "") == _pack_id(new_pack)
    ]
    if not same_pack:
        detail["audit"] = "new-pack"
        detail["change"] = matching[0].change
        detail["previous"] = None
        return [], detail

    previous = same_pack[-1]
    detail["previous"] = previous
    with tempfile.TemporaryDirectory(prefix="bp-protect-") as tmp:
        old_dir = Path(tmp) / "old"
        new_dir = Path(tmp) / "new"
        _materialize_tree(root, base, previous, old_dir)
        _materialize_tree(root, head, suite_dir, new_dir)
        candidates: list[tuple[int, Change, list[str]]] = []
        for change in matching:
            try:
                res = audit_suite_change(old_dir, new_dir, change)
                problems = list(res.errors)
            except SuiteError as exc:
                problems = list(exc.errors)
            candidates.append((len(problems), change, problems))
        candidates.sort(key=lambda item: (item[0], item[1].change))
        _, chosen, problems = candidates[0]
        detail["change"] = chosen.change
        if problems:
            return problems, detail
        detail["audit"] = "clean"
        return [], detail


def report(
    root: str | Path,
    base: str,
    head: str,
    *,
    allow_inline_chg: bool = False,
) -> ProtectionReport:
    repo = Path(root).resolve()
    base_sha = _verify_ref(repo, base)
    head_sha = _verify_ref(repo, head)
    result = ProtectionReport(base=base_sha, head=head_sha)
    changed = _changed_paths(repo, base_sha, head_sha)
    changed_paths = [path for _, path in changed]
    changed_set = set(changed_paths)

    chg_ref = head_sha if allow_inline_chg else base_sha
    accepted, accepted_sources, change_warnings = _accepted_changes_on_ref(repo, chg_ref)
    result.accepted_change_sources = accepted_sources
    result.warnings.extend(change_warnings)

    base_change_paths = set(_paths_at_ref(repo, base_sha, "changes"))
    for path in sorted(base_change_paths & changed_set):
        if (_file_at_ref(repo, base_sha, path) or b"") != (_file_at_ref(repo, head_sha, path) or b""):
            result.errors.append(f"{path}: existing change scope modified or deleted")

    if not allow_inline_chg:
        for path in sorted(changed_paths):
            if not path.startswith("changes/") or path in base_change_paths or not path.endswith((".yaml", ".yml")):
                continue
            raw = _file_at_ref(repo, head_sha, path)
            if raw is None:
                continue
            try:
                data = safe_load_yaml(raw.decode("utf-8"))
            except (UnicodeDecodeError, yaml.YAMLError):
                continue
            if isinstance(data, dict) and str(data.get("status") or "") == "accepted":
                result.errors.append(
                    f"{path}: candidate cannot accept its own change scope"
                )

    base_suites = _suite_dirs_from_paths(_paths_at_ref(repo, base_sha, "tests/frozen"))
    head_suites = _suite_dirs_from_paths(_paths_at_ref(repo, head_sha, "tests/frozen"))
    for suite_dir in sorted(_suite_dirs_from_paths(changed_paths)):
        if suite_dir not in head_suites:
            result.errors.append(f"{suite_dir}: frozen suite cannot be deleted")
            result.suites.append({"path": suite_dir, "action": "delete", "audit": "blocked"})
            continue
        if suite_dir in base_suites:
            result.errors.append(
                f"{suite_dir}: frozen suites are immutable; add a new version instead of editing in-place"
            )
            result.suites.append({"path": suite_dir, "action": "change", "audit": "immutable"})
            continue
        errors, detail = _audit_new_suite(repo, base_sha, head_sha, suite_dir, base_suites, accepted)
        result.errors.extend(f"{suite_dir}: {err}" for err in errors)
        result.suites.append(detail)

    if not allow_inline_chg:
        base_devs = _load_raw_deviations(repo, base_sha)
        head_devs = _load_raw_deviations(repo, head_sha)
        for kd_id, new in sorted(head_devs.items()):
            old = base_devs.get(kd_id)
            reasons = ["new known-deviation entry"] if old is None else _widening_reasons(old, new)
            if reasons:
                result.known_deviations.append({"id": kd_id, "widening": reasons})
                result.errors.append(
                    f"known deviation {kd_id} widens the oracle ({'; '.join(reasons)})"
                )

        partitions = build_change_partition_report(
            repo, base_sha, head_sha, allow_inline_chg=allow_inline_chg,
        )
        result.partitions = partitions
        result.tier1_violations = list(partitions["tier1_violations"])
        result.tier2_violations = list(partitions["tier2_unapproved_modifications"])
        for path in result.tier1_violations:
            result.errors.append(f"tier1 violation (strictly read-only): {path}")
        for path in result.tier2_violations:
            result.errors.append(f"tier2 violation (existing test modified without approved CHG): {path}")

    return result
