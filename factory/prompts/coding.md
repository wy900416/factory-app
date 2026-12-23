# Factory Implementation Task

Run: `{{RUN_ID}}`
Feature: `{{FEATURE_ID}}`

## Goal

Implement the contract and tasks for `{{FEATURE_ID}}` so that the trusted
`behavior-pack` gate (`bp gate` + `check` + `reconcile` + frozen suites) passes
with zero regressions.

## Contract Summary

{{CONTRACT_SUMMARY}}

## Tasks (`tasks.md`)

{{TASKS_TEXT}}

## Role Constraints (Strictly Enforced)

1. **Do NOT touch protected paths** (`{{PROTECTED_PATHS}}`). Any modification
   or untracked file inside protected paths (or rewriting git history) will
   **abort and completely roll back** this attempt.
2. Do NOT special-case or hard-code trace inputs or fixtures. Implement the
   general behavior specified by the contract.
3. Do NOT introduce undeclared CLI commands or HTTP routes.
4. Keep changes minimal, clean, and well-structured.
{{FEEDBACK}}
