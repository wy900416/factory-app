---
doc: ADOPT agent-based project structure recognition proposal
status: proposed
owner: tony
date: 2026-12-31
---
# ADOPT 项目结构识别提案：Agent 提议，代码验证

> **提案摘要**：把“这是什么项目、有哪些模块、源码和测试在哪里、构建/测试命令是什么”这类语义识别交给只读 Agent；确定性代码只负责验证 Agent 提议的路径、模块、命令和测试 selector 是否真实、安全、可执行。删除当前同时存在的“两套确定性 scanner（`factory/adopt.py` + `bpack/discovery.py`）+ Recon Agent”三套结构发现逻辑。Agent 不决定受保护路径，也不直接执行命令。

---

## 1. 背景

当前 [factory/adopt.py](/home/tony/workspace/factory-app/factory/adopt.py) 已经是 962 行，而 [docs/V2_PLAN.md](/home/tony/workspace/factory-app/docs/V2_PLAN.md) 给 ADOPT 的初始目标是约 350 行。复杂度主要来自以下叠加：

1. **确定性结构扫描（`factory/adopt.py`）**：解析 `settings.gradle` / `settings.gradle.kts`、`projectDir`、`include`，没有结果时再遍历目录寻找 `build.gradle` / `pom.xml` / `package.json`；
2. **确定性测试扫描（`factory/adopt.py`）**：用正则从 Java、Python、TypeScript / JavaScript 测试文件里提取测试类、测试方法和 Spring 注解线索；
3. **第二套确定性发现（`bpack/discovery.py`）**：在 `factory/orchestrator.py` 调用 `self.gate.discover(...)` → `bpack/contracts.py` 的 `build_discover_prompt` 时，`discover_test_inventory` 再次运行另一套独立的 `parse_gradle_settings_projects`、`infer_module_root`、`discover_build_environment`、`_scan_java_test_file`、`_scan_python_test_file`，并将推断结果与 `ReconPlan` **同时拼进同一个 Prompt**；
4. **Recon Agent**：再次识别构建工具、模块、命令和协议；
5. **结构校验**：校验 Recon 结果中的目录、wrapper 和 Gradle `--dry-run`；
6. **模块级 Mapper Agent**：按模块生成 behavior → test 候选；
7. **最终 Contract Agent**：在开启 `allow_write=True, allow_shell=True` 的状态下继续生成完整 v1 契约并进入旧 baseline 验证链。

结果是，同一个问题——哪些目录是模块、测试在哪里、应使用什么命令——同时由**三套机制**回答（`factory/adopt.py`、`bpack/discovery.py` 与 Recon Agent）。Agent 和确定性 scanner 不一致时，代码必须选择、回退并解释，复杂度越来越高。

**核心洞察**：项目结构识别是语义问题，适合 Agent；项目中的真实路径、真实命令和真实测试 selector 是事实问题，必须由代码验证。当前实现把这两件事混在了一起。

---

## 2. 建议

### 2.1 Agent 负责语义识别

一个只读 Recon Agent 负责输出结构提议：

- 构建工具：Gradle / Maven / Node / Python；
- 模块和子项目边界；
- `src/main`、`src/test`、文档、CI 配置所在位置；
- 推荐的 build / test 命令；
- 关键协议（CLI / HTTP / Kafka / TCP）；
- 结构判断的证据文件与简短依据。

Agent 的输出必须是固定 schema，而不是自由文本。示例：

```json
{
  "schema_version": 2,
  "build_tool": "gradle",
  "target_modules": ["order-service"],
  "modules": [
    {
      "name": "order-service",
      "root": "services/order",
      "build_file": "services/order/build.gradle",
      "build_tool": "gradle",
      "source_roots": ["services/order/src/main/java"],
      "test_roots": ["services/order/src/test/java"],
      "build_command": ["./gradlew", ":order-service:build"],
      "test_command": ["./gradlew", ":order-service:test"],
      "test_cwd": ".",
      "source_artifact": "services/order/build/libs/order-service.jar",
      "interpreter": ["java", "-jar"]
    }
  ],
  "excluded_test_paths": [
    {"path": "buildSrc/src/test", "reason": "构建插件自测，非业务模块回归"}
  ],
  "docs": ["docs/architecture.md"],
  "protocols": ["http"],
  "evidence": [
    {"path": "settings.gradle", "reason": "模块注册"},
    {"path": "services/order/build.gradle", "reason": "模块构建文件"}
  ]
}
```

