# Factory Targeted Contract Repair Task (ADOPT Mode — Attempt {{ATTEMPT}})

Target source: `{{SOURCE_PATH}}`
Feature ID: `{{FEATURE_ID}}`
Proposed change scope: `changes/{{CHANGE_ID}}.yaml`

## Targeted Repair Directives

- **Targeted Repair Only — Do NOT re-scan the entire repository.** Your previous contract draft is already present on disk in this workspace.
- Read and edit **only** the contract files implicated by the failure report below (plus at most the specific source or test method needed to resolve an assertion, selector, or expected-output mismatch).
- **Strict Interface Preservation**: Do NOT drop or remove any locked upstream protocol, discovered upstream operation, downstream dependency face, or passing behavior listed below. Shrinking protocol or operation scope across retries fails the `scope_shrinking` and `coverage` gates.

{{ESTABLISHED_SCOPE}}

## Compact Schema & Constraint Reminders

- **Do NOT modify implementation source files.** Any edit outside `specs/`, `corpus/`, `changes/`, `ledger/`, or `.github/` will be reverted.
- **Do NOT commit to git.**
- For `behaviors.yaml`:
  - Project-test-verified behaviors declare `evidence: {kind: test, tests: ["com.acme.FooTest"]}` (or `ClassName#methodName` selectors from the discovered test inventory) and optional `tag: "BEH-..."`.
  - Protocol-trace behaviors declare `evidence: {kind: trace, examples: [TR-...]}` referencing trace IDs in `corpus.jsonl`.
- For `runner.yaml`: keep deterministic `root`, `build`, `build_cwd`, `source`, `interpreter`, `test_cwd`, `test_command`, and optional `gradle_max_workers` / `gradle_no_daemon` / `max_workers` consistent with the inventory above.
- Keep `changes/{{CHANGE_ID}}.yaml` valid with mandatory keys `change: {{CHANGE_ID}}`, `pack: <pack>@<version>`, `boundary: <system>@<version>`, `behaviors: [BEH-...]`, and **`status: proposed`**, and record confirmed legacy bugs in `ledger/known-deviations.yaml` instead of blessing defects as desired behavior.
{{FEEDBACK}}
