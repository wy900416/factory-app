---
doc: factory-app v2 design proposal
status: proposed
owner: tony
date: 2026-12-30
---
# factory-app v2 设计提案：以冻结测试 Oracle 为中心

> **提案摘要**：v2 不再把 trace corpus 作为唯一或中心验证资产，而是把项目现有测试（JUnit 及将来的 Node 测试）作为主要行为证据，把映射到 behavior 的测试与构建/测试全局基建冻结为不可变 oracle，并对既有未映射测试实施存量只读保护。trace corpus 只保留 CLI / HTTP / Kafka / TCP / 外部服务等协议边界。ADOPT 改为文档、测试、源码驱动的有界无状态流水线；增量需求采用“最小 `UnsupportedOperationException` 签名骨架 + 冻结测试必红”的静态类型 TDD 落地协议；不可信代码执行收敛到 CI 专用 VM，最终由人点击合并。

---

## 1. 背景与问题

当前项目同时承担了：

1. `bpack` 行为契约验证器；
2. `factory` 自主 Agent 编排器；
3. 多协议测试基础设施（CLI / HTTP / Kafka / TCP / 外部服务）；
4. JUnit / Maven / Gradle 测试适配与静态断言审计；
5. 契约治理（CHG、known deviations、coverage、holdout、discriminating）。

这带来了三个问题：

- **验证资产与真实项目不匹配**：真实项目已有大量 JUnit 测试，但当前设计以 trace corpus 为中心，导致 ADOPT 生成大量重复 corpus，人工审阅噪音大、耗时长。
- **支持范围大于验证范围**：四类生命周期模式、三协议、多类测试适配和多种交付方式中，只有 ADOPT 在真实项目上跑通；最复杂的自动实现循环主要是合成测试。
- **安全边界被过度实现**：L1/L2/L3、bwrap、导出工作区、路径保护、子进程 `python -I` 等机制堆叠，但候选实现仍以普通用户权限运行，无法形成真实隔离。安全应依赖一个明确边界，而不是更多检查层。

同时，真实项目使用的技术栈是 Java + Gradle + JUnit + Spring Boot 与 Node / TypeScript；边界覆盖 CLI、HTTP、Kafka、TCP、文件系统 / SQLite 和外部服务。继续以 trace corpus 为唯一中心，会持续产生低价值 corpus 和维护成本。

---

## 2. 目标、非目标与已确认约束

### 2.1 目标

- 两个目标并存：**可信的行为回归门禁**与**自动实现新需求的 factory**。
- 先证明“ADOPT + gate”可靠，再接自动实现循环。
- 用项目现有测试降低 ADOPT 成本，减少契约和 corpus 噪音。
- 保持 Java / Spring / Gradle / JUnit 与 Node / TypeScript 的支持能力。
- 保持 CLI、HTTP、Kafka、TCP、文件系统 / SQLite、外部服务的边界验证能力。
- 保持零依赖、确定性的内置 mock / replay 能力。
- 把不可信 Agent 和被测代码的执行收敛到 CI 专用 VM。

### 2.2 v2 非目标

- 不做 holdout、不做 coverage 完整性门禁，也不引入行覆盖率兜底门禁；Phase 1–2 不做源码级变异检测（`trace` 边界保留现有轻量黑盒进程级冻结探针；映射测试的断言强度变异检测留到 Phase 3 以 PITest 插件形式按需引入）。
- 不要求本机沙箱；本机可以跑完整流程，但不具备安全隔离保证。
- 不自动合并；最终由人点击合并。
- 不在 v2 中确定 Node 测试框架（Jest / Vitest / Mocha / node:test 待定，先通过统一 adapter 接口解耦）。
- 不重写 bpack 的 contract / behaviors / comparator / frozen 数据模型。
- 不继续扩展四类生命周期独立状态机；先裁剪旧状态机，再收敛成“契约落地（ADOPT 或增量骨架）+ 自动实现”一条主流程。

### 2.3 已确认的产品约束

| 议题 | 结论 | 原因 |
|---|---|---|
| 主线排序 | 先做可信的 ADOPT + gate，再接自动实现 | 先把验证闭环做实，避免自动实现建立在不可靠的验证之上 |
| 威胁模型 | 需要对抗性隔离 | Agent 和被测代码都不可信 |
| 隔离边界 | CI 使用专用 VM / self-hosted runner；本机无安全隔离 | 本机保留文件级路径护栏仅作快速防呆回滚，最终合并只接受 CI 结果 |
| 主要证据 | 已有 JUnit / 项目测试为主，trace corpus 为辅 | 真实项目已有大量测试，避免重复造 corpus |
| JUnit 映射 | `tests: [...]` 列表（审阅单元）+ `manifest.json` `Class#method`（校验单元）+ `@Tag` | 契约保持类级可读性，Gate 保留方法级精确核对 |
| behavior 粒度 | 契约审阅按类级为主（1..N 个测试类 / 文件，`@Tag` 兜底巨型类）；冻结校验落到 `Class#method` | 控制契约规模且不降低现有方法级执行校验粒度 |
| 冻结范围（Tier-1） | 映射测试、`tests/frozen/manifest.json`、构建脚本、显式测试基类、测试全局配置、API 签名快照、trace / frozen suite | 堵住改构建脚本、减测试方法、伪造 XML 或注入全局配置绕过测试文件的后门 |
| 未映射测试与夹具（Tier-2） | 既有文件在自动实现循环中只读（禁 `M/D/R`），允许新增（`A`）；修改须走 Escalation 人工审批 | 防止自动修复通过暗改旧测试拿绿灯，同时保留新增测试与新数据夹具的自由 |
| 强制检查 | 完整现有回归测试、trace corpus、frozen suite（+ 增量 API 签名超集校验） | v2 不引入 holdout / coverage；映射测试断言强度变异检测留 Phase 3（PITest） |
| 人工确认点 | 契约确认 +（按需 Escalation 特批）+ 最终点击合并 | 契约是主审批单元；异常破例与最终合并由人拍板 |
| 自动实现 | 允许自动修复直到通过或预算耗尽 | 减少人工介入，但预算耗尽或需动旧测试时必须升级 |
| 回归时机 | 每轮先跑受影响模块，最终合并前跑全仓库 | 平衡反馈速度和合并前完整性 |
| Flaky 处置 | 走 CHG 人工移出映射并记录原因，禁止静默自动重试 | 自动重试会掩盖真实并发/竞态回归，破坏不可变 oracle |
| 治理 | CHG 只保留为契约变更记录；known deviations 放入契约审阅 | 契约提交即审批事实，避免重复状态机 |
| 兼容性 | 允许大改 CLI、模式、状态机、目录格式 | 以清晰架构为先，不背历史兼容包袱 |
| ADOPT 时间预算 | 1 小时内 | 降低真实项目上的建基线成本 |
| ADOPT 测试修改权限 | 只允许添加标签 / 注解，不生成断言或新测试 | 不改变存量测试语义，只建立基线映射 |
| 项目技术栈 | Java + Gradle + JUnit + Spring Boot；Node / TypeScript | 真实项目技术栈 |
| 协议范围 | CLI、HTTP、Kafka、TCP、文件系统 / SQLite、外部服务 | 真实项目覆盖的集成面 |
| mock 策略 | 继续内置 mock / replay | 保持零依赖和确定性；作为适配层保留 |

