---
doc: factory-app design
status: draft for review
owner: tony
date: 2026-12-23
depends_on: behavior-pack >= master@a964b87 (bp gate, HTTP runner, inside/outside state)
---
# factory-app 设计文档

> **一句话**：人只写需求和拍板歧义；Agent 负责写契约和写代码；`behavior-pack` 负责证明“没有改坏不该改的东西”。
> factory-app 是三者之间的**调度器 + 隔离器 + 记账员**，本身不做判定。

---

## 1. 目标与非目标

### 目标

| ID | 目标 | 度量 |
|---|---|---|
| G1 | 人只提供需求（Markdown）并回答选择题，不手写 YAML/JSONL/代码 | 每单人工分钟数（中位数） |
| G2 | 交付物通过 `bp gate --base <契约提交> --head <候选提交>`，且历史冻结套件零回归 | gate 通过率；逃逸缺陷数 |
| G3 | 编码 Agent 无法让一份被篡改的契约/测试“通过” | 受保护路径 diff 为空是交付前提 |
| G4 | 支持多个 Agent 后端（Copilot、Grok Build），可互换、可交叉验证 | 同一单可切换 driver |
| G5 | 可中断、可恢复、可审计：每一步的输入、命令、结果都落盘 | 任意一单可从事件日志重放 |

### 非目标

- 不重新实现任何判定逻辑。所有判定都调用 `bp`（`gate` / `check` / `protect` / `diff` / `freeze` / `accept`）。
- 不做代码生成模型；模型能力来自外部 Agent CLI。
- 第一版不做 Web UI、不做多租户、不做云端调度。
- 不追求“Agent 绝对改不动文件”；追求的是 **“改了也过不了门禁，并且会被发现”**（见 §4）。

---

## 2. 关键决策（先看这里）

| # | 决策 | 理由 | 被否决的方案 |
|---|---|---|---|
| D1 | **独立仓库** `factory-app`，`behavior-pack` 作为固定版本的外部依赖 | 裁判和选手分离；factory 的网络/SDK 依赖不污染 `bp` | 放进 behavior-pack 仓库 |
| D2 | **Python 3.10+，stdlib + PyYAML**（与 bp 一致） | 可直接 import `bp` 的 JSON 结构；一个运行时 | TypeScript（ACP 官方 SDK 更全，但多一个运行时） |
| D3 | 安全边界 = **文件系统隔离 + 宿主侧门禁**，不依赖 Agent 的权限回调 | 调研发现 Copilot CLI 的 `--acp` 模式存在内部自动批准、未必把 `session/request_permission` 发给客户端的情况；权限回调只能当纵深防御 | 依赖 ACP 权限拦截做隔离（**更正我上一轮的建议**） |
| D4 | 契约 Agent 拿到的是**导出的副本**（无 `.git`、无 `src/`），而不是 sparse-checkout | 有 shell 的 Agent 能 `git show HEAD:src/...`，sparse-checkout 挡不住 | sparse-checkout / 只靠提示词 |
| D5 | 编码阶段的硬性交付条件：**受保护路径相对契约提交的 diff 必须为空** | 简单、可机械验证，不依赖沙箱强度 | 只依赖 chmod 只读 |
| D6 | 采用 **三段式落地**（审批提交 → 契约提交 → 实现提交） | `bp protect` 要求新冻结套件对应的 accepted `CHG` 必须已经在 base 上；不能自签自批 | 一个 PR 里同时提交 CHG + 套件 + 代码 |
| D7 | 第一版 driver：**Copilot headless** 为主，Grok headless 为第二供应商；ACP 放 M4 | headless 最简单、最可控；ACP 的价值是流式进度和会话复用，不是安全 | 一开始就做 ACP |

> [!WARNING]
> D3 是对我上一轮“用 ACP 权限回调做物理隔离”建议的更正。ACP 的权限请求在 Copilot CLI 中的实现并不保证总会路由到客户端，因此不能作为安全边界。

---

## 3. 总体架构

