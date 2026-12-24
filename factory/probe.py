"""M3 ambiguity probe: dual-vendor independent regen + pairwise bp diff."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import yaml

from factory.drivers.base import AgentDriver, AgentTask, ToolPolicy
from factory.gate import DiffReport, GateRunner
from factory.models import DecisionItem, DecisionOption


@dataclass(frozen=True)
class ProbeOutcome:
    status: str  # "clean" | "auto_tighten" | "escalate" | "skipped"
    summary: str
    decisions: tuple[DecisionItem, ...] = ()
    tighten_feedback: str = ""
    diff_report: dict[str, Any] | None = None
    ambiguity_rate: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


def should_run_probe(policy: str, mode: str, added_behaviors_count: int) -> bool:
    if policy == "never":
        return False
    if policy == "always":
        return True
    # "auto": run for GREENFIELD, MODIFY, or >=3 added behaviors.
    return mode in ("GREENFIELD", "MODIFY") or added_behaviors_count >= 3


def _find_impl_file(workdir: Path) -> Path | None:
    """Locate the implementation produced by a probe agent inside its empty directory."""
    candidates: list[Path] = []
    for preferred in ("impl.py", "app.py", "main.py", "server.py", "cli.py"):
        p = workdir / preferred
        if p.is_file():
            return p
    for path in sorted(workdir.rglob("*")):
        if not path.is_file():
            continue
        if path.name.startswith(".") or "__pycache__" in path.parts:
            continue
        if path.suffix in (".py", ".js", ".ts", ".sh"):
            candidates.append(path)
    return candidates[0] if candidates else None


def _runner_settings(repo_root: Path, feature_id: str) -> tuple[list[str] | None, dict[str, Any] | None]:
    runner_path = repo_root / "specs" / feature_id / "runner.yaml"
    if not runner_path.is_file():
        return None, None
    data = yaml.safe_load(runner_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return None, None
    interpreter = data.get("interpreter") if isinstance(data.get("interpreter"), list) else None
    cfg: dict[str, Any] = {}
    for key in ("protocol", "serve_args", "port_env", "health_path", "startup_timeout"):
        if key in data and data[key] is not None:
            cfg[key] = data[key]
    return interpreter, (cfg or None)


def _feature_paths(repo_root: Path, feature_id: str) -> tuple[Path | None, Path, Path]:
    fdir = repo_root / "specs" / feature_id
    pack_path = fdir / "behaviors.yaml"
    corpus_path = fdir / "corpus.jsonl"
    boundary_path: Path | None = None
    if pack_path.is_file():
        pack = yaml.safe_load(pack_path.read_text(encoding="utf-8")) or {}
        ref = str(pack.get("boundary") or "")
        systems = repo_root / "specs" / "systems"
        if systems.is_dir():
            for path in sorted(systems.glob("*.yaml")):
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                if isinstance(data, dict) and f"{data.get('system')}@{data.get('version')}" == ref:
                    boundary_path = path
                    break
    return boundary_path, pack_path, corpus_path


def run_probe(
    gate: GateRunner,
    drivers: Sequence[AgentDriver],
    repo_root: str | Path,
    feature_id: str,
    run_dir: str | Path,
    *,
    timeout_s: int,
    env_allowlist: Sequence[str],
    request_text: str = "",
) -> ProbeOutcome:
    """Freeze a temporary suite, run two isolated probes, diff them, and check expected outputs."""
    root = Path(repo_root).resolve()
    rdir = Path(run_dir).resolve()
    if len(drivers) < 2:
        return ProbeOutcome(
            status="skipped",
            summary="probe skipped: fewer than two probe drivers configured",
        )

    probe_root = rdir / "probe"
    if probe_root.exists():
        shutil.rmtree(probe_root)
    probe_root.mkdir(parents=True, exist_ok=True)
    tmp_suite = probe_root / "suite"
    probe_a_dir = probe_root / "probe-a"
    probe_b_dir = probe_root / "probe-b"
    probe_a_dir.mkdir(parents=True, exist_ok=True)
    probe_b_dir.mkdir(parents=True, exist_ok=True)

    # 1. Temporary freeze (not committed to target repo).
    gate.freeze(root, feature_id, out=tmp_suite)
    # 2. Pack-only regeneration prompt.
    regen_prompt = gate.regen(root, feature=feature_id)
    prompt_path = rdir / "prompts" / "probe-regen.md"
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text(regen_prompt, encoding="utf-8", newline="\n")

    # 3. Copy corpus fixtures (if any) read-only into each probe directory.
    corpus_fixtures = root / "corpus"
    for pdir in (probe_a_dir, probe_b_dir):
        if corpus_fixtures.is_dir():
            shutil.copytree(corpus_fixtures, pdir / "corpus", symlinks=False)

    # 4. Run Probe-A and Probe-B in isolated empty directories.
    impls: dict[str, Path] = {}
    labels = ("probe-a", "probe-b")
    for label, driver in zip(labels, drivers[:2]):
        workdir = probe_a_dir if label == "probe-a" else probe_b_dir
        transcript = rdir / "transcripts" / f"{label}.log"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        task = AgentTask(
            role="probe",
            workdir=workdir,
            prompt=(
                f"{regen_prompt}\n\n"
                "Write your standalone implementation file (e.g. `impl.py`) directly in this directory."
            ),
            timeout_s=timeout_s,
            tool_policy=ToolPolicy(allow_write=True, allow_shell=True),
            env={},
            transcript_path=transcript,
            env_allowlist=tuple(env_allowlist),
        )
        result = driver.run(task)
        if result.exit_code != 0:
            return ProbeOutcome(
                status="escalate",
                summary=f"{label} ({driver.name}) exited with code {result.exit_code}",
                decisions=(
                    DecisionItem(
                        id="Q-001",
                        question=f"Probe agent {label} failed ({driver.name}). Proceed without probe or inspect?",
                        options=(
                            DecisionOption(id="A", label="Proceed with contract as written", source=label),
                            DecisionOption(id="B", label="Revise contract and re-run", source=label),
                        ),
                    ),
                ),
            )
        impl_path = _find_impl_file(workdir)
        if impl_path is None:
            return ProbeOutcome(
                status="escalate",
                summary=f"{label} ({driver.name}) did not produce an implementation file",
                decisions=(
                    DecisionItem(
                        id="Q-001",
                        question=f"Probe agent {label} produced no implementation file. Proceed anyway?",
                        options=(
                            DecisionOption(id="A", label="Proceed with contract as written", source=label),
                            DecisionOption(id="B", label="Revise contract and re-run", source=label),
                        ),
                    ),
                ),
            )
        impls[label] = impl_path

    interpreter, runner_cfg = _runner_settings(root, feature_id)
    diff: DiffReport = gate.diff(
        root,
        suite=tmp_suite,
        impls=impls,
        interpreter=interpreter,
        runner_config=runner_cfg,
    )

    # 5. Also verify both probes against expected observations to catch "both agree but wrong".
    boundary_path, pack_path, corpus_path = _feature_paths(root, feature_id)
    expected_mismatches: dict[str, set[str]] = {"probe-a": set(), "probe-b": set()}
    if boundary_path and pack_path.is_file() and corpus_path.is_file():
        for label, impl_path in impls.items():
            chk = gate.check(
                root,
                boundary=boundary_path,
                pack=pack_path,
                corpus=corpus_path,
                source=str(impl_path),
                runner_config=runner_cfg,
            )
            for res in chk.results:
                if res.get("class") == "regression":
                    expected_mismatches[label].add(str(res.get("behavior") or ""))

    if diff.divergences:
        # Activate request_text: if the original requirement explicitly states
        # one probe's behavior (matching concrete output tokens that the other
        # probe lacks), auto-tighten the contract instead of escalating.
        req_lower = (request_text or "").casefold()
        tighten_notes: list[str] = []
        unresolved_divs: list[dict[str, Any]] = []
        if req_lower.strip():
            for div in diff.divergences:
                beh = str(div.get("behavior") or "")
                trace = str(div.get("trace") or "")
                pairs = div.get("pairs") or []
                resolved_by_req = False
                if pairs and pairs[0].get("differences"):
                    first_diff = pairs[0]["differences"][0]
                    if isinstance(first_diff, dict):
                        val_a = str(first_diff.get("a") or first_diff.get("expected") or "").strip()
                        val_b = str(first_diff.get("b") or first_diff.get("actual") or "").strip()
                    else:
                        val_a, val_b = "", ""
                    a_hit = bool(val_a) and len(val_a) >= 2 and val_a.casefold() in req_lower
                    b_hit = bool(val_b) and len(val_b) >= 2 and val_b.casefold() in req_lower
                    if a_hit and not b_hit:
                        tighten_notes.append(
                            f"- `{beh}` ({trace}): `request.md` specifies {val_a!r} (not {val_b!r}); tighten contract to enforce {val_a!r}."
                        )
                        resolved_by_req = True
                    elif b_hit and not a_hit:
                        tighten_notes.append(
                            f"- `{beh}` ({trace}): `request.md` specifies {val_b!r} (not {val_a!r}); tighten contract to enforce {val_b!r}."
                        )
                        resolved_by_req = True
                if not resolved_by_req:
                    unresolved_divs.append(div)
        else:
            unresolved_divs = list(diff.divergences)

        if tighten_notes and not unresolved_divs:
            return ProbeOutcome(
                status="auto_tighten",
                summary=(
                    f"probe divergence resolved automatically by request.md "
                    f"({len(tighten_notes)} behavior(s))"
                ),
                tighten_feedback=(
                    "## Probe Divergence Resolved by Original Request\n\n"
                    "Independent probes diverged, but `request.md` already specifies the intended behavior:\n\n"
                    + "\n".join(tighten_notes)
                ),
                diff_report=diff.to_dict(),
                ambiguity_rate=diff.ambiguity_rate,
            )

        decisions: list[DecisionItem] = []
        for idx, div in enumerate(unresolved_divs or diff.divergences, 1):
            beh = str(div.get("behavior") or "")
            trace = str(div.get("trace") or "")
            pairs = div.get("pairs") or []
            detail = ""
            if pairs and pairs[0].get("differences"):
                detail = str(pairs[0]["differences"][0])
            decisions.append(
                DecisionItem(
                    id=f"Q-{idx:03d}",
                    behavior=beh,
                    trace=trace,
                    question=f"Independent probes diverged on {beh} ({trace}). Which behavior is intended?",
                    options=(
                        DecisionOption(
                            id="A",
                            label="Keep probe-a behavior",
                            source="probe-a",
                            detail=detail,
                        ),
                        DecisionOption(
                            id="B",
                            label="Keep probe-b behavior",
                            source="probe-b",
                            detail=detail,
                        ),
                    ),
                )
            )
        return ProbeOutcome(
            status="escalate",
            summary=(
                f"ambiguity detected: {len(diff.divergent_behaviors)} behavior(s) diverged "
                f"(rate={diff.ambiguity_rate:.3f})"
            ),
            decisions=tuple(decisions),
            diff_report=diff.to_dict(),
            ambiguity_rate=diff.ambiguity_rate,
        )

    both_wrong = sorted(expected_mismatches["probe-a"] & expected_mismatches["probe-b"])
    if both_wrong:
        decisions = [
            DecisionItem(
                id=f"Q-{idx:03d}",
                behavior=beh,
                question=(
                    f"Both independent probes agreed with each other on {beh}, "
                    "but contradicted the contract expectation. Is the contract expectation wrong?"
                ),
                options=(
                    DecisionOption(
                        id="A",
                        label="Keep current contract expectation (probes misunderstood)",
                        source="contract",
                    ),
                    DecisionOption(
                        id="B",
                        label="Update contract expectation to match both probes",
                        source="probe-a+probe-b",
                    ),
                ),
            )
            for idx, beh in enumerate(both_wrong, 1)
        ]
        return ProbeOutcome(
            status="escalate",
            summary=(
                f"expectation mismatch: both probes agreed but failed contract on "
                f"{', '.join(both_wrong)}"
            ),
            decisions=tuple(decisions),
            diff_report=diff.to_dict(),
            ambiguity_rate=diff.ambiguity_rate,
        )

    return ProbeOutcome(
        status="clean",
        summary="both independent probes agreed and matched contract expectations",
        diff_report=diff.to_dict(),
        ambiguity_rate=diff.ambiguity_rate,
    )
