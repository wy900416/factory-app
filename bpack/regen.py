"""Pack-only regeneration prompt and pairwise implementation diff."""

from __future__ import annotations

import itertools
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from bpack.compare import Difference, behavior_comparators_map, compare
from bpack.frozen import Suite, run_suite, slug
from bpack.replay import http_downstream_faces
from bpack.runner import upstream_protocols
from bpack.state import inside_stores
from bpack.validate import boundary_id


def build_regen_prompt(boundary: dict, pack: dict, corpus_path: str) -> str:
    commands = [
        op
        for face in (boundary.get("faces") or {}).get("upstream") or []
        for op in (face.get("operations") or [])
    ]
    observables = [
        obs
        for face in (boundary.get("faces") or {}).get("user") or []
        for obs in (face.get("observables") or [])
    ]
    outcomes = list((boundary.get("outcomes") or {}).keys())
    env = boundary.get("env") or {}
    suite = slug(pack["pack"], pack["version"])
    protocols = upstream_protocols(boundary) or ["cli"]
    mutable_stores = inside_stores(boundary)
    downstream_faces = http_downstream_faces(boundary)

    lines = [
        "# Regenerate an implementation from a behavior pack",
        "",
        "Work strictly from the boundary, behaviors, and corpus below without reading any existing implementation.",
        "",
        f"- boundary: `{boundary_id(boundary)}`",
        f"- upstream protocol: {', '.join(f'`{p}`' for p in protocols)}",
        f"- upstream operations: {', '.join(f'`{c}`' for c in commands)}",
        f"- user observables: {', '.join(f'`{o}`' for o in observables)}",
        f"- outcome classes: {', '.join(f'`{o}`' for o in outcomes)}",
        "",
        "## Execution environment",
        "",
    ]
    for key, value in env.items():
        lines.append(f"- `{key}`: `{json.dumps(value, ensure_ascii=False)}`")
    if mutable_stores:
        lines += ["", "## Isolated mutable state (`mode: inside`)", ""]
        for store_name, decl in mutable_stores.items():
            lines.append(f"- `{store_name}`: `kind: {decl['kind']}`, target `{decl['target']}`")
    if downstream_faces:
        lines += ["", "## Downstream HTTP endpoints (`mode: outside`)", ""]
        for face in downstream_faces:
            lines.append(f"- `{face['name']}`: base URL in `${face['base_url_env']}`")
    lines += ["", "## Behaviors", ""]
    for behavior in pack.get("behaviors") or []:
        lines += [
            f"### {behavior['id']} — {behavior.get('title', '')}",
            f"- given: {behavior.get('given', '')}",
            f"- when: {behavior.get('when', '')}",
            f"- then: {behavior.get('then', '')}",
            f"- examples: {', '.join(behavior.get('examples') or [])}",
            "",
        ]
    lines += [
        "## Executable examples",
        "",
        f"Corpus: `{corpus_path}`. Frozen suite: `tests/frozen/{suite}`.",
        "",
    ]
    return "\n".join(lines)


@dataclass(frozen=True)
class PairDiff:
    left: str
    right: str
    differences: tuple[Difference, ...]


@dataclass(frozen=True)
class CaseDivergence:
    trace: str
    behavior: str
    pairs: tuple[PairDiff, ...]


@dataclass(frozen=True)
class AmbiguityReport:
    suite: str
    implementations: tuple[str, ...]
    cases: int
    behaviors: int
    divergences: tuple[CaseDivergence, ...]

    @property
    def divergent_behaviors(self) -> set[str]:
        return {d.behavior for d in self.divergences}

    @property
    def rate(self) -> float:
        return len(self.divergent_behaviors) / self.behaviors if self.behaviors else 0.0

    def to_dict(self) -> dict:
        return {
            "suite": self.suite,
            "implementations": list(self.implementations),
            "cases": self.cases,
            "behaviors": self.behaviors,
            "divergent_cases": len(self.divergences),
            "divergent_behaviors": sorted(self.divergent_behaviors),
            "ambiguity_rate": round(self.rate, 4),
            "divergences": [{
                "trace": d.trace,
                "behavior": d.behavior,
                "pairs": [{
                    "left": p.left,
                    "right": p.right,
                    "differences": [diff.detail for diff in p.differences],
                } for p in d.pairs],
            } for d in self.divergences],
        }


def compare_implementations(
    suite: Suite,
    implementations: Mapping[str, str | Path],
    root: str | Path | None = None,
    *,
    interpreter: Sequence[str] | None = None,
    runner_config: dict | None = None,
) -> AmbiguityReport:
    if len(implementations) < 2:
        raise ValueError("need at least two implementations to compare")
    actuals: dict[str, dict] = {}
    with suite.execution_root(root) as base:
        for name, path in implementations.items():
            actuals[name] = run_suite(
                suite, path, root=base, interpreter=interpreter, runner_config=runner_config,
            ).actuals
    comparators = suite.boundary["comparators"]
    beh_comps = behavior_comparators_map(suite.boundary, suite.pack)
    names = list(implementations)
    divergences: list[CaseDivergence] = []
    for case in suite.cases:
        active_comps = beh_comps.get(case.behavior, comparators)
        pairs: list[PairDiff] = []
        for left, right in itertools.combinations(names, 2):
            diffs = compare(actuals[left][case.trace], actuals[right][case.trace], active_comps)
            if diffs:
                pairs.append(PairDiff(left, right, tuple(diffs)))
        if pairs:
            divergences.append(CaseDivergence(case.trace, case.behavior, tuple(pairs)))
    return AmbiguityReport(
        suite=suite.suite_id,
        implementations=tuple(names),
        cases=len(suite.cases),
        behaviors=len(suite.behavior_ids),
        divergences=tuple(divergences),
    )