```mermaid
flowchart LR
    H["Human: request.md + 选择题回答"] --> CLI["factory CLI"]
    CLI --> ORCH["Orchestrator 状态机"]
    ORCH --> WS["Workspace Manager: worktree / 导出副本 / 受保护路径快照"]
    ORCH --> DRV["Agent Drivers"]
    DRV --> CP["Copilot CLI (headless / ACP)"]
    DRV --> GK["Grok Build (headless)"]
    ORCH --> GATE["Gate Runner: 受信任的 bp"]
    GATE --> BP["behavior-pack (固定版本, 目标仓库之外)"]
    ORCH --> LOG[".factory/runs/ID: state.json + events.jsonl"]
    ORCH --> ESC["Escalation: 选择题 / CHG 审批"]
    ESC --> H
```

### 组件

| 组件 | 职责 | 不负责 |
|---|---|---|
| `factory` CLI | `init` / `adopt` / `run` / `approve` / `resume` / `status` | 任何判定 |
| Orchestrator | 状态机、重试预算、把 gate 结果翻译成反馈 | 写代码、写契约 |
| Workspace Manager | 创建/销毁 worktree、导出契约副本、快照受保护路径、回滚 | — |
| Agent Driver | 统一接口调用外部 Agent，收集输出与改动 | 权限决策 |
| Gate Runner | 用**受信任路径**的 `bp` 执行命令，解析 JSON | 解释“对错”之外的东西 |
| Escalation | 生成 `HUMAN_ESCALATION`（Markdown + JSON），等待人类回答 | — |
| Run Store | 持久化状态、事件、产物路径，支持 `resume` | — |

### 受信任的 `bp`

- factory 配置一个 **目标仓库之外** 的 `bp` 安装（`BP_HOME`，固定 commit）。
- 所有门禁命令都以 `PYTHONPATH=$BP_HOME python -m cli ...` 执行，永远不从目标仓库 import `cli/engine/sdd`。
- 启动时记录 `bp --version` 和 `BP_HOME` 的 git commit 到 run 日志。

---

## 4. 信任模型

### 4.1 角色与可见性

| 角色 | 工作目录 | 能看到 | 能写 | 硬性约束（机械检查） |
|---|---|---|---|---|
| **Contract-Agent** | 导出副本 `contract-ws/`（无 `.git`、无实现目录） | 需求、`specs/`、`corpus/`、已有 `tests/frozen/`（只读参考） | `specs/<feature>/*`、`specs/systems/*`、`corpus/**`、`changes/CHG-*.yaml`（只能 `proposed`） | 回写时只接受上述白名单路径；`CHG` 的 `status` 强制改回 `proposed` |
| **Probe-A / Probe-B** | 各自空目录 | 仅 `bp regen` 输出 + 契约副本里的 fixtures | 自己的目录 | 不同供应商；互相不可见 |
| **Coding-Agent** | 候选 worktree `impl-ws/` | 全仓库 | 理论上全仓库（不信任） | 交付前：受保护路径 diff 必须为空，否则整轮作废并回滚 |
| **Verifier** | 宿主进程 | 候选提交（只读） | 报告文件 | 只用 `BP_HOME` 的 `bp` |

**受保护路径（默认）**：`specs/`、`tests/frozen/`、`changes/`、`ledger/`、`corpus/`、`.github/`、`AGENTS.md`、`.factory/`。可在 `factory.yaml` 中扩展，不可缩减到不含 `tests/frozen/` 和 `changes/`。

### 4.2 三层防线

| 层 | 机制 | 性质 |
|---|---|---|
| L1 预防（可选） | 容器/bubblewrap 只读挂载受保护路径；或 driver 的工具白名单（`--available-tools` / `--excluded-tools`） | 尽力而为，取决于环境 |
| L2 检测（必需） | 每轮结束：`git diff --name-only <contract_commit> -- <protected>` 非空 → 回滚该轮 + 记违规 + 反馈给 Agent | 机械、确定 |
| L3 判定（必需） | 宿主用受信任 `bp` 跑 `bp gate --base <contract_commit> --head <candidate>`，内含 `bp protect` | 机械、确定 |

