---
feature: 001-factory-cli-baseline
updated: 2026-12-23
---
# Validation: 001-factory-cli-baseline

## Strategy

The executable behavior contract lives in `behaviors.yaml` and maps directly to
`FR-001`..`FR-010` via `requirements:`. All 25 traces run `python3 factory/cli.py`
against read-only fixture repositories under `corpus/fixtures/` with exact
comparators on `exit_code`, `stdout`, and `stderr`.

## Evidence

| Requirement | Evidence |
|---|---|
| FR-001 | `bp check --feature 001-factory-cli-baseline` passes `TR-0001`..`TR-0002`; `tests/test_cli_e2e.py::CliE2ETests::test_version_init_run_status_approve_resume_report` |
| FR-002 | `bp check --feature 001-factory-cli-baseline` passes `TR-0003`..`TR-0004`; `tests/test_store.py::StoreTests::test_run_allocation_persistence_and_events` |
| FR-003 | `bp check --feature 001-factory-cli-baseline` passes `TR-0005`..`TR-0006`; `tests/test_escalation.py::EscalationTests::test_open_questions_summary_write_load_and_answers` |
| FR-004 | `bp check --feature 001-factory-cli-baseline` passes `TR-0007`..`TR-0008`; `tests/test_store.py::StoreTests::test_run_allocation_persistence_and_events` |
| FR-005 | `bp check --feature 001-factory-cli-baseline` passes `TR-0009`..`TR-0012`; `tests/test_cli_e2e.py::CliE2ETests::test_version_init_run_status_approve_resume_report` |
| FR-006 | `bp check --feature 001-factory-cli-baseline` passes `TR-0013`; `tests/test_cli_e2e.py::CliE2ETests::test_version_init_run_status_approve_resume_report` |
| FR-007 | `bp check --feature 001-factory-cli-baseline` passes `TR-0014`..`TR-0016`; `tests/test_escalation.py::EscalationTests::test_open_questions_summary_write_load_and_answers` |
| FR-008 | `bp check --feature 001-factory-cli-baseline` passes `TR-0017`..`TR-0019`; `tests/test_orchestrator.py::OrchestratorTests::test_stuck_loop_escalates_after_three_identical_failures` |
| FR-009 | `bp check --feature 001-factory-cli-baseline` passes `TR-0020`..`TR-0021`; `tests/test_config.py::ConfigTests::test_init_and_load_round_trip` |
| FR-010 | `bp check --feature 001-factory-cli-baseline` passes `TR-0022`..`TR-0025`; `tests/test_config.py::ConfigTests::test_protected_extra_unions_with_defaults_and_rejects_escape` |

## Success criteria evidence

| Criterion | Evidence |
|---|---|
| SC-001 | `bp check --feature 001-factory-cli-baseline` reports 25 clean, 0 regression, exit 0. |
| SC-002 | `python3 -m engine.frozen run tests/frozen/factory.cli@1 --source factory/cli.py` passes 25/25 case(s). |
| SC-003 | `bp reconcile --feature 001-factory-cli-baseline` reports 25 trace(s), 0 error(s), 0 warning(s). |
| SC-004 | `bp spec check --strict` and `bp gate --base <approval_commit> --head HEAD` pass with 0 error(s), 0 warning(s). |

## Commands

```bash
PYTHONPATH=/home/tony/Documents/deepseek-harness/behavior-pack python3 -m cli spec check --strict --root .
PYTHONPATH=/home/tony/Documents/deepseek-harness/behavior-pack python3 -m cli spec trace 001-factory-cli-baseline --root .
PYTHONPATH=/home/tony/Documents/deepseek-harness/behavior-pack python3 -m cli check --feature 001-factory-cli-baseline --root .
PYTHONPATH=/home/tony/Documents/deepseek-harness/behavior-pack python3 -m cli reconcile --feature 001-factory-cli-baseline --root .
PYTHONPATH=/home/tony/Documents/deepseek-harness/behavior-pack python3 -m engine.frozen run tests/frozen/factory.cli@1 --source factory/cli.py
```