将 `source_roots`、`test_roots`、`build_command`、`test_command`、`test_cwd`、`source_artifact`、`interpreter` 下沉到 `modules[]` 中，以支持异构多模块仓（如 Gradle 后端 + Node 前端同仓）及各模块独立产物/集成测试任务；`target_modules` 标记本次 `--source` 命中的范围；`excluded_test_paths` 显式记录不纳入契约映射的测试目录或文件及原因。

### 2.2 确定性代码负责验证与拦截

建议保留一个与语言无关的 `ReconPlanValidator`，只检查事实，不负责推断项目语义：

- 所有路径相对仓库且不包含 `..`，不能逃出仓库；
- 模块根目录存在，并包含 Agent 声称的 build 文件；
- 模块目录之间不重复、不互相嵌套（或显式允许嵌套并记录）；
- 声明的 source root / test root 存在；
- 声明的文档和证据文件存在；
- build / test 命令是字符串列表，不包含 shell 包装器；
- 对构建/测试命令做**纯静态结构校验（`structurally_valid`）**：检查 wrapper 路径合法性、无 shell 包装，并对 CLI flags 做**严格白名单过滤**（禁止 `-I/--init-script`、`-b`、`-c`、任意 `-D` 等可执行任意代码的参数）；
- 注意：`./gradlew ... --dry-run` 会执行仓库内的 `gradlew` 脚本和 Gradle Configuration 阶段代码，**本质上是代码执行而非静态校验**。它必须放在 **Untrusted Test Sandbox / CI VM**（或显式确认的本机非隔离开发模式）中执行，不得在 Trusted Gate Controller 上对未审批命令自动直跑；
- 测试 selector 在抽取阶段只能来自 `RepoIndex` 的测试文件/类级白名单；在审批后/Commit 1 冻结阶段必须落到测试报告的 `executed_cases`；
- 所有 Agent 输出必须通过 schema 校验，校验失败 fail-closed。

### 2.3 不把安全策略交给 Agent

以下内容由确定性规则或人决定，Agent 只能读取，不能修改：

- Tier-1 / Tier-2 受保护路径；
- 哪些测试是冻结 oracle；
- 哪些命令允许自动执行；
- 哪些分支、目录、CI 配置可以被修改；
- 执行沙箱、权限、网络和挂载规则。

**原因**：如果 Agent 能决定“哪些测试受保护”或“哪些目录是测试目录”，它就可以把某些测试排除在 oracle 之外。结构识别可以推测，保护边界必须由人批准。

### 2.4 模块级 `ReconPlan` 到 `runner.yaml` 的映射规则

当前 `bpack` 的契约模型是**单 `feature` 对应单份 `specs/<feature>/runner.yaml`**（单一 `build`、单一 `test_command`、单一可选 `source`）。遵守 `V2_PROPOSAL.md`“不重写 `bpack` 数据模型”的原则，**不在 `runner.yaml` 中引入 `modules[]` 多运行器结构**，而是由确定性代码按以下三条规则消费 `ReconPlan.modules[]`：

1. **标准主路径：`1 Feature = 1 Module`（推荐默认）**
   - 单模块仓，或在多模块仓按 `V2_PROPOSAL.md` 推荐方式执行 `factory adopt --source <module.root>` 时，`len(target_modules) == 1`；
   - 该 `ReconModule` 的 `build_command`、`test_command`、`test_cwd`、`source_artifact`、`interpreter` **1:1 写入** `specs/<feature>/runner.yaml`；
   - **配套隔离**：多模块仓分次接入多个模块会产生多个 `feature`（如 `001-order`、`002-billing`），`tests/frozen/` 下的 v2 测试冻结清单必须**按 `feature` 隔离存储/索引**（如 `tests/frozen/<feature>.manifest.json`），防止后冻结的模块覆盖前一个模块的 `manifest.json`。