> [!IMPORTANT]
> 交付的充分条件只有 L2 + L3。L1 只是减少浪费的重试轮次。

### 4.3 剩余风险（明确接受）

- Coding-Agent 可以读取契约内容并“面向测试编程”（例如特判某个 trace 的输入）。缓解：提示词禁止 + 变异测试（`bp metrics --mutants`）+ 契约中保留**留出 trace**（见 §6.4），不是根治。
- Contract-Agent 写出的契约本身可能不符合人类意图。缓解：歧义探针 + 人类审批 `CHG` + 契约摘要（人类读的是摘要和选择题，不是 YAML）。

---

## 5. 工作流

### 5.1 模式

| 模式 | 触发条件 | 是否必须人类介入 |
|---|---|---|
| `ADOPT` | 目标仓库某个 seam 尚无冻结套件 | 是：审阅基线摘要 + 已知缺陷，批准 `CHG` |
| `GREENFIELD` | 新 seam / 新 pack | 仅当存在歧义或开放问题；但新 pack 仍需一次 `CHG` 批准（D6） |
| `INCREMENT` | 已有 pack，仅新增行为 | 仅当存在歧义；`CHG` 只列新增 `BEH-*`，可配置为“新增行为自动批准” |
| `MODIFY` | 修改已有冻结行为 | 必须：批准列出受影响 `BEH-*` 的 `CHG` |

> [!NOTE]
> “新增行为自动批准”是一个策略开关（`auto_approve_additive: true`），默认关闭。打开后 factory 以配置的 owner 身份提交 `CHG`，`bp protect` 仍会检查套件只增不删、比较器不放宽。

### 5.2 状态机

```mermaid
stateDiagram-v2
    [*] --> INTAKE
    INTAKE --> CLASSIFY
    CLASSIFY --> CONTRACT
    CONTRACT --> CONTRACT: spec check 失败且有重试预算
    CONTRACT --> PROBE: 契约通过结构检查
    PROBE --> CONTRACT: 可自动收紧的分叉
    PROBE --> APPROVAL: 需要人类决定 / 需要批准 CHG
    PROBE --> LAND_CONTRACT: 无歧义且无需批准
    APPROVAL --> CONTRACT: 人类选择后回写契约
    APPROVAL --> LAND_CONTRACT: 批准 CHG
    LAND_CONTRACT --> IMPLEMENT
    IMPLEMENT --> IMPLEMENT: gate 失败且有重试预算
    IMPLEMENT --> VERIFY: 本地 gate 通过
    VERIFY --> DELIVER: 受信任 gate 通过
    VERIFY --> IMPLEMENT: 受信任 gate 失败
    IMPLEMENT --> ESCALATED: 预算耗尽
    CONTRACT --> ESCALATED: 预算耗尽
    DELIVER --> [*]
    ESCALATED --> [*]
```

### 5.3 三段式落地（D6）

```mermaid
sequenceDiagram
    participant H as Human
    participant F as factory
    participant R as 目标仓库 (integration 分支)
    participant BP as 受信任 bp
    F->>F: Contract-Agent 生成契约 + CHG(proposed)
    F->>H: 契约摘要 + 选择题 + CHG 审批
    H->>F: factory approve RUN --accept
    F->>R: 提交 1「审批提交」: CHG status=accepted (作者=人类 owner)
    F->>R: 提交 2「契约提交」: spec/behaviors/corpus + bp freeze 产物
    F->>BP: bp gate --base 提交1 --head 提交2 (protect 校验套件变更被授权)
    F->>F: Coding-Agent 在 worktree 中实现
    F->>BP: bp gate --base 提交2 --head 候选
    F->>R: 提交 3..n「实现提交」或打开 PR
```

- 提交 1 是人类决策的唯一落点，作者/签名使用人类身份（`git commit --author` 或要求人类自己执行 `factory approve`，后者在本机签名）。
- 提交 2 的门禁会证明：新增/变更的冻结套件被 base 上已接受的 `CHG` 覆盖，且没有删除 case、没有放宽比较器。
- 提交 3 的门禁会证明：实现阶段没有碰任何契约与冻结套件，且所有已接受 seam 全绿。