---

## 3. 建议：以冻结测试 Oracle 为中心

### 3.1 证据只有两类与映射基数规则

v2 的 behavior 只接受两种 evidence：

1. **test**：指向项目里的一个或多个测试类 / 测试文件（JUnit，未来适配 Node 测试框架），辅以显式 `@Tag("BEH-...")` 标签。
2. **trace**：指向 CLI / HTTP / Kafka / TCP / 外部服务边界的行为 trace。

建议契约示意：

```yaml
behaviors:
  - id: BEH-ORDER-001
    requirements: [FR-001]
    evidence:
      kind: test
      tests:
        - com.acme.OrderServiceTest
      tag: BEH-ORDER-001
    # 或：
    # kind: trace
    # examples: [TR-0001, TR-0002]
```

**基数与粒度规则（审阅单元与校验单元分层）**：

- **契约审阅单元按类级映射**：在 `behaviors.yaml` 中，`tests: [...]` 以测试类 / 测试文件为主（一个 behavior 对应 1..N 个测试类），供人工控制审阅规模；针对存量千行级巨型 `*ServiceTest`，允许辅以类级 / `@Nested` / 方法级 `@Tag("BEH-...")` 建立锚点，后续增量优先新建独立测试类并追加进 `tests: [...]`。
- **冻结校验单元落到 `Class#method`**：类级审阅**不降低机械校验粒度**。Commit 1 冻结时将映射解析展开为 `ClassName#methodName` 全集写入 `tests/frozen/manifest.json`（保留现有 `test_adapter.py` 的 `Class#method` selector 匹配能力），供 Gate 逐方法核对 `executed_cases`。
- **Schema 一次性切换（不留单值兼容分支）**：`evidence.tests` 仅接受非空列表；旧式单值 `test:` 字段在 `bp check-contract` 中直接报错并提示改为列表，不做静默双轨兼容。
- **删除运行期静态断言正则审计**：不再在运行阶段通过正则或 AST 猜测测试是否有“真实断言”或“operation anchor”。

### 3.2 冻结范围与 Tier-1 / Tier-2 双档路径护栏

放弃静态追踪“某个映射测试依赖了哪些 fixture 文件”（跨语言静态依赖推断必然漏报，会把刚删除的静态发现复杂度请回来），改用目录/路径约定分为两档机械护栏（在编码循环中复用 `workspace.py` 做本地快速防呆回滚，并在 Gate 中做 Git tree 校验）：

| 档位 | 规则（相对 `contract_commit`） | 覆盖路径 | 设计原因 |
|---|---|---|---|
| **Tier-1：严格只读** | 禁止新增（`A`）、修改（`M`）、删除（`D`）、重命名（`R`）及未跟踪残留 | 1. 映射到 behavior 的测试文件<br>2. 契约与冻结清单：`specs/`、`changes/`、`tests/frozen/`（含 **`tests/frozen/manifest.json`**：记录每条 behavior 的映射 `Class#method` 全集与 Commit 1 `executed_cases` 基线）、Commit 1 产出的公开 API 签名快照<br>3. 构建、锁文件与编译配置：`build.gradle*`、`settings.gradle*`、`gradle.properties`、`*init.gradle*`、`gradle.lockfile`、`gradle/**`、`pom.xml`、`.mvn/**`、`package.json`、`package-lock.json`、`pnpm-lock.yaml`、`yarn.lock`、`tsconfig*.json` 及测试框架配置（如 `jest.config.*`、`vitest.config.*`）<br>4. 显式声明的共享测试基类路径（`*TestBase*` 命名识别仅作 advisory 提示；即便漏标，既有基类仍受 Tier-2 禁 `M/D/R` 保护，修改只会导致违规或测试变红，属于 fail-closed）<br>5. 测试全局配置：`src/test/resources/` 下的 `junit-platform.properties`、`application*.{yml,yaml,properties}`、`META-INF/**` | 只锁测试文件而不锁构建入口、锁文件与全局配置，Agent 可通过 `gradle.properties`（注入 `org.gradle.jvmargs=-javaagent`）、`.mvn/jvm.config`、`build.gradle` 加 `exclude`、写假 XML，或新建高优先级 `application.properties` / `junit-platform.properties`（开启 `junit.jupiter.extensions.autodetection.enabled`、`conditions.deactivate` 或改写 Tag 过滤）无痕绕过冻结测试；`manifest.json` 则为 Gate 核对“方法数不降、全量执行”提供不可变基准 |
| **Tier-2：存量只读、允许新增** | 既有文件禁止修改/删除/重命名（`git diff --diff-filter=MDCR <contract_commit>` 必须为空）；允许新增文件（`A`） | 1. 未映射的既有测试代码（其余 `src/test/**` / `test/**`）<br>2. 普通测试数据夹具（其余 `src/test/resources/**`） | 允许实现阶段合法新增单元测试与新测试所需的资源夹具，同时封死对既有回归测试和既有夹具的就地暗改；若新增夹具通过通配扫描污染了已冻结测试，冻结测试会在 Gate 上直接变红（动态 fail-closed） |

**既有未映射测试冲突的唯一出口**：

