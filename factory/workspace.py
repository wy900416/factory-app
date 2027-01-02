"""Git worktree management, contract export isolation, L2 enforcement, and single-stage commits."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Sequence

import yaml

CONTRACT_EXPORT_DIRS: tuple[str, ...] = ("specs", "corpus", "changes", "ledger", "tests/frozen")
CONTRACT_EXPORT_FILES: tuple[str, ...] = ("README.md",)
ADOPT_ALLOWED_PREFIXES: tuple[str, ...] = ("specs/", "corpus/", "changes/", "ledger/", ".github/")
CHG_FILENAME_RE = re.compile(r"^CHG-[A-Za-z0-9._-]+\.ya?ml$")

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
DEFAULT_TIER2_PATTERNS: tuple[str, ...] = ("src/test/**", "**/src/test/**", "test/**", "tests/**")


def _match_tier_glob(rel_path: str, pattern: str) -> bool:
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
    return any(_match_tier_glob(p, pat) for pat in (*DEFAULT_TIER1_PATTERNS, *tier1_extra))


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
    return any(_match_tier_glob(p, pat) for pat in expanded)


class WorkspaceError(RuntimeError):
    """Raised when workspace isolation or git operations fail."""


class ReconReadOnlyViolation(WorkspaceError):
    """Raised when a read-only Recon or Mapper execution mutates its 0444/0555 snapshot workspace."""


@dataclass(frozen=True)
class ContractSyncResult:
    synced: tuple[str, ...] = ()
    rejected: tuple[str, ...] = ()
    forced_proposed: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProtectedCheckResult:
    ok: bool
    violations: tuple[str, ...] = ()
    history_rewritten: bool = False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot_tree(root: Path) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    if not root.is_dir():
        return snapshot
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for filename in sorted(filenames):
            full = Path(dirpath) / filename
            if full.is_symlink():
                continue
            snapshot[full.relative_to(root).as_posix()] = _sha256_file(full)
    return snapshot


def _readonly_tree_fingerprint(root: Path) -> dict[str, tuple[str, int, str]]:
    fp: dict[str, tuple[str, int, str]] = {}
    if not root.exists():
        return fp
    fp["."] = ("dir", os.lstat(root).st_mode & 0o777, "")
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        dp = Path(dirpath)
        for d in dirnames:
            full_d = dp / d
            rel_d = full_d.relative_to(root).as_posix()
            st = os.lstat(full_d)
            if full_d.is_symlink():
                fp[rel_d] = ("symlink", st.st_mode & 0o777, os.readlink(full_d))
            else:
                fp[rel_d] = ("dir", st.st_mode & 0o777, "")
        for fn in sorted(filenames):
            full_f = dp / fn
            rel_f = full_f.relative_to(root).as_posix()
            st = os.lstat(full_f)
            if full_f.is_symlink():
                fp[rel_f] = ("symlink", st.st_mode & 0o777, os.readlink(full_f))
            elif full_f.is_file():
                fp[rel_f] = ("file", st.st_mode & 0o777, _sha256_file(full_f))
            else:
                fp[rel_f] = ("other", st.st_mode & 0o777, "")
    return fp


def _chmod_writable_for_cleanup(root: Path) -> None:
    if not root.exists() or root.is_symlink():
        return
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        for d in dirnames:
            p = dp / d
            if not p.is_symlink():
                try:
                    os.chmod(p, 0o700)
                except OSError:
                    pass
        for fn in filenames:
            p = dp / fn
            if not p.is_symlink():
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass


def _is_safe_rel(rel: str) -> bool:
    if not rel or rel.startswith("/"):
        return False
    return ".." not in PurePosixPath(rel).parts


def _force_chg_proposed(path: Path) -> bool:
    text = path.read_text(encoding="utf-8")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise WorkspaceError(f"invalid YAML in synced change file {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise WorkspaceError(f"synced change file {path.name} must be a YAML mapping")
    if data.get("status") == "proposed":
        return False
    data["status"] = "proposed"
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")
    return True


def compute_contract_digest(
    root: str | Path,
    feature_id: str,
    change_path: str | None = None,
) -> str:
    """Compute deterministic SHA-256 manifest digest over contract files."""
    base = Path(root).resolve()
    entries: list[tuple[str, str]] = []
    for directory in (base / "specs" / feature_id, base / "specs" / "systems", base / "corpus"):
        if not directory.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(directory, followlinks=False):
            dirnames.sort()
            for filename in sorted(filenames):
                full = Path(dirpath) / filename
                if full.is_symlink() or not full.is_file():
                    continue
                entries.append((full.relative_to(base).as_posix(), _sha256_file(full)))
    if change_path:
        chg_file = base / change_path
        if chg_file.is_file() and not chg_file.is_symlink():
            entries.append((change_path.replace("\\", "/"), _sha256_file(chg_file)))
    entries.sort()
    hasher = hashlib.sha256()
    for rel, digest in entries:
        hasher.update(f"{rel}:{digest}\n".encode("utf-8"))
    return hasher.hexdigest()


class WorkspaceManager:
    """Owns worktrees, isolated contract exports, L2 checks, and single-stage commits."""

    def __init__(
        self,
        repo_root: str | Path,
        protected_paths: Sequence[str],
        *,
        integration_branch: str = "factory/integration",
    ) -> None:
        self.repo_root = Path(repo_root).expanduser().resolve()
        cleaned = tuple(p.strip().replace("\\", "/").rstrip("/") for p in protected_paths if p.strip())
        if not cleaned:
            raise WorkspaceError("protected_paths must not be empty")
        self.protected_paths = cleaned
        self.integration_branch = integration_branch

    def _git(self, cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if check and proc.returncode != 0:
            raise WorkspaceError(
                f"git {' '.join(args)} failed in {cwd}: {(proc.stderr or proc.stdout).strip()}"
            )
        return proc

    def current_head(self, cwd: Path | None = None) -> str:
        return self._git(cwd or self.repo_root, "rev-parse", "HEAD").stdout.strip()

    def rev_exists(self, ref: str, cwd: Path | None = None) -> bool:
        return self._git(cwd or self.repo_root, "rev-parse", "--verify", ref, check=False).returncode == 0

    def ensure_integration_branch(self) -> str:
        top_proc = self._git(self.repo_root, "rev-parse", "--show-toplevel")
        toplevel = Path(top_proc.stdout.strip()).resolve()
        if toplevel != self.repo_root:
            try:
                rel_sub = self.repo_root.relative_to(toplevel).as_posix()
            except ValueError:
                rel_sub = self.repo_root.name
            raise WorkspaceError(
                f"{self.repo_root} is a subdirectory of git repository {toplevel}; "
                f"pass --repo {toplevel} and target the subproject via --source {rel_sub}/..."
            )
        if self.rev_exists(f"refs/heads/{self.integration_branch}"):
            return self._git(self.repo_root, "rev-parse", f"refs/heads/{self.integration_branch}").stdout.strip()
        head = self.current_head()
        self._git(self.repo_root, "branch", self.integration_branch, head)
        return head

    def create_worktree(self, dest: str | Path, ref: str, *, branch: str | None = None) -> Path:
        target = Path(dest).resolve()
        if target.exists():
            self.remove_worktree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if branch:
            self._git(self.repo_root, "worktree", "add", "-B", branch, str(target), ref)
        else:
            self._git(self.repo_root, "worktree", "add", "--detach", str(target), ref)
        return target

    def remove_worktree(self, dest: str | Path) -> None:
        target = Path(dest).resolve()
        if target.exists():
            self._git(self.repo_root, "worktree", "remove", "--force", str(target), check=False)
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
        self._git(self.repo_root, "worktree", "prune", check=False)

    def export_contract_workspace(
        self,
        src_root: str | Path,
        dest: str | Path,
        *,
        request_text: str | None = None,
    ) -> dict[str, str]:
        """Export an allowlisted copy (NO .git, NO .factory, NO implementation src/)."""
        src = Path(src_root).resolve()
        target = Path(dest).resolve()
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True, exist_ok=True)

        for rel_dir in CONTRACT_EXPORT_DIRS:
            src_dir = src / rel_dir
            if src_dir.is_dir():
                dst_dir = target / rel_dir
                dst_dir.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src_dir, dst_dir, symlinks=False, ignore_dangling_symlinks=True)

        for rel_file in CONTRACT_EXPORT_FILES:
            src_file = src / rel_file
            if src_file.is_file() and not src_file.is_symlink():
                dst_file = target / rel_file
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)

        snapshot = _snapshot_tree(target)
        if request_text is not None:
            (target / "REQUEST.md").write_text(request_text, encoding="utf-8", newline="\n")
        return snapshot

    def export_readonly_recon_workspace(
        self,
        src_root: str | Path,
        dest: str | Path,
        rel_files: Sequence[str],
    ) -> dict[str, tuple[str, int, str]]:
        """Export indexed files (NO .git, NO .factory, NO binaries/symlinks) with 0444/0555 permissions."""
        src = Path(src_root).resolve()
        target = Path(dest).resolve()
        if target.exists():
            self.cleanup_readonly_recon_workspace(target)
        target.mkdir(parents=True, exist_ok=True)

        for raw_rel in sorted(dict.fromkeys(rel_files)):
            rel = raw_rel.strip().replace("\\", "/").lstrip("./")
            if not _is_safe_rel(rel) or rel.startswith((".git/", ".factory/")):
                continue
            src_file = src / rel
            if src_file.is_symlink() or not src_file.is_file():
                continue
            try:
                src_file.resolve().relative_to(src)
            except ValueError:
                continue
            dst_file = target / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_file, dst_file)

        all_dirs: list[Path] = []
        for dirpath, _dirnames, filenames in os.walk(target, topdown=False, followlinks=False):
            dp = Path(dirpath)
            for fn in filenames:
                os.chmod(dp / fn, 0o444)
            all_dirs.append(dp)
        for dp in all_dirs:
            os.chmod(dp, 0o555)
        return _readonly_tree_fingerprint(target)

    def verify_readonly_recon_workspace(
        self,
        dest: str | Path,
        baseline_fp: dict[str, tuple[str, int, str]],
    ) -> None:
        """Fail-closed if any file, directory, symlink, or permission bit changed in the readonly snapshot."""
        target = Path(dest).resolve()
        after_fp = _readonly_tree_fingerprint(target)
        if after_fp == baseline_fp:
            return
        diffs: list[str] = []
        all_keys = sorted(set(baseline_fp) | set(after_fp))
        for k in all_keys:
            b = baseline_fp.get(k)
            a = after_fp.get(k)
            if b is None:
                diffs.append(f"created {k!r}")
            elif a is None:
                diffs.append(f"deleted {k!r}")
            elif b != a:
                if b[1] != a[1]:
                    diffs.append(f"chmod {k!r} ({oct(b[1])} -> {oct(a[1])})")
                else:
                    diffs.append(f"modified {k!r}")
        raise ReconReadOnlyViolation(
            f"read-only Recon/Mapper workspace was mutated ({len(diffs)} change(s)): {', '.join(diffs[:8])}"
        )

    def cleanup_readonly_recon_workspace(self, dest: str | Path) -> None:
        target = Path(dest).resolve()
        if not target.exists():
            return
        _chmod_writable_for_cleanup(target)
        shutil.rmtree(target, ignore_errors=True)

    def _is_contract_writable(
        self,
        rel: str,
        *,
        target_feature: str,
        allowed_change_path: str | None = None,
        initial_snapshot: dict[str, str] | None = None,
        allow_test_and_skeleton: bool = False,
        dst_root: Path | None = None,
    ) -> bool:
        if not _is_safe_rel(rel):
            return False
        if rel.startswith(("tests/frozen/", "ledger/", ".git/", ".factory/")) or rel in (
            "tests/frozen", "ledger", ".git", ".factory", "REQUEST.md",
        ):
            return False
        if rel.startswith("specs/systems/") or rel.startswith(f"specs/{target_feature}/"):
            return True
        if rel.startswith("corpus/"):
            if rel.startswith(f"corpus/{target_feature}/"):
                return True
            if initial_snapshot is not None and rel in initial_snapshot:
                return False
            return True
        posix = PurePosixPath(rel)
        if len(posix.parts) == 2 and posix.parts[0] == "changes" and CHG_FILENAME_RE.match(posix.parts[1]):
            return allowed_change_path is None or rel == allowed_change_path.replace("\\", "/")
        if allow_test_and_skeleton and not is_tier1_path(rel):
            norm_slash = f"/{rel.lstrip('/')}"
            if "/src/main/" in norm_slash:
                return True
            if is_tier2_path(rel):
                # Commit 1 may add/revise NEW Tier-2 test files, never overwrite existing baseline Tier-2 tests.
                if dst_root is None:
                    return True
                if (dst_root / ".git").exists():
                    in_head = self._git(dst_root, "cat-file", "-e", f"HEAD:{rel}", check=False)
                    return in_head.returncode != 0
                return not (dst_root / rel).exists()
        return False

    def sync_contract_back(
        self,
        contract_ws: str | Path,
        target_root: str | Path,
        initial_snapshot: dict[str, str],
        *,
        target_feature: str,
        allowed_change_path: str | None = None,
        allow_test_and_skeleton: bool = False,
    ) -> ContractSyncResult:
        ws = Path(contract_ws).resolve()
        dst_root = Path(target_root).resolve()
        synced: list[str] = []
        rejected: list[str] = []
        forced_proposed: list[str] = []

        for dirpath, dirnames, filenames in os.walk(ws, followlinks=False):
            dirnames.sort()
            safe_dirs: list[str] = []
            for dname in dirnames:
                full_dir = Path(dirpath) / dname
                if full_dir.is_symlink():
                    rejected.append(full_dir.relative_to(ws).as_posix())
                else:
                    safe_dirs.append(dname)
            dirnames[:] = safe_dirs

            for filename in sorted(filenames):
                full_path = Path(dirpath) / filename
                rel = full_path.relative_to(ws).as_posix()
                if rel == "REQUEST.md":
                    continue
                if full_path.is_symlink():
                    rejected.append(rel)
                    continue
                if initial_snapshot.get(rel) == _sha256_file(full_path):
                    continue
                if not self._is_contract_writable(
                    rel,
                    target_feature=target_feature,
                    allowed_change_path=allowed_change_path,
                    initial_snapshot=initial_snapshot,
                    allow_test_and_skeleton=allow_test_and_skeleton,
                    dst_root=dst_root,
                ):
                    rejected.append(rel)
                    continue
                dest = (dst_root / rel).resolve()
                try:
                    dest.relative_to(dst_root)
                except ValueError:
                    rejected.append(rel)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(full_path, dest)
                posix = PurePosixPath(rel)
                if len(posix.parts) == 2 and posix.parts[0] == "changes" and CHG_FILENAME_RE.match(posix.parts[1]):
                    if _force_chg_proposed(dest):
                        forced_proposed.append(rel)
                synced.append(rel)

        return ContractSyncResult(
            synced=tuple(sorted(synced)),
            rejected=tuple(sorted(rejected)),
            forced_proposed=tuple(sorted(forced_proposed)),
        )

    def _load_manifest_tier1_files(self, wt: Path) -> list[str]:
        frozen_dir = wt / "tests" / "frozen"
        if not frozen_dir.is_dir():
            return []
        tier1_files: set[str] = set()
        for mf in sorted(frozen_dir.iterdir()):
            if not mf.is_file():
                continue
            if mf.name == "manifest.json" or mf.name.endswith(".manifest.json"):
                try:
                    data = json.loads(mf.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(data, dict) and data.get("schema_version") == 2:
                    digests = data.get("tier1_digests")
                    if isinstance(digests, dict):
                        tier1_files.update(str(k).replace("\\", "/") for k in digests)
        return sorted(tier1_files)

    def check_tier1_paths(
        self,
        worktree: str | Path,
        base_commit: str,
        *,
        tier1_extra: Sequence[str] = (),
    ) -> tuple[str, ...]:
        """Tier-1: strictly read-only (forbids A/M/D/R and untracked files)."""
        wt = Path(worktree).resolve()
        mf_files = self._load_manifest_tier1_files(wt)
        candidates: set[str] = set()
        for cmd in (
            ("diff", "--name-only", "-z", base_commit),
            ("ls-files", "--others", "--exclude-standard", "-z"),
        ):
            proc = self._git(wt, *cmd)
            for item in proc.stdout.split("\0"):
                if item and not item.startswith(".factory/runs/"):
                    candidates.add(item)
        return tuple(sorted(
            p for p in candidates
            if is_tier1_path(p, tier1_extra=tier1_extra, manifest_tier1_files=mf_files)
        ))

    def check_tier2_paths(
        self,
        worktree: str | Path,
        base_commit: str,
        *,
        tier1_extra: Sequence[str] = (),
        approved_test_edits: Sequence[str] = (),
        tier2_patterns: Sequence[str] = DEFAULT_TIER2_PATTERNS,
    ) -> tuple[str, ...]:
        """Tier-2: existing files read-only (forbids M/D/C/R), new files (A) allowed."""
        wt = Path(worktree).resolve()
        mf_files = self._load_manifest_tier1_files(wt)
        approved_set = {p.replace("\\", "/").lstrip("./") for p in approved_test_edits}
        proc = self._git(wt, "diff", "--name-only", "--diff-filter=MDCR", "-z", base_commit)
        violations = {
            item for item in proc.stdout.split("\0")
            if item
            and not item.startswith(".factory/runs/")
            and is_tier2_path(
                item,
                tier1_extra=tier1_extra,
                manifest_tier1_files=mf_files,
                tier2_patterns=tier2_patterns,
            )
            and item.replace("\\", "/").lstrip("./") not in approved_set
        }
        return tuple(sorted(violations))

    def check_dual_tier_guardrails(
        self,
        worktree: str | Path,
        base_commit: str,
        *,
        tier1_extra: Sequence[str] = (),
        approved_test_edits: Sequence[str] = (),
    ) -> ProtectedCheckResult:
        """Combined Tier-1 (strict A/M/D/R/untracked) + Tier-2 (M/D/C/R only) check."""
        wt = Path(worktree).resolve()
        anc = self._git(wt, "merge-base", "--is-ancestor", base_commit, "HEAD", check=False)
        if anc.returncode != 0:
            return ProtectedCheckResult(
                ok=False,
                violations=("<HEAD does not descend from contract commit>",),
                history_rewritten=True,
            )
        t1 = self.check_tier1_paths(wt, base_commit, tier1_extra=tier1_extra)
        t2 = self.check_tier2_paths(
            wt, base_commit,
            tier1_extra=tier1_extra,
            approved_test_edits=approved_test_edits,
        )
        violations = tuple(
            [f"tier1:{p}" for p in t1] + [f"tier2:{p}" for p in t2]
        )
        return ProtectedCheckResult(ok=not violations, violations=violations, history_rewritten=False)

    def check_protected_paths(self, worktree: str | Path, base_commit: str) -> ProtectedCheckResult:
        """L2 check: protected paths must be untouched relative to base_commit (diff + untracked + ignored)."""
        wt = Path(worktree).resolve()
        anc = self._git(wt, "merge-base", "--is-ancestor", base_commit, "HEAD", check=False)
        if anc.returncode != 0:
            return ProtectedCheckResult(
                ok=False,
                violations=("<HEAD does not descend from contract commit>",),
                history_rewritten=True,
            )

        violations: set[str] = set()
        for cmd in (
            ("diff", "--name-only", "-z", base_commit, "--", *self.protected_paths),
            ("ls-files", "--others", "--exclude-standard", "-z", "--", *self.protected_paths),
            ("ls-files", "--others", "-i", "--exclude-standard", "-z", "--", *self.protected_paths),
        ):
            proc = self._git(wt, *cmd)
            for item in proc.stdout.split("\0"):
                if item and not item.startswith(".factory/runs/"):
                    violations.add(item)

        ordered = tuple(sorted(violations))
        return ProtectedCheckResult(ok=not ordered, violations=ordered, history_rewritten=False)

    def reset_worktree_hard(self, worktree: str | Path, ref: str) -> None:
        wt = Path(worktree).resolve()
        self._git(wt, "reset", "--hard", ref)
        self._git(wt, "clean", "-fdx")

    def rollback_contract_landing(
        self,
        worktree: str | Path,
        base_ref: str,
        *,
        change_rel_path: str | None = None,
        preserve_dir: str | Path | None = None,
    ) -> Path | None:
        """Roll back a failed contract commit to `base_ref` while preserving generated contract artifacts.

        Unlike `reset_worktree_hard`, this uses `git reset --mixed` so generated `specs/`,
        `corpus/`, `changes/`, and `ledger/` remain intact in the worktree, and optionally
        snapshots all generated artifacts (including `tests/frozen/`) into `preserve_dir`.
        """
        wt = Path(worktree).resolve()
        preserved: Path | None = None
        if preserve_dir is not None:
            dest = Path(preserve_dir).resolve()
            if dest.exists():
                shutil.rmtree(dest)
            dest.mkdir(parents=True, exist_ok=True)
            for rel_dir in ("specs", "corpus", "changes", "ledger", "tests/frozen"):
                src_dir = wt / rel_dir
                if src_dir.is_dir():
                    dst_dir = dest / rel_dir
                    dst_dir.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(src_dir, dst_dir, symlinks=False, ignore_dangling_symlinks=True)
            preserved = dest

        # Undo the failed contract commit without deleting working-tree contract files.
        self._git(wt, "reset", "--mixed", base_ref)

        # Restore `tests/frozen` in the worktree to match `base_ref` so a subsequent retry
        # can re-freeze cleanly (the unlanded frozen copy is preserved in `preserve_dir`).
        frozen_in_base = self._git(wt, "ls-tree", "-r", "--name-only", base_ref, "--", "tests/frozen", check=False)
        self._git(wt, "clean", "-fdx", "--", "tests/frozen", check=False)
        if frozen_in_base.returncode == 0 and frozen_in_base.stdout.strip():
            self._git(wt, "checkout", base_ref, "--", "tests/frozen", check=False)
        else:
            frozen_dir = wt / "tests" / "frozen"
            if frozen_dir.exists():
                shutil.rmtree(frozen_dir, ignore_errors=True)
            tests_dir = wt / "tests"
            if tests_dir.is_dir() and not any(tests_dir.iterdir()):
                tests_in_base = self._git(wt, "ls-tree", "-r", "--name-only", base_ref, "--", "tests", check=False)
                if not (tests_in_base.returncode == 0 and tests_in_base.stdout.strip()):
                    tests_dir.rmdir()

        # Revert CHG status back to `proposed` if commit_contract_single_stage flipped it to `accepted`.
        if change_rel_path:
            chg_file = wt / change_rel_path
            if chg_file.is_file():
                try:
                    data = yaml.safe_load(chg_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("status") == "accepted":
                        data["status"] = "proposed"
                        chg_file.write_text(
                            yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                            encoding="utf-8",
                            newline="\n",
                        )
                except Exception:  # noqa: BLE001 - preserve malformed CHG verbatim for inspection
                    pass

        return preserved

    def checkpoint_attempt(self, worktree: str | Path) -> str:
        return self.current_head(Path(worktree).resolve())

    def rollback_violating_attempt(self, worktree: str | Path, restore_ref: str, contract_commit: str) -> None:
        wt = Path(worktree).resolve()
        self._git(wt, "reset", "--hard", restore_ref)
        self._git(wt, "clean", "-fdx", "--", *self.protected_paths)
        self._git(wt, "clean", "-fd")
        check = self.check_protected_paths(wt, contract_commit)
        if not check.ok or self.check_tier1_paths(wt, contract_commit):
            if check.history_rewritten:
                self._git(wt, "reset", "--hard", contract_commit)
            else:
                self._git(wt, "reset", "--hard", contract_commit)
                self._git(wt, "clean", "-fdx")

    def check_and_revert_adopt_source(self, worktree: str | Path, base_commit: str) -> list[str]:
        wt = Path(worktree).resolve()
        changed: set[str] = set()
        for cmd in (
            ("diff", "--name-only", "-z", base_commit),
            ("ls-files", "--others", "--exclude-standard", "-z"),
        ):
            proc = self._git(wt, *cmd)
            for item in proc.stdout.split("\0"):
                if not item or item.startswith(".factory/runs/"):
                    continue
                if any(item == p.rstrip("/") or item.startswith(p) for p in ADOPT_ALLOWED_PREFIXES):
                    continue
                changed.add(item)

        reverted = sorted(changed)
        for rel in reverted:
            in_base = self._git(wt, "cat-file", "-e", f"{base_commit}:{rel}", check=False)
            if in_base.returncode == 0:
                self._git(wt, "checkout", base_commit, "--", rel)
            else:
                path = wt / rel
                if path.is_file() or path.is_symlink():
                    path.unlink()
                elif path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
        return reverted

    def diff_paths(
        self,
        worktree: str | Path,
        base_ref: str,
        paths: Sequence[str],
        *,
        max_chars: int = 4000,
    ) -> str:
        """Return bounded unified git diff for `paths` against `base_ref`."""
        wt = Path(worktree).resolve()
        if not paths:
            return ""
        proc = self._git(wt, "diff", base_ref, "--", *paths, check=False)
        out = (proc.stdout or "").strip()
        if len(out) > max_chars:
            return out[:max_chars].rstrip() + "\n... (truncated)"
        return out

    def commit_approved_test_edit_chg(
        self,
        worktree: str | Path,
        change_rel_path: str,
        *,
        contract_commit: str,
    ) -> str:
        """Commit human-approved `approved_test_edits` in `changes/CHG-*.yaml` onto `contract_commit`."""
        wt = Path(worktree).resolve()
        if self.current_head(wt) != contract_commit:
            self._git(wt, "reset", "--hard", contract_commit)
        self._git(wt, "add", "--", change_rel_path)
        if self._git(wt, "diff", "--cached", "--quiet", check=False).returncode == 0:
            return self.current_head(wt)
        self._git(wt, "commit", "-m", f"chore(contract): approve Tier-2 test edit in {change_rel_path}")
        return self.current_head(wt)

    def commit_contract_single_stage(
        self,
        worktree: str | Path,
        feature_id: str,
        *,
        change_rel_path: str | None,
        owner: str,
        include_ledger: bool = False,
        include_tests_and_skeleton: bool = False,
    ) -> str:
        """Single-stage contract commit: accept CHG + commit specs, corpus, and frozen suite together."""
        wt = Path(worktree).resolve()
        if change_rel_path:
            change_file = wt / change_rel_path
            if not change_file.is_file():
                raise WorkspaceError(f"missing change file: {change_file}")
            data = yaml.safe_load(change_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise WorkspaceError(f"invalid change file: {change_file}")
            data["status"] = "accepted"
            if not data.get("owner"):
                data["owner"] = owner
            change_file.write_text(
                yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                encoding="utf-8",
                newline="\n",
            )

        candidates = [p for p in ("changes", "specs", "corpus", "tests/frozen") if (wt / p).exists()]
        if include_ledger and (wt / "ledger").exists():
            candidates.append("ledger")
        if include_tests_and_skeleton:
            for cmd in (
                ("diff", "--name-only", "-z", "HEAD"),
                ("ls-files", "--others", "--exclude-standard", "-z"),
            ):
                proc = self._git(wt, *cmd)
                for item in proc.stdout.split("\0"):
                    if not item or item.startswith((".factory/runs/", "tests/frozen/")):
                        continue
                    if is_tier1_path(item):
                        continue
                    norm_slash = f"/{item.lstrip('/')}"
                    if "/src/main/" in norm_slash or is_tier2_path(item):
                        candidates.append(item)
        if not candidates:
            raise WorkspaceError(f"no contract paths found in {wt}")
        self._git(wt, "add", "-A", "--", *dict.fromkeys(candidates))
        self._git(wt, "commit", "--allow-empty", "-m", f"feat(contract): accept and freeze {feature_id}")
        return self.current_head(wt)

    def commit_candidate(
        self,
        worktree: str | Path,
        run_id: str,
        *,
        contract_commit: str,
        feature_id: str | None = None,
    ) -> str:
        """Squash implementation into one clean commit on top of contract_commit."""
        wt = Path(worktree).resolve()
        check = self.check_protected_paths(wt, contract_commit)
        if not check.ok:
            raise WorkspaceError(
                f"refusing to commit candidate with protected-path violations: {', '.join(check.violations)}"
            )
        if self.current_head(wt) != contract_commit:
            self._git(wt, "reset", "--soft", contract_commit)
        self._git(wt, "add", "-A")
        staged_proc = self._git(
            wt, "diff", "--cached", "--name-only", "-z", contract_commit, "--", *self.protected_paths,
        )
        staged_violations = [
            item for item in staged_proc.stdout.split("\0") if item and not item.startswith(".factory/runs/")
        ]
        if staged_violations:
            raise WorkspaceError(f"refusing to commit staged protected-path changes: {', '.join(staged_violations)}")
        if self._git(wt, "diff", "--cached", "--quiet", check=False).returncode == 0:
            raise WorkspaceError("candidate has no implementation changes to commit")
        subject = f"feat: implement {feature_id} ({run_id})" if feature_id else f"feat: implement run {run_id}"
        self._git(wt, "commit", "-m", subject)
        return self.current_head(wt)

    def update_branch_ref(self, branch: str, commit: str) -> None:
        self._git(self.repo_root, "branch", "-f", branch, commit)

    def deliver_candidate(
        self,
        worktree: str | Path,
        candidate_commit: str,
        *,
        mode: str,
        run_id: str,
        title: str,
        body: str,
    ) -> str:
        wt = Path(worktree).resolve()
        if mode == "local-commit":
            return candidate_commit
        branch_name = f"factory/{run_id}"
        self.update_branch_ref(branch_name, candidate_commit)
        if mode == "branch":
            return branch_name
        if mode == "pr":
            self._git(wt, "push", "-u", "origin", branch_name)
            pr_proc = subprocess.run(
                [
                    "gh", "pr", "create",
                    "--base", self.integration_branch,
                    "--head", branch_name,
                    "--title", title,
                    "--body", body,
                ],
                cwd=str(wt),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if pr_proc.returncode != 0:
                raise WorkspaceError(
                    f"gh pr create failed ({pr_proc.returncode}): {(pr_proc.stderr or pr_proc.stdout).strip()}"
                )
            return pr_proc.stdout.strip() or branch_name
        raise WorkspaceError(f"unsupported delivery mode: {mode!r}")