### 5.4 IMPLEMENT 循环

```text
for attempt in 1..max_coding_attempts:
    driver.run(role=coding, workdir=impl-ws, prompt=coding_prompt(feedback))
    protected_diff = git diff --name-only CONTRACT_COMMIT -- <protected paths>
    if protected_diff:
        git checkout CONTRACT_COMMIT -- <protected paths>; git clean -fd -- <protected paths>
        feedback = violation(protected_diff); continue
    report = bp gate --root impl-ws --format json     # 本地快速判定
    if report.ok: break
    feedback = summarize(report)                       # 只取失败 check 的 errors，按 trace 聚合，截断
else:
    escalate("coding_convergence_failed", last report)
```

反馈摘要规则：
- 只包含失败项：`check:*` 的回归 trace、`reconcile:*` 的未声明/缺失接口、`frozen:*` 的首个差异、`spec-check` 的错误。
- 每个 trace 给出 `expected` vs `actual` 的最小片段，单轮反馈上限（默认 6 KB）。
- 连续两轮同一组失败 → 在反馈中提示“换一种思路”，第三轮仍相同 → 升级给人类。

---

## 6. Agent Driver

### 6.1 接口

```python
class AgentDriver(Protocol):
    name: str                      # "copilot-headless" | "copilot-acp" | "grok-headless"
    vendor: str                    # "github" | "xai"

    def run(self, task: AgentTask) -> AgentResult: ...

@dataclass
class AgentTask:
    role: Literal["contract", "coding", "probe"]
    workdir: Path
    prompt: str
    timeout_s: int
    tool_policy: ToolPolicy        # 尽力传递给后端；不作为安全保证
    env: dict[str, str]            # 只传白名单变量

@dataclass
class AgentResult:
    exit_code: int
    transcript_path: Path          # 原始输出落盘
    summary: str                   # 后端给出的最终消息
    duration_s: float
    usage: dict | None             # token/成本，若后端提供
```

### 6.2 后端

| Driver | 调用方式 | 用途 | 待验证项 |
|---|---|---|---|
| `copilot-headless` | `copilot -p <prompt>`，配合工具允许/排除参数，`cwd=workdir` | M0 起的主力 | 非交互权限参数的确切名称；输出是否可结构化 |
| `grok-headless` | `grok -p <prompt> --directory <workdir>`，JSON 输出 | 第二供应商；歧义探针 | 输出格式参数、预算参数的确切名称 |
| `copilot-acp` | `copilot --acp`，JSON-RPC over stdio；`session/new` → `session/prompt`，监听 `session/update` | M4：流式进度、会话复用 | 权限请求是否实际路由到客户端（不影响安全，见 D3） |

> [!NOTE]
> 上表中的命令行参数来自公开资料检索，实现前需用 `--help` 逐一确认；driver 层负责吸收这些差异，状态机不感知。

### 6.3 提示词

- Contract-Agent：`bp spec prompt <stage> <feature> --full` 或 `bp discover`（ADOPT）的输出 + factory 追加的角色约束（白名单路径、`CHG` 只能 `proposed`、必须写判别性 trace、不确定就写 Open questions）。
- Coding-Agent：契约摘要 + `tasks.md` + 上一轮反馈 + 角色约束（受保护路径会被回滚、不得特判 trace 输入、不得新增未声明接口）。
- Probe：`bp regen` 输出原样。

所有提示词作为文件落盘到 run 目录，便于复现。

### 6.4 留出 trace（防“面向测试编程”）

- Contract-Agent 为每个行为额外产出 ≥1 条 trace，标记 `holdout: true`（存放在 factory 私有目录，不进入 Coding-Agent 可见的 worktree）。
- VERIFY 阶段由宿主把留出 trace 临时并入一份私有 corpus 跑 `bp check --corpus <private>`；失败视为“过拟合”，回到 IMPLEMENT。
- 依赖：`bp check` 已支持显式 `--boundary/--pack/--corpus`，无需改 bp。留出 trace 在交付后合入正式 corpus（走下一次 `CHG`）。