- 自动实现循环中**不设全局放行开关**，也不做“断言级 diff 解析”（不改断言仅改 mock/入参同样能废掉测试，且在 Java 单测类中删一个方法在 Git 层也是文件修改 `M`）。
- 若某个既有未映射测试因新需求确实过时：
  1. 优先在契约阶段（Commit 1）前置声明并随契约审阅同步调整；
  2. 若在实现阶段暴露冲突，Agent 只能提交结构化 **Escalation**（指明冲突测试文件与关联 `BEH-*`）升级给人审批；人工批准后必须生成覆盖该文件的**可审计变更记录**，方可放行该文件的修改/删除，并强制进入最终合并摘要。
- **Commit 2 新增测试的映射生命周期闭环**：`behaviors.yaml` 与 `tests/frozen/manifest.json` 在 Commit 2 全程处于 Tier-1 严格只读，**禁止实现阶段直接扩展契约 behavior 映射**。Commit 2 新增的测试默认仅作为**普通项目回归测试**合入（合并后在下一轮自动受 Tier-2 存量只读保护），不自动获得契约 Oracle 身份；若确需将新测试升格为契约 Oracle，必须在合并前（或下一轮）经人工确认单独执行一次 `bp freeze` 契约刷新提交以更新 `behaviors.yaml` 与 `tests/frozen/manifest.json`。

### 3.3 完整回归仍然是提交要求，但与契约 Oracle 职责不同

强制检查为：

- 完整现有回归测试（构建是运行测试的前置条件）；
- trace corpus（CLI / HTTP / Kafka / TCP / 集成边界）；
- frozen suite（及增量模式下的公开 API 签名超集校验）。

**原因**：

- 既有未映射测试受 Tier-2 文件级只读保护（未经 Escalation 人工批准不可修改或删除），因此不会在自动修复中被静默弱化；但未映射测试未经过契约级业务语义审阅，且本轮新增（`A`）测试不受既有契约约束。
- Gate 报告和最终合并说明必须把**冻结映射测试（契约 Oracle）**、**既有未映射回归测试**、**Escalation 特批变更**与**本轮新增测试**区分展示。

### 3.4 判别力分层策略（v2 不引入 holdout / coverage 门禁）

v2 第一版不做 holdout 和 coverage 完整性门禁，也不引入“行覆盖率 > 0”这类几乎从不失败、反而制造虚假安全感的弱检查。测试判别力按生命周期场景分层处理：

| 场景 | 测试来源 | 判别力风险 | v2 策略 |
|---|---|---|---|
| **ADOPT（存量纳管）** | 人工编写（早于 Agent 介入） | 低（并非针对 Agent 刷绿灯构造；核心风险是后续被篡改） | **不做判别器**。篡改风险由冻结 + Tier-1/Tier-2 只读护栏解决 |
| **增量 / 新需求（Phase 2）** | Contract 阶段先于实现生成 | 高（存在空壳测试或弱断言风险） | **TDD 骨架协议免费提供“接触性判别”**（见 §5.2：在 `UnsupportedOperationException` 骨架下必红、实现后变绿，空壳 `assertTrue(true)` 在骨架下即绿会被直接拒收）；**断言强度判别留到 Phase 3 以 PITest 插件形式仅针对映射测试引入** |
| **协议边界（`kind: trace`）** | 契约 trace corpus | 中（常量返回假服务） | 保留现有轻量黑盒进程级 stub 探针，仅在 `bp freeze` 时一次性执行，不进每轮 Gate |

> **诚实边界声明**：Phase 2 的 TDD 骨架协议机械保证“映射测试确实触达了新 API 且依赖其执行完成”，但不保证断言强度（例如调用新方法不抛异常后仅 `assertTrue(true)` 仍可过关）；闭合断言强度只能靠变异测试，明确留待 Phase 3 通过成熟生态工具 PITest 解决，绝不在 `bpack` 内自研跨语言源码 stub 生成器。

### 3.5 Flaky 测试处置策略

真实 Java / Spring 测试套件常因端口竞争、共享数据库残留、执行顺序或时钟敏感产生偶发失败（flaky）：

- **禁止对冻结映射测试做静默自动重试（含封堵 `resume --retry` 绕过口）**：自动重试会把候选代码新引入的并发/竞态回归伪装成偶发抖动自我消化，直接在不可变 Oracle 上打出漏洞。现有 `factory resume --retry` 会整轮重跑并覆盖已红的冻结测试结果，属于静默重试通道，v2 必须收紧：**凡已产生冻结测试失败结果的 run，禁止直接 `--retry` 重刷验证**（若为固有 flake 只能走 CHG 移出映射；若为代码缺陷需继续修复则必须产生新的候选实现提交）；允许原提交 `--retry` 的情形**仅限未进入测试执行的纯基础设施失败**（如构建依赖拉取失败、CI VM 启动异常），且每次重试必须累加并写入 Gate 报告的 `retry_count` 字段。
- **唯一合法处置路径**：确认某个已冻结映射测试存在固有 flake 后，必须通过契约变更（CHG）由人工批准将其移出 behavior 映射（降级隔离修复）并记录原因。

---

## 4. ADOPT 重新设计

### 4.1 ADOPT 的真实价值定位

ADOPT 面对的是已经跑通的存量实现，映射测试在冻结当下“按构造即绿”——**ADOPT 冻结动作本身并不证明存量代码没有 bug，它的价值 100% 在于为后续增量修改建立不可变回归基线**。因此：

- ADOPT 的核心交付物是一张**低噪音、人工可快速审阅的 `behavior -> tests` 映射表与缺口清单**，而不是一张“验证通过”的证书；
- “1 小时内完成”衡量的是建基线的映射与审阅成本，不应为了提高 ADOPT 阶段的所谓 oracle 强度去叠加额外判别器。

### 4.2 输入与流程

输入：项目文档、现有测试与测试元数据、源码（仅用于查漏和核对，不复制实现细节）。

```text
文档 + 测试 + 源码
        ↓
确定性 inventory
  - 测试类 / 方法 / 标签
  - 文档章节与需求
  - 构建模块与依赖图
  - 源码索引
        ↓
按模块的无状态抽取
  - 每个模块只看到必要上下文
  - 输出 behavior 候选
  - 每个候选必须给出证据引用
        ↓
确定性合并、去重、稳定 ID
        ↓
给映射测试添加标签 / 注解（如 @Tag）
        ↓
人工审阅：behavior -> tests 映射 + 缺口
```

