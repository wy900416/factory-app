"""Shared test helpers: temp git repos, valid bpack contracts, and minimal fake bpack for pin tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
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
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc


def init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Test User")
    git(path, "config", "user.email", "test@example.com")
    (path / "README.md").write_text("# Sample App\n", encoding="utf-8")
    (path / "src").mkdir(exist_ok=True)
    (path / "src" / "app.py").write_text(
        "import sys\n"
        "def run(arg):\n"
        "    return f'echo:{arg}'\n"
        "if __name__ == '__main__':\n"
        "    print(run(sys.argv[1] if len(sys.argv) > 1 else ''))\n",
        encoding="utf-8",
    )
    git(path, "add", "-A")
    git(path, "commit", "-m", "initial commit")
    return path


MINIMAL_FAKE_BP_CLI = r'''
import json
import sys


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if "--version" in args:
        print("bp 0.3.0-fake")
        return 0
    if args and args[0] == "check-contract":
        print(json.dumps({
            "root": ".",
            "features": [],
            "open_questions": [],
            "summary": {"features": 0, "errors": 0, "warnings": 0, "open_questions": 0},
        }))
        return 0
    print(f"unsupported fake command: {args}", file=sys.stderr)
    return 2
'''


def create_fake_bp(dest: Path) -> tuple[Path, str]:
    """Create a minimal git-backed bpack repo for pin/shadowing tests and return (path, commit_sha)."""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "bpack").mkdir(parents=True, exist_ok=True)
    (dest / "bpack" / "__init__.py").write_text('__version__ = "0.3.0-fake"\n', encoding="utf-8")
    (dest / "bpack" / "cli.py").write_text(MINIMAL_FAKE_BP_CLI, encoding="utf-8")
    git(dest, "init", "-b", "main")
    git(dest, "config", "user.name", "BP Test")
    git(dest, "config", "user.email", "bp@example.com")
    git(dest, "add", "-A")
    git(dest, "commit", "-m", "fake bp commit")
    commit = git(dest, "rev-parse", "HEAD").stdout.strip()
    return dest, commit


def write_sample_contract(
    root: Path,
    feature_id: str,
    *,
    pack_name: str = "sample/cli",
    version: int = 1,
    boundary_name: str = "sample",
    source: str = "src/app.py",
    change_id: str = "CHG-1",
    change_status: str = "proposed",
    expected_stdout: str = "echo:hello\n",
    include_holdout: bool = False,
    open_question: str | None = None,
) -> None:
    """Populate a real-bpack-valid contract inside root/specs/<feature_id>/ and changes/<change_id>.yaml."""
    sys_dir = root / "specs" / "systems"
    sys_dir.mkdir(parents=True, exist_ok=True)
    boundary_doc = {
        "system": boundary_name,
        "version": 1,
        "owner": "tony",
        "declared_at": "2026-12-23",
        "faces": {
            "upstream": [
                {
                    "protocol": "cli",
                    "operations": ["run"],
                    "auth": "none",
                }
            ],
            "user": [
                {
                    "surface": "terminal",
                    "observables": ["stdout", "stderr", "exit_code"],
                }
            ],
            "downstream": [],
        },
        "outcomes": {"ok": "exit 0"},
        "state": {
            "files": {
                "mode": "read-only",
                "paths": "per trace, from state.paths",
                "reset": "none",
            }
        },
        "env": {"clock": {"mode": "real"}, "network": "none"},
        "comparators": [
            {"path": "exit_code", "mode": "exact"},
            {"path": "stdout", "mode": "exact"},
            {"path": "stderr", "mode": "exact"},
        ],
        "exclude": [],
        "unknowns": [],
    }
    (sys_dir / f"{boundary_name}.boundary.yaml").write_text(
        yaml.safe_dump(boundary_doc, sort_keys=False), encoding="utf-8"
    )

    fdir = root / "specs" / feature_id
    fdir.mkdir(parents=True, exist_ok=True)
    oq_section = f"- [ ] {open_question}\n" if open_question else "- [x] None.\n"
    (fdir / "spec.md").write_text(
        f"---\nfeature: {feature_id}\ntitle: Sample\nowner: tony\n---\n"
        f"# Feature: Sample\n\n## Open questions\n{oq_section}",
        encoding="utf-8",
    )
    (fdir / "tasks.md").write_text("# Tasks\n\n- [ ] T001 implement src/app.py (FR-001)\n", encoding="utf-8")

    examples = ["TR-0001"]
    traces: list[dict[str, Any]] = [
        {
            "id": "TR-0001",
            "behavior": "BEH-SAMPLE-001",
            "boundary": f"{boundary_name}@1",
            "outcome": "ok",
            "inbound": {"argv": ["hello"]},
            "state": {"paths": []},
            "env": {"clock": "2026-01-01T00:00:00Z"},
            "outbound": {"exit_code": 0, "stdout": expected_stdout, "stderr": ""},
            "source": "hand",
        }
    ]
    if include_holdout:
        traces.append(
            {
                "id": "TR-0002",
                "behavior": "BEH-SAMPLE-001",
                "boundary": f"{boundary_name}@1",
                "outcome": "ok",
                "inbound": {"argv": ["secret"]},
                "state": {"paths": []},
                "env": {"clock": "2026-01-01T00:00:00Z"},
                "outbound": {"exit_code": 0, "stdout": "echo:secret\n", "stderr": ""},
                "source": "hand",
                "holdout": True,
            }
        )
        examples.append("TR-0002")

    pack_doc: dict[str, Any] = {
        "pack": pack_name,
        "version": version,
        "boundary": f"{boundary_name}@1",
        "owner": "tony",
        "updated_at": "2026-12-23",
        "behaviors": [
            {
                "id": "BEH-SAMPLE-001",
                "title": "Echo input argument",
                "requirements": ["FR-001"],
                "examples": examples,
                "given": "an input string argument is provided",
                "when": "the CLI runs with that argument",
                "then": "stdout prints echo:<arg> and exits 0",
                "comparators": ["exit_code", "stdout", "stderr"],
                "invariants": [],
                "since": f"{pack_name}@{version}",
            }
        ],
    }
    (fdir / "behaviors.yaml").write_text(yaml.safe_dump(pack_doc, sort_keys=False), encoding="utf-8")
    (fdir / "corpus.jsonl").write_text(
        "\n".join(json.dumps(t) for t in traces) + "\n",
        encoding="utf-8",
    )
    (fdir / "runner.yaml").write_text(
        yaml.safe_dump({"source": source, "root": ".", "commands": ["run"]}, sort_keys=False),
        encoding="utf-8",
    )

    chg_dir = root / "changes"
    chg_dir.mkdir(parents=True, exist_ok=True)
    chg_doc = {
        "change": change_id,
        "pack": f"{pack_name}@{version}",
        "boundary": f"{boundary_name}@1",
        "behaviors": ["BEH-SAMPLE-001"],
        "reason": "sample contract",
        "owner": "tony",
        "status": change_status,
        "declared_at": "2026-12-23",
    }
    (chg_dir / f"{change_id}.yaml").write_text(yaml.safe_dump(chg_doc, sort_keys=False), encoding="utf-8")


class TempWorkspace:
    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="factory-test-"))
        self.state_dir = self.tmp / "factory-state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._prev_state_dir = os.environ.get("FACTORY_STATE_DIR")
        os.environ["FACTORY_STATE_DIR"] = str(self.state_dir)

    def cleanup(self) -> None:
        if self._prev_state_dir is None:
            os.environ.pop("FACTORY_STATE_DIR", None)
        else:
            os.environ["FACTORY_STATE_DIR"] = self._prev_state_dir
        for child in self.tmp.iterdir():
            if (child / ".git").is_dir():
                git(child, "worktree", "prune", check=False)
        shutil.rmtree(self.tmp, ignore_errors=True)
