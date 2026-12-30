---
doc: factory-app v2 implementation checklist
status: proposed
owner: tony
date: 2026-12-30
ref: docs/V2_PROPOSAL.md
---
# factory-app v2 实施清单（Implementation Checklist）

> **关联设计**：[`docs/V2_PROPOSAL.md`](V2_PROPOSAL.md)
> **总体目标**：在不推倒重写 `bpack` 核心契约/比较器/多协议运行器的前提下，把整仓生产代码从当前的 **~18.8k LOC** 收敛回 **~11k LOC**，依次跑通 **Phase 1（真实 Java 仓无状态 ADOPT + CI 双环 Gate）** 与 **Phase 2（增量静态类型 TDD 必红契约 + 自动实现闭环）**。

---

## 0. 分支演进与阶段解耦原则

1. **保留 `main` 可回滚对照基线**：不在 `main` 原地先删唯一跑通的 v1 ADOPT；先在当前 `main` 打标签 `v1-adopt-baseline`，切出独立分支 `v2` 实施裁剪与重构。
2. **禁止在旧状态机叠补丁**：在 `v2` 分支内部，先删除静态正则断言审计、coverage 门禁、holdout、`bwrap` 与四模式分支，再写 v2 单主线编排。
3. **Phase 1 与 Phase 2 严格解耦**：**TDD `UOE` 签名骨架、Commit 1 `mode: contract-red` 三分支矩阵、`javap` 公开 API 签名快照一律后置到 Phase 2**，绝不阻塞 Phase 1 的真实 Java 仓 ADOPT + Gate 验收。
4. **同仓 A/B 验收后再切换主线**：用同一个真实 Java / Spring / Gradle / JUnit 项目对比 `v1-adopt-baseline` 与 `v2` 分支的 ADOPT 耗时、契约审阅噪音及 Gate 稳定性，达标后再合入 `main` 退役旧代码。

---

## 1. 模块级代码处置清单（v1 → v2 文件映射）

### 1.1 `bpack/` 裁判包（当前 ~12,700 LOC → 目标 ~8,200 LOC）

