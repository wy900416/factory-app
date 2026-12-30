# Factory Contract Task ({{MODE}} Mode)

Feature: `{{FEATURE_ID}}`
Proposed change file: `changes/{{CHANGE_ID}}.yaml`

## Human Request

{{REQUEST_TEXT}}

## Contract Guidance

{{BP_PROMPT}}

## Role Constraints (Strictly Enforced)

1. You are working in an **isolated contract export** without `.git` or
   implementation source code.
2. Only edits to whitelisted paths are synced back:
   - `specs/{{FEATURE_ID}}/**`
   - `specs/systems/**`
   - `corpus/**` (new files or `corpus/{{FEATURE_ID}}/**`)
   - `changes/{{CHANGE_ID}}.yaml` (status is mechanically forced to `proposed`)
3. Never edit `tests/frozen/` or `ledger/`.
4. Every behavior MUST include `requirements: [FR-...]` and at least one
   **discriminating public trace** that kills trivial stubs.
5. For genuine ambiguity not answered by the request, add an unchecked item
   `- [ ] ...` under `## Open questions` in `specs/{{FEATURE_ID}}/spec.md`.
6. Write `changes/{{CHANGE_ID}}.yaml` with mandatory keys
   `change: {{CHANGE_ID}}`, `pack: <pack>@<version>`,
   `boundary: <system>@<version>`, `behaviors: [BEH-...]`, and
   **`status: proposed`** (plus `reason`, `owner`, `declared_at`).
{{ANSWERS}}{{FEEDBACK}}
