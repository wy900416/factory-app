---
doc: factory-app post-merge hardening & validation plan
status: completed
owner: tony
date: 2026-12-25
---
# 合并后加固与演进执行计划

> **目标**：在不引入超前复杂度的前提下，补齐 `bpack` 裁判层的回归测试防线、修正仓内过时指引，并通过真实业务仓闭环验证 `factory` + `bpack`（含 CLI / HTTP / Kafka 三协议）的端到端可用性。

---

## 0. 已拍板的架构取舍（Scope & Non-Goals）

基于 `behavior-pack@3c9b82f → factory-app@4369ae6` 的行为存活率评估与代码核实，本计划明确以下边界：

| 议题 | 结论 | 原因 |
|---|---|---|
| 多 feature 时的 `default_feature()` | **保持 fail-closed**（报 `multiple features found; pass --feature`） | 静默选第一个 feature 存在验证错目标的风险；`factory/gate.py` 已全量显式传 `--feature`，全仓验证走 `bp gate` 即可。 |
| `mutation`（AST 自动变异） | **暂不恢复** | 强绑定 Python AST 且维护成本高；当前 `verify_discriminating`（跨语言平凡 stub 击杀）+ 可选 `holdout` 已覆盖主要反过拟合场景。 |
| `metrics`（指标报表） | **暂不恢复进 `bpack`** | 指标应来源于真实运行积累，后续若需要，应在 `factory` 侧基于 `$FACTORY_STATE_DIR/runs/*/events.jsonl` 聚合，而不放回裁判包。 |
| `known.py`（已知偏差独立 CLI） | **暂不恢复** | 已知偏差加载、匹配、到期失效与防放宽校验已保留在 `bpack/classify.py`、`bpack/gate.py` 与 `bpack/protect.py`，直接维护 YAML 账本即可。 |
| `bpack` 自身冻结基线 `tests/frozen/bpack@1/` | **延后至协议面稳定后** | 当前仍在快速补齐协议支持（如刚接入 Kafka），过早自举冻结会带来高频 CHG 维护摩擦；现阶段优先通过迁移高价值单测建立防线。 |

> **报告勘误备忘**：代码核实确认 `bpack/regen.py` 仍完整保留 `compare_implementations` 与 `AmbiguityReport`（入口 `bp diff`），`changes/CHG-*.yaml` 单段式保护仍在运行，`factory-app` 仓内也不存在 `GOAL.md`。

---

## Phase 1：仓内指引与文档对齐（预计 0.5 小时）

**目标**：消除文档/规则中残留的旧 `behavior-pack` 命令与概念，避免人工或 Agent 误调用已删除入口。

### 任务清单
- [x] **更新 `AGENTS.md`**
  - 将已删除的 `bp spec next`、`bp spec new`、`bp spec prompt` 与 `specs/constitution.md` 替换为当前有效工作流：
    - 初始化与新建：`bp init --root .`、`bp new "<title>" --root .`
    - 契约与追溯检查：`bp check-contract --root .`、`bp trace --root . --feature <id>`
    - 冻结与门禁：`bp freeze --root . --feature <id> --verify-discriminating`、`bp gate --root . --base <rev> --head HEAD --checkout-head`
  - 明确写入多 feature 规则：仓库存在多个 feature 时，单特征命令必须显式传 `--feature <id>`；全仓验证使用 `bp gate --root .`。
- [x] **人工确认 `.github/copilot-instructions.md` 与 `docs/DESIGN.md` 一致性**
  - 核对是否存在旧 `bp spec *` 或三段式提交流水线残留引用，保持与 `README.md`、`docs/DESIGN.md` 同步。

### 验收标准
- 仓库内 `AGENTS.md` 与 `docs/` 不再出现已删除的 `bp spec next` / `specs/constitution.md` 等无效命令引用。

---

## Phase 2：迁入旧 `behavior-pack` 核心单测（预计 1 天）

**目标**：把旧仓保留模块的约 180~200 条成熟边缘用例直接迁移至 `tests/bpack/`，**零生产代码膨胀**，大幅提升 `bpack` 裁判层的回归安全网（当前 `tests/test_bpack_core.py` 仅 5 个综合用例）。

### 迁移原则
1. **原生导入**：全部改写为 `from bpack.* import ...` 与 `from bpack.cli import main`，**禁止**使用 `engine -> bpack` 符号链接兼容层。
2. **夹具自包含**：测试数据通过 `tempfile.TemporaryDirectory` 构造或精简放入 `tests/fixtures/`，绝不硬编码依赖外部 `/home/tony/workspace/behavior-pack` 路径。
3. **剔除已删除接口断言**：只迁保留能力的行为断言；旧模块级 `python -m engine.<mod>` CLI 断言改为调用对应 Python API 或 `bp <subcmd>`。
4. **耗时受控**：全量 `python3 -m unittest discover -s tests -t .` 控制在 90 秒以内。