| 文件 | 当前行数 | v2 动作 | 具体删除 / 保留 / 改造点 |
|---|---:|---|---|
| `bpack/coverage.py` | 576 | **删除门禁** | 从 `gate.py`、`cli.py` 移除 coverage 完整性阻断门禁（文件删除或彻底剥离出 gate 调用链） |
| `bpack/test_adapter.py` | 1,144 | **大幅裁剪 (~280 行)** | **删除**：`audit_mapped_tests`、`_JAVA_TAUTOLOGY_RE`、`_JAVA_ASSERTION_PATTERNS`、operation anchor 源码匹配及 `_AUDIT_MEM_CACHE` / 磁盘缓存（约 860 行）；<br>**保留并改造**：`ClassName#methodName` selector 匹配、JUnit XML 解析、动态执行，抽象为语言无关的 `TestRunnerAdapter` 接口与 `SuiteExecutionReport` |
| `bpack/discovery.py` | 1,248 | **大幅裁剪 (~200 行)** | **删除**：跨语言 HTTP 路由 / CLI 子命令 / Kafka topic 业务接口完整性推断；<br>**保留**：确定性枚举 `src/test/**` 测试类、测试方法、注解与 `@Tag` 的轻量 inventory（供 ADOPT 分片与 `manifest.json` 展开使用） |
| `bpack/reconcile.py` | 564 | **降级非门禁** | 从 `bp gate` 硬性阻断项中移除；仅保留 `bp reconcile` 作为独立可选诊断命令 |
| `bpack/discriminating.py` | 155 | **局部裁剪 (~120 行)** | 移除第 95–97 行对 `audit_mapped_tests` 的调用；原样保留 `_CLI_STUBS` / `_HTTP_STUBS` / `_KAFKA_STUBS` 黑盒进程级探针，仅在 `bp freeze` 对 `evidence.kind == "trace"` 行为一次性执行 |
| `bpack/frozen.py` | 770 | **裁剪 + 扩展** | **删除**：`holdout` 剥离与 `--holdout-out` / `--require-holdout` 逻辑；<br>**新增**：冻结时展开并写入 `tests/frozen/manifest.json`（含 `BEH-* -> [Class#method, ...]`、`executed_cases` 基线、映射测试文件与 API 签名快照的 SHA-256 清单） |
| `bpack/validate.py` & `contracts.py` | 1,461 | **Schema 升级** | `behaviors.yaml` 校验升级为 `evidence: {kind: test, tests: [...], tag?: ...}` 或 `evidence: {kind: trace, examples: [...]}`；遇到旧版单值 `test:` 或散落 `verifier: test-adapter` 直接报错提示迁移；移除 `known-deviations` 独立账本强依赖（并入契约文件审阅字段） |
| `bpack/protect.py` | 368 | **升级双档校验** | 扩展 Git diff 审计为 **Tier-1（严格禁 `A/M/D/R`）** + **Tier-2（`git diff --diff-filter=MDCR` 禁改既有，允许 `A`）**，支持校验 `CHG` 中登记的已获批 `approved_test_edits` |
| `bpack/gate.py` | 545 | **重构双模式 Gate** | **删除**：`holdout`、`coverage_reports`、`reconcile` 阻断；<br>**新增**：`--mode {merge,contract-red}` 双期望模式、消费 `TestRunnerAdapter` 归一化指标、核对 `tests/frozen/manifest.json`、Phase 2 公开 API 成员签名超集核对、输出四分区「测试与映射变更报告」 |
| `bpack/runner.py` | 572 | **增强 Gradle 新鲜度** | 在 `apply_gradle_settings` / JUnit Adapter 执行前清理标准报告目录（`**/build/test-results/**`、`**/target/surefire-reports/**`），注入 `--no-build-cache`，检测 Gradle ≥ 7.6 自动为测试 task 追加 `--rerun` |
| `bpack/api_snapshot.py` | 0 | **Phase 2 新增 (~180 行)** | 调用 `javap -public -cp <classes>`（未来扩展 `tsc --declaration`）提取 Commit 1 触及骨架类的公开字段/方法声明集合，过滤类头、内部类、`synthetic`/`bridge`、Lombok 与 `<init>`，执行 `Commit 1 ⊆ Commit 2` 校验 |
| `bpack/compare.py` / `corpus.py` / `check.py` / `classify.py` / `regen.py` | 1,900 | **保留** | 核心比较器、trace 加载与 diff 分类模型保持不变（仅清理对独立 `known-deviations.yaml` 的旧耦合） |
| `bpack/http_runner.py` / `kafka_broker.py` / `kafka_runner.py` / `tcp_replay.py` / `replay.py` / `services.py` / `state.py` | 3,260 | **保留（适配层）** | 零依赖多协议运行器与离线 mock/replay 原样保留 |
| `bpack/cli.py` | 657 | **参数瘦身** | 移除 `--holdout*`，为 `bp gate` 增加 `--mode {merge,contract-red}` 与 `--retry-count` |

### 1.2 `factory/` 编排包（当前 ~6,080 LOC → 目标 ~3,300 LOC）

