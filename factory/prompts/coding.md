# Factory Implementation Task

Run: `{{RUN_ID}}`
Feature: `{{FEATURE_ID}}`

## Goal

Implement the contract for `{{FEATURE_ID}}` so that the isolated `bp gate`
(`check` + `reconcile` + frozen suites) passes with zero regressions.

## Contract Summary

{{CONTRACT_SUMMARY}}

## Tasks

{{TASKS_TEXT}}

## Role Constraints (Strictly Enforced)

1. **Do NOT touch protected paths** (`{{PROTECTED_PATHS}}`). Any modification,
   untracked/ignored file inside protected paths, or history rewrite will
   **abort and completely roll back** this attempt.
2. Read `specs/{{FEATURE_ID}}/` (`behaviors.yaml`, `corpus.jsonl`, `runner.yaml`)
   and `specs/systems/` carefully, and preserve all existing frozen contracts.
3. Do NOT special-case or hard-code trace inputs; implement the general behavior.
4. Do NOT introduce undeclared CLI commands, HTTP routes, or Kafka topics.
{{FEEDBACK}}