### 4.3 防 context rot

针对已确认的五种 context rot 场景，采取以下措施：

1. **长对话遗忘**：ADOPT 使用无状态分片完成，每个模块独立运行，不依赖上一个模块的对话记忆。
2. **上下文装不下**：先做 inventory，再做检索；按模块、测试类、文档章节切块。
3. **多 Agent 不一致**：每片只输出结构化结果，最终由确定性合并步骤去重和排序。
4. **重复读代码**：生成源码和测试索引，复用检索结果，不重复整仓阅读。
5. **摘要越来越长**：每个 behavior 的输出有固定 schema 和长度约束，不生成大段自由文本。

### 4.4 其他约束

- ADOPT 期望在 1 小时内完成；大项目按模块增量运行。
- ADOPT 只为映射测试添加标签 / 注解，不改断言、不生成新测试。
- 如果某个 behavior 没有测试，记录为契约缺口，不伪造测试。
- 契约大小按文档和测试自然生成，不人为设目标；behavior 粒度以测试类 / 文件为主（巨型类辅以 `@Tag`），防止膨胀。
- trace corpus 只补测试类无法表达的 CLI / HTTP / Kafka / TCP / 外部服务边界。

---

## 5. Factory 流程与双场景 Commit 1 协议

### 5.1 统一主流程

裁剪旧版四类独立生命周期状态机，收敛为单一主线（ADOPT 在 Commit 1 验证通过后即可直接进入交付；增量需求继续走 Commit 2 自动实现循环）：

```text
契约生成（存量 ADOPT 抽取 / 增量契约 + 最小骨架 + 验收测试）
        ↓
人工确认契约（含最小公开 API 骨架与映射测试）
        ↓
Commit 1：契约落地与机械校验（冻结 Tier-1 资产与 API 签名快照）
        ↓  [ADOPT 到此经 CI VM 验证后直接合并交付]
Commit 2：Agent 自动实现（仅增量 / 变更需求）
  - Tier-1 严格只读，Tier-2 既有文件只读（冲突须走 Escalation）
  - 自动修复直到通过或预算耗尽；每轮先跑受影响模块
        ↓
CI 专用 VM 全量 Gate：
  - Tier-1 / Tier-2 保护校验 + 公开 API 签名超集校验
  - 完整回归测试（含冻结映射测试全覆盖核对）
  - trace corpus & frozen suite
        ↓
最终人工点击合并
```

### 5.2 Commit 1 的两种机械验收语义（存量 vs 增量）

在 Java / TypeScript 等静态类型语言中，增量需求若涉及新类、新方法或新 DTO 字段，未改 `src/main` 时测试代码直接调用新 API 必然导致编译失败（`cannot find symbol`）；反之若不校验测试编译与失败原因，又可能把语法错误或幻觉 API 冻进不可变集合导致 Commit 2 死锁。因此 Commit 1 按场景执行以下确定性协议：

1. **存量 ADOPT 模式（Commit 1 必绿，走 Gate `mode: merge`）**：
   - 仅允许契约文件与既有测试上的标签/注解变更（`src/main` diff 必须为空）；
   - 运行映射测试与 trace 必须**编译通过且全部变绿**。
2. **增量 / 行为变更模式（Commit 1 必红且红因受控，走 Gate `mode: contract-red` 三分支矩阵）**：
   - **分支 A — 新增或变更公开 API 签名（Java / TypeScript）**：允许 Commit 1 同时提交 `src/main` 中的最小公开 API 签名骨架（方法体仅 `throw new UnsupportedOperationException("TODO")`）+ 冻结测试 + 契约；要求 `testCompile` 100% 通过，且新增/变更映射测试全部因 `UnsupportedOperationException` 或 `AssertionError` 失败；
   - **分支 B — 不改公开签名的 bug fix / 内部行为变更**：**机械要求 Commit 1 的 `src/main` diff 为空**，仅提交新增/更新的冻结测试 + 契约；要求对现有 `src/main` 编译通过，且新增映射测试全部因 `AssertionError` 失败（证明复现了缺陷或新旧行为差异）；
   - **分支 C — `kind: trace` 增量协议边界**：**机械要求 Commit 1 的 `src/main` diff 为空**，仅提交新增/更新的 `corpus.jsonl` trace + 契约；要求对现有基线运行 `bp check` 必红，且通过一次性黑盒进程 stub 探针；
   - 任何编译错误、Spring 容器启动/依赖装配崩溃、引用不存在符号或未写实现即“假绿”（`passed > 0`）的结果，一律打回契约阶段，禁止冻结。

> **Commit 1 `src/main` 骨架写权限面的零 AST 机械约束**：
> 不在 `bpack` 中自研 Java/TS 静态源码安全扫描器（Spring 注解如 `@Value("#{...}")` 即使方法体仅有 `UOE` 仍可执行代码，静态正则必然漏报），改用三条机械规则收敛风险：
> 1. **执行隔离对齐**：Commit 1 的 `mode: contract-red` 编译与测试**同样在不可信 Test Sandbox（CI VM/容器）内执行**，绝不在可信控制器宿主上裸跑；
> 2. **默认禁写 `src/main`**：凡不涉及公开签名新增/变更（上述分支 B、C），机械强制 Commit 1 `src/main` diff 为 0；
> 3. **体积硬上限与内联审阅**：分支 A 触碰 `src/main` 时施加严格的文件数与行数预算上限，并在契约确认摘要中**原样内联展示全部 `src/main` diff**（明确将最小 API 签名纳入人工契约审阅，配合 `passed == 0` 动态兜底）。

> **构建脚本修改的唯一窗口约束**：由于 Tier-1 在 Commit 1 之后即锁死 `build.gradle*` / `gradle/**` / `pom.xml` / `package.json`，**Commit 1 是唯一允许调整构建配置的窗口**——测试依赖（如 `spring-boot-starter-test`、`awaitility`）、`test` task 的 JUnit XML 输出与 Tag 过滤配置、以及 Gradle Wrapper 版本（推荐升级至 ≥ 7.6 以支持 `--rerun`）必须在 Commit 1 一次定稿并随契约审阅落地。Commit 2 若发现缺少依赖或构建配置问题，严禁在实现阶段直接改构建文件，只能退回重开契约或走 Escalation 人工审批。

