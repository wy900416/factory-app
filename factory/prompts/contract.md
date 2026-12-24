# Factory Contract Task ({{MODE}} Mode)

Feature: `{{FEATURE_ID}}`
Proposed change file: `changes/{{CHANGE_ID}}.yaml`

## Human Request

{{REQUEST_TEXT}}

## Authoritative Stage Guidance (from `bp`)

{{BP_PROMPT}}

## Role Constraints (Strictly Enforced)

1. You are working in an **isolated contract export** without `.git` or
   implementation source code. Do NOT attempt to inspect paths outside this
   workspace.
2. Only edits to these whitelisted paths are synced back:
   - `specs/{{FEATURE_ID}}/**`
   - `specs/systems/**`
   - `specs/roadmap.md`
   - `corpus/**`
   - `changes/CHG-*.yaml` (status will be mechanically forced to `proposed`)
3. Never edit `tests/frozen/` or `ledger/`.
4. Every behavior MUST include at least one **discriminating public trace**
   whose expected output would fail a plausible naive implementation (such as
   empty success, fixed error, or echoing args).
5. Every behavior MUST include at least one **private holdout trace** marked
   with `"holdout": true` in `corpus.jsonl` so the verifier can detect
   overfitting (it will be stripped into external private storage by `bp freeze`).
6. Cover **boundary and error cases** explicitly: empty input, invalid
   arguments, out-of-range/boundary values, and non-zero exit codes / 4xx errors.
7. For any genuine ambiguity not answered by the request, add an unchecked item
   `- [ ] ...` under `## Open questions` in `spec.md` instead of guessing.
8. Update `changes/{{CHANGE_ID}}.yaml` with **`status: proposed`** listing every
   new or modified `BEH-*` id.
{{ANSWERS}}{{FEEDBACK}}