2. **同构多模块整仓接入：确定性命令聚合**
   - 当用户对多模块仓执行整仓 `factory adopt --source .`（`len(target_modules) > 1`）时，**仅当**所有 `target_modules` 共享同一构建器与顶层 wrapper / `test_cwd`（如 Gradle 根工程 `./gradlew` 或 Maven `./mvnw`）且本次仅生成 `kind: test` 行为（无多服务 `source` JAR 冲突）时，确定性代码自动聚合 task 列表（如 `["./gradlew", ":order:test", ":billing:test"]` 或 `["./mvnw", "-pl", "order,billing", "test"]`）写入单个基线 Feature 的 `runner.yaml`。
3. **异构多模块或多产物冲突：Fail-Closed 引导分模块接入**
   - 若整仓 `target_modules` 同时包含异构构建器（如 Gradle 后端 + Node 前端），或包含多个需要各自独立运行 `kind: trace` 的服务产物，确定性代码**直接 fail-closed 拦截**，打印 Recon 识别出的模块清单与对应的 `factory adopt --source <module.root>` 命令建议，拒绝拼凑不可执行的混合 `runner.yaml`。

---

## 3. 目标流程

```text
ADOPT:
  1. 确定性 RepoIndex（文件级轻量索引，不做语义推断）
        ↓
  2. 只读 Recon Agent（ADOPT 必选，未单独配置时默认只读复用 contract driver）
     输出 ReconPlan（模块、roots、候选命令、excluded_test_paths、证据）
        ↓
  3. ReconPlanValidator（纯静态：schema、路径、文件、flags 白名单、无孤儿测试）
        ↓
  4. 并行只读 Mapper Agent（零执行）
     仅绑定到 RepoIndex 中的测试文件/类级标识（巨型类可提议 @Tag）
        ↓
  5. 确定性代码落盘生成 behaviors.yaml、runner.yaml 与 CHG-*.yaml 初稿
     （如需补充 boundary.yaml 或 kind: trace，仅调用受限 Agent，
       并机械锁定已验证的 runner.yaml 命令字段与 evidence.tests 不被篡改）
        ↓
  6. 人工审阅（映射表、excluded_test_paths 置顶高亮、缺口、待批准命令）
        ↓
  7. Commit 1 冻结阶段（在测试沙箱 / CI VM 内执行已批准的 test_command）
     TestRunnerAdapter 解析真实报告生成 manifest.json 的 expanded_cases（Class#method）；
     若任一映射测试类 expanded_cases 为空则 fail-closed
```

其中：

- `RepoIndex` 只做文件级枚举，不做语义推断；
- Recon Agent 只读，不写源码、不执行 shell、不修改契约；且在 ADOPT 模式下不可因缺少 `drivers.recon` 而静默跳过；
- Mapper Agent 只消费已验证的 `ReconPlan` 和 `RepoIndex` 文件/类级白名单，不再接触多套并存的发现结果；
- 下游不再放任拥有 `allow_write=True, allow_shell=True` 的 Contract Agent 重写 `runner.yaml` 命令或自由改写 `evidence.tests`；
- 最终人工审阅的对象是映射表、被排除测试路径、缺口和待批准命令，而不是 Agent 的自然语言总结。

---

## 4. 对测试枚举的处理

结构识别和测试方法枚举相关，但必须解开“`executed_cases` 需要先执行测试，而未审批命令不能执行”的时序死锁。建议对齐 `V2_PROPOSAL.md` 的**契约类级审阅 + `manifest.json` 方法级冻结**分层设计：

1. **抽取阶段（零执行）**：
   - 保留一个最小、通用的测试文件枚举器（作为 `RepoIndex` 的一部分），只认真实测试文件路径与测试类/文件级标识；
   - 不再维护每种语言的测试方法正则（Java、Python、TypeScript 各自一套的 `method` 提取）；
   - Mapper Agent 只选择文件/类级 selector，巨型类可提议 `@Tag`。