### 5.3 Commit 2 公开 API 签名单调超集校验

骨架进入 `src/main` 后处于实现阶段可写区。Commit 2 的主防线是**冻结测试 + `testCompile`**（删改被调用方法会直接编译失败）；在此之上增加一条低成本的编译器签名快照校验，用于拦截参数类型放宽（如 `String -> CharSequence`）、返回类型协变、受检异常抹除等 `testCompile` 会放过的契约面漂移：

- **单调超集判据**：`Commit 1 骨架类的公开成员签名集合 ⊆ Commit 2 对应类的公开成员签名集合`（使用编译器自带工具提取，如 Java `javap -public`、TypeScript `tsc --declaration`）。允许 Commit 2 新增辅助类、新增 Repository/组件方法以及扩展构造器，禁止删除或修改 Commit 1 已声明的成员签名（注：Java `record` 增删组件会改变 canonical 访问器签名，按修改拒绝符合 DTO 契约语义）。
- **四个实现约束**：
  1. **快照存入 Tier-1 只读区**：签名快照在 Commit 1 生成并随契约一起提交至 Tier-1 受保护路径；禁止放在构建临时目录或可写区由 Commit 2 自产自比。
  2. **范围仅限 Commit 1 触及的骨架类**：只提取 Commit 1 diff 中 `src/main` 下 `A/M` 源文件对应的编译产物，不锁全仓既有内部 `public` 类，也不扫描注解处理器生成的派生类（如 MapStruct `*Impl`）。
  3. **只比声明成员，不比类型头**：仅提取字段与方法声明行参与集合比较，忽略类头部的 `extends` / `implements` / `final` / `abstract` 修饰变化（允许 Commit 2 为骨架类实现新内部接口）。
  4. **过滤编译器合成成员与构造器 `<init>`**：过滤 `synthetic`、`bridge`、匿名/内部类（`$1`、`$Builder`）、Lombok 生成成员，并统一忽略构造器 `<init>`（Commit 1 空骨架类会由 `javac` 隐式生成无参 `public Foo()`，Commit 2 接入 Spring 构造器注入后该隐式无参构造器会消失；而构造器不兼容在直接 `new` 的单测中会触发 `testCompile` 失败，在 Spring 测试中会触发容器装配失败，两侧均 fail-closed）。

---

## 6. Gate 与安全设计

### 6.1 双环信任边界（Gate Controller vs Test Sandbox）与同 JVM 诚实降级

仅把候选代码放进 CI VM 还不够——若 Gate 裁判（`bp gate`）与被测代码在同一可写环境、同一权限下运行，候选代码仍可通过篡改工作区 XML 报告或进程状态伪造绿灯。因此 CI 环境必须拆分为两层：

```text
Trusted Gate Controller / Verifier（沙箱外 / 特权控制层）
  - 持有干净 Git 基线、Tier-1 只读快照与 manifest.json
  - 校验 Git diff、SHA-256 摘要，并从沙箱外部发起黑盒 trace / frozen 协议探测
        │
        │ 只读挂载 Tier-1 资产；采集受控测试执行结果
        ▼
Untrusted Test Execution Sandbox（CI 专用 VM / 隔离容器）
  - 运行不可信候选代码、Gradle / Maven / Node 构建与进程内测试（Commit 1 & Commit 2）
```

- **跨进程硬隔离（`kind: trace` / `frozen`）**：黑盒 CLI / HTTP / Kafka / TCP 验证由外部 Trusted Gate Controller 发起请求并核对响应，候选代码无法接触裁判内存与判定结果，具备完整对抗性隔离。
- **同进程测试的诚实安全声明降级（`kind: test`）**：JUnit / Node 单元与集成测试（如 `OrderServiceTest`）与被测业务代码（`OrderService`）**天然运行在同一个 JVM / V8 内存空间内**。即便把控制器移出沙箱并只读挂载 Tier-1 文件，同一 JVM 内的恶意 `src/main` 代码在理论上仍可通过反射、调用栈嗅探（`StackTraceElement`）或 Shutdown Hook 干扰同进程测试结果。因此提案明确声明：对进程内 `kind: test`，CI 沙箱与 Tier-1 只读挂载保证的是**宿主机安全、冻结文件不可篡改、裁判程序不可篡改**，**不承诺防御同一 JVM/V8 进程内存空间内的对抗性运行时劫持**。
- **本地路径护栏不是安全边界**：本机保留 Tier-1 / Tier-2 Git 路径检查与自动回滚，定位纯粹是**自动编码循环中的快速防呆护栏（Fast-fail Guardrail）**；最终合并只接受 CI Gate 结果。

### 6.2 Gate 阶段与 `TestRunnerAdapter` 归一化契约

Gate 明确分成三个阶段：

1. **静态阶段**：校验契约 schema、Tier-1 / Tier-2 Git 路径变更（核对已批准的 Escalation 记录）、冻结资产 SHA-256 摘要一致。
2. **执行阶段**：在 CI VM 内执行构建、公开 API 签名超集核对、完整回归测试、trace corpus、frozen suite。
3. **报告阶段**：只提取归一化结构化报告交给下游与合并界面。

**Adapter 接口解耦**：Gate 主体不写死任何 JUnit XML 或 Gradle 专有逻辑，只消费 `TestRunnerAdapter` 返回的语言无关归一化指标：

- `executed_cases`：本次实际执行的测试方法标识集合（如 `ClassName#methodName`）；
- `passed` / `failed` / `errors` / `skipped`：各状态计数及失败异常类型摘要；
- `report_fresh`：报告新鲜度校验结果；
- `retry_count`：当前 run 发生的基础设施级重试次数。

**Gate 期望模式（严禁混用）**：

- **`mode: contract-red`（增量 / 行为变更的 Commit 1 契约冻结校验）**：要求 `testCompile` 100% 通过、`report_fresh == true`，且新增/变更映射测试全部命中 `executed_cases`、`skipped == 0`，并**全部以 `AssertionError` 或 `UnsupportedOperationException` 失败**。出现任何 `passed > 0` 即“未写实现先假绿”，直接拒绝；编译失败、容器装配崩溃或其他异常同样拒绝。校验通过后将该批 `Class#method` 固化写入 `tests/frozen/manifest.json`。
- **`mode: merge`（增量 Commit 2 最终合并门禁，以及存量 ADOPT 的 Commit 1 基线验证）**：要求 `exit_code == 0`、`report_fresh == true`、`tests/frozen/manifest.json` 中记录的全部冻结映射 `Class#method` 均命中 `executed_cases` 且用例数较冻结基线未减少、`failed == 0`、`errors == 0`、映射测试 `skipped == 0`。