### 分批实施计划

#### Batch 2A：纯逻辑裁判层（优先，预计 2~3 小时）
| 来源（旧仓 `behavior-pack/tests/engine/`） | 目标文件（当前仓） | 重点覆盖 |
|---|---|---|
| `test_compare_registry.py` (28) | `tests/bpack/test_compare.py` | 6 种比较器边界、非法配置、路径提取、容差与序列顺序 |
| `test_classify_report.py` (22) | `tests/bpack/test_classify.py` | 4 分类判定、变更范围匹配、known deviation 匹配与到期自动失效 |
| `test_corpus_loader.py` (16) + `test_selection.py` (6) | `tests/bpack/test_corpus.py` | JSONL schema 校验、0 trace fail-closed、trace/behavior/limit 筛选 |
| `test_validate.py` (17) | `tests/bpack/test_validate.py` | `boundary.yaml` / `behaviors.yaml` 严格校验与错误归因 |

#### Batch 2B：执行器、隔离状态与对账层（预计 3 小时）
| 来源（旧仓 `behavior-pack/tests/engine/`） | 目标文件（当前仓） | 重点覆盖 |
|---|---|---|
| `test_runner.py` (10) + `test_stateful_runner.py` (6) + `test_http_runner.py` (3) + `test_downstream_replay.py` (5) + `test_nonpython_runner.py` (5，去 `sdd` 依赖) | `tests/bpack/test_runners.py` | CLI/HTTP 执行、env allowlist、只读状态指纹、`fs`/`sqlite` 隔离与 SeedCache、HTTP 下游回放与故障、非 Python 解释器 |
| `test_reconcile.py` (22) | `tests/bpack/test_reconcile.py` | 命令/HTTP 路由/outcome/behavior/store 对账与 `boundary.exclude` 排除规则 |

#### Batch 2C：冻结套件、安全加固、歧义对比与 Check（预计 3 小时）
| 来源（旧仓 `behavior-pack/tests/engine/`） | 目标文件（当前仓） | 重点覆盖 |
|---|---|---|
| `test_frozen_suite.py` (21) + `test_frozen_audit.py` (9) + `test_stateful_freeze.py` (1) + `test_p0_hardening.py` (6) + `test_p2_scenarios.py` (3) | `tests/bpack/test_frozen.py` | SHA-256 篡改检测、删用例/放宽比较器审计、fixture 打包、holdout 剥离与 P0 安全边界 |
| `test_ambiguity.py` (6) + `test_nonpython_diff.py` (6) + `test_regenerate_prompt.py` (3) | `tests/bpack/test_regen_diff.py` | `build_regen_prompt` 脱敏、`compare_implementations` 与 `bp diff` 两两分歧报告 |
| `test_check.py` (14) | `tests/bpack/test_check.py` | `evaluate_check`、声明式不变量、`actuals` 离线检查与 `bp check --feature` |

### 验收标准
- `python3 -m unittest discover -s tests -t .` 全绿，总用例数达到 **200+**。
- 删除任何临时外部依赖后，在干净 checkout 上测试依然 100% 通过。

---

## Phase 3：真实客户端兼容性与端到端实战演练（预计 1~2 天）

**目标**：验证 `factory-app` 在真实业务场景（而非仅 mock 测试）下的可用性，特别是刚接入的离线 Mock Kafka Broker 与第三方 Kafka 客户端的协议兼容性。

### 任务清单
- [x] **Kafka 真实第三方客户端兼容性测试**
  - 在安装 `pip install -e ".[kafka]"`（`kafka-python-ng`）的环境下，新增可选集成测试（无包时自动 `unittest.skipUnless`）：
    - 使用真实 `KafkaProducer` 向 `MockKafkaBroker` 发送消息（含 key、value、headers、gzip/uncompressed）；
    - 使用真实 `KafkaConsumer`（含 consumer group `FindCoordinator / JoinGroup / SyncGroup / Fetch / OffsetCommit` 全流程）从 `MockKafkaBroker` 消费预置消息并提交 offset。
  - 修复真实客户端握手过程中暴露出的任何线协议细节问题。
- [x] **演练场景 A（HTTP + SQLite 存量/增量服务）**
  - 在独立测试仓跑通：`factory init` → `factory run request.md` → `factory approve --answer / --accept-chg` → `factory resume` → `bp gate --checkout-head` → `factory cleanup`。
  - 检查 Contract-Agent 产出的契约质量、Coding-Agent 触发 L2 回滚时的反馈压缩可读性。
- [x] **演练场景 B（Kafka Consumer + Producer Worker 服务）**
  - 跑通一个消费上游 topic、产出下游事件并提交 offset 的真实 Worker，验证 `drain_timeout`、`settle_ms`、`exit_mode: auto` 与 `bp freeze --verify-discriminating` 在真实实现上的稳定性。