| 文件 | 当前行数 | v2 动作 | 具体删除 / 保留 / 改造点 |
|---|---:|---|---|
| `factory/drivers/base.py` | 270 | **删除 `bwrap` (~140 行)** | 删除 `wrap_with_bwrap`、`SandboxError` 及 `ToolPolicy` 中的 `bwrap` 掩码拼装；保留 `AgentDriver` 协议与 `filter_env` 最小环境白名单 |
| `factory/config.py` | 387 | **配置升级** | **删除**：`sandbox: bwrap`、`auto_approve_additive`、`holdout`、`require_holdout`；<br>**新增**：`tier1_paths`（内置默认构建/全局测试配置规则 + `tier1_extra`）、`tier2_paths`（默认 `src/test`、`test`）、`skeleton_max_lines`（Phase 2 Commit 1 `src/main` diff 上限）、CI Sandbox 执行器配置（本地直跑 vs 远程/容器 Test Sandbox 驱动） |
| `factory/workspace.py` | 562 | **升级双档护栏** | 将 `check_protected_paths` 拆为两步：<br>1. **Tier-1**：`git diff --name-only` + `ls-files --others` 严格零变更；<br>2. **Tier-2**：`git diff --diff-filter=MDCR <contract_commit> -- <tier2_paths>`（扣除已批准 Escalation 文件列表后必须为空，允许新增 `A`） |
| `factory/orchestrator.py` | 2,000 | **重写收敛 (~850 行)** | **删除**：四模式独立分支、coverage signoff、`--allow-exclusions`、scope ratchet、`auto_approve_additive`、holdout 搬运；<br>**保留并收敛**：单一流水线 `CONTRACT (ADOPT 无状态抽取 | 增量契约) -> APPROVAL -> COMMIT_1 (contract-red | merge) -> [IMPLEMENT <-> LOCAL_CHECK]* -> CI_GATE (merge) -> HUMAN_MERGE`；<br>**收紧 `resume --retry`**：若 `state` 已记录冻结测试执行失败，拒绝原提交 `--retry`；仅 `infra_failure` 允许 `--retry` 并递增 `retry_count` |
| `factory/adopt.py` | 0 | **Phase 1 新增 (~350 行)** | 抽离无状态分片 ADOPT 流水线：确定性 inventory → 按模块构造有界上下文并发/顺序调用 Agent 输出固定 JSON/YAML 候选 → 确定性去重排序分配稳定 `BEH-*` → 向映射 Java 测试类注入 `@Tag("BEH-...")` |
| `factory/gate.py` | 594 | **重构双环调用** | 保持 `python -I` 隔离调用 `bpack`；支持区分 **Trusted Gate Controller**（宿主机/控制层执行静态护栏 + 黑盒 `trace`）与 **Untrusted Test Sandbox**（在 CI VM / 隔离容器内只读挂载 Tier-1 路径运行 `gradlew test`） |
| `factory/escalation.py` & `models.py` | 490 | **扩展审计记录** | 增加 `TEST_CONFLICT` Escalation 类型（记录冲突的既有 Tier-2 测试文件、关联 `BEH-*`、diff 摘要）；人工 `factory approve --approve-test-edit <file>` 后自动写入 `changes/CHG-*.yaml` 的 `approved_test_edits`；Commit 1 审批卡片内联展示全部 `src/main` 骨架 diff |
| `factory/cli.py` / `store.py` / `feedback.py` / `drivers/{copilot,grok,mock}.py` | 1,228 | **保留并适配** | 移除 `--auto-approve`、`--allow-exclusions`；增加 `--approve-test-edit`；保持外部 `$FACTORY_STATE_DIR` 存储结构 |

---

## 2. 核心 Schema 与接口契约规范

### 2.1 `specs/<feature>/behaviors.yaml`（v2 证据格式）

```yaml
pack: order/core
version: 1
boundary: order-service@1
owner: tony
updated_at: "2026-12-30"
known_deviations: []          # 原独立 ledger/known-deviations.yaml 并入契约审阅对象
behaviors:
  - id: BEH-ORDER-001
    title: Create order and persist initial state
    requirements: [FR-001]
    evidence:
      kind: test              # 枚举: test | trace（不再使用旧 verifier: test-adapter）
      tests:                  # 必填非空列表（契约审阅单元：类名或相对测试文件路径）
        - com.acme.order.OrderServiceTest
      tag: BEH-ORDER-001      # 可选：巨型测试类切分或 JUnit @Tag 锚点
  - id: BEH-ORDER-HTTP-001
    title: Reject malformed order payload over HTTP
    requirements: [FR-002]
    evidence:
      kind: trace
      examples: [TR-0001]
    comparators: [status, body]
```

### 2.2 `tests/frozen/manifest.json`（Tier-1 冻结校验清单）

```json
{
  "schema_version": 2,
  "feature": "001-order-core",
  "pack": "order/core@1",
  "contract_commit_base": "<git-sha>",
  "mapped_behaviors": {
    "BEH-ORDER-001": {
      "selectors": ["com.acme.order.OrderServiceTest"],
      "tag": "BEH-ORDER-001",
      "expanded_cases": [
        "com.acme.order.OrderServiceTest#createOrderSuccess",
        "com.acme.order.OrderServiceTest#createOrderDuplicateRejected"
      ]
    }
  },
  "executed_cases_baseline": [
    "com.acme.order.OrderServiceTest#createOrderSuccess",
    "com.acme.order.OrderServiceTest#createOrderDuplicateRejected"
  ],
  "tier1_digests": {
    "src/test/java/com/acme/order/OrderServiceTest.java": "sha256:...",
    "specs/001-order-core/api-signatures.json": "sha256:..."
  }
}
```

