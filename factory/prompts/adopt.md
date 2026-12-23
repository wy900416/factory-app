# Factory Contract Discovery Task (ADOPT Mode)

{{DISCOVER_PROMPT}}

---

## Factory Constraints

- **Do NOT modify implementation source files.** Any edit outside `specs/`,
  `corpus/`, `changes/`, `ledger/`, `AGENTS.md`, or `.github/` will be reverted.
- Write the candidate baseline artifacts for feature `{{FEATURE_ID}}`:
  - `specs/systems/<system>.boundary.yaml`
  - `specs/{{FEATURE_ID}}/spec.md`, `plan.md`, `tasks.md`, `validation.md`
  - `specs/{{FEATURE_ID}}/behaviors.yaml`, `corpus.jsonl`, `runner.yaml`
- Create a proposed change scope file `changes/{{CHANGE_ID}}.yaml` listing all
  behaviors in the new baseline, with **`status: proposed`**.
- Do NOT mark the feature `accepted` and do NOT commit to git.
- Record any surprising current bugs in `ledger/known-deviations.yaml` rather
  than baking defects into correctness.
{{FEEDBACK}}
