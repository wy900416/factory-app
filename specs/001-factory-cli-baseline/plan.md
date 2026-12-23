---
feature: 001-factory-cli-baseline
spec: spec.md
updated: 2026-12-23
---
# Plan: Factory CLI baseline

## Summary

Adopt `factory/cli.py` as the first frozen behavior-pack seam (`factory/cli@1`)
using read-only fixture repositories under `corpus/fixtures/`. Every declared
CLI subcommand (`init`, `adopt`, `run`, `status`, `approve`, `resume`, `report`)
and all four outcome classes (`success`, `usage-error`, `config-error`,
`state-error`) are reconciled and exercised by 25 exact traces without changing
application code.

## Technical context

- Language/runtime: Python 3.13.5, stdlib + PyYAML (`>=6.0`).
- Entrypoint: `factory/cli.py` (directly runnable via `python3 factory/cli.py` as well as `python3 -m factory`).
- Shared boundary: `specs/systems/factory.boundary.yaml` (`factory@1`).
- Executable contract: `specs/001-factory-cli-baseline/behaviors.yaml` (`factory/cli@1`), `specs/001-factory-cli-baseline/corpus.jsonl`, `specs/001-factory-cli-baseline/runner.yaml`.
- Read-only fixtures: `corpus/fixtures/empty-repo`, `corpus/fixtures/seeded-repo`, `corpus/fixtures/bad-config-repo`, `corpus/fixtures/bad-deliver-repo`.
- Frozen oracle: `tests/frozen/factory.cli@1/`.

## Constitution check

| Principle | Status | Evidence |
|---|---|---|
| P1 | PASS | Behavior contract and boundary are declared in `specs/systems/factory.boundary.yaml` and `specs/001-factory-cli-baseline/behaviors.yaml` before freezing `@1`. |
| P2 | PASS | Every FR-001..FR-010 is backed by exact `bp check` traces and resolvable unit/E2E tests in `tests/`. |
| P3 | PASS | Change scope `changes/CHG-1.yaml` names exactly `BEH-FACTORY-001`..`BEH-FACTORY-010`; zero edits to `factory/` implementation code during adoption. |
| P4 | PASS | Out-of-scope mutating and external-vendor paths are recorded explicitly under `exclude` in `specs/systems/factory.boundary.yaml`. |
| P5 | PASS | Frozen suite `tests/frozen/factory.cli@1` is generated strictly from the declared contract and read-only fixtures, independent of live agent drivers. |

## Decisions

- **Read-only fixtures instead of mutable `inside` stores for `@1`**: `status`, `report`, `resume` (idempotent/rejected), and `approve`/`init`/`run`/`adopt` rejection paths emit zero host paths and zero wall-clock timestamps, enabling exact byte-for-byte comparison with zero comparator relaxations.
- **Anchored `/.factory/runs/` in `.gitignore`**: keeps live runtime logs ignored at repo root while letting `corpus/fixtures/seeded-repo/.factory/runs/` be tracked by Git and bundled into the self-contained frozen suite.
- **Two-commit D6 landing**: `changes/CHG-1.yaml` (`status: accepted`) lands first as the approval commit, followed by the contract and `tests/frozen/factory.cli@1/` baseline commit verified by `bp protect` and `bp gate`.
