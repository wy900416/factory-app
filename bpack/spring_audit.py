"""Spring Boot `--debug` condition evaluation runtime audit (v2 Phase 3).

Closes the residual risk documented in `docs/V2_PROPOSAL.md` §9.1:
Detects when a newly added (Tier-2 `A`) `@Configuration` / `@TestConfiguration`
class under `src/test/java` is positively matched during `@SpringBootTest`
component scanning, and fails closed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

_POSITIVE_MATCHES_HEADER_RE = re.compile(r"^\s*Positive matches:\s*$", re.IGNORECASE)
_NEGATIVE_SECTION_RE = re.compile(
    r"^\s*(?:Negative matches|Exclusions|Unconditional classes):\s*$",
    re.IGNORECASE,
)
_MATCH_ENTRY_RE = re.compile(r"^\s+([A-Za-z_][A-Za-z0-9_.$]*)(?:#([A-Za-z_][A-Za-z0-9_]*))?\s+matched:\s*$")


def parse_spring_positive_matches(debug_log: str) -> set[str]:
    """Extract matched configuration class names from Spring Boot `--debug` output."""
    matched_classes: set[str] = set()
    in_positive = False
    for line in debug_log.splitlines():
        if _POSITIVE_MATCHES_HEADER_RE.match(line):
            in_positive = True
            continue
        if in_positive and _NEGATIVE_SECTION_RE.match(line):
            in_positive = False
            continue
        if not in_positive:
            continue
        m = _MATCH_ENTRY_RE.match(line)
        if m:
            cls_simple_or_fq = m.group(1).strip()
            matched_classes.add(cls_simple_or_fq)
    return matched_classes


def _java_class_candidates(rel_path: str) -> set[str]:
    p = rel_path.replace("\\", "/")
    marker = "src/test/java/"
    if marker in p:
        p = p.split(marker, 1)[1]
    fqcn = p.removesuffix(".java").replace("/", ".")
    simple = fqcn.rsplit(".", 1)[-1]
    return {fqcn, simple}


def detect_added_spring_test_config_overrides(
    debug_log: str,
    added_test_files: Iterable[str],
) -> list[str]:
    """Intersect Spring positive-matched classes with newly added `src/test/java` files.

    Returns sorted list of violating added file paths (non-empty => fail-closed reject).
    """
    matched = parse_spring_positive_matches(debug_log)
    if not matched:
        return []
    matched_simple = {m.rsplit(".", 1)[-1] for m in matched}
    violations: list[str] = []
    for raw in added_test_files:
        rel = str(raw).replace("\\", "/")
        if "src/test/java/" not in rel or not rel.endswith(".java"):
            continue
        candidates = _java_class_candidates(rel)
        if (candidates & matched) or (Path(rel).stem in matched_simple):
            violations.append(rel)
    return sorted(set(violations))
