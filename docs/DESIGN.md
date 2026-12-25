---
doc: factory-app & bpack unified architecture
status: implemented (merged & slimmed)
owner: tony
date: 2026-12-25
---
# 合并瘦身架构设计（`bpack` + `factory`）

> **核心原则**：人只写需求和拍板未决问题；Agent 写行为契约与实现代码；受信任的 `bpack` 在独立子进程中证明“没有改坏不该改的东西”。

---

## 1. 为什么合并且瘦身

在早期双仓版本中，`behavior-pack`（13.2k LOC）与 `factory-app`（6.6k LOC）合计近 2 万行生产代码，存在三类超前复杂度：

1. **重型 SDD Markdown 检查器**：近 3,700 行代码耗在 Markdown 表格格式、6 级状态阶梯、`constitution.md` / `roadmap.md` / `plan.md` / `validation.md` 强制行和 AST 测试扫描上，而非行为契约本身。
2. **三段式提交流水线**：为了配合复杂血缘检查，将单次契约落地拆成「审批提交 → 契约提交 → 实现提交」三笔提交。
3. **过早叠加的实验性外围组件**：`obligations` v2、AST `auto_mutants`、独立 `SPEC_REVIEW`、双供应商 `PROBE`、`copilot-acp` 流式协议、统计报表 `report` 以及在两仓重复实现的 `holdout` 逻辑。

本次重构将两个仓库合并至单一仓库下的**两个独立 Python 包**（`bpack/` 与 `factory/`），总生产代码量缩减约 **50%**，同时保留全部核心确定性验证能力与强安全隔离边界。

---

## 2. 关键架构不变量

| # | 决策 | 设计说明 |
|---|---|---|
| D1 | **合仓不合进程** | `factory/` 绝不 in-process `import bpack`。`factory/gate.py` 始终通过 `python -I`（isolated mode，忽略 `cwd`、`PYTHONPATH` 与用户 site-packages）在受信任 `bp_home` 目录下启动独立子进程调用 `bpack.cli`。即使目标仓库放入恶意 `bpack/cli.py` 或 `cli/bp.py`，也无法污染裁判。 |
| D2 | **降维保留 `FR -> BEH -> TR` 追溯** | 删除重型 Markdown 排版/表格/阶梯校验，保留 `behaviors.yaml` 的 `requirements: [FR-...]` 字段与 `bp trace` 矩阵，同时保留 `spec.md` 中 `## Open questions` 未勾选项提取。 |
| D3 | **单段式契约落地 + 双模式 `bp protect`** | 人工批准后一次完成「写入 `CHG(accepted)` + `bp freeze` + 提交契约」（Commit 1），并用 `bp protect --allow-inline-chg` 校验；编码阶段的候选实现（Commit 2）再用严格模式 `bp gate --checkout-head`（禁止 inline CHG）校验，任何篡改 `changes/`、`tests/frozen/` 或放宽 `ledger/known-deviations.yaml` 的候选提交都会被直接阻断。 |
| D4 | **契约隔离导出与白名单回写** | Contract-Agent 仅在导出的白名单目录（无 `.git`、无 `src/`、无 `.factory`）中工作；回写拒绝 symlink、禁止修改已有共享 `corpus/`、强制 `CHG` 的 `status: proposed`，回写后立即销毁导出副本。 |
| D5 | **外部化运行存储与 L1/L2/L3 纵深防线** | 所有运行态数据与 worktree 存放在目标仓库外的 `$FACTORY_STATE_DIR`；L1 可选 fail-closed `bwrap`（`--ro-bind` 受保护路径、`--tmpfs` 遮蔽外部 `runs/`）；L2 每轮机械检测受保护路径 diff/未跟踪/gitignored/祖先链并回滚；L3 由 `python -I` 子进程执行干净树 `bp gate --checkout-head`。 |
| D6 | **去重与可选开关** | `holdout` 收敛至 `bpack/frozen.py`（`bp freeze --holdout-out`）与 `bpack/gate.py`（零泄漏脱敏），并在 `factory.yaml` 中默认关闭（按需开启）；`verify_discriminating`（平凡 stub 反过拟合）继续保留。 |

---

## 3. 总体架构

```mermaid
flowchart LR
    H["Human: request.md + 回答 Open Questions / 批准 CHG"] --> FCLI["factory CLI"]
    FCLI --> ORCH["Orchestrator (5 阶段状态机)"]
    ORCH --> WS["WorkspaceManager (导出隔离 / L2 回滚 / 单段式提交)"]
    ORCH --> DRV["Drivers: copilot-headless / grok-headless / script (+ 可选 fail-closed bwrap L1)"]
    ORCH --> GATE["GateRunner (python -I 子进程边界)"]
    GATE -. "独立进程 + 极简环境" .-> BP["bpack (bp CLI: check / freeze / protect / gate / trace)"]
    ORCH --> STORE["外部 RunStore ($FACTORY_STATE_DIR: runs / workspaces / locks)"]
    ORCH --> ESC["Escalation (JSON + Markdown)"]
    ESC --> H
```

---

## 4. 5 阶段状态机与单段式落地

