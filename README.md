# factory-app

**Deterministic behavior-contract verifier (`bpack` / `bp`) and fail-closed Software Factory orchestrator (`factory`).**

`factory-app` turns natural-language software requirements into verified, regression-gated code changes. It separates responsibilities across three distinct actors:

1. **Humans** author requirement briefs, answer open design questions, and approve explicit behavior change scopes (`changes/CHG-*.yaml`).
2. **AI Agents** author executable behavior contracts (`specs/`) and application code (`src/`, etc.) inside isolated workspaces.
3. **`bpack` (`bp`)** acts as a deterministic, black-box referee in an isolated subprocess—proving that implementations satisfy every declared behavior, kill trivial stubs, preserve frozen test oracles, and introduce zero unauthorized regressions.

---

## Table of Contents

- [Architecture Overview](#architecture-overview)
  - [Core Design Invariants](#core-design-invariants)
  - [Five-Stage State Machine](#five-stage-state-machine)
  - [Operating Modes](#operating-modes)
  - [Defense-in-Depth Isolation (L1 / L2 / L3)](#defense-in-depth-isolation-l1--l2--l3)
- [Requirements & Installation](#requirements--installation)
- [Quick Start](#quick-start)
  - [1. Automated Software Factory (`factory`)](#1-automated-software-factory-factory)
  - [2. Standalone Behavior Verification (`bp`)](#2-standalone-behavior-verification-bp)
- [Contract Workspace & File Schemas](#contract-workspace--file-schemas)
- [`bpack` (`bp`) Capabilities & CLI Reference](#bpack-bp-capabilities--cli-reference)
  - [Protocols, State & Offline Replay](#protocols-state--offline-replay)
  - [Comparators, Invariants & Diff Classification](#comparators-invariants--diff-classification)
  - [Anti-Triviality & Private Holdout Suites](#anti-triviality--private-holdout-suites)
  - [`bp` Subcommands](#bp-subcommands)
- [`factory` Configuration & CLI Reference](#factory-configuration--cli-reference)
  - [`factory.yaml` Configuration](#factoryyaml-configuration)
  - [Agent Drivers](#agent-drivers)
  - [`factory` Subcommands & Exit Codes](#factory-subcommands--exit-codes)
  - [External Run Store (`$FACTORY_STATE_DIR`)](#external-run-store-factory_state_dir)
- [Repository Layout & Testing](#repository-layout--testing)

---

## Architecture Overview

This repository ships two independent Python packages under a single distribution:

- **`bpack`** (`bp` CLI, `v0.3.0`): Deterministic behavior-contract validator, multi-protocol black-box trace runner (CLI, HTTP, Kafka), surface reconciler, frozen-suite generator, and Git-level oracle protector.
- **`factory`** (`factory` CLI, `v0.2.0`): Slim 5-stage Software Factory orchestrator that coordinates headless coding agents, human approvals, workspace sandboxing, and `bpack` verification gates.

```mermaid
flowchart LR
    H["Human: request.md + Decisions / CHG Approval"] --> FCLI["factory CLI"]
    FCLI --> ORCH["Orchestrator (5-Stage State Machine)"]
    ORCH --> WS["WorkspaceManager (Export Isolation / L2 Rollback / Commits)"]
    ORCH --> DRV["Drivers: copilot-headless / grok-headless / script (+ optional bwrap L1)"]
    ORCH --> GATE["GateRunner (python -I Subprocess Boundary)"]
    GATE -. "Isolated process & minimal env" .-> BP["bpack (bp CLI: check / freeze / protect / gate)"]
    ORCH --> STORE["External RunStore ($FACTORY_STATE_DIR)"]
    ORCH --> ESC["Escalation (escalation.json + escalation.md)"]
    ESC --> H
```

### Core Design Invariants

- **Merged Repo ≠ Merged Process**: `factory` **never** imports `bpack` in-process for verification. Every `bp` invocation runs inside `GateRunner` via `python -I` (Python isolated mode, ignoring `PYTHONPATH`, user site-packages, and the target repo's working directory) from a trusted `bp_home` with a minimal environment allowlist. Untrusted files in a target repository cannot shadow or monkey-patch the verifier.
- **Lightweight `FR -> BEH -> TR` Traceability**: Requirements (`FR-*`) map directly to behaviors (`BEH-*`) in `behaviors.yaml`, which map to executable input/output traces (`TR-*`) in `corpus.jsonl`. Ambiguities are surfaced via unchecked `- [ ] ...` items under `## Open questions` in `spec.md` or `# OPEN QUESTION` / `# TBD` / `# TODO` markers in `behaviors.yaml`.
- **Two-Commit Single-Stage Contract Landing**:
  1. **Commit 1 (Contract Commit)**: After human approval, `factory` verifies the SHA-256 contract digest (preventing post-approval tampering), runs `bp freeze` (optionally stripping private holdout traces to external storage and verifying discriminating traces), sets `changes/CHG-*.yaml` to `status: accepted`, commits `specs/`, `changes/`, `corpus/`, and `tests/frozen/`, and audits the commit with `bp protect --allow-inline-chg`.
  2. **Commit 2 (Candidate Implementation Commit)**: The coding agent implements application changes on top of `contract_commit`. After passing L2 protected-path checks, changes are squashed into a single commit and verified with strict `bp gate --checkout-head` (**without** `--allow-inline-chg`), blocking any attempt to alter frozen suites, forge `CHG` approvals, or widen `ledger/known-deviations.yaml`.

### Five-Stage State Machine

```mermaid
stateDiagram-v2
    [*] --> CONTRACT
    CONTRACT --> CONTRACT: check-contract fails (within budget)
    CONTRACT --> APPROVAL: Contract schema & corpus valid
    APPROVAL --> CONTRACT: Human answers Open Questions (--answer) + resume
    APPROVAL --> IMPLEMENT: Human accepts CHG (--accept-chg) -> Commit 1 + bp protect
    APPROVAL --> DELIVER: ADOPT mode passes full bp gate on Commit 1
    IMPLEMENT --> IMPLEMENT: L2 protected-path rollback or non-zero exit (within budget)
    IMPLEMENT --> VERIFY: L2 clean -> squash candidate commit (Commit 2)
    VERIFY --> IMPLEMENT: bp gate fails & not stuck (within budget)
    VERIFY --> DELIVER: Strict bp gate --checkout-head (+ optional holdout) passes
    CONTRACT --> ESCALATED: Budget exhausted
    IMPLEMENT --> ESCALATED: Budget exhausted
    VERIFY --> ESCALATED: Stuck loop / missing holdout / empty gate / digest mismatch
    DELIVER --> [*]
    ESCALATED --> [*]
```

### Operating Modes

`factory` supports four lifecycle modes:

| Mode | Trigger | Behavior |
|---|---|---|
| `GREENFIELD` | `factory run <req.md>` on a repo with no existing `tests/frozen/` suites | Drafts initial system boundary, feature behavior pack, corpus, and `CHG`, then implements from scratch. |
| `INCREMENT` | `factory run <req.md>` on a repo that already has `tests/frozen/` suites (new feature) | Adds a new feature slice while guarding all existing frozen suites against regressions. Can auto-approve when `policy.auto_approve_additive: true`. |
| `MODIFY` | `factory run <req.md> --feature <id>` when `specs/<id>/behaviors.yaml` already exists | Evolves an existing behavior contract under an explicit `changes/CHG-*.yaml` scope audited against prior frozen suites. |
| `ADOPT` | `factory adopt --source <entry>` | Brownfield onboarding: inspects an existing implementation **read-only** (reverting any accidental source edits), authors a baseline contract + `ledger/known-deviations.yaml`, freezes the oracle, verifies `bp gate`, and delivers directly without a coding loop. |

### Defense-in-Depth Isolation (L1 / L2 / L3)

1. **Contract Export Isolation**: During `CONTRACT` (in `GREENFIELD` / `INCREMENT` / `MODIFY`), the contract agent runs with `allow_shell=False` inside an allowlisted directory copy (`specs/`, `corpus/`, `changes/`, `ledger/`, `tests/frozen/`, `README.md`, `REQUEST.md`) containing **no `.git`**, **no `.factory`**, and **no implementation source code**. Write-back rejects symlinks, blocks modifications to `tests/frozen/`, `ledger/`, or pre-existing shared `corpus/` files, forces any synced `changes/CHG-*.yaml` back to `status: proposed`, and wipes the export directory immediately.
2. **L1 — Fail-Closed Bubblewrap Sandbox (`policy.sandbox: bwrap`)**: When enabled, wraps agent subprocesses in `bwrap` with a read-only `/` bind, read-only binds over all protected paths inside the worktree, and `--tmpfs` masks hiding `$FACTORY_STATE_DIR/runs` (including private holdout traces and transcripts), `$FACTORY_STATE_DIR/locks`, `~/.ssh`, and `~/.aws`. If `bwrap` is unavailable, execution fails closed (`SandboxError`) rather than falling back to unsandboxed execution.
3. **L2 — Mechanical Git Protected-Path & Ancestry Enforcement**: After every coding attempt, `WorkspaceManager` verifies that `HEAD` still descends from `contract_commit` and checks tracked diffs, untracked files, and gitignored files across protected paths (`specs`, `tests/frozen`, `changes`, `ledger`, `corpus`, `.github`, `AGENTS.md`, `.factory`, `factory.yaml`, plus `policy.protected_extra`). Any violation triggers an immediate hard rollback and structured violation feedback.
4. **L3 — Clean-Tree Isolated `bp gate --checkout-head`**: Verification exports the committed Git tree (`git archive`) into a fresh temporary directory inside an isolated `python -I` subprocess, ensuring untracked working-tree artifacts can never influence gate results.

---

## Requirements & Installation

- **Python**: `>= 3.10`
- **Git**: `git` CLI available on `PATH`
- **Core Dependency**: `PyYAML >= 6.0`
- **Optional Tooling**:
  - `kafka-python-ng >= 2.2` (optional `kafka` extra, used for Kafka client compatibility tests; `bpack`'s built-in Mock Kafka Broker itself uses only the Python standard library)
  - `bwrap` ([bubblewrap](https://github.com/containers/bubblewrap)) when `policy.sandbox: bwrap` is enabled
  - `gh` ([GitHub CLI](https://cli.github.com/)) when `deliver: pr` is configured
  - Headless agent CLI (`copilot`, `grok`, or a custom command via the `script` driver)

Install in editable or standard mode from the repository root:

```bash
python3 -m pip install -e .

# Optional: include Kafka client test dependency
python3 -m pip install -e ".[kafka]"
```

Verify both CLI entry points are installed:

```bash
bp --version
factory --version
```

---

## Quick Start

### 1. Automated Software Factory (`factory`)

Initialize `factory.yaml` in a target Git repository:

```bash
factory init --repo /path/to/target-repo --owner alice --deliver branch
```

Write a requirement brief (e.g. `request.md`) and start a factory run:

```bash
factory run request.md --repo /path/to/target-repo
```

When the contract stage converges, the run pauses at `APPROVAL` (`status: waiting_human`, exit code `0`) and writes `escalation.md` / `escalation.json` in the external run directory. Inspect run status:

```bash
factory status --repo /path/to/target-repo
factory status <run_id> --repo /path/to/target-repo --json
```

- **If open questions exist**, answer them first and resume contract convergence:
  ```bash
  factory approve <run_id> --repo /path/to/target-repo --answer OQ-001="Return HTTP 409 on duplicate key"
  factory resume <run_id> --repo /path/to/target-repo
  ```
- **Once open questions are resolved**, approve the change scope (`CHG`) and resume to land the contract, run the coding/verification loop, and deliver:
  ```bash
  factory approve <run_id> --repo /path/to/target-repo --accept-chg
  factory resume <run_id> --repo /path/to/target-repo
  ```

To onboard an existing brownfield module without modifying its source code:

```bash
factory adopt --repo /path/to/target-repo --source src/app.py --title "App CLI baseline"
```

### 2. Standalone Behavior Verification (`bp`)

You can use `bp` directly in any repository without `factory`:

```bash
# 1. Initialize specs/systems/ and changes/
bp init --root . --owner alice

# 2. Create a numbered feature slice (e.g., specs/001-greeting-cli/)
bp new "Greeting CLI" --root . --owner alice

# 3. Validate contracts, check open questions, and view FR -> BEH -> TR traceability
bp check-contract --root .
bp trace --root . --feature 001-greeting-cli

# 4. Run corpus traces against the implementation and reconcile surface coverage
bp check --root . --feature 001-greeting-cli --format markdown
bp reconcile --root . --feature 001-greeting-cli

# 5. Freeze into a SHA-256-verified oracle under tests/frozen/ (verifying stub discrimination)
bp freeze --root . --feature 001-greeting-cli --verify-discriminating

# 6. Run the unified fail-closed regression gate across Git revisions
bp gate --root . --base main --head HEAD --checkout-head --format markdown
```

---

## Contract Workspace & File Schemas

A covered target repository uses the following declarative layout:

```text
<target-repo>/
├── factory.yaml                          # Factory orchestrator configuration
├── specs/
│   ├── systems/
│   │   └── <system>.boundary.yaml        # System boundary: faces, outcomes, state, env, comparators
│   └── 001-<feature-slug>/
│       ├── spec.md                       # Feature summary, FR-* notes, and ## Open questions
│       ├── tasks.md                      # Implementation task checklist
│       ├── behaviors.yaml                # Behavior pack (BEH-* -> FR-* & TR-*)
│       ├── corpus.jsonl                  # Reproducible black-box traces (one JSON object per line)
│       └── runner.yaml                   # Implementation entry point & protocol runner settings
├── changes/
│   └── CHG-1.yaml                        # Explicit authorization for new/modified pack behaviors
├── ledger/
│   └── known-deviations.yaml             # Optional time-bounded legacy deviations (review_by)
└── tests/
    └── frozen/
        └── <pack>@<version>/             # Immutable SHA-256-manifested frozen test suite
```

### Minimal Contract Example

**`specs/systems/greeter.boundary.yaml`**

```yaml
system: greeter
version: 1
owner: alice
declared_at: "2026-12-28"
faces:
  upstream:
    - protocol: cli
      operations: [greet]
  user:
    - surface: terminal
      observables: [stdout, stderr, exit_code]
  downstream: []
outcomes:
  ok: "exit 0 with greeting"
state:
  files:
    mode: read-only
    paths: "per trace, from state.paths"
env:
  clock:
    mode: real
comparators:
  - path: exit_code
    mode: exact
  - path: stdout
    mode: exact
  - path: stderr
    mode: exact
exclude: []
unknowns: []
```

**`specs/001-greeter/behaviors.yaml`**

```yaml
pack: greeter/cli
version: 1
boundary: greeter@1
owner: alice
updated_at: "2026-12-28"
behaviors:
  - id: BEH-GREET-001
    title: Greet user by name
    requirements: [FR-001]
    examples: [TR-0001]
    given: a user name is passed on the command line
    when: the greet subcommand runs
    then: stdout prints Hello, <name>! and exits with code 0
    comparators: [exit_code, stdout, stderr]
    invariants:
      - type: stderr_empty_on_success
    since: greeter/cli@1
```

**`specs/001-greeter/corpus.jsonl`**

```json
{"id":"TR-0001","behavior":"BEH-GREET-001","boundary":"greeter@1","outcome":"ok","inbound":{"argv":["greet","Alice"]},"state":{"paths":[]},"env":{"clock":"2026-01-01T00:00:00Z"},"outbound":{"exit_code":0,"stdout":"Hello, Alice!\n","stderr":""},"source":"hand"}
```

**`specs/001-greeter/runner.yaml`**

```yaml
source: src/greeter.py
root: .
commands: [greet]
```

**`changes/CHG-1.yaml`**

```yaml
change: CHG-1
pack: greeter/cli@1
boundary: greeter@1
behaviors: [BEH-GREET-001]
reason: initial greeter contract
owner: alice
status: accepted
declared_at: "2026-12-28"
```

---

## `bpack` (`bp`) Capabilities & CLI Reference

### Protocols, State & Offline Replay

- **Upstream Runners**:
  - **CLI (`protocol: cli`)**: Executes commands with deterministic, UTF-8, `PYTHONHASHSEED=0`, allowlisted environments and captures `exit_code`, `stdout`, `stderr`, state observations, and downstream calls.
  - **HTTP Service (`protocol: http`)**: Launches the service on an ephemeral localhost port (`port_env`, `serve_args`), polls TCP or `health_path` readiness within `startup_timeout`, executes single or multi-step HTTP requests, and records status, headers, and body.
  - **Kafka Consumer / Worker (`protocol: kafka`)**: Spins up an in-process, zero-Docker pure-Python **Mock Kafka Broker** speaking the standard Kafka TCP binary wire protocol (`ApiVersions`, `Metadata`, `Produce` v0–v7 [MessageSet v0/v1 + RecordBatch v2 with CRC32C], `Fetch` v0–v7, `ListOffsets`, consumer group coordination, and offset commits). Pre-seeds inbound topic messages, drains batch or daemon workers (`drain_timeout`, `settle_ms`, `exit_mode`), and records committed offsets and produced downstream messages.
- **State Isolation (`boundary.state`)**:
  - `mode: read-only`: Fingerprints declared `state.paths` before and after execution and fails if any read-only fixture is mutated.
  - `mode: inside` (`kind: fs` or `kind: sqlite`): Materializes per-trace isolated filesystem directories or SQLite databases (with a thread-safe `.sql` `SeedCache`) inside temporary workspaces and snapshots resulting files or database rows into the observation payload.
- **Downstream Replay (`boundary.faces.downstream`, `mode: outside`)**:
  - `kind: http`: Ephemeral localhost HTTP stub servers bound via `base_url_env`, matching request method/path/headers/body from `trace.downstream` and recording outbound calls.
  - `kind: kafka`: Offline Mock Kafka Brokers bound via `bootstrap_env` (supporting error-code injection and downstream message capture).

### Comparators, Invariants & Diff Classification

- **6 Comparator Modes** (`bpack/compare.py`):
  - `exact`: Deep structural equality.
  - `normalized`: Applies registered normalizers (`mask-timestamp`, `mask-json-field`) prior to comparison.
  - `invariant`: Structural/format checks (`unique`, `sorted`, `non-empty`, `uuid`, `base62-6`, `one-of`, or numeric thresholds `lt:<n>`, `le:<n>`, `gt:<n>`, `ge:<n>`).
  - `membership`: Set/subset/superset membership rules on list observations.
  - `distributional`: Statistical/numeric tolerance comparisons across numeric fields.
  - `sequence`: Ordered subsequence / sequence matching on event lists.
- **Declarative Behavior Invariants**: Per-behavior assertions in `behaviors.yaml` including `exit_code_in`, `stdout_contains`, `stderr_empty_on_success` (`no_stderr_on_success`), and `json_valid`.
- **Diff Classification** (`bpack/classify.py`): Every trace observation is classified as `clean`, `regression`, `declared change` (when covered by an authorized `CHG`), `ambiguity`, or `known deviation` (matched against `ledger/known-deviations.yaml` entries whose `review_by` date has not expired).

### Anti-Triviality & Private Holdout Suites

- **Discriminating Trace Verification (`bp freeze --verify-discriminating`)**: Runs each behavior's public traces against built-in trivial stubs (e.g., CLI `empty_success` / `fixed_error` / `echo_args`; HTTP `200 {}` / `500 {"error":"err"}`; Kafka `noop` / `crash`). Every behavior must have at least one public trace that kills every trivial stub.
- **Zero-Leakage Holdout Suites (`bp freeze --holdout-out <path>` & `bp gate --holdout <path>`)**: Traces marked `"holdout": true` in `corpus.jsonl` (or placed in `holdout.jsonl`) are stripped out of the repository into an external private path before freezing and before any coding agent sees the workspace. During `VERIFY`, `bp gate` evaluates the candidate implementation against both public frozen suites and private holdout traces without leaking holdout inputs or expected outputs into agent feedback.

### `bp` Subcommands

> **Multi-Feature Rule:** When `specs/` contains more than one feature with `behaviors.yaml`, single-feature commands fail closed unless `--feature <feature-id>` is passed explicitly. Whole-repository verification (`bp gate`, `bp check-contract`) discovers all covered features automatically.

| Subcommand | Description |
|---|---|
| `bp init [--root .] [--owner NAME]` | Initialize a minimal `specs/systems/` and `changes/` workspace. |
| `bp new TITLE [--root .] [--owner NAME] [--slug SLUG]` | Allocate the next `specs/NNN-slug/` directory with `spec.md` and `tasks.md`. |
| `bp check-contract [FEATURES...] [--root .] [--json]` | Validate boundaries, behavior packs, corpus schemas, and extract unresolved open questions. |
| `bp trace [FEATURE] [--feature ID] [--root .] [--json]` | Display the `FR -> BEH -> TR` traceability matrix and unlinked behaviors. |
| `bp prompt [FEATURE] [--feature ID] [--out FILE]` | Emit the contract authoring prompt for a feature slice. |
| `bp discover --feature ID [--source PATH] [--out FILE]` | Emit a read-only brownfield behavior discovery prompt. |
| `bp check [--feature ID] [--source PATH] [--change CHG] [--format json\|markdown]` | Execute corpus traces against an implementation and classify differences. |
| `bp reconcile [--feature ID] [--source PATH]` | Reconcile declared upstream CLI subcommands, HTTP routes, or Kafka topics against the implementation AST/config and corpus coverage. |
| `bp freeze [--feature ID] [--verify-discriminating] [--holdout-out PATH] [--require-holdout]` | Freeze a validated contract into a self-contained SHA-256 suite under `tests/frozen/<pack>@<ver>/`. |
| `bp run-frozen SUITE --source PATH` | Execute a frozen suite directly against an implementation entry point. |
| `bp accept --old SUITE --new SUITE --change CHG` | Audit a new frozen suite version against a previous version under an accepted `CHG`. |
| `bp protect --base REV [--head REV] [--allow-inline-chg]` | Audit Git diffs between `base` and `head` for frozen-suite immutability, `CHG` authorization, and deviation-ledger non-widening. |
| `bp gate [--base REV] [--head REV] [--checkout-head] [--holdout PATH] [--format json\|markdown]` | Run the unified fail-closed gate: `protect` + `contract-check` + `check` + `reconcile` + `frozen` (+ optional `holdout`). |
| `bp regen [--feature ID] [--out FILE]` | Emit a clean-room regeneration prompt solely from the boundary, pack, and corpus. |
| `bp diff [--feature ID \| --suite PATH] --impl NAME=PATH --impl NAME2=PATH2` | Run multiple implementations against a frozen suite and compute pairwise behavioral divergence (`ambiguity_rate`). |

---

## `factory` Configuration & CLI Reference

### `factory.yaml` Configuration

Generate `factory.yaml` via `factory init` or copy [`factory.example.yaml`](factory.example.yaml):

```yaml
owner: tony

# Optional path/commit pin for an external read-only bpack checkout.
# When null, uses the bundled trusted bpack package in an isolated `python -I` subprocess.
bp_home: null
bp_commit: null
bp_pin_strict: false

integration_branch: factory/integration
deliver: branch        # branch | pr | local-commit

drivers:
  contract: copilot-headless
  coding: copilot-headless
  options: {}          # Per-driver overrides (executable, model, extra_args, command, etc.)

budgets:
  contract_attempts: 4
  coding_attempts: 8
  agent_timeout_s: 1800
  feedback_max_bytes: 6144
  stuck_repeat_limit: 3

policy:
  auto_approve_additive: false
  sandbox: none        # none | bwrap (bwrap fails closed if binary is missing)
  protected_extra: []  # Additional repo-relative paths to protect during coding
  env_allowlist: []    # Additional host environment variable names exposed to agents
  holdout: false       # Strip and enforce private holdout traces during freeze & verify
  require_holdout: false
  verify_discriminating: true
```

### Agent Drivers

Configure `drivers.contract` and `drivers.coding` independently in `factory.yaml`:

- **`copilot-headless`**: Invokes GitHub Copilot CLI (`copilot -p <prompt>`). Supports `executable`, `model`, and `extra_args` under `drivers.options.copilot-headless`.
- **`grok-headless`**: Invokes xAI Grok Build CLI (`grok -p <prompt> --directory <workdir> --output-format json`). Supports `executable`, `model`, `output_format`, and `extra_args` under `drivers.options.grok-headless`.
- **`script`**: Invokes any local executable or wrapper script configured via `drivers.options.script.command`, passing `FACTORY_ROLE` (`contract` or `coding`), `FACTORY_WORKDIR`, `FACTORY_PROMPT_FILE`, and `FACTORY_PYTHON` in the environment. Ideal for custom LLM harnesses and deterministic E2E testing.

### `factory` Subcommands & Exit Codes

| Subcommand | Description |
|---|---|
| `factory init --owner NAME [--repo .] [--deliver branch\|pr\|local-commit]` | Create `factory.yaml` in the target repository and ensure `.factory/runs/` is gitignored. |
| `factory run REQUEST_MD [--repo .] [--mode MODE] [--feature ID] [--auto-approve]` | Run a Markdown requirement file through the 5-stage Software Factory pipeline. |
| `factory adopt --source PATH [--repo .] [--feature ID] [--title TITLE] [--auto-approve]` | Discover, freeze, verify, and deliver a baseline behavior contract for existing brownfield code. |
| `factory status [RUN_ID] [--repo .] [--json]` | List all recorded runs for the repository or inspect detailed state and active escalations for one run. |
| `factory approve RUN_ID [--answer ID=VALUE ...] [--accept-chg]` | Submit human answers to open questions or accept a `CHG` scope (blocks `--accept-chg` while open questions remain). |
| `factory resume RUN_ID [--retry] [--extend-budget N]` | Resume a `waiting_human` run after approval, or retry an `escalated` run with `--retry` (and optional extra attempt budget). |
| `factory cleanup [--repo .] [--run-id ID]` | Remove temporary external Git worktrees (`contract-git`, `impl-ws`, `contract-ws`). |

**Exit Codes**:
- `0`: Run completed (`delivered`) or cleanly paused awaiting human decision (`waiting_human`), or management command succeeded.
- `1`: Run escalated (`escalated`) or failed (`failed`).
- `2`: Invalid CLI arguments, missing files, configuration error, or workspace/gate execution error.

### External Run Store (`$FACTORY_STATE_DIR`)

To prevent target repository pollution and keep private holdout traces unreachable from coding sandboxes, `factory` writes all mutable state outside the target repository under `$FACTORY_STATE_DIR` (defaulting to `~/.local/share/factory-app`):

```text
$FACTORY_STATE_DIR/
├── locks/<repo-slug-hash>/               # Exclusive flock repo.lock & run-<id>.lock
├── runs/<repo-slug-hash>/<run-id>/
│   ├── state.json                        # Atomic RunState snapshot
│   ├── events.jsonl                      # Append-only structured audit log
│   ├── escalation.json / escalation.md   # Machine & human escalation summaries
│   ├── prompts/                          # Rendered contract / adopt / coding prompts
│   ├── transcripts/                      # Full agent stdout/stderr & timing logs
│   ├── gate-reports/                     # JSON reports from bp check-contract / protect / gate
│   └── holdout/                          # Stripped private holdout corpus (masked under bwrap)
└── workspaces/<repo-slug-hash>/<run-id>/
    ├── contract-git/                     # Detached Git worktree for contract landing
    ├── contract-ws/                      # Ephemeral allowlisted export for contract agent
    └── impl-ws/                          # Detached Git worktree for coding & verification
```

---

## Repository Layout & Testing

```text
factory-app/
├── bpack/                  # Standalone deterministic behavior-contract verifier (`bp`)
├── factory/                # 5-stage Software Factory orchestrator (`factory`)
│   ├── drivers/            # copilot-headless, grok-headless, script, and mock drivers
│   └── prompts/            # Prompt templates for contract, adopt, and coding roles
├── tests/                  # Unit, property, adversarial, Kafka, and E2E integration tests
│   └── bpack/              # Unit tests for bpack validation, comparators, runners, and frozen suites
├── docs/                   # Architecture and design notes
├── factory.example.yaml    # Annotated example configuration for target repositories
└── pyproject.toml          # Package metadata and CLI scripts (`bp`, `factory`)
```

Run the full test suite from the repository root:

```bash
python3 -m unittest discover -s tests -t . -v
```
