"""Optional targeted PITest assertion-strength plugin (v2 Phase 3).

Targets ONLY mapped test classes from `tests/frozen/manifest.json` (`targetTests`)
and changed production classes (`targetClasses`) to close the weak-assertion gap
(`assertTrue(true)`) without running full-repo mutation testing.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class PitestSummary:
    total_mutations: int
    killed: int
    survived: int
    no_coverage: int
    timed_out: int = 0

    @property
    def kill_rate(self) -> float:
        if self.total_mutations <= 0:
            return 0.0
        return (self.killed + self.timed_out) / self.total_mutations

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_mutations": self.total_mutations,
            "killed": self.killed,
            "survived": self.survived,
            "no_coverage": self.no_coverage,
            "timed_out": self.timed_out,
            "kill_rate": round(self.kill_rate, 4),
        }


def extract_target_tests_from_manifest(manifest: dict[str, Any]) -> list[str]:
    """Extract deduplicated test class FQDNs from v2 `manifest.json`."""
    classes: set[str] = set()
    for info in (manifest.get("mapped_behaviors") or {}).values():
        if not isinstance(info, dict):
            continue
        for sel in info.get("selectors") or ():
            cls_name = str(sel).split("#", 1)[0].split("::", 1)[0].strip()
            if cls_name:
                classes.add(cls_name)
        for cid in info.get("expanded_cases") or ():
            cls_name = str(cid).split("#", 1)[0].strip()
            if cls_name:
                classes.add(cls_name)
    return sorted(classes)


def build_pitest_gradle_args(
    target_classes: Sequence[str],
    target_tests: Sequence[str],
    *,
    gradle_task: str = "pitest",
    output_formats: Sequence[str] = ("XML",),
) -> list[str]:
    """Build Gradle CLI args for targeted PITest execution."""
    args = [gradle_task]
    if target_classes:
        args.append(f"-Ppitest.targetClasses={','.join(sorted(set(target_classes)))}")
    if target_tests:
        args.append(f"-Ppitest.targetTests={','.join(sorted(set(target_tests)))}")
    if output_formats:
        args.append(f"-Ppitest.outputFormats={','.join(output_formats)}")
    return args


def parse_pitest_mutations_xml(xml_path_or_text: str | Path) -> PitestSummary:
    """Parse a PITest `mutations.xml` report into a `PitestSummary`."""
    if isinstance(xml_path_or_text, Path) or (
        isinstance(xml_path_or_text, str) and not xml_path_or_text.lstrip().startswith("<")
    ):
        text = Path(xml_path_or_text).read_text(encoding="utf-8")
    else:
        text = xml_path_or_text
    root = ET.fromstring(text)
    killed = survived = no_coverage = timed_out = total = 0
    for mut in root.iter("mutation"):
        total += 1
        status = str(mut.attrib.get("status") or "").upper()
        if status == "KILLED":
            killed += 1
        elif status == "SURVIVED":
            survived += 1
        elif status == "NO_COVERAGE":
            no_coverage += 1
        elif status == "TIMED_OUT":
            timed_out += 1
    return PitestSummary(
        total_mutations=total,
        killed=killed,
        survived=survived,
        no_coverage=no_coverage,
        timed_out=timed_out,
    )


def evaluate_pitest_report(summary: PitestSummary, *, min_kill_rate: float = 0.7) -> tuple[bool, str]:
    """Check whether targeted mutation kill rate meets threshold."""
    if summary.total_mutations == 0:
        return True, "0 mutations generated (skipped)"
    ok = summary.kill_rate >= min_kill_rate
    pct = f"{summary.kill_rate * 100:.1f}%"
    thr = f"{min_kill_rate * 100:.1f}%"
    detail = f"PITest kill rate {pct} ({summary.killed + summary.timed_out}/{summary.total_mutations}) vs threshold {thr}"
    return ok, detail