> [!NOTE]
> 留出机制是 M3 的可选项。M0–M2 先依赖变异测试。

---

## 7. 歧义探针（PROBE）

1. 冻结候选套件到临时目录（`bp freeze --out <tmp>`），不进仓库。
2. `bp regen --feature <f>` 生成仅含契约的提示词。
3. Probe-A（Copilot）和 Probe-B（Grok）在各自空目录独立实现。
4. `bp diff --suite <tmp> --impl a=... --impl b=... --format json`。
5. 分类：
   - 两者都通过且一致 → 无歧义。
   - 分叉且需求文本已能回答 → 打回 Contract-Agent 收紧 `then` / 补 trace（最多 1 次）。
   - 分叉且需求未提及 → 生成选择题给人类（A/B 的实际输出原样展示）。
   - 两者一致但都与期望不符 → 期望本身可能写错，生成选择题。

成本控制：probe 只在 `GREENFIELD` / `MODIFY` 或契约新增 ≥3 个行为时默认开启；`factory.yaml` 可关。

---

## 8. 人类交互

### 8.1 Escalation 产物

`.factory/runs/<id>/escalation.md`（人读）+ `escalation.json`（机读）：

```json
{
  "event": "HUMAN_ESCALATION",
  "run": "2026-12-23-0007",
  "reason": "ambiguity_detected | open_questions | chg_approval | coding_convergence_failed",
  "summary": "新增 2 个行为，修改 1 个已有行为 BEH-TASK-004",
  "decisions": [
    {
      "id": "Q-001",
      "behavior": "BEH-TASK-007",
      "question": "列表为空时返回什么？",
      "options": [
        {"id": "A", "label": "200 + []", "source": "probe-a"},
        {"id": "B", "label": "204 无 body", "source": "probe-b"}
      ]
    }
  ],
  "change_scope": {"path": "changes/CHG-9.yaml", "behaviors": ["BEH-TASK-004", "BEH-TASK-007"]}
}
```

### 8.2 命令

```bash
factory run request.md --repo ~/apps/taskhub           # 跑到需要人类为止
factory status                                          # 列出待决事项
factory approve 2026-12-23-0007 --answer Q-001=A --accept-chg
factory resume 2026-12-23-0007
```

人类看到的是：需求复述、行为清单（中文一句话 + 示例输入输出）、选择题、受影响的已有行为列表。不要求人类读 YAML。

---

## 9. 数据与目录

### factory-app 仓库

```text
factory-app/
  factory/
    cli.py               # 入口
    orchestrator.py      # 状态机
    workspace.py         # worktree / 导出 / 快照 / 回滚
    gate.py              # 调用受信任 bp，解析 JSON
    feedback.py          # gate 报告 -> Agent 反馈
    escalation.py
    store.py             # run 持久化
    drivers/
      base.py
      copilot_headless.py
      grok_headless.py
      copilot_acp.py     # M4
    prompts/
      contract.md
      coding.md
  tests/
  factory.example.yaml
```

### 目标仓库内（由 factory 写入）

```text
<target-repo>/
  factory.yaml           # 受保护；人类维护
  .factory/              # 受保护；建议 .gitignore 中排除 runs/
    runs/<id>/
      state.json
      events.jsonl
      prompts/  transcripts/  gate-reports/
      escalation.md  escalation.json
      holdout/           # 留出 trace（M3）
```

### `factory.yaml`

```yaml
owner: tony
bp_home: ~/Documents/deepseek-harness/behavior-pack   # 受信任 bp，固定 commit
bp_commit: a964b87
integration_branch: factory/integration
deliver: pr            # pr | branch | local-commit
drivers:
  contract: copilot-headless
  coding: copilot-headless
  probe: [copilot-headless, grok-headless]
budgets:
  contract_attempts: 4
  coding_attempts: 8
  agent_timeout_s: 1800
policy:
  auto_approve_additive: false
  probe: auto          # auto | always | never
  protected_extra: []
```

---