### 2.3 `TestRunnerAdapter` 归一化协议（Gate 解耦边界）

```python
@dataclass(frozen=True)
class NormalizedCaseResult:
    case_id: str              # 标准格式: "com.acme.OrderServiceTest#createOrderSuccess"
    status: str               # "passed" | "failed" | "error" | "skipped"
    exception_type: str = ""  # 如 "java.lang.UnsupportedOperationException", "org.opentest4j.AssertionFailedError"
    detail: str = ""

@dataclass(frozen=True)
class SuiteExecutionReport:
    adapter: str              # "junit-gradle" | "junit-maven" | (Phase 3: "vitest" | "jest" | ...)
    command: tuple[str, ...]
    exit_code: int
    compile_ok: bool          # 编译阶段是否成功（区分编译失败 vs 测试运行失败）
    report_fresh: bool        # 旧报告已清理且产出文件时间戳 >= 本次启动时间
    retry_count: int          # 纯基础设施重试次数（默认 0）
    executed_cases: tuple[str, ...]
    cases: tuple[NormalizedCaseResult, ...]
    passed: int
    failed: int
    errors: int
    skipped: int
```

**Gate 双模式判定表**：

| 检查项 | `mode: contract-red`（仅增量 Commit 1，`kind: test`） | `mode: merge`（ADOPT Commit 1 & 增量 Commit 2） |
|---|---|---|
| `compile_ok` | **必须 `True`**（编译失败直接打回契约） | **必须 `True`** |
| `report_fresh` | **必须 `True`** | **必须 `True`** |
| 映射用例命中 `executed_cases` | 新增/变更映射用例 **100% 命中** | `manifest.json` 中 `expanded_cases` **100% 命中且数量不降** |
| 映射用例 `skipped` | **必须 `== 0`** | **必须 `== 0`** |
| 映射用例通过/失败要求 | **`passed == 0`**（假绿直接拒绝），且所有失败用例 `exception_type` 仅允许属于 `{AssertionError, AssertionFailedError, ComparisonFailure, UnsupportedOperationException}` | **`failed == 0` 且 `errors == 0`**，且全仓回归 `exit_code == 0` |

### 2.4 Tier-1 / Tier-2 默认路径规则清单

- **Tier-1（严格只读：禁 `A/M/D/R` + 禁 untracked）**：
  - 契约与冻结区：`specs/**`、`changes/**`、`tests/frozen/**`、`corpus/**`、`factory.yaml`、`AGENTS.md`、`.github/**`
  - 映射测试文件：由 `manifest.json` 的 `tier1_digests` 动态精确锁定
  - 构建、锁文件与编译入口：`build.gradle*`、`settings.gradle*`、`gradle.properties`、`*init.gradle*`、`gradle.lockfile`、`gradle/**`、`gradlew*`、`pom.xml`、`.mvn/**`、`mvnw*`、`package.json`、`package-lock.json`、`pnpm-lock.yaml`、`yarn.lock`、`tsconfig*.json`、`jest.config.*`、`vitest.config.*`
  - 显式声明的共享测试基类：`factory.yaml` 中 `policy.tier1_extra` 指定的基类/工具类路径
  - 测试全局自动加载配置：`**/src/test/resources/junit-platform.properties`、`**/src/test/resources/application*.yml`、`**/src/test/resources/application*.yaml`、`**/src/test/resources/application*.properties`、`**/src/test/resources/META-INF/**`
- **Tier-2（存量只读、允许新增：`git diff --diff-filter=MDCR <contract_commit>` 为空，允许 `A`）**：
  - 扣除上述 Tier-1 路径后的 `**/src/test/**`、`test/**`、`tests/**`（含未映射既有测试与普通 `src/test/resources/**` 数据夹具）

### 2.5 `changes/CHG-*.yaml` 统一审计记录格式

```yaml
change: CHG-002
feature: 001-order-core
kind: contract                # contract | flaky-unmap | test-escalation
behaviors: [BEH-ORDER-001]
reason: "Add order cancellation behavior"
owner: tony
declared_at: "2026-12-30"
flaky_unmapped: []            # kind=flaky-unmap 时必填：移出映射的 Class#method 与偶发原因
approved_test_edits:          # Escalation 人工特批修改/删除的 Tier-2 既有测试文件
  - path: src/test/java/com/acme/order/LegacyOrderFlowTest.java
    conflict_behavior: BEH-ORDER-001
    approved_by: tony
    approved_at: "2026-12-30T16:00:00Z"
    reason: "Old test asserted legacy synchronous status before async cancellation change"
```