2. **审批后 / Commit 1 冻结阶段（测试沙箱内执行已批准命令）**：
   - 由 `TestRunnerAdapter` 执行已批准的 `test_command`，从 JUnit XML / Jest JSON / Vitest report 等结构化结果中提取 `executed_cases`（`Class#method`），写入 `tests/frozen/manifest.json` 的 `expanded_cases`；
   - 若任一被映射的测试类在真实报告中 `expanded_cases` 为空（例如全 `@Disabled`、空壳类或类名不匹配），立刻 fail-closed 拦截。

**原因**：既避免了维护易出错的各语言方法级正则（注解、参数化测试、嵌套类、`@Disabled`、动态测试等），又无需在人工/CI 批准命令前提前执行测试。

---

## 5. 删除与保留

### 建议删除

- `factory/adopt.py` `_discover_modules` 中的 Gradle `settings.gradle*` / `projectDir` / `include` 解析及遍历目录寻找模块的回退逻辑；
- `factory/adopt.py` `_scan_test_whitelist` 中按 Java / Python / TypeScript 分开的正则提取；
- `bpack/discovery.py` 中与 Recon 重复的语义推断与方法级正则（`parse_gradle_settings_projects`、`infer_module_root`、`discover_build_environment`、`_scan_java_test_file`、`_scan_python_test_file`、`discover_test_inventory`）；
- `bpack/contracts.py` `build_discover_prompt` 中的启发式构建建议块（`suggested_build_cmd` / `suggested_test_cmd`）及 `factory adopt` 内部的双轨 Prompt 拼接；
- `factory/orchestrator.py` 中 `_get_recon_driver()` 在未配置时静默跳过 Recon 的分支，以及下游无约束 Contract Agent 覆盖已验证命令/selector 的路径；
- 与 Recon Agent 重复的模块 / 构建工具判断及只为“确定性 fallback”存在的代码路径。

### 保留

- `RepoIndex`（下沉至 `bpack/discovery.py`，全仓唯一文件级轻量枚举器，零语义猜测）：枚举构建文件、wrapper、CI 文件、文档与候选测试文件路径；
- `bp discover` CLI 与 `build_discover_prompt`（保留 CLI 契约不断裂，升级内部语义）：
  - `bp discover --json` 改为输出 `RepoIndex` v2 JSON（供独立 `bp` 用户及 `factory` 跨 `python -I` 进程统一获取 `RepoIndex`）；
  - `bp discover`（调用 `build_discover_prompt`）保留纯契约与多协议 IO Schema 规范输出（独立调用时仅附 `RepoIndex` 纯文件路径列表，不再猜测命令或提取测试方法；`factory adopt` 补写 `boundary.yaml` / `kind: trace` 时仅取纯协议 Schema 说明）；
- `bpack/discovery.py` 中运行期解析 JVM 产物真正用到的辅助函数（如 `is_runnable_jar_artifact`、`discover_runnable_jars`、`detect_gradle_build_dir_name`）；
- `ReconPlanValidator`：schema、路径、存在性、模块、命令 flags 白名单、无孤儿测试、证据校验；
- 沙箱/CI 侧的命令预演验证（如 Gradle `--dry-run`）；
- `ground_candidates_against_whitelist` 的思想：Agent 输出必须落到真实测试集合；
- 人工审阅、稳定 ID、缓存、状态和审计记录；
- 安全边界、CI VM、Tier-1 / Tier-2 规则。

### 可清理

- `inject_junit_tag` / `verify_tag_only_diff` 如果不再进入生产链路，应删除或接入正式流程；
- Recon Plan 与 deterministic scanner 的 A/B 输出如果不再使用，不应长期保留冗余逻辑。

---

## 6. 安全与确定性要求

