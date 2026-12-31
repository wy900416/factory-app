# Factory Implementation Task

Run: `{{RUN_ID}}`
Feature: `{{FEATURE_ID}}`

## Goal

Implement the contract for `{{FEATURE_ID}}` so that the isolated `bp gate --mode merge`
(`protect` Tier-1/Tier-2 guardrails + `contract-check` + `check` + `frozen` suites + `test-adapter`)
passes with zero regressions.

## Contract Summary

{{CONTRACT_SUMMARY}}

## Tasks

{{TASKS_TEXT}}

## Role Constraints (Strictly Enforced)

1. **Do NOT touch Tier-1 protected paths** (`{{PROTECTED_PATHS}}`, build/test runner configs, and contract-mapped test files recorded in `tests/frozen/manifest.json`). Any Tier-1 modification, untracked file, or history rewrite will **abort and completely roll back** this attempt.
2. **Tier-2 existing tests are read-only by default**: you may add new unit/helper test files (`A`), but modifying or deleting an existing Tier-2 test (`M`/`D`/`R`) without an approved CHG exemption will pause the run with `TEST_CONFLICT` for human review.
3. Read `specs/{{FEATURE_ID}}/` (`behaviors.yaml`, `corpus.jsonl`, `runner.yaml`)
   and `specs/systems/` carefully, and preserve all existing frozen contracts.
4. Do NOT special-case or hard-code trace inputs; implement the general behavior.
{{FEEDBACK}}