---

## 3. 分阶段实施任务清单（Execution Tasks）

### Phase 0：分支隔离与核心瘦身（预计 1 天）

- [ ] **P0-1 建立基线与分支**：在 `main` 当前 HEAD 创建 annotated tag `v1-adopt-baseline`，切出 `v2` 开发分支。
- [ ] **P0-2 移除 `bwrap` 与 `holdout`**：清理 `factory/drivers/base.py` 中的 `wrap_with_bwrap`、`factory/config.py` 中的 `sandbox: bwrap` / `holdout*`、`bpack/frozen.py` 与 `bpack/gate.py` 中的 holdout 剥离与校验分支。
- [ ] **P0-3 移除静态断言正则审计与 coverage 门禁**：删除 `bpack/test_adapter.py` 中 `audit_mapped_tests` 及缓存逻辑（保留 selector 解析与 XML 读取）；删除 `bpack/coverage.py` 并从 `bpack/gate.py` 移除 `reconcile` / `coverage` 硬阻断。
- [ ] **P0-4 裁剪 `bpack/discovery.py`**：删除 HTTP/CLI/Kafka 业务源码接口静态推断，仅保留 `discover_test_inventory(root)`（枚举测试类、测试方法、类/方法级 `@Tag` 及 Gradle/Maven 构建目录）。
- [ ] **P0-5 清理单测套件**：移除专门测试 `bwrap`、`holdout`、静态正则断言审计与 `coverage` 门禁的旧单测，确保保留的 `tests/bpack/`（比较器、corpus、多协议 runner、Mock Kafka、TCP replay、frozen SHA-256）100% 全绿。

**Phase 0 验收门禁**：
- `bpack/` + `factory/` 总行数下降 ≥ 3,500 行；
- `python3 -m unittest discover -s tests/bpack -t .` 全绿。

---

### Phase 1：真实 Java 项目 ADOPT + Tier-1/2 + CI 双环 Gate（预计 2–3 天）

#### 工作包 1A：v2 契约 Schema 与 `manifest.json` 冻结
- [ ] **P1-1 升级 `bpack/validate.py`**：支持 `evidence.kind: test`（`tests: [...]` 非空列表 + 可选 `tag`）与 `evidence.kind: trace`（`examples: [...]`）；对旧式单值 `test:` 或 `verifier: test-adapter` 报明确迁移错误；支持契约内联 `known_deviations`。
- [ ] **P1-2 升级 `bpack/frozen.py`**：对 `kind: test` 行为结合测试 inventory 与 JUnit 执行报告展开 `ClassName#methodName` 列表，写出 `tests/frozen/manifest.json`（含 `expanded_cases`、`executed_cases_baseline`、`tier1_digests`）；对 `kind: trace` 行为继续生成冻结 trace 套件并运行一次性黑盒进程 stub 探针。

#### 工作包 1B：`TestRunnerAdapter` 与 Gradle 新鲜度机制
- [ ] **P1-3 实现 `SuiteExecutionReport` 与 JUnit Gradle/Maven Adapter**：将 `bpack/test_adapter.py` 重构为标准 `TestRunnerAdapter` 实现，提取每个 `<testcase>` 的 `classname#name`、状态及 `<failure type="...">` / `<error type="...">` 异常类名，识别编译阶段失败（`compile_ok=False`）。
- [ ] **P1-4 落地报告新鲜度清理与 Gradle 版本自适应**：
  - 执行前递归清理工作区内 `**/build/test-results/**` 与 `**/target/surefire-reports/**`；
  - 统一注入 `--no-build-cache`（绝不注入全局 `--rerun-tasks`）；
  - 解析 `gradle/wrapper/gradle-wrapper.properties`（或 `gradle --version` 缓存）：若 **Gradle ≥ 7.6**，自动在测试 task 后追加 `--rerun` 以兜底自定义 `report_path`；`< 7.6` 依靠清目录 + mtime ≥ 启动时间戳校验。