Phase 3 接入 Node 测试框架时只需实现该 `TestRunnerAdapter` 接口，无需修改 Gate 主体的双模式判定逻辑。

### 6.3 报告新鲜度机制（防 Gradle `UP-TO-DATE` 与 `FROM-CACHE`）

报告新鲜度在具体 Runner / Adapter 层落地（配置于 `runner.yaml` / JUnit Adapter），防止增量构建跳过测试执行或复用缓存报告：

- **清理旧报告**：每次执行测试命令前，强制删除工作区内的 `**/build/test-results/**`（Maven 对应 `**/target/surefire-reports/**`），并记录执行起始快照。
- **任务级强制重跑与禁缓存**：Gradle 命令注入任务级 `:test --rerun`（或对应测试 task 后的 `--rerun`）与 `--no-build-cache`：
  - 禁用缓存防止 `FROM-CACHE` 拉出新建缓存 XML 绕过新鲜度快照造成**假绿**；
  - 强制重跑防止 `UP-TO-DATE` 不产出 XML 触发 `total == 0` 造成**假红**烧光修复预算；
  - **不使用全局 `--rerun-tasks`**，避免在多模块项目上连带强制重编所有上游模块。
- **Gradle 版本兼容与互补关系**：清目录直接移除了标准输出，Gradle 会因任务声明输出缺失而重新执行测试，因此在 **Gradle < 7.6** 上依靠“清标准报告目录 + `--no-build-cache`”即可覆盖常规路径，无需接受常规假红；任务级 `--rerun`（要求 **Gradle ≥ 7.6**）负责进一步兜底 `runner.yaml` 自定义 `report_path` 未落入默认清理目录的场景，两者互补。同时校验所有产出报告文件的修改时间不早于本次测试启动时间。

### 6.4 测试与映射变更报告

最终人工不需要审阅全部业务代码 diff，但 Gate 报告和合并摘要必须分区展示：

1. **Tier-1 冻结资产**（映射测试、构建脚本、全局测试配置、API 签名快照）：修改/删除计数（应恒为 0，非 0 直接拒绝）；
2. **Tier-2 既有未映射测试与既有夹具**：未经特批的修改/删除计数（应恒为 0，非 0 直接拒绝）；
3. **Escalation 特批变更记录**：单列经人工批准修改或废弃的既有测试文件、冲突的 `BEH-*`、审批依据与 diff 链接；
4. **本轮新增（`A`）测试与新增夹具清单**：列出所有 `src/test/**` 新增文件供合并前快速扫视（含排查恶意 `@Configuration` 替身类）；Commit 2 新增测试仅作普通回归测试，若需升格为契约映射必须单独走人工确认的 `bp freeze` 契约刷新提交。

---

## 7. 模块取舍建议（v1 → v2 裁剪表）

> **实施顺序约束**：在独立 `v2` 分支上先按本表完成旧状态机与静态审计模块的删除和瘦身，再在干净骨架上落 v2 机制（同时保留 `main` 上已验证的 v1 ADOPT 作为对照与回滚基线），禁止在现有 2,000 行多模式编排器上直接叠 `if v2` 补丁。

| 模块 / 能力 | v2 建议 | 原因 |
|---|---|---|
| contract / boundary / behaviors / corpus / comparator / frozen | **保留**（`evidence.tests: [...]` 一次性切换，不兼容单值 `test:`） | 行为契约与冻结套件（含 `tests/frozen/manifest.json` `Class#method` 基线）是核心资产 |
| `test_adapter.py` 动态执行、`Class#method` selector 校验与报告解析 | **保留并收敛为 `TestRunnerAdapter` 接口** | 原样保留方法级 `Class#method` selector 匹配与执行核对，向 Gate 输出归一化指标 |
| `test_adapter.py` 中 `audit_mapped_tests` 的断言正则与 operation anchor 审计 | **删除**（砍掉 `_JAVA_ASSERTION_PATTERNS` 等约 900 行静态源码启发式） | 静态正则判断断言真伪不可靠；注意只删静态源码审计，不删 `Class#method` selector 动态校验 |
| `discovery.py` 源码接口完整性推断 vs 测试枚举 | **拆分裁剪**：删除业务接口/路由/anchor 推断；仅保留百行级 `src/test/**` 测试类/方法/`@Tag` 枚举 | ADOPT 与 `manifest.json` 需要确定性测试枚举索引，但不需要跨框架业务接口静态推断 |
| `coverage.py` / `reconcile.py` 作为门禁 | **删除门禁职责**（按需降级为非阻断参考报告） | v2 不做 coverage 完整性门禁 |
| holdout | **v2 删除** | 依赖严格机密隔离与额外状态管理；当前先不引入 |
| `discriminating.py` / 变异检测 | **分层裁剪**：`trace` 保留 155 行黑盒进程冻结探针；`test` 删除静态审计，Phase 3 接 PITest | Phase 2 靠 TDD 骨架免费获接触性判别；断言强度留 Phase 3 调成熟 PITest，不自研源码 stub 生成器 |
| Kafka / TCP mock / replay | **保留，作为可选协议适配层** | 满足零外部依赖与确定性要求，不侵入核心契约模型 |
| CLI / HTTP / Kafka / TCP 协议运行器 | **保留** | 真实项目需要覆盖这些协议边界 |
| `orchestrator.py` 四类生命周期独立状态机 | **裁剪合并为单主线流程** | 收敛为“Commit 1 契约落地（ADOPT / 增量骨架）+ Commit 2 自动实现” |
| auto-approve / coverage signoff / scope ratchet | **删除** | 与“契约提交即审批”重复 |
| CHG 状态机 | **简化为契约变更记录** | 契约提交本身即审批事实（同时承载 Flaky 移出映射与 Escalation 特批审计记录） |
| known deviations 独立账本 | **移入契约审阅** | 让例外在同一个审批对象中可见 |
| L1/L2/L3 + `bwrap` + 自定义多层沙箱 | **删 `bwrap` 与本地安全承诺；安全归 CI VM，本地留 Tier-1/Tier-2 路径防呆** | 真实隔离只靠 CI 专用 VM + 只读 Oracle；`workspace.py` 文件级路径检查仅作本地快速防呆回滚 |
| `bpack` / `factory` 双包结构与 `python -I` 裁判调用 | **保留** | 合仓不合进程边界清晰，无需推倒重写 |

