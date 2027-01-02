---
doc: ADOPT agent-based project structure recognition implementation plan
status: proposed
owner: tony
date: 2026-12-31
ref: docs/V2_ADOPT_STRUCTURE_PROPOSAL.md
---
# ADOPT 项目结构识别实施计划（Implementation Plan）

> **关联提案**：[`docs/V2_ADOPT_STRUCTURE_PROPOSAL.md`](V2_ADOPT_STRUCTURE_PROPOSAL.md)  
> **上位蓝图**：[`docs/V2_PROPOSAL.md`](V2_PROPOSAL.md)、[`docs/V2_PLAN.md`](V2_PLAN.md)  
> **总体目标**：消除当前代码库中并存的三套结构发现实现（`factory/adopt.py` 确定性扫描、`bpack/discovery.py` 确定性扫描、Recon Agent），收敛为 **“确定性 `RepoIndex` → 只读 Recon Agent 提议 `ReconPlan` v2 → 纯静态 `ReconPlanValidator` 拦截 → 只读 Mapper Agent 类级绑定 → 确定性落盘与字段机械锁 → 人工/CI 审批命令与排除项 → 测试沙箱 Commit 1 冻结展开 `manifest.json`”** 的单一闭环，并将 `factory/adopt.py`（当前 962 行）与 `bpack/discovery.py`（当前 424 行）合计 ~1,386 行压缩至 **~450–520 行**。

---

## 0. 执行原则与架构不变量

1. **子阶段命名隔离**：统一使用 `Stage 0–3`，避免与 [`docs/V2_PLAN.md`](V2_PLAN.md) 整仓里程碑 `Phase 1–3` 冲突（本计划整体隶属 `V2_PLAN` 的 Phase 1 收敛范畴，Stage 3 对应 Phase 3 多栈扩展）。
2. **零未审批执行（Trusted Controller 零代码执行）**：在人工或 CI `approved` 之前，控制器宿主机**绝不执行**任何 Agent 提议的构建或测试命令（包括 `./gradlew --dry-run` 与原 `_run_adopt_baseline_replay` 中的前置 `test-adapter` / `check`）。
3. **Recon 必选、唯一且执行层强制只读**：ADOPT 模式下不再允许 `Recon` 静默跳过；只读约束必须由**只读快照工作区（`0444`/`0555` 权限 + 树哈希审计）+ Driver 只读工具白名单（不支持则抛 `DriverPolicyError` fail-closed）+ 可选 `sandbox_runner` `:ro` 挂载**三层强制，绝不依赖 Prompt 或忽略 `ToolPolicy` 的软提示。
4. **单 `runner.yaml` 契约模型不变**：保持 `1 Feature = 1 runner.yaml`（不引入 `runner.yaml` `modules[]`）；单模块 1:1 映射，同构多模块（仅 `kind: test`）确定性聚合命令，异构或多服务 `trace` 模块 fail-closed 引导按 `--source <module>` 分 Feature 接入，并将冻结清单按 Feature 隔离（`tests/frozen/<feature>.manifest.json`）防覆盖。
5. **测试文件全覆盖守恒**：`RepoIndex` 枚举出的每个疑似测试文件必须满足：`属于某已声明模块的 test_roots` **互斥或** `显式登记在 excluded_test_paths（含非空原因）`，不存在静默遗漏的第三态。
6. **已校验字段机械锁定**：确定性生成的 `runner.yaml` 命令/路径字段与 `behaviors.yaml` 已对齐的 `evidence.tests` 列表，不得被后续补写 `boundary.yaml` / `corpus.jsonl` 的受限 Agent 覆盖或删改。

---

## 1. 模块级代码处置清单（文件与符号级映射）

