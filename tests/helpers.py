"""Shared test helpers: temp git repos and realistic fake behavior-pack CLI."""

from __future__ import annotations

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


FAKE_BP_MAIN = r'''
import json
import os
import re
import subprocess
import sys
from pathlib import Path
import yaml

def _arg(args, name, default=None):
    if name in args:
        idx = args.index(name)
        if idx + 1 < len(args):
            return args[idx + 1]
    return default

def _exec_py(script_path, argv):
    proc = subprocess.run(
        [sys.executable, str(script_path), *argv],
        capture_output=True,
        text=True,
        check=False,
    )
    return {"exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

def _load_corpus(path):
    rows = []
    if not path.is_file():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows

def _eval_feature(root, feature_id, *, corpus_override=None, source_override=None):
    fdir = root / "specs" / feature_id
    corpus_path = Path(corpus_override) if corpus_override else (fdir / "corpus.jsonl")
    runner_path = fdir / "runner.yaml"
    runner = yaml.safe_load(runner_path.read_text(encoding="utf-8")) if runner_path.is_file() else {}
    src = source_override or (runner or {}).get("source", "src/app.py")
    src_path = Path(src) if Path(src).is_absolute() else (root / src)
    rows = _load_corpus(corpus_path)
    results = []
    clean = 0
    regression = 0
    for row in rows:
        argv = (row.get("inbound") or {}).get("argv") or []
        exp = row.get("outbound") or {}
        act = _exec_py(src_path, [str(a) for a in argv])
        diffs = []
        for key in ("exit_code", "stdout", "stderr"):
            if key in exp and exp[key] != act[key]:
                diffs.append({"path": key, "expected": exp[key], "actual": act[key], "detail": f"{key} mismatch"})
        if diffs:
            regression += 1
            results.append({"trace": row["id"], "behavior": row.get("behavior", ""), "class": "regression", "action": "block", "differences": diffs})
        else:
            clean += 1
            results.append({"trace": row["id"], "behavior": row.get("behavior", ""), "class": "clean", "action": "pass", "differences": []})
    return {
        "exit_code": 1 if regression else 0,
        "summary": {"clean": clean, "regression": regression, "declared change": 0, "ambiguity": 0, "known deviation": 0},
        "results": results,
    }

def _run_protect(root, base, head):
    errors = []
    diff = subprocess.run(["git", "diff", "--name-only", base, head], cwd=str(root), capture_output=True, text=True, check=False)
    changed = [p for p in diff.stdout.splitlines() if p]
    for p in changed:
        if p.startswith("changes/") and p.endswith((".yaml", ".yml")):
            show = subprocess.run(["git", "show", f"{head}:{p}"], cwd=str(root), capture_output=True, text=True, check=False)
            if show.returncode == 0:
                doc = yaml.safe_load(show.stdout) or {}
                in_base = subprocess.run(["git", "cat-file", "-e", f"{base}:{p}"], cwd=str(root), check=False)
                if in_base.returncode != 0 and doc.get("status") == "accepted":
                    errors.append(f"{p}: candidate cannot accept its own change scope")
    # If new suite added, require accepted CHG on base.
    new_suites = {
        "/".join(Path(p).parts[:3])
        for p in changed
        if len(Path(p).parts) >= 4 and Path(p).parts[0] == "tests" and Path(p).parts[1] == "frozen"
    }
    if new_suites:
        ls = subprocess.run(["git", "ls-tree", "-r", "--name-only", base, "--", "changes"], cwd=str(root), capture_output=True, text=True, check=False)
        accepted_packs = set()
        for cp in ls.stdout.splitlines():
            if not cp.endswith((".yaml", ".yml")):
                continue
            raw = subprocess.run(["git", "show", f"{base}:{cp}"], cwd=str(root), capture_output=True, text=True, check=False)
            doc = yaml.safe_load(raw.stdout) or {}
            if doc.get("status") == "accepted" and doc.get("pack"):
                accepted_packs.add(str(doc["pack"]))
        for suite_dir in sorted(new_suites):
            m = subprocess.run(["git", "show", f"{head}:{suite_dir}/manifest.json"], cwd=str(root), capture_output=True, text=True, check=False)
            pack_ref = json.loads(m.stdout).get("pack", "") if m.returncode == 0 else ""
            if pack_ref not in accepted_packs:
                errors.append(f"{suite_dir}: missing accepted change scope for {pack_ref!r} on base")
    return {"base": base, "head": head, "ok": not errors, "errors": errors, "warnings": [], "requires_review": []}

def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if "--version" in args:
        print("bp 0.2.0-fake")
        return 0
    cmd = args[0] if args else ""
    if cmd == "adopt":
        root = Path(_arg(args, "--root", ".")).resolve()
        owner = _arg(args, "--owner", "unassigned")
        (root / "specs" / "systems").mkdir(parents=True, exist_ok=True)
        const = root / "specs" / "constitution.md"
        if not const.is_file():
            const.write_text(f"---\nowner: {owner}\n---\n# Constitution\n", encoding="utf-8")
        road = root / "specs" / "roadmap.md"
        if not road.is_file():
            road.write_text("# Roadmap\n\n| Phase | Feature | Status |\n|---|---|---|\n", encoding="utf-8")
        print(json.dumps({"root": str(root), "owner": owner, "changes": []}))
        return 0
    if cmd == "spec":
        sub = args[1]
        root = Path(_arg(args, "--root", ".")).resolve()
        if sub == "new":
            title = args[2]
            specs = root / "specs"
            existing = [int(p.name[:3]) for p in specs.iterdir() if p.is_dir() and re.match(r"^\d{3}-", p.name)]
            num = max(existing, default=0) + 1
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "feature"
            fid = f"{num:03d}-{slug}"
            fdir = specs / fid
            fdir.mkdir(parents=True, exist_ok=True)
            (fdir / "spec.md").write_text(f"---\nfeature: {fid}\ntitle: {title}\nstatus: draft\n---\n# Feature: {title}\n\n## Open questions\n", encoding="utf-8")
            (fdir / "tasks.md").write_text("# Tasks\n\n- [ ] T001 implement\n", encoding="utf-8")
            road = specs / "roadmap.md"
            if road.is_file():
                road.write_text(road.read_text(encoding="utf-8").rstrip() + f"\n| 1 | {fid} | draft |\n", encoding="utf-8")
            print(f"created {fdir}")
            return 0
        if sub == "status":
            fid, status = args[2], args[3]
            spec = root / "specs" / fid / "spec.md"
            txt = spec.read_text(encoding="utf-8")
            txt = re.sub(r"^status:.*$", f"status: {status}", txt, count=1, flags=re.M)
            spec.write_text(txt, encoding="utf-8")
            road = root / "specs" / "roadmap.md"
            if road.is_file():
                rtxt = road.read_text(encoding="utf-8")
                rtxt = re.sub(rf"(\|\s*\d+\s*\|\s*{re.escape(fid)}\s*\|\s*)[^|]+(\|)", rf"\g<1>{status} \g<2>", rtxt)
                road.write_text(rtxt, encoding="utf-8")
            return 0
        if sub == "prompt":
            stage, fid = args[2], args[3]
            print(f"# Prompt stage={stage} feature={fid}")
            return 0
        if sub == "check":
            cleaned = []
            skip = False
            for a in args[2:]:
                if skip:
                    skip = False
                    continue
                if a == "--root":
                    skip = True
                    continue
                if a.startswith("--"):
                    continue
                cleaned.append(a)
            specs = root / "specs"
            fids = cleaned or sorted(p.name for p in specs.iterdir() if p.is_dir() and re.match(r"^\d{3}-", p.name))
            feat_reports = []
            all_oqs = []
            total_errors = 0
            for fid in fids:
                fdir = specs / fid
                issues = []
                if not (fdir / "behaviors.yaml").is_file():
                    issues.append({"level": "error", "code": "missing_behaviors", "message": f"{fid}: missing behaviors.yaml"})
                if not (fdir / "corpus.jsonl").is_file():
                    issues.append({"level": "error", "code": "missing_corpus", "message": f"{fid}: missing corpus.jsonl"})
                f_oqs = []
                spec_md = fdir / "spec.md"
                if spec_md.is_file():
                    for lineno, line in enumerate(spec_md.read_text(encoding="utf-8").splitlines(), 1):
                        m = re.match(r"^\s*(?:[-*]|\d+\.)\s+\[\s\]\s+(.*\S)\s*$", line)
                        if m:
                            oq = {"id": f"OQ-{len(f_oqs)+1:03d}", "location": f"specs/{fid}/spec.md:{lineno}", "question": m.group(1).strip()}
                            f_oqs.append(oq)
                            all_oqs.append({"feature": fid, **oq})
                errs = sum(1 for i in issues if i["level"] == "error")
                total_errors += errs
                feat_reports.append({"feature": fid, "issues": issues, "open_questions": f_oqs, "errors": errs, "warnings": 0})
            print(json.dumps({"root": str(root), "constitution": {"issues": []}, "roadmap": {"issues": []}, "features": feat_reports, "open_questions": all_oqs, "summary": {"features": len(fids), "errors": total_errors, "warnings": 0, "open_questions": len(all_oqs)}}))
            return 1 if total_errors else 0
    if cmd == "discover":
        fid = _arg(args, "--feature")
        src = _arg(args, "--source")
        print(f"# Discover feature={fid} source={src}")
        return 0
    if cmd == "freeze":
        root = Path(_arg(args, "--root", ".")).resolve()
        fid = _arg(args, "--feature")
        out = _arg(args, "--out")
        fdir = root / "specs" / fid
        pack = yaml.safe_load((fdir / "behaviors.yaml").read_text(encoding="utf-8"))
        suite_name = f"{pack['pack'].replace('/', '.')}@{pack['version']}"
        dest = Path(out).resolve() if out else (root / "tests" / "frozen" / suite_name)
        dest.mkdir(parents=True, exist_ok=True)
        corpus = _load_corpus(fdir / "corpus.jsonl")
        manifest = {"suite_id": suite_name, "pack": f"{pack['pack']}@{pack['version']}", "boundary": pack.get("boundary"), "cases": corpus}
        (dest / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        print(f"froze {suite_name} at {dest}")
        return 0
    if cmd == "check":
        root = Path(_arg(args, "--root", ".")).resolve()
        fid = _arg(args, "--feature")
        corpus_override = _arg(args, "--corpus")
        source_override = _arg(args, "--source")
        if fid:
            res = _eval_feature(root, fid, corpus_override=corpus_override, source_override=source_override)
        else:
            pack_path = Path(_arg(args, "--pack"))
            res = _eval_feature(root, pack_path.parent.name, corpus_override=corpus_override, source_override=source_override)
        print(json.dumps(res))
        return res["exit_code"]
    if cmd == "reconcile":
        print("reconcile ok")
        return 0
    if cmd == "regen":
        fid = _arg(args, "--feature")
        print(f"# Regen prompt for {fid}")
        return 0
    if cmd == "diff":
        suite_dir = Path(_arg(args, "--suite")).resolve()
        manifest = json.loads((suite_dir / "manifest.json").read_text(encoding="utf-8"))
        impls = {}
        for i, a in enumerate(args):
            if a == "--impl" and i + 1 < len(args):
                name, path = args[i + 1].split("=", 1)
                impls[name] = Path(path)
        names = list(impls)
        divergences = []
        beh_set = set()
        for case in manifest.get("cases") or []:
            argv = [str(x) for x in (case.get("inbound") or {}).get("argv") or []]
            a_res = _exec_py(impls[names[0]], argv)
            b_res = _exec_py(impls[names[1]], argv)
            if a_res != b_res:
                beh_set.add(case.get("behavior", ""))
                divergences.append({
                    "trace": case.get("id", ""),
                    "behavior": case.get("behavior", ""),
                    "pairs": [{"left": names[0], "right": names[1], "differences": [f"expected {a_res} vs {b_res}"]}],
                })
        total_beh = len({c.get("behavior", "") for c in manifest.get("cases") or []}) or 1
        out = {
            "suite": manifest.get("suite_id"),
            "implementations": names,
            "cases": len(manifest.get("cases") or []),
            "behaviors": total_beh,
            "divergent_cases": len(divergences),
            "divergent_behaviors": sorted(beh_set),
            "ambiguity_rate": round(len(beh_set) / total_beh, 4),
            "divergences": divergences,
        }
        print(json.dumps(out))
        return 1 if divergences else 0
    if cmd == "protect":
        root = Path(_arg(args, "--root", ".")).resolve()
        pre_app = _arg(args, "--pre-approval")
        approval = _arg(args, "--approval")
        base = _arg(args, "--base")
        head = _arg(args, "--head", "HEAD")
        if pre_app and approval:
            res = _run_protect(root, approval, base if base else head)
            seg1 = subprocess.run(["git", "diff", "--name-only", pre_app, approval], cwd=str(root), capture_output=True, text=True, check=False)
            for p in seg1.stdout.splitlines():
                if p and not re.match(r"^changes/CHG-[A-Za-z0-9._-]+\.ya?ml$", p):
                    res["errors"].append(f"approval segment forbidden change: {p}")
            if base and base != head:
                seg3 = subprocess.run(["git", "diff", "--name-only", base, head], cwd=str(root), capture_output=True, text=True, check=False)
                for p in seg3.stdout.splitlines():
                    if p.startswith(("specs/", "tests/frozen/", "changes/", "ledger/", "corpus/")):
                        res["errors"].append(f"candidate segment forbidden change: {p}")
            res["ok"] = not res["errors"]
        else:
            res = _run_protect(root, base, head)
        print(json.dumps(res))
        return 0 if res["ok"] else 1
    if cmd == "gate":
        root = Path(_arg(args, "--root", ".")).resolve()
        base = _arg(args, "--base")
        head = _arg(args, "--head")
        holdout = _arg(args, "--holdout")
        checkout_head = "--checkout-head" in args
        req_features = []
        for i, a in enumerate(args):
            if a == "--feature" and i + 1 < len(args):
                req_features.append(args[i + 1])

        tmp_export = None
        exec_root = root
        if checkout_head and head:
            import io, tarfile, tempfile
            tmp_export = tempfile.TemporaryDirectory(prefix="fake-bp-head-")
            exec_root = Path(tmp_export.name)
            arch = subprocess.run(["git", "archive", "--format=tar", head], cwd=str(root), capture_output=True, check=False)
            if arch.returncode == 0 and arch.stdout:
                with tarfile.open(fileobj=io.BytesIO(arch.stdout), mode="r:") as tf:
                    tf.extractall(exec_root)

        try:
            checks = []
            if base:
                prot = _run_protect(root, base, head or "HEAD")
                checks.append({"name": "protect", "ok": prot["ok"], "detail": f"{len(prot['errors'])} error(s)", "errors": prot["errors"]})
            specs = exec_root / "specs"
            fids = sorted(p.name for p in specs.iterdir() if p.is_dir() and re.match(r"^\d{3}-", p.name)) if specs.is_dir() else []
            spec_errs = []
            for fid in fids:
                if not (specs / fid / "behaviors.yaml").is_file():
                    spec_errs.append(f"{fid}: missing behaviors.yaml")
            checks.append({"name": "spec-check", "ok": not spec_errs, "detail": f"{len(fids)} feature(s)", "errors": spec_errs})
            road = specs / "roadmap.md"
            targets = []
            if road.is_file():
                for line in road.read_text(encoding="utf-8").splitlines():
                    if "|" in line and "accepted" in line.lower():
                        parts = [p.strip(" `*") for p in line.strip("| ").split("|")]
                        if len(parts) >= 3 and parts[2].lower() == "accepted":
                            targets.append(parts[1])
            for fid in req_features:
                if fid not in targets:
                    targets.append(fid)
            for fid in targets:
                if (specs / fid / "behaviors.yaml").is_file():
                    ev = _eval_feature(exec_root, fid)
                    errs = [f"{r['trace']} ({r['behavior']}): regression" for r in ev["results"] if r["class"] == "regression"]
                    checks.append({"name": f"check:{fid}", "ok": ev["exit_code"] == 0, "detail": f"{ev['summary']['clean']} clean, {ev['summary']['regression']} regression", "errors": errs})
                    checks.append({"name": f"reconcile:{fid}", "ok": True, "detail": "ok", "errors": []})
                    pack = yaml.safe_load((specs / fid / "behaviors.yaml").read_text(encoding="utf-8"))
                    sname = f"{pack['pack'].replace('/', '.')}@{pack['version']}"
                    sdir = exec_root / "tests" / "frozen" / sname
                    checks.append({"name": f"frozen:{sname}", "ok": sdir.is_dir() and ev["exit_code"] == 0, "detail": "pass" if (sdir.is_dir() and ev["exit_code"] == 0) else "fail", "errors": errs})
                    if holdout:
                        hp = Path(holdout)
                        if not hp.is_file():
                            checks.append({"name": f"holdout:{fid}", "ok": False, "detail": "missing holdout", "errors": [f"{fid}: missing holdout"]})
                        else:
                            hev = _eval_feature(exec_root, fid, corpus_override=str(hp))
                            h_errs = [f"{r['behavior']}: regression" for r in hev["results"] if r["class"] != "clean"]
                            checks.append({"name": f"holdout:{fid}", "ok": hev["exit_code"] == 0, "detail": f"{hev['summary']['clean']} clean", "errors": h_errs})
            ok = bool(checks) and all(c["ok"] for c in checks)
            print(json.dumps({"root": str(root), "base": base, "head": head, "ok": ok, "exit_code": 0 if ok else 1, "features": targets, "summary": {"total": len(checks), "passed": sum(1 for c in checks if c["ok"]), "failed": sum(1 for c in checks if not c["ok"])}, "checks": checks}))
            return 0 if ok else 1
        finally:
            if tmp_export is not None:
                tmp_export.cleanup()
    if cmd == "metrics":
        print(json.dumps({"suite": "fake@1", "cases": 1, "mutation_score": 0.9}))
        return 0
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2

if __name__ == "__main__":
    raise SystemExit(main())
'''