1. **Agent 的“只读”必须由执行层强制（绝不仅靠 Prompt 或 `ToolPolicy` 软提示）**：
   - **只读快照工作区**：Recon 与 Mapper Agent 不在原 Git worktree 中运行，而是在导出的无 `.git` / 无 `.factory` / 无二进制临时快照目录中运行，所有文件设为 `0444`、目录设为 `0555`（OS 权限级阻断写入与 wrapper 直接执行），且运行后比对目录树 SHA-256 快照，任何越权改动或权限篡改立即 fail-closed；
   - **Driver 能力级 fail-closed**：所有 Driver（含默认复用的 `contract` driver）在只读任务下必须启用显式只读工具白名单（如 `--available-tools view,grep,glob`）禁用写和 shell；若当前 Driver（如未支持工具限制的 CLI 或自定义模板）无法在执行层禁用写/shell 且未包裹外部 `sandbox_runner`，必须直接抛错拒绝运行（`DriverPolicyError`），禁止静默忽略 `ToolPolicy`；
   - **沙箱只读挂载**：配置 CI VM / `sandbox_runner` 时，以 `:ro` 只读挂载该快照目录。
2. **Agent 提议不是事实**：未经过 validator 的路径、命令、selector 不得进入执行链；
3. **命令分级（严格区分静态校验与代码执行）**：
   - `candidate`：Agent 提出，未校验、未执行；
   - `structurally_valid`：纯静态校验通过（无 shell 包装、wrapper 路径合法、CLI flags 通过严格白名单过滤，禁止 `-I/--init-script`、`-b`、`-c`、任意 `-D` 等）；
   - `approved`：人工或 CI 批准可在沙箱内执行；
   - `dry_run_verified` / `executed`：在 **Untrusted Test Sandbox / CI VM**（或显式确认的本机非隔离开发模式）中完成 `--dry-run` 或实际执行并通过验证。
4. **受保护路径不交给 Agent**：Tier-1 / Tier-2 规则由配置或人决定。
5. **必须防止隐藏测试（支持单模块与显式排除）**：`RepoIndex`（按目标范围或整仓）发现的每个疑似测试文件，必须要么归属某个已声明模块的 `test_roots`，要么出现在 `ReconPlan.excluded_test_paths`（必填排除原因，并在人工审阅卡片中置顶高亮）；出现未归类的孤儿测试文件才 fail-closed。
6. **缓存要有可失效 key**：`repo commit` + `RepoIndex hash` + `--source` 目标路径 + 工作区未提交变更摘要（dirty status hash）+ `agent driver / model` 配置 + Recon Prompt 版本号/hash + `schema version`。
7. **失败要 fail-closed**：Recon Agent 无效输出、路径不安全、命令未验证时，不自动回退到猜测结构；应给出明确错误和可审阅的 fallback 选项。

---

## 7. 建议的阶段计划

> 注：为避免与 `docs/V2_PLAN.md` 的整仓 `Phase 1–3` 里程碑混淆，本提案内部子阶段统一命名为 `Stage 0–3`。

### Stage 0：测量当前重复度

- 在真实 Java / Spring / Gradle / JUnit 项目上，同时记录：
  - `factory/adopt.py` 与 `bpack/discovery.py` 两套确定性 scanner 的模块与测试结果；
  - Recon Agent 的 `ReconPlan`；
  - 三者差异。
- 测量当前 ADOPT 的时间和人工干预点。

### Stage 1：引入 Agent 作为结构识别的唯一来源

- 新增轻量的 `RepoIndex` 和模块化 `ReconPlan` v2 schema（含 `target_modules`、`excluded_test_paths`）；
- 接入 `ReconPlanValidator`（纯静态校验 + CLI flags 白名单），将 Gradle `--dry-run` 收敛到沙箱/显式本机开发模式；
- ADOPT 模式下 Recon 必选（默认只读复用 `contract` driver），并由确定性代码落盘生成契约初稿与锁定已验证字段；
- 抽取阶段保留文件/类级测试枚举，审批后 Commit 1 冻结阶段通过 `TestRunnerAdapter` 解析真实报告生成 `expanded_cases`；
- 用真实项目 A/B 对比，确认没有漏模块、漏测试或误命令。