| 文件 | 当前行数 | 目标行数 | 动作 | 具体删除 / 保留 / 新增符号 |
|---|---:|---:|---|---|
| `bpack/discovery.py` | 424 | ~150 | **裁剪 + 承载唯一 `RepoIndex`** | **删除**：`parse_gradle_settings_projects`、`resolve_gradle_project_path`、`infer_module_root`、`_infer_module_root`、`discover_build_environment`、`_scan_java_test_file`、`_scan_python_test_file`、`discover_test_inventory` 及对应语法正则；<br>**保留**：`is_runnable_jar_artifact`、`discover_runnable_jars`、`detect_gradle_build_dir_name`、`_jar_sort_key`；<br>**新增**：纯文件级、零语义推断的 `RepoIndex` 与 `build_repo_index(root, source=None)`（全仓唯一枚举器）。 |
| `bpack/cli.py` & `bpack/contracts.py` | 1,620 | ~1,540 | **保留 `bp discover` 但去启发式** | 1. `cmd_discover --json`：改为输出 `build_repo_index` 的 `RepoIndex` v2 JSON（供独立 `bp` 用户及 `factory` 通过 `GateRunner` 跨 `python -I` 消费）；<br>2. `build_discover_prompt(feature_id, source, *, root=None, include_repo_index=True)`：保留契约与多协议 IO Schema 规范（不断裂 CLI 与既有协议测试）；`root` 非空且 `include_repo_index=True` 时仅附 `RepoIndex` 纯文件路径列表（彻底删除 `suggested_build_cmd`/`suggested_test_cmd` 与方法清单）；`factory adopt` 补写 `boundary.yaml` 时传 `include_repo_index=False`。 |
| `factory/adopt.py` | 962 | ~340 | **重构收敛** | **删除**：`_discover_modules`、`_SETTINGS_PROJECT_DIR_RE`、`_infer_source_module_rel`、`_scan_test_whitelist`（Java/Python/TS 方法级正则）、控制器直跑的 `_verify_gradle_command_dry_run`、`inject_junit_tag` / `verify_tag_only_diff`；<br>**新增/改造**：消费 `bp discover --json` 的 `RepoIndex`、`compute_recon_cache_key`、`ReconPlan` v2、`ReconPlanValidator`（纯静态 + flags 白名单 + 孤儿测试检查）、`resolve_runner_mapping`（单模块 1:1 / 同构聚合 / 异构 fail-closed）、`materialize_adopt_contract_draft`、`verify_locked_adopt_fields`。 |
| `factory/workspace.py` | ~562 | +45 | **只读快照工作区** | **新增** `export_readonly_recon_workspace(src_root, dest, repo_index)` 与 `verify_and_cleanup_readonly_workspace(dest, baseline_snapshot)`：导出无 `.git` / 无 `.factory` / 无二进制的只读快照目录，递归设置文件 `0o444`、目录 `0o555`（剥夺写权限与 wrapper 可执行位），执行后比对 `_snapshot_tree`（含文件权限/增删改），违例即抛 `ReconReadOnlyViolation`。 |
| `factory/drivers/{base,copilot_headless,grok_headless,mock}.py` | ~580 | +55 | **Driver 执行层只读强制** | **新增** `DriverPolicyError` 与 `enforce_readonly_policy(task)`：<br>1. `CopilotHeadlessDriver`：当 `allow_write=False` 或 `allow_shell=False` 时强制注入显式白名单 `--available-tools view,grep,glob`（替代脆弱黑名单 `--excluded-tools`），若自定义 `command` 模板未引用 `{available_tools}` 则抛 `DriverPolicyError`；<br>2. `GrokHeadlessDriver` / `ScriptDriver`：当前不支持原生禁用 shell/write 工具时，若任务要求只读且未包裹 `policy.sandbox_runner`，**直接 fail-closed 抛 `DriverPolicyError`**（禁止像现状一样静默忽略 `ToolPolicy`）。 |
| `factory/orchestrator.py` | ~2,000 | 净减 ~120 | **收口执行与权限** | 1. `_get_recon_driver`：ADOPT 下必返支持只读强制的 driver（默认复用 `contract` driver 并经 `enforce_readonly_policy` 校验）；<br>2. Recon / Mapper 统一在 `export_readonly_recon_workspace` 快照目录（及可选 `sandbox_runner` `:ro` 挂载）内运行；<br>3. 下游补写 `boundary.yaml` / `kind: trace` 的受限 Agent 同样运行在 `export_contract_workspace`（无源码、无 `.git`、`allow_shell=False`）中，写回后执行 `verify_locked_adopt_fields`；<br>4. 将 `_run_adopt_baseline_replay` 中未审批命令执行后置到 `APPROVAL` 之后的 `_land_and_continue`。 |
| `factory/escalation.py` & `factory/config.py` | ~697 | +50 | **审批卡片与配置收紧** | `build_contract_summary` 置顶高亮待批准命令、`excluded_test_paths`、模块映射/聚合说明与 `gaps`；`PolicyConfig` 在 ADOPT 下禁止 `pre_analyze=False` 静默绕过。 |
| `bpack/frozen.py`, `bpack/gate.py`, `bpack/protect.py` | — | +35 | **按 Feature 隔离冻结清单** | 将 v2 测试冻结清单路径规范化为按 Feature 隔离的 `tests/frozen/<feature>.manifest.json`（`load_frozen_manifest_v2` 向后兼容读取旧单文件 `tests/frozen/manifest.json`），确保多模块分次 `factory adopt --source <mod>` 冻结多个 Feature 时互不覆盖且各自独立校验。 |