## 10. 对 behavior-pack 的依赖与缺口

| 需要的能力 | bp 现状 | 处理 |
|---|---|---|
| 全仓门禁 + JSON | `bp gate --format json` 已有 | 直接用 |
| 契约结构检查 | `bp spec check --json` 已有 | 直接用 |
| 临时冻结 | `bp freeze --out` 已有 | 直接用 |
| 再生提示词 / 成对比较 | `bp regen`、`bp diff --format json` 已有 | 直接用 |
| 私有 corpus 检查（留出） | `bp check --boundary --pack --corpus` 已有 | 直接用 |
| 新 pack 需要 base 上已接受的 CHG | `bp protect` 强制 | factory 采用三段式落地（D6） |
| `bp gate` 只跑某些 feature | 无 | 暂不需要；若 seam 多导致慢，再给 bp 加 `--feature` |
| gate 报告中给出每个失败 trace 的 expected/actual | `frozen:*` 只给首个差异的 detail | M1 先用 `bp check --format json` 补充细节；若不够再改 bp |

原则：**factory 先绕过，绕不过再改 bp，并且改 bp 走 bp 自己的 SDD 流程。**

---

## 11. 里程碑

| 里程碑 | 内容 | 完成标准 |
|---|---|---|
| **M0 骨架 + ADOPT** | CLI、run store、workspace、gate runner、`copilot-headless` driver；`factory adopt` 包装 `bp adopt` + `bp discover`，人类审批后三段式落地基线 | 在 1 个你已有的 App 上冻结出 `@1`，`bp gate` 全绿，全程只用 factory 命令 |
| **M1 IMPLEMENT 循环** | 受保护路径检测/回滚、反馈摘要、重试预算、VERIFY | 在该 App 上手写一份契约变更后，Coding-Agent 自动收敛到 gate 全绿；人为让 Agent 改冻结套件会被回滚 |
| **M2 CONTRACT + 审批** | Contract-Agent（导出副本）、`spec check` 重试、escalation、`factory approve` | 从一页需求到交付，人类只做一次 `approve` |
| **M3 PROBE + 留出** | `grok-headless` driver、歧义探针、选择题、留出 trace | 至少一次真实需求中探针抓到分叉并转成选择题 |
| **M4 ACP + 容器** | `copilot-acp` driver、可选 bubblewrap/docker 只读挂载 | 流式进度可见；L1 预防生效（不改变 L2/L3） |
| **M5 度量** | 每单人工分钟、重试轮数、gate 失败分类、变异分数趋势 | `factory report` 输出最近 N 单统计 |

建议验收用例（贯穿 M0–M3，在一个**新的空仓库**里，全程禁止人类改代码/测试）：

1. Day 1：15 行需求 → 带 SQLite + 外部 HTTP 调用的小服务，冻结 `@1`。
2. Day 2：5 行增量需求 → 新接口，`@1` 零回归。
3. Day 3：修改接口 A 的共用逻辑（会连带影响接口 B）→ 冻结套件抓住 B 的回归，Agent 自行拆开修复，只改变 `CHG` 授权的 A。

---

## 12. 开放问题

1. **交付方式**：本地分支、本地提交，还是在 GitHub 上开 PR（依赖 `gh`，且 trusted-verifier 工作流会再跑一次）？默认按 `pr` 设计。
2. **人类签名**：审批提交由人类本机执行 `factory approve`（天然是人类身份），还是允许 factory 代提交并标注 `Approved-by`？前者更干净。
3. **首个 ADOPT 目标**：你已有的 App 是什么协议（CLI / HTTP）、什么存储（SQLite / Postgres / 文件）、有没有外部 HTTP 依赖？Postgres 目前 bp 不支持 `inside` 快照，需要先确认。
4. **运行环境**：M0–M3 是否接受只在本机跑（L1 预防较弱，依赖 L2/L3）？
5. **Grok Build 的可用性**：是否已有 API key / 订阅？没有的话 M3 的第二供应商可以先用 Copilot 的另一个模型代替（同供应商、不同模型，交叉验证效果会弱一些）。