### Stage 2：删除重复 parser 与回退

- 删除 `factory/adopt.py` 中的 Gradle settings parser、模块 fallback walker、语言特定测试方法正则；
- 清理 `bpack/discovery.py` 中重复的模块/构建推断与测试扫描（仅保留 JVM 产物解析辅助函数），移除 `build_discover_prompt` 中的双轨拼接；
- 清理未接入的 tag 注入 / diff helper；
- 将 ADOPT 的成本压到 1 小时内，把 `factory/adopt.py` 收敛到接近 `V2_PLAN.md` 的目标体量。

### Stage 3：扩展

- Maven / Node / Python 等栈在 Stage 1–2 通过后再扩展；
- 新栈只扩展 adapter / prompt，不再复制一套结构识别代码。

---

## 8. 验收标准

- Recon Agent 输出必须通过 schema 与路径 / 文件 / 命令验证；
- 不存在 Agent 未验证命令直接执行的情况；
- 不存在 `RepoIndex` 发现的疑似测试文件既不在 `test_roots` 也不在 `excluded_test_paths` 的静默情况；
- 不存在下游 Contract Agent 绕过 `ReconPlanValidator` 写入未验证命令或篡改已验证 `evidence.tests` 的路径；
- 不存在未审批命令在 Trusted Gate Controller 上自动执行（包括 `--dry-run`）；
- Recon / Mapper 的只读约束由快照工作区文件权限（`0444`/`0555` + 树哈希校验）与 Driver 显式白名单/沙箱共同强制，不支持只读约束的 Driver 必须 fail-closed；
- `ReconPlan.modules[]` 到 `runner.yaml` 的映射遵循“单模块 1:1 / 同构确定性聚合 / 异构 fail-closed 引导分模块”，且多模块分次冻结不会互相覆盖 `tests/frozen/` 清单；
- `bp discover` 与 `bp discover --json` 保持 CLI 可用且基于单一 `RepoIndex` 工作，无断裂；
- 不再维护 Gradle 模块解析、Java / Python / TypeScript 测试方法正则等多套结构识别实现；
- 真实 Java 项目的 ADOPT 仍能在 1 小时内完成；
- 模块、source root、test root、build/test command 的错误能在进入契约前被代码验证拦截；
- ADOPT 相关代码量明显下降，且没有把复杂度转移到更多 prompt 或更多专用 parser 上。

---

## 9. 风险与反对意见

**风险：Agent 不可靠。**

- 对策：只读、结构化输出、schema 校验、证据、路径/命令/selector 校验、缓存、fail-closed。

**风险：Agent 可能漏掉模块或测试。**

- 对策：确定性 `RepoIndex` 独立枚举测试文件；Agent 声明的 roots 必须覆盖 index；漏报即报警。

**风险：执行 Agent 提议的命令有安全风险。**

- 对策：命令只能作为 candidate；经验证和人工/CI 批准后才执行；禁止 shell wrapper 和未验证命令。

**反对意见：确定性扫描更快、更稳定，为什么不用？**

- 回答：确定性扫描适合校验事实，不适合识别任意项目语义。当前问题是两者同时做；应保留代码验证，不保留第二套结构发现器。

**反对意见：这样是否把复杂度转到了 prompt？**

- 回答：结构识别的本质是语义判断，交给 Agent 是合理归属；需要控制的是输出 schema、验证器和缓存，而不是再写一套 parser。

---

## 10. 结论

**建议接受本项目结构识别调整：Agent 负责提出结构，代码负责验证，人和 CI 负责批准执行与保护边界。**

这项调整的主要收益不是“少一个模块”，而是消除当前 ADOPT 中三套结构发现实现（`factory/adopt.py`、`bpack/discovery.py` 与 Recon Agent）并存的状态：

- Recon Agent 知道项目在语义上是什么；
- 确定性代码知道哪些路径、命令和执行结果是真的；
- 二者职责清晰后，ADOPT 才能从“多层防御性解析”收缩回一个可维护的流水线。