---

## 2. 核心数据结构、接口规范与安全规则

### 2.1 `RepoIndex` 与可失效缓存 Key

`RepoIndex` 定义在 `bpack/discovery.py`（通过 `bp discover --root <wt> [--source <src>] --json` 暴露，`factory` 经 `GateRunner` `python -I` 调用，全仓零重复目录遍历逻辑），只做确定性文件系统遍历（遵守 `.gitignore` 与 `_SKIP_DIRS`），不做任何构建语义解析：

```python
@dataclass(frozen=True)
class RepoIndex:
    build_files: tuple[str, ...]        # settings.gradle*, build.gradle*, pom.xml, package.json, pyproject.toml...
    wrappers: tuple[str, ...]           # gradlew, gradlew.bat, mvnw, ...
    ci_files: tuple[str, ...]           # .github/workflows/*.yml, .gitlab-ci.yml, Jenkinsfile...
    doc_files: tuple[str, ...]          # README*, docs/**/*.md
    candidate_test_files: tuple[str, ...]  # 路径含 test/tests/spec 或文件名匹配 *Test.* / *Tests.* / *IT.* / test_* / *.test.* / *.spec.*
    source_files_sample: tuple[str, ...]   # 供模块上下文引用的源码相对路径列表
    index_sha256: str                   # 上述有序路径集合 + 构建/CI 文件内容摘要的 SHA-256
```

**缓存存储与复合 Key**（存放在 `$FACTORY_STATE_DIR/cache/recon/<cache_key>.json`，支持跨 run 安全复用）：

```text
cache_key = sha256(
    schema_version
  + git_head_sha
  + working_tree_dirty_sha256   # git status --porcelain + diff hash（干净工作区为空串）
  + repo_index.index_sha256
  + normalized_target_source    # --source 归一化相对路径（如 "." 或 "services/order"）
  + driver_name_and_model       # driver 标识与模型配置
  + recon_prompt_template_sha256
)
```

### 2.2 `ReconPlan` v2 Schema（模块化）

```python
@dataclass(frozen=True)
class ReconModule:
    name: str
    root: str                           # 仓库内相对目录，如 "." 或 "services/order"
    build_file: str                     # 相对路径，必须真实存在
    build_tool: str                     # "gradle" | "maven" | "node" | "python"
    source_roots: tuple[str, ...]       # 必须真实存在且位于 root 下（或显式共享）
    test_roots: tuple[str, ...]         # 必须真实存在
    build_command: tuple[str, ...] = ()
    build_cwd: str = "."
    test_command: tuple[str, ...] = ()
    test_cwd: str = "."
    source_artifact: str | None = None  # 对接 runner.yaml source
    interpreter: tuple[str, ...] = ()   # 对接 runner.yaml interpreter

@dataclass(frozen=True)
class ExcludedTestPath:
    path: str                           # 相对文件或目录路径，必须真实存在
    reason: str                         # 必填非空字符串，进入人工审批卡片

@dataclass(frozen=True)
class ReconEvidence:
    path: str                           # 真实存在的文件路径
    reason: str

@dataclass(frozen=True)
class ReconPlan:
    schema_version: Literal[2]
    build_tool: str
    target_modules: tuple[str, ...]     # 非空，必须是 modules[].name 的子集
    modules: tuple[ReconModule, ...]    # 非空
    excluded_test_paths: tuple[ExcludedTestPath, ...]
    docs: tuple[str, ...]
    protocols: tuple[str, ...]          # 子集: {"cli", "http", "kafka", "tcp"}
    evidence: tuple[ReconEvidence, ...] # 非空
```

### 2.3 `ReconPlanValidator` 纯静态校验规则与命令四态机

`validate_recon_plan_v2(repo_root: Path, index: RepoIndex, raw: Any, *, source: str | None) -> ReconPlan`（校验失败抛 `ReconValidationError`，绝不静默丢弃字段后回退）：

