---
version: 1.0.0
ratified: 2026-12-23
owner: "tony"
---
# Constitution

> One page, versioned. A plan that violates an article is an exception with
> evidence, not a silent deviation.

## Mission

factory-app is the Software Factory orchestrator: humans declare intent and
resolve ambiguity, coding and contract agents do the generation in isolated
workspaces, and an external trusted `behavior-pack` installation proves nothing
outside the declared change scope regressed.

## Principles

### P1 — The specification is the source of truth

Behavior and intent are declared before implementation. Code is replaceable;
the specification is not.

### P2 — Acceptance is executable

Every requirement has evidence that can be re-run. Prose alone is not
acceptance.

### P3 — Smallest change, explicit scope

No hidden scope. A change names the requirements it may touch; everything else
is expected to stay unchanged.

### P4 — Decisions are recorded

Ambiguity is resolved before implementation and written down with the
alternatives considered.

### P5 — Tests come from the specification

Tests are derived from the declared behavior, never from the implementation
being judged.

## Quality gates

- QG-01: `bp spec check` reports 0 errors for every accepted feature.
- QG-02: every requirement maps to at least one task and one validation row.
- QG-03: every success criterion has recorded evidence.
- QG-04: no accepted feature contains an open question.
- QG-05: the full test suite passes before a feature is accepted.

## Non-goals

- Re-implementing behavior verification or diff classification inside `factory-app`.
- Building an LLM backend, web UI, multi-tenant scheduler, or cloud runtime in v1.
- Relying on agent permission callbacks as the primary security boundary.
