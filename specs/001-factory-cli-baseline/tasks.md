---
feature: 001-factory-cli-baseline
updated: 2026-12-23
---
# Tasks: Factory CLI baseline

## Tasks

- [x] T001 Define CLI boundary, outcomes, exclusions, and exact comparators (FR-001, FR-002, FR-003, FR-004, FR-005, FR-006, FR-007, FR-008, FR-009, FR-010) in `specs/systems/factory.boundary.yaml`
- [x] T002 Create read-only empty repository fixture (FR-001, FR-005, FR-009) in `corpus/fixtures/empty-repo/README.md`
- [x] T003 Create seeded repository fixture with waiting/delivered/escalated runs (FR-002, FR-003, FR-004, FR-005, FR-006, FR-007, FR-008) in `corpus/fixtures/seeded-repo/factory.yaml`
- [x] T004 Create invalid config fixtures for escape and enum rejections (FR-010) in `corpus/fixtures/bad-config-repo/factory.yaml` and `corpus/fixtures/bad-deliver-repo/factory.yaml`
- [x] T005 Author executable behavior pack linking all requirements (FR-001, FR-002, FR-003, FR-004, FR-005, FR-006, FR-007, FR-008, FR-009, FR-010) in `specs/001-factory-cli-baseline/behaviors.yaml`
- [x] T006 Record 25 exact traces covering all 7 CLI subcommands and 4 outcome classes (FR-001, FR-002, FR-003, FR-004, FR-005, FR-006, FR-007, FR-008, FR-009, FR-010) in `specs/001-factory-cli-baseline/corpus.jsonl`
- [x] T007 Declare Python runner metadata for `factory/cli.py` (FR-001, FR-002, FR-003, FR-004, FR-005, FR-006, FR-007, FR-008, FR-009, FR-010) in `specs/001-factory-cli-baseline/runner.yaml`
- [x] T008 Record validation strategy, FR/SC evidence, and re-runnable commands (FR-001, FR-002, FR-003, FR-004, FR-005, FR-006, FR-007, FR-008, FR-009, FR-010) in `specs/001-factory-cli-baseline/validation.md`
- [x] T009 Declare accepted initial change scope for `factory/cli@1` (FR-001, FR-002, FR-003, FR-004, FR-005, FR-006, FR-007, FR-008, FR-009, FR-010) in `changes/CHG-1.yaml`
- [x] T010 Freeze self-contained suite and pass `bp gate` (FR-001, FR-002, FR-003, FR-004, FR-005, FR-006, FR-007, FR-008, FR-009, FR-010) in `tests/frozen/factory.cli@1/manifest.json`