1. **路径安全与存在性**：所有路径相对 `repo_root`、无 `..`、解析符号链接后仍在 `repo_root` 内；所有声明的 `root`、`build_file`、`source_roots`、`test_roots`、`docs`、`evidence[].path`、`excluded_test_paths[].path` 必须存在于磁盘。
2. **模块边界一致性**：`modules[].name` 唯一；同级 `modules[].root` 不重复；若存在父子目录嵌套（如聚合根 `.` 与子模块 `services/order`），父模块的 `source_roots` / `test_roots` 不得与子模块重叠；`--source` 指定子路径时，`target_modules` 必须覆盖该路径所属模块。
3. **孤儿测试零容忍（防藏匿测试）**：
   - 取校验范围 `scoped_tests`：整仓 ADOPT 时为 `index.candidate_test_files` 全集；指定 `--source <subpath>` 时，目标模块内测试文件必须 100% 归类，目标模块外测试文件自动在审阅摘要汇总为 `out_of_target_scope_tests: N files`（不阻塞单模块接入，但可见）；
   - 对范围内的每个测试文件 `t`：必须满足 `any(is_under(t, tr) for m in plan.modules for tr in m.test_roots)` 或 `any(is_under(t, ex.path) for ex in plan.excluded_test_paths)`，且两者不得同时命中；否则直接报错列出所有孤儿测试文件路径。
4. **命令四态与 CLI Flags 严格白名单**：
   - 状态枚举：`candidate` → `structurally_valid` → `approved` → `dry_run_verified` / `executed`。
   - 禁止 shell 包装器：`sh`、`bash`、`zsh`、`cmd`、`powershell`、`env`、`eval`、`python -c`、`node -e`、`npx -c` 等一律拒绝。
   - 可执行文件白名单：相对路径 wrapper（如 `./gradlew`、`./mvnw`，必须存在于对应 `cwd` 且不是符号链接逃逸）或已知标准构建器名称（`gradle`、`mvn`、`npm`、`pnpm`、`yarn`、`pytest`、`python3`）。
   - **禁止高危参数黑名单 + 形态白名单**：
     - Gradle / Maven：严禁 `-I`、`--init-script`、`-b`、`--build-file`、`-c`、`--settings-file`、`--project-dir`、`-g`、`--gradle-user-home`、`-s`（Maven custom settings）、任意 `-D*` / `-P*` 代码/路径注入参数；仅允许标准 task selector（匹配 `^:?[A-Za-z0-9_.-]+(:[A-Za-z0-9_.-]+)*$`）及安全固定开关（`--no-daemon`、`--no-build-cache`、`--console=plain`、`--info`、`--stacktrace`、`--rerun`、`-B`、`-ntp`）。

### 2.4 执行层只读强制机制（Recon / Mapper / 受限补全 Agent）

为彻底消除“Prompt 劝导只读但 `ToolPolicy` 被 Driver 忽略”的漏洞，只读性在执行层分三道关卡强制实施：

1. **OS 文件权限与离线快照隔离（`WorkspaceManager.export_readonly_recon_workspace`）**：
   - 严禁把真实 Git worktree `wt` 作为 `workdir` 传给 Recon 或 Mapper Agent；
   - 仅将 `RepoIndex` 收录的文本构建配置、文档、源码与测试文件拷贝到 `$FACTORY_STATE_DIR/scratch/recon-<id>/`（不拷贝 `.git/`、`.factory/`、二进制产物、符号链接）；
   - 递归将快照内所有普通文件 `chmod 0o444`、所有目录 `chmod 0o555`：本机内核直接拦截对已有文件/目录的任何写入（`EACCES`），且 `./gradlew` / `./mvnw` 均无可执行位；
   - Driver 退出后比对快照目录树指纹（路径集合 + 文件 mode + SHA-256），任何变化直接抛 `ReconReadOnlyViolation` fail-closed（不再采用“事后 `git checkout` 静默回滚并继续采信输出”的宽松做法）。