### 验收标准
- `kafka-python-ng` 真实 Producer / Consumer 对接 `MockKafkaBroker` 全流程通过。
- 两个真实演练场景无人工改代码即可走完 `CONTRACT -> APPROVAL -> IMPLEMENT -> VERIFY -> DELIVER` 闭环，并将发现的痛点记录为下一轮迭代输入。

### 实战演练发现与已落地修复记录（Iteration Findings）

1. **已修复：`MockKafkaBroker` 空轮询/心跳刷新 `_last_activity` 导致 `settle_ms` 失效**：
   - 真实 `kafka-python-ng` `KafkaConsumer` 在排空预置消息后会持续发送空 `Fetch` 与 `Heartbeat`；此前 `_dispatch` 无条件刷新 `_last_activity` 导致常驻 Worker 每次卡满 `drain_timeout`。已改为仅在有实际数据的 `Fetch` 及控制/写入请求上刷新活动时间戳，排空收敛从秒级降至 ~100ms。
2. **已修复：`MockKafkaBroker` `ListOffsets` 按时间戳查询（`offsets_for_times`）协议细节**：
   - 补齐 `ts >= 0` 时按 `record.timestamp_ms >= ts` 查找并返回真实 `(timestamp, offset)`（越界返回 `(-1, -1)`），`kafka-python-ng` `offsets_for_times()` 完全兼容。
3. **已修复：`verify_discriminating` 在空 SQLite/FS 状态 stub 缺失嵌套比较路径时误抛 `ComparatorError`**：
   - 先校验期望 `outbound` 路径合法性；若平凡 stub 因未建表/未写文件导致 `actual` 缺失路径，现正确判定为该平凡 stub 被击杀。
4. **已修复：`factory` 多 feature 增量（`INCREMENT`）`VERIFY` 阶段跨 feature 回归防护**：
   - `Orchestrator` 在 `VERIFY` 阶段现对全仓已覆盖 features 运行 `bp gate --checkout-head`（并在启用 holdout 时合并目标 feature 的私有 holdout 检查），防止增量改动静默破坏存量基线。
5. **已修复：`bp check` 缺省 `source` 空字符串误解析为工作区根目录，以及 `bp prompt`/`bp discover`/`coding.md` 补齐 Kafka 指引**。
6. **下一轮迭代输入备忘**：
   - **SQLite 空库表级比较器约定**：当请求在建表前提前返回（如 HTTP 400/404）且 `state.<db>: empty` 时，`observe_state` 返回 `{}`；契约比较器推荐使用 `state.<db>`（而非 `state.<db>.<table>`）或提供空表 schema `seed.sql`。
   - **`deliver: branch` 下的集成基线推进**：默认 `deliver: branch` 交付到 `factory/<run_id>` 后，人工合并进主分支时需同步推进 `factory/integration`（或使用 `deliver: local-commit` 自动推进），后续可考虑提供 `factory land <run_id>` 辅助命令。

---

## Phase 4：延后事项与触发条件（Deferred Backlog）

以下能力**当前不做**，仅当满足对应触发条件时启动：

| 候选项 | 触发条件 | 建议形态 |
|---|---|---|
| `bpack` 自举冻结套件 (`tests/frozen/bpack@1/`) | CLI 参数面与协议（CLI/HTTP/Kafka）连续 2 个月无破坏性变更 | 冻结核心 `bp check/reconcile/gate` CLI 契约并在 CI 运行 |
| `factory` 运行指标统计 | 已在真实业务仓累计跑完 ≥ 20 次 `factory run` | 新增 `factory metrics` 命令，仅聚合 `$FACTORY_STATE_DIR/runs/*/events.jsonl`（耗时、重试轮次、人工介入次数、升级原因分布） |
| 真实外部 Kafka / Postgres 状态支持 | 离线 Mock Broker 或 SQLite 无法覆盖目标服务的真实依赖语义（如 Postgres 专有 SQL、Kafka 事务/多分区重平衡） | 作为 `mode: external` 可选插件式扩展，不破坏默认零依赖离线模式 |
| 变异测试加强 | 出现真实案例：Coding-Agent 同时骗过 `verify_discriminating` 与 `holdout` | 优先强化 `holdout` 与针对性语义 stub，最后才考虑语言绑定 AST 变异 |

---

## 执行顺序建议

1. **先做 Phase 1**（0.5h）— 清掉 `AGENTS.md` 里的过时命令，立即可交付。
2. **再做 Phase 2（2A → 2B → 2C）**（1 天）— 每完成一个 Batch 跑一次全量测试并提交一个干净 commit。
3. **最后做 Phase 3**（1~2 天）— 用 `kafka-python-ng` 实测协议兼容性 + 真实业务仓跑通 `factory` 闭环。
