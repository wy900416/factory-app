---
feature: 001-factory-cli-baseline
title: Factory CLI baseline
status: accepted
phase: 1
owner: tony
created: 2026-12-23
updated: 2026-12-23
---
# Feature: Factory CLI baseline

## Why

`factory-app` orchestrates contract authoring, isolated coding, and trusted
`behavior-pack` verification through its `factory` CLI (`factory/cli.py`).
Freezing an executable `@1` baseline for the CLI's read-only inspection,
metrics reporting, idempotent resume, and rejection contracts ensures future
orchestrator changes cannot silently break CLI behavior or error handling.

## Users

- Operators running `factory status`, `factory report`, `factory approve`, and `factory resume`.
- Automation scripts consuming `--json` output and exit codes from `factory/cli.py`.
- Developers modifying `factory-app` who need a regression oracle independent of implementation edits.

## User stories

### US-001 — Inspect run status safely

As an operator or script, I want `factory status` to list runs or show a single
run's state and escalation details (and reject invalid or missing run IDs), so
that I can track progress reliably.

### US-002 — Aggregate run metrics

As an operator, I want `factory report` to summarize runs in Markdown or JSON
and support `--last N`, so that I can measure human minutes, retries,
violations, failure categories, and mutation score trends.

### US-003 — Reject invalid approval and resume requests

As an operator, I want `factory approve` and `factory resume` to fail fast on
missing flags, malformed answers, unknown runs, or escalated runs while
returning cleanly on already-delivered runs, so that run state stays valid.

### US-004 — Reject invalid configuration and init inputs

As a developer, I want `factory init`, `factory run`, and `factory adopt` to
reject invalid arguments and unsafe `factory.yaml` configurations before
launching any agent or mutating files.

## Requirements

| ID | Requirement | Priority | Story |
|---|---|---|---|
| FR-001 | `status` on a repo with no runs prints `no runs found` in text mode and `{"runs": []}` in `--json` mode, exiting 0. | must | US-001 |
| FR-002 | `status` on a seeded repo lists all runs with run ID, mode, stage, status, and feature in text mode and returns the full `runs` array in `--json` mode, exiting 0. | must | US-001 |
| FR-003 | `status <run_id>` prints the single run summary in text mode and includes its `escalation` payload in `--json` mode when `escalation.json` exists, exiting 0. | must | US-001 |
| FR-004 | `status` exits 2 with a `factory: error:` diagnostic on stderr for a missing run ID or a path-traversal run ID (`../escape`). | must | US-001 |
| FR-005 | `report` on empty and seeded repos renders Markdown and JSON summaries with status/mode counts, human minutes, retries, protected violations, failure categories, and mutation trends, exiting 0. | must | US-002 |
| FR-006 | `report --last N` restricts aggregation strictly to the latest `N` runs and reflects only their counts, metrics, and mutation trend, exiting 0. | must | US-002 |
| FR-007 | `approve` exits 2 with a `factory: error:` diagnostic on stderr when neither `--accept-chg` nor `--answer` is given, when `--answer` lacks `ID=VALUE`, or when the run does not exist. | must | US-003 |
| FR-008 | `resume` returns exit 0 idempotently for an already `delivered` run, and exits 2 with a `factory: error:` diagnostic for an `escalated` or missing run. | must | US-003 |
| FR-009 | `init` exits 2 with a `factory: error:` diagnostic for an empty `--owner` or an invalid `--deliver` enum value without creating `factory.yaml`. | must | US-004 |
| FR-010 | `run` and `adopt` exit 2 with a `factory: error:` diagnostic when `factory.yaml` contains a path-escaping `policy.protected_extra` entry or an invalid `deliver` enum value. | must | US-004 |

## Success criteria

| ID | Criterion | How verified |
|---|---|---|
| SC-001 | `bp check --feature 001-factory-cli-baseline` passes 25/25 traces with 0 regressions. | `bp check --feature 001-factory-cli-baseline` |
| SC-002 | Frozen suite `tests/frozen/factory.cli@1` passes 25/25 cases against `factory/cli.py`. | `python3 -m engine.frozen run tests/frozen/factory.cli@1 --source factory/cli.py` |
| SC-003 | `bp reconcile --feature 001-factory-cli-baseline` reports 0 errors and 0 warnings across all 7 CLI subcommands and 4 outcome classes. | `bp reconcile --feature 001-factory-cli-baseline` |
| SC-004 | `bp spec check --strict` and `bp gate --base <approval_commit> --head HEAD` pass with 0 errors and 0 warnings. | `bp gate --base <approval_commit> --head HEAD` |

## Non-goals

- Calling live external `copilot` or `grok` CLIs or creating GitHub pull requests.
- Freezing mutating happy paths that emit host-specific absolute paths or wall-clock timestamps.
- Modifying `factory/cli.py` implementation behavior during brownfield adoption.

## Open questions

- [x] None — this baseline captures the existing deterministic behavior of `factory/cli.py` as of commit `d1272e0`.