2. **Driver 级工具白名单与不支持即拒绝（`DriverPolicyError`）**：
   - 当 `not task.tool_policy.allow_write or not task.tool_policy.allow_shell` 时：
     - `CopilotHeadlessDriver` 强制拼接 `--available-tools view,grep,glob`（只读白名单优先于黑名单）；若用户自定义了 `command` 模板却未包含 `{available_tools}` 占位符，直接抛 `DriverPolicyError`；
     - `GrokHeadlessDriver` 与 `ScriptDriver`：除非显式配置了只读命令模板/参数或运行在 `policy.sandbox_runner` 外部隔离容器内，否则收到只读 `ToolPolicy` 时立即抛 `DriverPolicyError` 拒绝执行，绝不静默丢弃策略。
3. **CI / 容器沙箱只读挂载（`policy.sandbox_runner`）**：
   - 配置 `sandbox_runner` 时，将上述快照目录以只读卷（`:ro`）挂载入沙箱运行。

### 2.5 模块级 `ReconPlan.modules[]` 到单 `runner.yaml` 的确定性映射（`resolve_runner_mapping`）

契约层维持 **`1 Feature = 1 specs/<feature>/runner.yaml`**，不扩展 `runner.yaml` 多模块数组，由 `resolve_runner_mapping(plan: ReconPlan, *, has_trace_candidates: bool)` 确定性转换：

| 场景 | 判定条件 | `runner.yaml` 映射行为 |
|---|---|---|
| **单模块 / 指定子模块**（主路径） | `len(plan.target_modules) == 1`（如单模块仓或 `factory adopt --source services/order`） | 1:1 写入该模块的 `root`、`build`、`build_cwd`、`test_command`、`test_cwd`、`source`（来自 `source_artifact`）、`interpreter` |
| **同构多模块整仓基线** | `len(plan.target_modules) > 1`，所有目标模块 `build_tool` 相同且属于 `{"gradle", "maven"}`、共享同一 `test_cwd` 与 wrapper，且 `not has_trace_candidates` | **Gradle**：合并去重保序 task 参数，如 `["./gradlew", ":mod-a:test", ":mod-b:test"]`；<br>**Maven**：合并 `-pl mod-a,mod-b test`；`source` 留空（`bpack/gate.py` 对纯 `kind: test` Feature 不要求 `source`） |
| **异构多模块或多服务 Trace** | `len(plan.target_modules) > 1` 且构建器/wrapper 不同（如 Gradle + Node），或需要挂多个可运行 `source_artifact` 跑 `kind: trace` | **Fail-closed 抛 `MultiModuleScopeError`**：输出已识别模块清单及逐模块命令 `factory adopt --source <mod.root>`，引导按“一模块一 Feature”接入 |

同时，为保证“一模块一 Feature”分次冻结时不冲突，`write_frozen_manifest_v2`、`bpack/gate.py` 与 `bpack/protect.py` 统一改为读写 **`tests/frozen/<feature>.manifest.json`**（读取侧保留对旧路径 `tests/frozen/manifest.json` 的只读兼容）。

### 2.6 测试类级对齐与确定性契约初稿落盘

1. **只读 Mapper Agent（按 `target_modules` 并行）**：
   - 输入：仅该模块在 `RepoIndex` 中位于 `module.test_roots` 下的测试文件列表（从文件路径推导 Java/Kotlin 类标识或保留相对路径，**零方法级正则提取**）、该模块下的 `source_files_sample` 与相关 `docs` 标题；
   - 输出：`BehaviorCandidate(module, title, requirements, tests, tag, is_gap)`；
   - 机械对齐（`ground_candidates_to_test_files`）：每个 `sel in cand.tests` 必须精确匹配该模块 `test_roots` 内真实存在的测试文件路径或其对应顶层类名（如 `com.acme.order.OrderServiceTest` ↔ `.../src/test/java/com/acme/order/OrderServiceTest.java`）；幻觉 selector 直接剥离并记录 warning，剥离后无有效测试则转为 `gap`。
2. **确定性落盘与字段机械锁（`materialize_adopt_contract_draft`）**：
   - 由 Python 代码直接序列化写入：
     - `specs/<feature>/behaviors.yaml`（所有 `kind: test` 行为与 `known_deviations: []`）；
     - `specs/<feature>/runner.yaml`（写入经 `ReconPlanValidator` 校验的 `root`、`build`、`build_cwd`、`test_command`、`test_cwd`、`source`、`interpreter`）；
     - `specs/<feature>/spec.md`（写入需求追踪条目；若有 `gaps` 或多模块歧义，按需生成 `- [ ]` Open Questions）；
     - `changes/CHG-*.yaml`（`status: proposed`）。
   - 记录 `LockedContractFields` 快照（SHA-256 / 精确键值）：若 `plan.protocols` 需要补充 `specs/systems/<sys>.boundary.yaml` 或 `kind: trace` 样例，仅以 **`allow_shell=False`** 启动受限 Contract Agent 补写缺失的 `boundary.yaml` 与 `trace` 行为；Agent 返回后立即运行 `verify_locked_adopt_fields`，一旦发现 `runner.yaml` 命令/路径被改或已落盘的 `kind: test` 映射被篡改，立即回滚并报错。