#### 工作包 1C：Tier-1 / Tier-2 双档路径护栏
- [ ] **P1-5 改造 `factory/workspace.py` 与 `bpack/protect.py`**：
  - 实现 `check_tier1_paths`（匹配 §2.4 全部构建文件、锁文件、`gradle.properties`、`.mvn/**`、全局测试配置、映射测试文件与 `manifest.json`，零容忍 `A/M/D/R`/untracked）；
  - 实现 `check_tier2_paths`（运行 `git diff --diff-filter=MDCR <base> -- <tier2>`，仅豁免 `CHG` 中已签批的 `approved_test_edits` 路径，放行新增 `A`）。

#### 工作包 1D：CI 双环 Gate（`mode: merge`）、变更报告与 `retry` 收口
- [ ] **P1-6 实现 `bp gate --mode merge` 与四分区测试变更报告**：Gate 主体仅读取 `SuiteExecutionReport` 与 `manifest.json`，核对 `expanded_cases ⊆ executed_cases`、方法数不降、`failed == errors == skipped == 0`、`report_fresh == True`，并在 JSON/Markdown 报告中输出 §6.4 定义的四分区测试变更摘要（列出所有 `src/test` 新增文件）。
- [ ] **P1-7 拆分 Gate Controller 与 Test Sandbox 执行器（`factory/gate.py`）**：
  - 支持配置 `sandbox_runner`（如容器 / CI VM 执行命令）：由外部 Controller 只读挂载 Tier-1 路径启动测试沙箱，并在外部独立驱动黑盒 `trace` / `frozen` 检查；
  - 在 CLI 与报告输出中明确标注本地运行为 `UNISOLATED (dev-only, non-mergeable)`，且在文档/报告中写明进程内 `kind: test` 的同 JVM 安全边界声明。
- [ ] **P1-8 收紧 `factory resume --retry`**：在 `RunState` 中区分 `last_failure_kind: "frozen_test_failed" | "gate_failed" | "infra_error"`；凡已进入测试执行且出现冻结测试红灯的 run 禁止原提交 `--retry`（报错提示走 CHG 移出 flaky 映射或推进新实现提交）；纯 infra 失败重试时递增并透传 `--retry-count` 写入 Gate 报告。

#### 工作包 1E：无状态分片 ADOPT 流水线与真实 Java 仓对照验收
- [ ] **P1-9 实现 `factory/adopt.py` 无状态流水线**：
  1. 确定性生成模块划分、文档标题索引、测试类/方法 inventory；
  2. 按 Gradle 子模块（或包目录分片）独立调用 Contract Agent（固定输出 schema 与字数上限，要求每条候选 behavior 绑定既有测试类引用或标为 `GAP`）；
  3. 确定性合并去重、分配稳定 `BEH-*` ID；
  4. 向映射 Java 测试文件注入 `@Tag("BEH-...")`（严禁改断言或新增测试代码，并通过 `git diff` 校验除 `@Tag` 与 `import org.junit.jupiter.api.Tag;` 外无其他测试源码改动）；
  5. 暂停进入人工确认，确认后在测试沙箱跑 `bp gate --mode merge` 并冻结 `manifest.json`。
- [ ] **P1-10 真实 Java 项目同仓 A/B 验收**：在与 `v1-adopt-baseline` 相同的真实 Java / Spring Boot / Gradle 项目上跑完 ADOPT + CI Gate。

**Phase 1 验收门禁**：
- 真实 Java 项目 ADOPT 全流程耗时 **< 60 分钟**；
- 测试文件 diff 100% 仅含 `@Tag` 注解与对应 `import`；
- 篡改 `build.gradle`、`gradle.properties`、新建 `src/test/resources/junit-platform.properties`、修改任意既有未映射测试、模拟 Gradle `FROM-CACHE` / `UP-TO-DATE` 的对抗性演练用例全部被 fail-closed 拦截。

---

### Phase 2：增量 TDD 必红协议、API 签名超集与自动实现闭环（预计 2–3 天）