---

## 8. 分阶段落地

### Phase 0：分支隔离与最小骨架裁剪（保留 `main` 可回滚基线）

- 为 `main` 当前唯一在真实项目跑通的 v1 ADOPT 打标签基线（不做破坏性原地先行删除，保留随时回滚与同项目 A/B 对照能力）。
- 在独立 `v2` 分支上建立精简主线骨架（按 §7 移除静态断言正则审计、coverage 门禁、holdout、`bwrap` 与四模式分支，不在 2,000 行旧编排器上叠 `if v2` 补丁）。
- **阶段解耦**：将 TDD 骨架协议与公开 API 签名超集快照严格限定在 **Phase 2**，不作为 Phase 1 的前置门槛。

### Phase 1：真实 Java 项目的 ADOPT + CI 双环 Gate（与 v1 同仓对照验收）

- 在同一个真实 Java / Spring / Gradle / JUnit 项目上跑 `v2` 分支的 ADOPT + Gate。
- ADOPT 读取文档、测试、源码；按模块无状态生成 `behavior -> tests` 映射并仅添加 `@Tag` 标签，冻结产出 `tests/frozen/manifest.json`（`Class#method` 基线）。
- 冻结 Tier-1 资产（映射测试、`manifest.json`、构建脚本与锁文件、全局测试配置、关键 trace、frozen suite）。
- 人工确认契约映射表与缺口清单。
- CI 双环环境运行（Trusted Gate Controller + Untrusted Test Sandbox）：Tier-1/Tier-2 静态校验、带新鲜度保障（清报告目录 + `:test --rerun` + `--no-build-cache`）的完整回归测试、trace corpus、frozen suite（`mode: merge`）。
- **验收与切换**：ADOPT 1 小时内完成；产出的 `behavior -> tests` 映射表较 `main` 上 v1 基线噪音显著降低、人工审阅更快；验证通过后再将 `v2` 合入主线并正式退役旧模块。

### Phase 2：增量 TDD 骨架协议与自动实现闭环

- 增量需求在 Commit 1 提交「最小 `UnsupportedOperationException` 公开签名骨架 + 冻结测试 + API 签名快照」，机械验证编译通过且仅因断言/UOE 变红。
- Commit 2 自动实现循环：Tier-1 严格只读、Tier-2 既有文件只读（确需改过时测试必须走 Escalation -> 人工批准生成可审计记录）；每轮先跑受影响模块。
- 合并前在 CI 专用 VM 跑全仓回归 + 公开 API 成员签名单调超集校验 + Gate 测试变更分类报告。
- 最终合并仍由人点击。
- **验收**：自动修复收益大于人工成本；零暗改既有测试；骨架签名超集校验与 TDD 验红闭环无死锁、无严重误报。

### Phase 3：多语言与断言强度扩展

- Node / TypeScript 测试框架确定后，实现对应 `TestRunnerAdapter`（Gate 主体零改动）。
- 针对映射测试以插件形式接入 **PITest** targeted mutation，补齐增量测试的断言强度判别（`coverage` 与 `holdout` 仍不作为门禁恢复）。
- 逐步补齐更多真实协议与外部服务适配，以及按需加固 Spring 运行时配置来源审计（见 §9.1）。

---

## 9. 风险与待确认事项

1. **`src/test` 允许新增文件（Tier-2）带来的残余风险与 Spring 组件扫描替身通道**
   既有未映射测试的就地暗改已由 Tier-2 文件级只读 + Escalation 封堵，全局配置文件注入已由 Tier-1 冻结 `junit-platform.properties` / `application*` / `META-INF/**` 封堵。当前保留两个已知残余边界：
   - **新增测试与新增夹具**：本轮新增的未映射测试不受既有契约约束；新增资源夹具若被通配路径扫描加载并干扰冻结测试，由冻结测试在 Gate 动态变红（fail-closed）兜底。
   - **Spring 组件扫描替身 Bean 通道（已知残余风险）**：`src/test/java` 与业务代码通常位于同一根包下且处于测试 classpath 上，恶意或走捷径的 Agent 可在 `src/test/java` 下**新增（`A`）**一个带 `@Configuration` / `@TestConfiguration` + `@Bean` 的类，在不触碰任何既有文件与资源文件的前提下，借 `@SpringBootApplication` 组件扫描向同包 `@SpringBootTest` 注入替身 Bean 使测试假绿。Phase 1–2 将其登记为已知残余风险（在合并测试变更摘要中列出所有新增 `src/test` 文件供人扫视）；后续可在 Gate 运行期开启 Spring condition evaluation report（`--debug`），将正匹配配置类的源文件集合与 `git diff --diff-filter=A <contract_commit> -- src/test/java` 求交集，非空即拒绝（零静态解析器）。

2. **无 holdout 且不强制审阅全部业务代码 diff 下的可见测试过拟合风险**
   实现阶段 Coding Agent 可读取全部冻结映射测试与公开 trace，且 v2 不设私有 holdout、合并前不要求人工逐行审阅 `src/main` diff。TDD 骨架只能证明“测试触达了新 API”，无法阻止实现针对可见测试输入编写特判分支（查表式过拟合，连 Phase 3 的 PITest 变异测试也无法识别此类过拟合）。因此 v2 明确声明：**无隐藏测试时，对未覆盖生产输入的泛化能力不在机械保证范围内**；涉及核心资金/安全逻辑的变更应要求人工或独立审阅 `src/main` diff，或后续按需恢复外部轻量 holdout。

3. **增量阶段缺少断言强度变异检测（Phase 3 前的诚实边界）**
   Phase 2 的 TDD 骨架协议能拦截不调用新代码的空测试，但拦不住“调用了新方法却只写 `assertTrue(true)`”的弱断言；在 Phase 3 引入 PITest 前，这一环依赖契约确认阶段人工对新增映射测试的审阅。