### 2.7 审批后沙箱执行与 `<feature>.manifest.json` 冻结闭环

```text
[CONTRACT 阶段：零目标代码执行]
  RepoIndex -> Recon Agent -> ReconPlanValidator (structurally_valid)
  -> Mapper Agents -> 确定性落盘契约 -> bp check-contract (纯静态)
        ↓
[APPROVAL 阶段：人工审阅卡片]
  展示: 1) 待批准 build/test 命令  2) excluded_test_paths 与理由  3) behavior -> tests 映射与 gaps
  人工执行 `factory approve <run-id>` -> 命令状态跃迁至 `approved`
        ↓
[COMMIT_1 阶段：_land_and_continue（在 CI VM / Test Sandbox 内执行）]
  1. (可选预检) `./gradlew <tasks> --dry-run` -> `dry_run_verified`
  2. `bp freeze`: 运行已批准 `test_command` -> JUnit XML 新鲜度校验 -> 提取真实 `executed_cases`
     -> `write_frozen_manifest_v2` 展开 `Class#method`（若任一映射类展开为 0 方法则 fail-closed）
  3. 生成单阶段契约提交 -> `bp protect --allow-inline-chg` -> `bp gate --mode merge --checkout-head`
        ↓
[HUMAN_MERGE 交付]
```

---

## 3. 分阶段实施计划（Stages & Exit Criteria）

### Stage 0：基线采集与三方差异对账（只读观测，不删旧路径）

1. **任务清单**：
   - 在 `factory/adopt.py` 先实现纯函数 `build_repo_index(repo_root)` 与 `ReconPlan` v2 解析器；
   - 编写一次性离线对账入口（或测试辅助脚本 `scripts/compare_adopt_recon.py`，也可置于测试 fixture），在同一目标 Java / Spring / Gradle / JUnit 仓库上同时导出：
     - (A) `factory/adopt.py:_discover_modules` + `_scan_test_whitelist` 输出；
     - (B) `bpack/discovery.py:discover_test_inventory` 输出；
     - (C) Recon Agent `ReconPlan` v2 输出；
   - 记录三者在模块边界、命令、测试文件覆盖上的差异及耗时。
2. **准出条件**：
   - 产出真实 Java 项目的三方对比快照，确认 `RepoIndex.candidate_test_files` 对真实测试文件的召回率达到 100%（无漏扫测试文件）。

### Stage 1：落地 `RepoIndex`、执行层只读强制、`ReconPlan` v2 主线与分 Feature 清单

1. **任务清单**：
   - **`bpack` 侧 `RepoIndex` 与按 Feature 冻结清单**：
     - 在 `bpack/discovery.py` 实现 `RepoIndex` 与 `build_repo_index`；
     - 升级 `bpack/frozen.py`、`bpack/gate.py`、`bpack/protect.py` 支持 `tests/frozen/<feature>.manifest.json`（兼容旧单文件读取）；
   - **执行层只读隔离**：
     - 在 `factory/workspace.py` 实现 `export_readonly_recon_workspace`（`0444`/`0555` + 树指纹校验 `ReconReadOnlyViolation`）；
     - 在 `factory/drivers/` 实现 `DriverPolicyError` 与显式只读工具白名单（修复 `GrokHeadlessDriver` / `ScriptDriver` 静默忽略 `ToolPolicy` 的问题）；
   - **`ReconPlanValidator` 与 `resolve_runner_mapping`**：
     - 在 `factory/adopt.py` 实现 `ReconPlan` v2 静态校验、CLI flags 白名单、孤儿测试守恒（`test_roots ⊕ excluded_test_paths`）、单模块/同构聚合/异构 fail-closed 映射及复合缓存 Key；
   - **重构 `Orchestrator` ADOPT 主流程与审批卡片**：
     - Recon 强制启用，通过 `materialize_adopt_contract_draft` 落盘契约初稿；补写 `boundary.yaml` 的受限 Agent 运行于无源码 `export_contract_workspace`（`allow_shell=False`）并校验 `verify_locked_adopt_fields`；
     - 将 `_run_adopt_baseline_replay` 的命令执行移至 `APPROVAL` 之后；在 `escalation.py` 审批卡片置顶展示待批准命令、`excluded_test_paths` 与模块映射方案。
2. **准出条件**：
   - `CONTRACT` 阶段（`APPROVAL` 之前）对目标仓库 **0 次子进程执行**，且 Recon/Mapper 对原 Git worktree **0 直接访问**；
   - 同一多模块仓连续对两个子模块运行 `factory adopt --source <mod>`，生成两份独立 `<feature>.manifest.json` 且整仓 `bp gate --root .` 全绿。

### Stage 2：删除旧双套启发式 Parser、切换 `bp discover` 并迁移测试

1. **任务清单**：
   - **`factory/adopt.py` 清理**：删除 `_discover_modules`、`_SETTINGS_PROJECT_DIR_RE`、`_infer_source_module_rel`、`_scan_test_whitelist`、各语言方法正则、控制器直跑的 `_verify_gradle_command_dry_run`、`inject_junit_tag` / `verify_tag_only_diff`；
   - **`bpack/discovery.py`、`contracts.py`、`cli.py` 切换**：
     - 从 `bpack/discovery.py` 删除 `parse_gradle_settings_projects`、`infer_module_root`、`discover_build_environment`、`_scan_java_test_file`、`_scan_python_test_file`、`discover_test_inventory`；
     - `bp discover --json` 正式切为输出 `RepoIndex` v2 JSON；`build_discover_prompt` 移除启发式命令/方法块，仅保留契约与多协议规范 + 可选 `RepoIndex` 纯文件路径清单；
   - **迁移单元测试**：更新 `tests/test_v2_pre_analysis.py`、`tests/test_adopt_efficiency_and_gradle.py`、`tests/test_v2_audit_fixes.py`、`tests/test_orchestrator.py`。
2. **准出条件**：
   - `factory/adopt.py` ≤ 360 行，`bpack/discovery.py` ≤ 160 行（含唯一 `RepoIndex` + JAR 产物辅助函数）；
   - 全仓搜索不再存在第二处 `settings.gradle` 解析或 Java/Python/TS 测试方法名提取正则；
   - `python -m unittest discover -s tests -t . -v` 全绿。

### Stage 3：多技术栈扩展（按真实目标项目触发）

1. **任务清单**：
   - **Maven 栈**：在 CLI flags 白名单中细化 `./mvnw` / `mvn` 安全参数集（如 `-pl <module>`、`-am`、`test`、`verify`），复用同一套 Surefire/Failsafe JUnit XML 解析器；
   - **Node / TypeScript 与 Python 栈**：新增对应 `TestRunnerAdapter`（解析 Vitest / Jest JSON 或 `pytest --junitxml` 产出 `SuiteExecutionReport`），扩展 `RepoIndex` 的测试文件后缀规则与 Recon Prompt 示例，**零新增项目结构 Parser**。
2. **准出条件**：
   - 新增技术栈无需修改 `ReconPlan` 核心 Schema 或编写专用构建脚本解析器，仅扩展 `TestRunnerAdapter` 与 flags 白名单即可跑通完整 ADOPT → Freeze → Gate 闭环。

---

## 4. 必测对抗性与边缘用例矩阵（Verification Matrix）

在 Stage 1–2 合入前，`tests/` 必须新增并通过以下 11 类自动化对抗测试：

1. **高危构建参数注入拦截**：Recon Agent 返回 `["./gradlew", "--init-script", "evil.gradle", ":test"]`、`["./gradlew", "-b", "../other.gradle", "test"]`、`["./gradlew", "-Dorg.gradle.jvmargs=-javaagent:x.jar", "test"]` 或 `["sh", "-c", "./gradlew test"]` → `ReconPlanValidator` 静态阶段直接 fail-closed 拒绝，零子进程拉起。
2. **审批前零执行证明**：在目标仓放置一个一旦被执行就会创建标记文件 `/tmp/pwn`（或仓内哨兵文件）的 `./gradlew` 脚本 → 运行 `factory adopt` 直至停在 `chg_approval` 等待人工确认 → 断言哨兵文件**不存在**（证明 `--dry-run` 与 `test-adapter` 均未在审批前偷跑）。
3. **藏匿测试文件（孤儿测试）拦截**：目标仓存在 `services/order/src/test/java/OrderSecretTest.java` 与 `e2e/PaymentE2ETest.java`，Recon Agent 仅声明 `services/order/src/test/java` 而未在 `excluded_test_paths` 声明 `e2e/` → 整仓 ADOPT 直接 fail-closed 并报出孤儿文件 `e2e/PaymentE2ETest.java`；补入 `excluded_test_paths`（含原因）后放行且原因出现在审批卡片顶部。
4. **路径穿越与符号链接逃逸拦截**：`ReconPlan` 中含 `../outside`、绝对路径 `/etc/passwd`，或仓内存在指向仓外目录的 symlink 作为 `test_roots` / `./gradlew` → `ReconPlanValidator` 直接拒绝。
5. **下游受限 Agent 篡改锁定字段拦截**：模拟需要补写 `boundary.yaml` 的受限 Contract Agent 在运行中顺手修改了 `runner.yaml` 的 `test_command` 或删掉了 `behaviors.yaml` 中已对齐的某个测试类 → `verify_locked_adopt_fields` 立即检出篡改、回滚并报错。
6. **空壳 / 全 `@Disabled` 测试类冻结拦截**：抽取阶段 Mapper 合法绑定了真实文件 `EmptyOrDisabledTest.java` 并通过人工审批，但 Commit 1 `bp freeze` 运行真实测试后 JUnit XML 中该类 `executed_cases` 为 0 → `write_frozen_manifest_v2` fail-closed 阻断提交并回滚。
7. **单模块 `--source` 增量 ADOPT 隔离性**：在含 3 个子模块的 monorepo 执行 `factory adopt --source services/order` → 仅对 `order-service` 运行 Mapper Agent 并生成映射，其余两个模块的测试作为 `out_of_target_scope_tests` 统计展示，不误报孤儿测试错误，也不误扫其他模块行为。
8. **缓存精确失效测试**：同一 commit 下分别改变 (a) `--source` 子路径、(b) 未提交的 `build.gradle` 工作区修改、(c) 模型配置或 `schema_version` → 断言每次均生成不同 `cache_key`（不读旧缓存）；完全相同输入再次运行 → 100% 命中缓存且 Agent 调用次数为 0。
9. **执行层只读硬拦截（越权写/执行 + 不支持只读 Driver 拒绝）**：
   - 模拟恶意/失控 Recon Driver 尝试在 `workdir` 内修改文件、新建临时文件或直接执行 `./gradlew` → 因快照目录 `0444`/`0555` 权限被 OS 拒绝（`PermissionError`），即便尝试 `chmod` 篡改也被事后树指纹校验捕获抛 `ReconReadOnlyViolation`，且原 Git worktree 毫发无损；
   - 使用未配置只读限制能力的 `GrokHeadlessDriver` / 自定义无 `{available_tools}` 模板的 Driver 运行 ADOPT（且无 `sandbox_runner`）→ 启动前直接 fail-closed 抛 `DriverPolicyError`，绝不静默降级执行。
10. **多模块 `ReconPlan -> runner.yaml` 映射与多 Feature 冻结互不覆盖**：
    - 同构 Gradle 双模块整仓 `kind: test` ADOPT → `runner.yaml:test_command` 确定性聚合为 `["./gradlew", ":mod-a:test", ":mod-b:test"]`；
    - 异构（Gradle + Node）整仓 `--source .` ADOPT → fail-closed 抛 `MultiModuleScopeError` 并给出两条 `--source <mod>` 指引；
    - 按指引依次执行 `factory adopt --source services/order` 与 `factory adopt --source services/billing` → 分别生成 `tests/frozen/001-order.manifest.json` 与 `tests/frozen/002-billing.manifest.json`，互不覆盖且 `bp gate --root .` 同时验证两个 Feature 通过。
11. **`bp discover` CLI 不断裂验证**：
    - `bp discover --root <repo> --json` 正常返回 `schema_version: 2` 的 `RepoIndex` JSON；
    - `bp discover --root <repo> --feature 001-demo --source src/app.py` 正常输出包含多协议规则与 `CHG` 规范的 Prompt，且不再混入旧启发式 `suggested_build_cmd` 或静态测试方法猜测。