#### 工作包 2A：三分支 `mode: contract-red` 与 Commit 1 骨架零 AST 约束
- [ ] **P2-1 实现 `bp gate --mode contract-red` 三分支校验**：
  - 自动检测契约新增/变更 behavior 类型与 Commit 1 的 `src/main` diff：
    1. **新/改公开签名分支**：允许 `src/main` diff 非空（受 `policy.skeleton_max_lines` 文件数/行数硬上限约束），在 **Untrusted Test Sandbox** 内执行测试，要求 `compile_ok == True`、映射用例全命中、`passed == 0`、`skipped == 0`，且失败异常类型全部属于 `{AssertionError, AssertionFailedError, ComparisonFailure, UnsupportedOperationException}`；
    2. **不改签名 bugfix / 行为变更分支**：机械强制 Commit 1 `src/main` diff 为空，在 Test Sandbox 内编译通过且映射测试仅因断言异常变红（`passed == 0`）；
    3. **`kind: trace` 增量分支**：机械强制 Commit 1 `src/main` diff 为空，对基线跑 `bp check` 必红，且通过 `discriminating.py` 黑盒进程 stub 探针。
- [ ] **P2-2 契约确认卡片内联 `src/main` 骨架 diff 与构建窗口检查**：在 `escalation.md` 契约审批摘要中原样渲染 Commit 1 的全部 `src/main` diff 与构建脚本（`build.gradle*` 等）diff，供人工一次拍板 API 签名与测试依赖。

#### 工作包 2B：公开 API 成员签名单调超集校验
- [ ] **P2-3 实现 `bpack/api_snapshot.py`**：
  - Commit 1 编译后，对 `git diff --name-only <base> <contract_commit> -- '**/src/main/**/*.java'` 对应 `.class`（排除 `*$*` 匿名/内部类及注解处理器生成目录）运行 `javap -public`；
  - 剥离第一行类型头（忽略 `extends` / `implements` / `final` / `abstract`），过滤 `synthetic`、`bridge`、Lombok 生成成员及所有 `<init>(...)` 构造器，将规范化后的公开字段与方法签名集合写入 Tier-1 `specs/<feature>/api-signatures.json`（纳入 `manifest.json` SHA-256 保护）；
  - Commit 2 `bp gate --mode merge` 重新提取对应类成员签名，断言 `Commit 1 集合 ⊆ Commit 2 集合`（`record` 组件修改因访问器签名变化自动判拒绝）。

#### 工作包 2C：自动实现循环、受影响模块快跑与 Escalation 特批闭环
- [ ] **P2-4 受影响模块增量反馈循环**：在 `orchestrator.py` 的 Commit 2 循环中，每轮先做本地 Tier-1/Tier-2 Git 路径防呆检查（违规当轮秒级回滚并反馈）；通过后按 Gradle 子模块路径（如 `:order-service:test --rerun`）先跑受影响模块快速收敛，全部通过后再触发 CI Test Sandbox 跑全仓 `bp gate --mode merge`。
- [ ] **P2-5 既有未映射测试冲突 Escalation 闭环**：当 Coding Agent 判定既有 Tier-2 测试过时并输出结构化冲突声明（或触碰 Tier-2 被拦截达阈值）时，暂停并生成 `TEST_CONFLICT` Escalation；支持 `factory approve <run_id> --approve-test-edit <path> --reason "..."` 写入 `changes/CHG-*.yaml` 的 `approved_test_edits` 并恢复运行，最终在合并报告第 3 分区完整展示。
- [ ] **P2-6 禁止 Commit 2 直接扩展契约映射**：锁定 Commit 2 期间 `behaviors.yaml` 与 `manifest.json` 不可变；若需将新测试升格为契约 Oracle，提供独立 `factory refresh-contract`（或下一轮契约提交）触发人工确认与 `bp freeze`。

#### 工作包 2D：主线切换与文档收口
- [ ] **P2-7 合入 `main` 并更新 `README.md` / `AGENTS.md`**：Phase 1 与 Phase 2 真实 Java 演练全部通过后，将 `v2` 合入 `main`，同步更新 `README.md`、`AGENTS.md` 与 `factory.example.yaml`（移除已废弃命令与旧四模式描述，标注风险清单中的同 JVM 边界与无 holdout 过拟合说明）。

**Phase 2 验收门禁**：
- 在真实 Java / Spring 项目上完成至少 **1 个新增 API 需求** + **1 个不改签名 bugfix** + **1 个过时 Tier-2 测试 Escalation 审批** 的端到端演练；
- 故意在 Commit 1 塞入假绿空测试、编译错误测试、或在 Commit 2 放宽方法参数类型（`String -> CharSequence`）均被机械拦截。

