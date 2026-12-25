<!-- BEGIN behavior-pack:managed -->
## Behavior-pack (`bpack`) workflow

This repository uses `bpack` (`bp` CLI) for deterministic behavior contracts and
regression gating on covered seams. The project root is the repository root; all
`bp` commands use `--root .`.

### Core workflow

1. **Initialize or add a feature slice** (when creating a new seam):
   - `bp init --root .`
   - `bp new "<title>" --root .`
   - Optional authoring/discovery prompts: `bp prompt <feature-id> --root .` or
     `bp discover --root . --feature <feature-id> --source <entry>`
2. **Validate contracts and traceability**:
   - `bp check-contract --root .`
   - `bp trace --root . --feature <feature-id>`
3. **Verify implementation and reconcile surface coverage**:
   - `bp check --root . --feature <feature-id>`
   - `bp reconcile --root . --feature <feature-id>`
4. **Freeze contract and run the fail-closed gate**:
   - `bp freeze --root . --feature <feature-id> --verify-discriminating`
   - `bp gate --root . --base <rev> --head HEAD --checkout-head`

### Multi-feature rule

- When a repository contains **multiple features** under `specs/`, `default_feature()`
  is intentionally **fail-closed**: every single-feature command (`bp trace`,
  `bp check`, `bp reconcile`, `bp freeze`, `bp regen`, `bp diff`) **must** pass
  `--feature <feature-id>` explicitly.
- For whole-repository verification across all covered features, run
  `bp gate --root .` (or `bp check-contract --root .` for contract-only checks).

### Invariants

1. Never edit `tests/frozen/**`, an accepted shared corpus, or relax
   `ledger/known-deviations.yaml` to make a check pass.
2. Give every behavior (`BEH-*`) a `requirements: [FR-...]` mapping and at least
   one discriminating trace (`TR-*`) whose expected observation kills a
   plausible naive or stub implementation (`bp freeze --verify-discriminating`);
   a second happy path or vacuous edge case is not discrimination.
3. Any behavior change to a frozen contract requires an accepted
   `changes/CHG-*.yaml` scope audited by `bp protect` / `bp gate` (single-stage
   contract landing uses `bp protect --allow-inline-chg`; candidate
   implementation commits run strict `bp gate --checkout-head` without inline
   `CHG` edits).
4. Stop and ask — or record unchecked `- [ ] ...` items under
   `## Open questions` in `specs/<feature-id>/spec.md` — when requirements
   conflict or behavior is ambiguous.
5. If `bp` is unavailable, stop and ask the developer to install this package
   (`python3 -m pip install -e .`). Do not reproduce its checks by hand.

<!-- END behavior-pack:managed -->
