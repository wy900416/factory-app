"""Git worktree management, contract isolation, and L2 protected-path enforcement."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Sequence

import yaml

CONTRACT_EXPORT_DIRS: tuple[str, ...] = (
    "specs",
    "corpus",
    "changes",
    "ledger",
    "tests/frozen",
)
CONTRACT_EXPORT_FILES: tuple[str, ...] = (
    "README.md",
    "AGENTS.md",
)
ADOPT_ALLOWED_PREFIXES: tuple[str, ...] = (
    "specs/",
    "corpus/",
    "changes/",
    "ledger/",
    "AGENTS.md",
    ".github/",
)
CHG_FILENAME_RE = re.compile(r"^CHG-[A-Za-z0-9._-]+\.ya?ml$")


class WorkspaceError(RuntimeError):
    """Raised when workspace isolation or git operations fail."""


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
            rel = full.relative_to(root).as_posix()
            snapshot[rel] = _sha256_file(full)
    return snapshot


def _is_safe_rel(rel: str) -> bool:
    if not rel or rel.startswith("/"):
        return False
    posix = PurePosixPath(rel)
    if ".." in posix.parts:
        return False
    return True


def _force_chg_proposed(path: Path) -> bool:
    """Force changes/CHG-*.yaml status to `proposed`. Returns True if rewritten."""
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
    rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    path.write_text(rendered, encoding="utf-8", newline="\n")
    return True


def compute_contract_digest(
    root: str | Path,
    feature_id: str,
    change_path: str | None = None,
) -> str:
    """Compute a deterministic SHA-256 manifest digest over the contract files."""
    base = Path(root).resolve()
    entries: list[tuple[str, str]] = []
    targets: list[Path] = [
        base / "specs" / feature_id,
        base / "specs" / "systems",
        base / "corpus",
    ]
    for directory in targets:
        if not directory.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(directory, followlinks=False):
            dirnames.sort()
            for filename in sorted(filenames):
                full = Path(dirpath) / filename
                if full.is_symlink() or not full.is_file():
                    continue
                rel = full.relative_to(base).as_posix()
                entries.append((rel, _sha256_file(full)))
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
    """Owns worktrees, isolated contract exports, L2 checks, and 3-stage commits."""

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

    def current_branch(self, cwd: Path | None = None) -> str:
        proc = self._git(cwd or self.repo_root, "symbolic-ref", "--short", "HEAD", check=False)
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def rev_exists(self, ref: str, cwd: Path | None = None) -> bool:
        return self._git(cwd or self.repo_root, "rev-parse", "--verify", ref, check=False).returncode == 0

    def ensure_integration_branch(self) -> str:
        """Ensure integration_branch exists and return its commit SHA."""
        if self.rev_exists(f"refs/heads/{self.integration_branch}"):
            return self._git(
                self.repo_root, "rev-parse", f"refs/heads/{self.integration_branch}"
            ).stdout.strip()
        head = self.current_head()
        self._git(self.repo_root, "branch", self.integration_branch, head)
        return head

    def create_worktree(
        self,
        dest: str | Path,
        ref: str,
        *,
        branch: str | None = None,
    ) -> Path:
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
            req_path = target / "REQUEST.md"
            req_path.write_text(request_text, encoding="utf-8", newline="\n")
        return snapshot

    def _is_contract_writable(
        self,
        rel: str,
        *,
        target_feature: str,
        allow_other_features: Sequence[str] = (),
        allowed_change_path: str | None = None,
        initial_snapshot: dict[str, str] | None = None,
    ) -> bool:
        if not _is_safe_rel(rel):
            return False
        if rel.startswith("tests/frozen/") or rel == "tests/frozen":
            return False
        if rel.startswith("ledger/") or rel == "ledger":
            return False
        if rel.startswith(".git/") or rel == ".git":
            return False
        if rel.startswith(".factory/") or rel == ".factory":
            return False
        if rel == "REQUEST.md":
            return False
        if rel == "specs/roadmap.md":
            return True
        if rel.startswith("specs/systems/"):
            return True
        if rel.startswith(f"specs/{target_feature}/"):
            return True
        for other in allow_other_features:
            if rel.startswith(f"specs/{other}/"):
                return True
        if rel.startswith("corpus/"):
            # Only allow files under corpus/<target_feature>/ OR brand-new files.
            # Modifying pre-existing shared corpus files is blocked.
            if rel.startswith(f"corpus/{target_feature}/"):
                return True
            if initial_snapshot is not None and rel in initial_snapshot:
                return False
            return True
        posix = PurePosixPath(rel)
        if len(posix.parts) == 2 and posix.parts[0] == "changes" and CHG_FILENAME_RE.match(posix.parts[1]):
            if allowed_change_path is not None:
                return rel == allowed_change_path.replace("\\", "/")
            return True
        return False

    def sync_contract_back(
        self,
        contract_ws: str | Path,
        target_root: str | Path,
        initial_snapshot: dict[str, str],
        *,
        target_feature: str,
        allow_other_features: Sequence[str] = (),
        allowed_change_path: str | None = None,
    ) -> ContractSyncResult:
        """Copy only whitelisted contract changes back and force CHG status=proposed."""
        ws = Path(contract_ws).resolve()
        dst_root = Path(target_root).resolve()
        synced: list[str] = []
        rejected: list[str] = []
        forced_proposed: list[str] = []

        for dirpath, dirnames, filenames in os.walk(ws, followlinks=False):
            dirnames.sort()
            # Reject symlinked directories explicitly.
            safe_dirs: list[str] = []
            for dname in dirnames:
                full_dir = Path(dirpath) / dname
                rel_dir = full_dir.relative_to(ws).as_posix()
                if full_dir.is_symlink():
                    rejected.append(rel_dir)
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
                digest = _sha256_file(full_path)
                if initial_snapshot.get(rel) == digest:
                    continue
                if not self._is_contract_writable(
                    rel,
                    target_feature=target_feature,
                    allow_other_features=allow_other_features,
                    allowed_change_path=allowed_change_path,
                    initial_snapshot=initial_snapshot,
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
                if (
                    len(posix.parts) == 2
                    and posix.parts[0] == "changes"
                    and CHG_FILENAME_RE.match(posix.parts[1])
                ):
                    if _force_chg_proposed(dest):
                        forced_proposed.append(rel)
                synced.append(rel)

        return ContractSyncResult(
            synced=tuple(sorted(synced)),
            rejected=tuple(sorted(rejected)),
            forced_proposed=tuple(sorted(forced_proposed)),
        )

    def check_protected_paths(
        self,
        worktree: str | Path,
        base_commit: str,
    ) -> ProtectedCheckResult:
        """L2 check: protected paths must be untouched relative to base_commit."""
        wt = Path(worktree).resolve()
        anc = self._git(wt, "merge-base", "--is-ancestor", base_commit, "HEAD", check=False)
        if anc.returncode != 0:
            return ProtectedCheckResult(
                ok=False,
                violations=("<HEAD does not descend from contract commit>",),
                history_rewritten=True,
            )
        if not self.protected_paths:
            raise WorkspaceError("protected_paths must not be empty")

        violations: set[str] = set()
        diff_proc = self._git(
            wt,
            "diff",
            "--name-only",
            "-z",
            base_commit,
            "--",
            *self.protected_paths,
        )
        for item in diff_proc.stdout.split("\0"):
            if item:
                violations.add(item)

        untracked_proc = self._git(
            wt,
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            *self.protected_paths,
        )
        for item in untracked_proc.stdout.split("\0"):
            if item:
                violations.add(item)

        ignored_proc = self._git(
            wt,
            "ls-files",
            "--others",
            "-i",
            "--exclude-standard",
            "-z",
            "--",
            *self.protected_paths,
        )
        for item in ignored_proc.stdout.split("\0"):
            if item:
                violations.add(item)

        # Ignore only legacy .factory/runs/ read-only entries if present.
        for rel in sorted(violations):
            if rel.startswith(".factory/runs/"):
                violations.discard(rel)

        ordered = tuple(sorted(violations))
        return ProtectedCheckResult(ok=not ordered, violations=ordered, history_rewritten=False)

    def reset_worktree_hard(self, worktree: str | Path, ref: str) -> None:
        """Hard-reset worktree to ref and clean untracked/ignored files."""
        wt = Path(worktree).resolve()
        self._git(wt, "reset", "--hard", ref)
        self._git(wt, "clean", "-fdx")

    def checkpoint_attempt(self, worktree: str | Path, label: str = "pre-attempt") -> str:
        """Capture current HEAD + dirty state so a violating attempt can be reverted cleanly."""
        wt = Path(worktree).resolve()
        return self.current_head(wt)

    def rollback_violating_attempt(
        self,
        worktree: str | Path,
        restore_ref: str,
        contract_commit: str,
    ) -> None:
        """Revert the entire attempt and restore protected paths from contract_commit."""
        wt = Path(worktree).resolve()
        self._git(wt, "reset", "--hard", restore_ref)
        self._git(wt, "clean", "-fdx", "--", *self.protected_paths)
        self._git(wt, "clean", "-fd")
        # Ensure protected paths match contract_commit if restore_ref somehow differed.
        check = self.check_protected_paths(wt, contract_commit)
        if not check.ok:
            if check.history_rewritten:
                self._git(wt, "reset", "--hard", contract_commit)
            else:
                self._git(wt, "checkout", contract_commit, "--", *self.protected_paths)
                self._git(wt, "clean", "-fdx", "--", *self.protected_paths)

    def check_and_revert_adopt_source(
        self,
        worktree: str | Path,
        base_commit: str,
    ) -> list[str]:
        """In ADOPT mode, ensure discovery agent did not modify implementation code."""
        wt = Path(worktree).resolve()
        changed: set[str] = set()
        for cmd in (
            ("diff", "--name-only", "-z", base_commit),
            ("ls-files", "--others", "--exclude-standard", "-z"),
        ):
            proc = self._git(wt, *cmd)
            for item in proc.stdout.split("\0"):
                if not item:
                    continue
                if item.startswith(".factory/runs/"):
                    continue
                if any(
                    item == prefix.rstrip("/") or item.startswith(prefix)
                    for prefix in ADOPT_ALLOWED_PREFIXES
                ):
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

    def commit_approval(
        self,
        worktree: str | Path,
        change_rel_path: str,
        owner: str,
        *,
        extra_paths: Sequence[str] = (),
        author: str | None = None,
    ) -> str:
        """Stage 1 of D6: commit accepted CHG (and optional approved ledger edits)."""
        wt = Path(worktree).resolve()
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
        paths_to_stage = [change_rel_path, *extra_paths]
        self._git(wt, "add", "--", *paths_to_stage)
        change_id = str(data.get("change") or change_file.stem)
        msg = f"chore: accept {change_id} change scope for {data.get('pack', '')}"
        commit_args = ["commit", "--allow-empty", "-m", msg]
        if author:
            commit_args += ["--author", author]
        self._git(wt, *commit_args)
        return self.current_head(wt)

    def commit_contract(
        self,
        worktree: str | Path,
        feature_id: str,
        *,
        paths: Sequence[str] | None = None,
        message: str | None = None,
    ) -> str:
        """Stage 2 of D6: commit specs, corpus, and frozen suite on top of Commit 1."""
        wt = Path(worktree).resolve()
        if paths:
            self._git(wt, "add", "-A", "--", *paths)
        else:
            candidates = [
                p
                for p in ("specs", "corpus", "tests/frozen", "AGENTS.md", ".github")
                if (wt / p).exists()
            ]
            if not candidates:
                raise WorkspaceError(f"no contract paths found in {wt}")
            self._git(wt, "add", "-A", "--", *candidates)
        msg = message or f"feat(contract): land contract and frozen suite for {feature_id}"
        self._git(wt, "commit", "--allow-empty", "-m", msg)
        return self.current_head(wt)

    def commit_candidate(
        self,
        worktree: str | Path,
        run_id: str,
        *,
        contract_commit: str,
        feature_id: str | None = None,
    ) -> str:
        """Stage 3 of D6: squash implementation into one clean commit on top of contract_commit."""
        wt = Path(worktree).resolve()
        check = self.check_protected_paths(wt, contract_commit)
        if not check.ok:
            raise WorkspaceError(
                f"refusing to commit candidate with protected-path violations: {', '.join(check.violations)}"
            )
        # Collapse any commits made by the coding agent down to contract_commit.
        if self.current_head(wt) != contract_commit:
            self._git(wt, "reset", "--soft", contract_commit)
        self._git(wt, "add", "-A")
        # Re-verify staged diff doesn't touch protected paths.
        staged_proc = self._git(
            wt,
            "diff",
            "--cached",
            "--name-only",
            "-z",
            contract_commit,
            "--",
            *self.protected_paths,
        )
        staged_violations = [
            item for item in staged_proc.stdout.split("\0") if item and not item.startswith(".factory/runs/")
        ]
        if staged_violations:
            raise WorkspaceError(
                f"refusing to commit staged protected-path changes: {', '.join(staged_violations)}"
            )
        diff_check = self._git(wt, "diff", "--cached", "--quiet", check=False)
        if diff_check.returncode == 0:
            raise WorkspaceError("candidate has no implementation changes to commit")
        subject = f"feat: implement {feature_id} ({run_id})" if feature_id else f"feat: implement run {run_id}"
        self._git(wt, "commit", "-m", subject)
        return self.current_head(wt)

    def update_branch_ref(self, branch: str, commit: str) -> None:
        """Move or create a local branch ref at commit."""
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
        """Deliver candidate commit via local-commit, branch, or GitHub PR."""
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
                    "gh",
                    "pr",
                    "create",
                    "--base",
                    self.integration_branch,
                    "--head",
                    branch_name,
                    "--title",
                    title,
                    "--body",
                    body,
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