4. **本机无安全隔离**
   本机可以跑完整流程（含 Tier-1/Tier-2 本地快速回滚护栏），但只在 CI 专用 VM 上产生可合并结果。文档和 CLI 输出不得把本机通过描述为“已隔离验证安全”。

5. **Node 测试框架尚未确定**
   Phase 1–2 先通过 `TestRunnerAdapter` 归一化字段（`executed_cases` / `passed` / `failed` / `skipped` / `report_fresh`）把接口定死，不在 Gate 核心代码中泄漏 JUnit / Gradle 概念。

6. **现有测试标签现状与巨型测试类切分**
   若现有测试无标签，ADOPT 负责补 `@Tag` 标签（人工可审阅）；不依赖类名或注释猜测映射。

7. **零依赖 mock 的维护成本与完整回归耗时**
   Kafka / TCP mock 需持续用真实客户端验证兼容性并保持在适配层；回归测试每轮只跑构建图判定的受影响模块，合并前在 CI VM 跑全量。

---

## 10. 决策记录

本提案基于设计与代码交叉审查收敛结果，关键决策摘要如下：

| 问题 | 决策 |
|---|---|
| 首要目标 | 验证门禁 + 自动 factory，两者并重 |
| 主线排序 | 先执行模块裁剪，再做 ADOPT + CI Gate，最后接增量自动实现 |
| 威胁模型 | 需要对抗性隔离（Agent 和被测代码均不可信） |
| 安全边界与本地护栏 | CI 专用 VM + 只读 Oracle 是唯一安全边界；本地保留双档路径护栏仅作快速防呆回滚 |
| 真实协议 | CLI、HTTP、Kafka、TCP、文件系统 / SQLite、外部服务 |
| 技术栈 | Java + Gradle（推荐 ≥ 7.6）+ JUnit + Spring Boot；Node / TypeScript |
| 验证主轴 | 现有 JUnit / 项目测试为主，trace corpus 只用于协议边界 |
| behavior 粒度与映射 | 契约审阅按类级为主（`tests: [...]` 列表，一次性切换不兼容单值 `test:`，`@Tag` 兜底巨型类）；冻结校验在 `manifest.json` 落到 `Class#method` |
| Tier-1 严格只读范围 | 映射测试、契约/`tests/frozen/manifest.json`、构建与锁文件（`build.gradle*` / `gradle.properties` / `*init.gradle*` / `.mvn/**` / lockfiles / `tsconfig*`，仅 Commit 1 可改）、显式测试基类、全局测试配置（`junit-platform.properties` / `application*` / `META-INF/**`）、API 签名快照 |
| Tier-2 存量只读范围 | 其余 `src/test/**` 与普通 `src/test/resources/**`：既有文件禁 `M/D/R`，允许新增 `A`（**注：本条是对早期问答“未映射测试允许修改”的有意安全收紧，以消除自动修复弱化旧测试的最大风险**；新增测试仅作普通回归测试，不直接升格为契约映射） |
| 既有未映射测试冲突出口 | 禁止自动实现阶段直接修改；须契约前置声明或触发 Escalation 人工审批并生成可审计变更记录 |
| 增量 Commit 1 协议 | 唯一构建脚本调整窗口；`mode: contract-red` 在测试沙箱内运行，分三分支（新签名允许最小 UOE 骨架并限行数内联审阅；不改签名与 trace 增量强制 `src/main` diff 为 0），均要求必红且红因受控 |
| 增量 Commit 2 签名约束 | Commit 1 骨架类声明成员签名集合 ⊆ Commit 2 成员签名集合（不比类型头、忽略 `<init>`、快照存 Tier-1）；Gate `mode: merge` 要求全绿且 `manifest.json` 方法全覆盖 |
| 判别力与非目标 | 不做 holdout、coverage 门禁及覆盖率兜底；Phase 2 靠 TDD 骨架获接触性判别，断言强度留 Phase 3 以 PITest 针对映射测试引入 |
| Flaky 测试处置 | 走 CHG 人工移出映射并记录原因；封堵已红冻结测试的 `resume --retry`（仅未进测试的纯 infra 失败可重试并记入 `retry_count`） |
| Adapter 与报告新鲜度 | Gate 只消费 `TestRunnerAdapter` 归一化指标；Gradle 清报告目录（覆盖标准路径，<7.6 无假红）+ `:test --rerun`（≥7.6 兜底自定义路径）+ `--no-build-cache` |
| 人工确认点 | 契约确认 +（按需 Escalation 特批）+ 最终点击合并 |
| 自动实现与回归时机 | 自动修复直到通过或预算耗尽；每轮跑受影响模块，合并前 CI VM 跑全量 |
| 兼容性与 ADOPT 预算 | 允许大改 CLI / 模式 / 状态机；ADOPT 1 小时内完成且只打标签不写断言 |
| 治理与 mock 策略 | CHG 作为契约与特批变更记录；known deviations 放入契约审阅；保留内置零依赖 mock / replay |

---

## 11. 建议结论

1. **先裁旧骨架，不推倒重写，也不在旧状态机上打补丁。** 保留 contract / behaviors / corpus / comparator / frozen 数据模型，先按 §7 砍掉静态断言正则审计、多模式状态机、coverage 门禁与本地 `bwrap` 沙箱层，再落 v2 主线。
2. **把测试 Oracle 与保护面一起锁死。** 映射测试连同构建脚本、全局测试配置冻结在 Tier-1；既有未映射测试与资源夹具放入 Tier-2（存量只读、允许新增、冲突走 Escalation 可审计审批）。
3. **区分存量 ADOPT 与增量静态类型 TDD。** ADOPT 只做 1 小时内可审阅的基线映射（Commit 1 必绿）；增量需求在 Commit 1 落地最小 `UnsupportedOperationException` 签名骨架 + 冻结测试（机械要求编译通过且必红），Commit 2 辅以成员签名单调超集校验。
4. **唯一安全边界是 CI 专用 VM。** 本机保留双档路径检查仅作快速防呆回滚；Gate 主体通过语言无关的 `TestRunnerAdapter` 消费新鲜度受控的测试报告。
5. **诚实划定判别力边界。** Phase 1–2 不做伪覆盖率门禁、不自研源码 stub 引擎；接触性判别由 TDD 骨架免费提供，断言强度留待 Phase 3 以 PITest 插件按需闭合。