```mermaid
stateDiagram-v2
    [*] --> CONTRACT
    CONTRACT --> CONTRACT: check-contract 失败且有预算
    CONTRACT --> APPROVAL: 契约通过结构校验
    APPROVAL --> CONTRACT: 阶段 A 人类 --answer 后 resume 重新收敛
    APPROVAL --> IMPLEMENT: 阶段 B 人类 --accept-chg -> 单段式落地 + bp protect(--allow-inline-chg)
    APPROVAL --> DELIVER: ADOPT 模式单段式落地且 bp gate 全绿
    IMPLEMENT --> IMPLEMENT: L2 受保护路径违规回滚或非 0 退出 (有预算)
    IMPLEMENT --> VERIFY: L2 校验通过 -> squash 候选提交
    VERIFY --> IMPLEMENT: bp gate 失败且未触发死循环 (有预算)
    VERIFY --> DELIVER: 严格 bp gate --checkout-head (+ 可选 holdout) 全绿
    CONTRACT --> ESCALATED: 预算耗尽
    IMPLEMENT --> ESCALATED: 预算耗尽
    VERIFY --> ESCALATED: 死循环 / holdout 缺失 / 0 check / 摘要漂移
    DELIVER --> [*]
    ESCALATED --> [*]
```

### 单段式提交链

1. **Commit 1（契约提交，父提交 = `base_commit`）**：
   - 复算审批时锁定的契约 SHA-256 摘要（防审批后篡改）。
   - 调用 `bp freeze`（若开启 `policy.holdout`，同时剥离私有 holdout 到外部 `$FACTORY_STATE_DIR/runs/<id>/holdout/holdout.jsonl`）。
   - 将 `CHG` 置为 `status: accepted`，一次提交 `specs/`、`changes/`、`corpus/`、`tests/frozen/`。
   - 立即执行 `bp protect --base base_commit --head contract_commit --allow-inline-chg`；若失败则硬回滚至 `base_commit`。
2. **Commit 2（候选实现提交，父提交 = `contract_commit`）**：
   - Coding-Agent 在 `impl-ws/` 中修改业务代码，每轮先过 L2 受保护路径检查（diff + untracked + gitignored + 祖先链）。
   - 压缩提交至 `contract_commit` 之上，执行严格门禁 `bp gate --base contract_commit --head candidate_commit --feature <id> --checkout-head`（不含 `--allow-inline-chg`，若开启 holdout 则附加 `--holdout <external>`）。
   - `bp gate` 0 check 或 holdout 文件缺失均 fail-closed 阻断交付。

---

## 5. `bpack` 验证器能力边界

| 模块 | 职责 |
|---|---|
| `compare.py` | 6 种比较器：`exact`、`normalized`、`invariant`、`membership`、`distributional`、`sequence` |
| `validate.py` & `corpus.py` | 声明式 `boundary.yaml` / `behaviors.yaml` / `corpus.jsonl` 严格 schema 校验与 trace 选择 |
| `classify.py` | 4 分类 diff（`regression` / `declared change` / `ambiguity` / `known deviation`）与到期自动失效的已知偏差账本 |
| `runner.py` & `http_runner.py` & `kafka_runner.py` | CLI 子进程、HTTP/1.1 本地服务（临时端口、健康探活、多步请求）与 Kafka Consumer/Worker（离线本地 Mock Broker、上游预置消息、batch/daemon 消费排空与偏移量观测）黑盒执行器 |
| `state.py` & `replay.py` & `kafka_broker.py` | `mode: inside` 隔离文件系统与 SQLite 种子缓存（`SeedCache`）；`mode: outside` 离线本地 HTTP 下游 stub 回放与纯标准库 Kafka 二进制协议 Mock Broker（支持上下游及错误码注入） |
| `reconcile.py` & `discriminating.py` | 接口/结果/行为/存储覆盖对账，以及平凡 stub 反过拟合判别性校验 |
| `frozen.py` & `protect.py` & `gate.py` | 自包含 SHA-256 冻结套件、防删用例/防放宽比较器审计、单段/严格双模式 `protect`、干净树 `--checkout-head` 与零泄漏 `holdout` 门禁 |
| `contracts.py` | 轻量特征脚手架、`FR -> BEH -> TR` 追溯矩阵（`bp trace`）、`## Open questions` 提取 |

---

## 6. 裁剪清单

相对合并前双仓版本，本次已移除以下超前/重复模块：

- `behavior-pack/sdd/` 重型 Markdown 表格解析、6 级状态阶梯、`constitution.md` / `roadmap.md` / `plan.md` / `tasks.md` / `validation.md` 强制校验与 AST 测试扫描器
- `behavior-pack/engine/obligations.py`、`behavior-pack/engine/mutation.py`（AST 自动变异）与三段式 `protect` 血缘校验
- `factory/spec_review.py`（`SPEC_REVIEW`）、`factory/probe.py`（双供应商 `PROBE`）、`factory/holdout.py`（与 `bpack/frozen.py` 重复）、`factory/report.py`、`factory/drivers/copilot_acp.py`
- 仓库内旧版 `factory.cli` 自举冻结基线（`specs/001-factory-cli-baseline/`、`tests/frozen/`）

原有 `/home/tony/workspace/behavior-pack` 仓库保持原样未修改，可作为历史参考备份。