---

### Phase 3：多语言、断言强度与运行时审计扩展（按触发条件启动）

| 扩展项 | 启动触发条件 | 实施要点 |
|---|---|---|
| **Node / TypeScript `TestRunnerAdapter` 与 `tsc -d` 快照** | 首个真实 Node / TS 目标项目确定具体测试框架（Vitest / Jest / `node:test`） | 实现对应 JSON/JUnit reporter 解析产出 `SuiteExecutionReport`；在 `api_snapshot.py` 增加 `tsc --declaration --emitDeclarationOnly` 导出成员子集比对；Gate 主体零改动 |
| **PITest 映射测试断言强度插件** | Phase 2 稳定运行后，需闭合“触达了新 API 但断言过弱（如 `assertTrue(true)`）”缺口 | 作为 `bp freeze` / CI Gate 可选插件，仅以 `manifest.json` 中的映射测试类 (`targetTests`) 和本轮变更业务类 (`targetClasses`) 运行 targeted PITest |
| **Spring 组件扫描替身 Bean 运行时拦截** | 审计发现或需机械封堵 `src/test/java` 下新增 `@Configuration` 替身类污染 `@SpringBootTest` | Gate 运行冻结测试时开启 Spring `--debug` condition evaluation report，解析正匹配配置类源文件路径，与 `git diff --diff-filter=A <contract_commit> -- '**/src/test/java/**'` 求交集，非空即 fail-closed 拒绝 |
| **外部轻量 Holdout（可选恢复）** | 高敏业务场景出现针对可见 JUnit 测试输入的查表过拟合，且团队不希望人工审 `src/main` diff | 仅针对外部黑盒 `trace` 边界在 Trusted Gate Controller 侧加载沙箱不可见的私有 `holdout.jsonl` 执行补充校验 |

---

## 4. 必测对抗性与边缘用例矩阵（Verification Matrix）

每个阶段合并前必须在 `tests/` 中落地以下自动化回归测试：

1. **Tier-1 绕过拦截**：修改 `build.gradle`、`gradle.properties`、`.mvn/jvm.config`、`package-lock.json`，或**新增** `src/test/resources/application-test.properties` / `junit-platform.properties` → 本地护栏与 `bp protect` 均必须拒绝。
2. **Tier-2 存量保护与新增放行**：在 `src/test/java` 新增 `NewHelperTest.java` 与 `src/test/resources/fixtures/new.json` → 放行；修改或删除既有未映射 `LegacyTest.java` 1 行代码 → 未经 Escalation 批准必须拒绝，经 `--approve-test-edit` 写入 `CHG` 后放行且出现在报告第 3 分区。
3. **Gradle 新鲜度防假绿/假红**：预置旧的 `build/test-results/test/TEST-Foo.xml`（全绿）并模拟缓存恢复或自定义 `report_path` → 旧报告被清理，Gradle ≥ 7.6 注入 `--rerun` + `--no-build-cache`，绝不读取陈旧绿灯报告。
4. **`contract-red` 死法甄别**：
   - 新增测试为空壳 `assertTrue(true)`（`passed == 1`）→ `contract-red` 拒绝冻结；
   - 新增测试存在语法错误或 Spring DI 启动 `BeanCreationException` → `contract-red` 拒绝冻结；
   - 不改签名 bugfix 却在 Commit 1 修改了 `src/main` → `contract-red` 拒绝冻结；
   - 最小 `UOE` 骨架编译通过且测试因 `UnsupportedOperationException` / `AssertionFailedError` 失败 → `contract-red` 放行并生成 `manifest.json` + `api-signatures.json`。
5. **API 签名单调超集边界**：
   - Commit 2 为骨架 `@Service` 类新增构造器注入参数、实现新内部接口 `implements Auditable`、新增私有或跨包 `public` 辅助方法 → **放行**（不误杀）；
   - Commit 2 将骨架方法参数从 `String` 放宽为 `CharSequence`、删掉已声明方法、或修改 `record` DTO 组件 → **拒绝**。
6. **Flaky `resume --retry` 封堵**：冻结测试失败进入 `escalated` 后调用 `factory resume <id> --retry` → 直接报错阻断；模拟 VM 启动失败（未产生测试执行结果）调用 `--retry` → 放行且 Gate 报告 `retry_count == 1`。