FAKE_FROZEN_MAIN = r'''
import json
import subprocess
import sys
from pathlib import Path

def main():
    args = sys.argv[1:]
    suite_dir = Path(args[1]).resolve()
    src = Path(args[args.index("--source") + 1]).resolve()
    manifest = json.loads((suite_dir / "manifest.json").read_text(encoding="utf-8"))
    for case in manifest.get("cases") or []:
        argv = [str(x) for x in (case.get("inbound") or {}).get("argv") or []]
        proc = subprocess.run([sys.executable, str(src), *argv], capture_output=True, text=True, check=False)
        exp = case.get("outbound") or {}
        if exp.get("exit_code") != proc.returncode or exp.get("stdout") != proc.stdout:
            print(f"FAIL {case.get('id')}: expected {exp} got rc={proc.returncode} stdout={proc.stdout!r}")
            return 1
    print("frozen suite passed")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''


def create_fake_bp(dest: Path) -> tuple[Path, str]:
    """Create a fake git-backed behavior-pack repo and return (path, commit_sha)."""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "cli").mkdir(parents=True, exist_ok=True)
    (dest / "cli" / "__init__.py").write_text("", encoding="utf-8")
    (dest / "cli" / "bp.py").write_text(FAKE_BP_MAIN, encoding="utf-8")
    (dest / "cli" / "__main__.py").write_text("import sys\nfrom .bp import main\nsys.exit(main())\n", encoding="utf-8")
    (dest / "engine" / "frozen").mkdir(parents=True, exist_ok=True)
    (dest / "engine" / "__init__.py").write_text("", encoding="utf-8")
    (dest / "engine" / "frozen" / "__init__.py").write_text("", encoding="utf-8")
    (dest / "engine" / "frozen" / "__main__.py").write_text(FAKE_FROZEN_MAIN, encoding="utf-8")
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
    """Populate a valid contract inside root/specs/<feature_id>/ and changes/<change_id>.yaml."""
    import json

    sys_dir = root / "specs" / "systems"
    sys_dir.mkdir(parents=True, exist_ok=True)
    boundary_doc = {
        "system": boundary_name,
        "version": 1,
        "owner": "tony",
        "faces": {"upstream": {"protocol": "cli", "observables": ["stdout", "stderr", "exit_code"]}},
        "outcomes": {"ok": "success"},
        "state": {"files": {"mode": "read-only"}},
        "comparators": [
            {"path": "exit_code", "kind": "exact"},
            {"path": "stdout", "kind": "exact"},
            {"path": "stderr", "kind": "exact"},
        ],
        "unknowns": [],
    }
    (sys_dir / f"{boundary_name}.boundary.yaml").write_text(
        yaml.safe_dump(boundary_doc, sort_keys=False), encoding="utf-8"
    )

    fdir = root / "specs" / feature_id
    fdir.mkdir(parents=True, exist_ok=True)
    oq_section = f"- [ ] {open_question}\n" if open_question else ""
    (fdir / "spec.md").write_text(
        f"---\nfeature: {feature_id}\ntitle: Sample\nstatus: draft\n---\n"
        f"# Feature: Sample\n\n## Open questions\n{oq_section}",
        encoding="utf-8",
    )
    (fdir / "tasks.md").write_text("# Tasks\n\n- [ ] T001 implement src/app.py (FR-001)\n", encoding="utf-8")

    examples = ["TR-0001"]
    traces = [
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
        yaml.safe_dump({"source": source, "root": "."}, sort_keys=False),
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
        import os

        self.tmp = Path(tempfile.mkdtemp(prefix="factory-test-"))
        self.state_dir = self.tmp / "factory-state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._prev_state_dir = os.environ.get("FACTORY_STATE_DIR")
        os.environ["FACTORY_STATE_DIR"] = str(self.state_dir)

    def cleanup(self) -> None:
        import os

        if self._prev_state_dir is None:
            os.environ.pop("FACTORY_STATE_DIR", None)
        else:
            os.environ["FACTORY_STATE_DIR"] = self._prev_state_dir
        # Remove any git worktrees before deleting directory.
        for child in self.tmp.iterdir():
            if (child / ".git").is_dir():
                git(child, "worktree", "prune", check=False)
        shutil.rmtree(self.tmp, ignore_errors=True)
