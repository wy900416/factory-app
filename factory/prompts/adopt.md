# Factory Contract Discovery Task (ADOPT Mode)

{{DISCOVER_PROMPT}}

---

## Factory Constraints

- **Do NOT modify implementation source files.** Any edit outside `specs/`,
  `corpus/`, `changes/`, `ledger/`, or `.github/` will be reverted.
- Write the baseline behavior contract for `{{FEATURE_ID}}`:
  - `specs/systems/<system>.boundary.yaml`
  - `specs/{{FEATURE_ID}}/behaviors.yaml` (linking `requirements: [FR-...]`), `corpus.jsonl`, `runner.yaml`
  - `specs/{{FEATURE_ID}}/spec.md` (concise notes + `## Open questions` if ambiguous)
- Create a proposed change scope file `changes/{{CHANGE_ID}}.yaml` with
  mandatory keys `change: {{CHANGE_ID}}`, `pack: <pack>@<version>`,
  `boundary: <system>@<version>`, `behaviors: [BEH-...]`, and
  **`status: proposed`** (plus `reason`, `owner`, `declared_at`).
- Do NOT commit to git.
- Record confirmed legacy bugs in `ledger/known-deviations.yaml` rather than
  blessing defects as desired behavior.
{{FEEDBACK}}
