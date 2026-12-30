---
doc: factory-app v2 design proposal
status: proposed
owner: tony
date: 2026-12-30
---
# factory-app v2 设计提案：以冻结测试 Oracle 为中心

> **提案摘要**：v2 不再把 trace corpus 作为唯一或中心验证资产，而是把项目现有测试（JUnit 及将来的 Node 测试）作为主要行为证据，把映射到 behavior 的测试冻结为不可变 oracle。trace corpus 只保留 CLI / HTTP / Kafka / TCP / 外部服务等边界。ADOPT 改为文档、测试、源码驱动的有界流水线；自动实现只在 CI 专用 VM 中运行，最终由人点击合并。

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

- 不做 holdout、coverage 完整性门禁、discriminating / 变异检测。
- 不要求本机沙箱；本机可以跑完整流程，但不具备隔离保证。
- 不自动合并；最终由人点击合并。
- 不在 v2 中确定 Node 测试框架（Jest / Vitest / Mocha / node:test 待定）。
- 不重写 bpack 的 contract / behaviors / comparator / frozen 数据模型。
- 不继续扩展四类生命周期独立状态机；先收敛成 ADOPT + 自动实现一条主流程。

### 2.3 已确认的产品约束

| 议题 | 结论 | 原因 |
|---|---|---|
| 主线排序 | 先做可信的 ADOPT + gate，再接自动实现 | 先把验证闭环做实，避免自动实现建立在不可靠的验证之上 |
| 威胁模型 | 需要对抗性隔离 | Agent 和被测代码都不可信 |
| 隔离边界 | CI 使用专用 VM / self-hosted runner；本机无隔离 | 本机接受无隔离，最终合并只接受 CI 结果 |
| 主要证据 | 已有 JUnit / 项目测试为主，trace corpus 为辅 | 真实项目已有大量测试，避免重复造 corpus |
| JUnit 映射 | 在测试上加显式标签 / 注解 | 映射稳定，测试与行为的关联可审计 |
| behavior 粒度 | 一个 behavior = 一个测试类 / 测试文件 | 控制契约规模，避免按测试方法切碎 |
| 测试冻结范围 | 只冻结映射到 behavior 的测试 | 映射测试作为 oracle；其他测试属于项目回归资产 |
| 未映射测试 | 实现 Agent 可以修改 | 保留项目自有回归测试的演进灵活性；风险见第 9 节 |
| 强制检查 | 完整现有回归测试、trace corpus、frozen suite | v2 不引入 holdout / coverage / discriminating |
| 人工确认点 | 契约确认 + 最终点击合并 | 契约是审批单元；最终合并是人的最终决定 |
| 自动实现 | 允许自动修复直到通过或预算耗尽 | 减少人工介入，但预算耗尽必须升级 |
| 回归时机 | 每轮先跑受影响模块，最终合并前跑全仓库 | 平衡反馈速度和合并前完整性 |
| 治理 | CHG 只保留为契约变更记录；known deviations 放入契约审阅 | 契约提交即审批事实，避免重复状态机 |
| 兼容性 | 允许大改 CLI、模式、状态机、目录格式 | 以清晰架构为先，不背历史兼容包袱 |
| ADOPT 时间预算 | 1 小时内 | 降低真实项目上的总成本 |
| ADOPT 测试修改权限 | 只允许添加标签 / 注解，不生成断言或新测试 | 不改变测试质量，只建立映射 |
| 项目技术栈 | Java + Gradle + JUnit + Spring Boot；Node / TypeScript | 真实项目技术栈 |
| 协议范围 | CLI、HTTP、Kafka、TCP、文件系统 / SQLite、外部服务 | 真实项目覆盖的集成面 |
| mock 策略 | 继续内置 mock / replay | 保持零依赖和确定性；作为适配层保留 |

---

## 3. 建议：以冻结测试 Oracle 为中心

### 3.1 证据只有两类

v2 的 behavior 只接受两种 evidence：

1. **test**：指向项目里的测试类 / 测试文件（JUnit，未来适配 Node 测试框架）。
2. **trace**：指向 CLI / HTTP / Kafka / TCP / 外部服务边界的行为 trace。

建议契约示意：

```yaml
behaviors:
  - id: BEH-ORDER-001
    requirements: [FR-001]
    evidence:
      kind: test
      test: com.acme.OrderServiceTest
    # 或：
    # kind: trace
    # examples: [TR-0001, TR-0002]
```

**原因**：

- 现有测试是最便宜、最接近真实业务的行为证据。
- trace corpus 继续用于协议边界，不必为每个内部行为重复构造输入输出。
- 一个 behavior 对应一个测试类 / 文件，契约大小可控，人工审阅成本显著降低。
- 不再需要在运行阶段通过 AST / 正则判断测试是否有“真实断言”；这是契约审阅阶段的问题。

### 3.2 冻结映射测试

契约提交时冻结：

- 映射到 behavior 的测试类 / 测试文件；
- 这些测试依赖的 fixture；
- 关键 trace corpus 和 frozen suite。

实现阶段：

- 映射测试不可修改；
- 未映射的既有回归测试允许修改；
- 可以新增测试；新增测试可以映射到 behavior，但映射变更进入最终人工审阅。

**原因**：

- 映射测试是契约审批后的行为 oracle，必须不可变。
- 未映射测试属于项目自己的回归资产，允许团队和 Agent 继续演进；但这个选择削弱了“完整回归测试”作为对抗性证明的强度，必须明确记录。
- 新增测试映射到 behavior 是契约的扩展，必须由最终合并前的人确认，否则“只审契约”会被绕过。

### 3.3 完整回归仍然是提交要求，但不是不可变 oracle

强制检查为：

- 完整现有回归测试（构建是运行测试的前置条件）；
- trace corpus（CLI / HTTP / 集成边界）；
- frozen suite。

**原因**：

- 这是用户明确选择的 v2 门槛。
- 但由于未映射测试允许修改，**完整回归测试不能被视为不可变基线**；真正受保护的只有映射测试、trace corpus 和 frozen suite。
- gate 报告和最终合并说明必须把这两类测试区分开，避免“完整回归通过”造成虚假的安全感。

### 3.4 v2 第一版不做 holdout / coverage / discriminating

**原因**：

- 当前 real project 只验证了 ADOPT，还没有证据支持把这些机制作为核心。
- holdout 依赖真实隔离；coverage 依赖静态发现；discriminating 依赖 stub 语义。三者都会引入新的信任假设和维护成本。
- 先用“契约审阅 + 冻结映射测试 + trace / frozen suite + CI 专用 VM”建立最小可信闭环。
- 等出现真实需求后再评估是否恢复，不作为 v2 默认能力。

---

## 4. ADOPT 重新设计

### 4.1 输入

- 项目文档；
- 现有测试与测试元数据；
- 源码（用于查漏和核对，不用于复制实现细节）。

### 4.2 流程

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
给映射测试添加标签 / 注解
        ↓
人工审阅：behavior -> 测试映射 + 缺口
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
- 契约大小按文档和测试自然生成，不人为设目标；但 behavior 粒度固定为测试类 / 文件，防止膨胀。
- trace corpus 只补测试类无法表达的 CLI / HTTP / Kafka / TCP / 外部服务边界。

---

## 5. Factory 流程

```text
ADOPT / 契约生成
        ↓
人工确认契约
        ↓
契约提交（映射测试、fixture、trace、frozen suite）
        ↓
Agent 自动实现
  - 自动修复直到通过或预算耗尽
  - 每轮先跑受影响模块
        ↓
CI 专用 VM：
  - 完整回归测试
  - trace corpus
  - frozen suite
        ↓
最终人工点击合并
```

- 每次自动修复后先跑受影响模块；最终合并前跑全仓库测试。
- 预算耗尽、无法自动修复、默认分支/环境异常时升级给人。
- 不要求最终合并前人工审阅全部代码 diff；但测试 / 映射变更必须可审阅。
- 最终合并仍由人点击，不自动合并。
- 本机可以运行完整流程，但本机结果不具备隔离保证；最终合并只接受 CI 专用 VM 的结果。

**原因**：

- 真实项目的约束是“只确认契约，但最终合并由人点击”；流程需要同时满足自动化和可追责。
- 每轮跑受影响模块可降低自动修复成本；全仓库测试只在合并前跑，避免每次修复都付出最大成本。
- CI 专用 VM 是当前唯一可信的隔离边界，因此必须成为合并授权点。

---

## 6. Gate 与安全设计

### 6.1 安全边界

- **CI 专用 VM / self-hosted runner 是唯一安全边界**。
- 候选代码、Gradle / Maven / Node 构建和测试、Kafka / TCP mock 服务都在 CI VM 内运行。
- 映射测试、frozen suite、trace corpus 在 gate 执行时只读。
- 本机可以跑完整流程，但明确无隔离；本机结果不能作为最终合并的授权依据。

**原因**：

- 用户已确认本机接受无隔离，因此对抗性隔离只能在 CI 承诺。
- 与其继续维护大量基于路径、Git diff 和 bwrap 的自定义检查，不如把真实边界放到 VM 和只读挂载上。

### 6.2 gate 阶段

建议把 gate 明确分成：

1. **静态阶段**：校验契约、测试映射、冻结资产与批准版本一致。
2. **执行阶段**：在 CI VM 内执行构建、完整回归测试、trace corpus、frozen suite。
3. **报告阶段**：只把结构化结果交给下游；不把候选代码可写的中间文件当作可信输入。

### 6.3 测试变更报告

建议 gate 和最终合并说明区分并展示：

- 受保护的映射测试：是否被修改（应拒绝）；
- 未映射回归测试：新增、修改、删除的清单；
- 新测试及其 behavior 映射变更；
- 因测试变更导致“完整回归”结果的可信度提示。

**原因**：

- 未映射测试允许修改，意味着完整回归不是不可变 oracle；如果不展示测试变更，自动修复可能通过弱化测试获得绿灯。
- 最终人工不需要审全部代码 diff，但至少应看到测试 / 映射变更摘要。

---

## 7. 模块取舍建议

| 模块 / 能力 | v2 建议 | 原因 |
|---|---|---|
| contract / boundary / behaviors / corpus / comparator | **保留** | 行为契约数据模型是核心资产 |
| JUnit 测试执行与 JUnit XML 映射 | **保留并升为主要路径** | 复用项目已有测试 |
| `test-adapter` 的静态“真实断言”审计、operation anchor 审计 | **删除** | 静态判断测试质量不可靠，且映射测试冻结后不再需要每次重审 |
| discovery 的源码接口完整性推断 | **删除或降级为 advisory** | 静态发现永远存在漏报，且需要维护各语言 / 框架解析器 |
| coverage / reconcile 作为 gate | **删除或降级为报告** | v2 不做 coverage 完整性门禁 |
| holdout | **v2 删除** | 依赖隔离和秘密管理；当前先不引入 |
| discriminating / 变异检测 | **v2 删除** | 先把基本验证闭环做实 |
| Kafka / TCP mock / replay | **保留，作为适配层** | 用户需要零依赖和确定性；但不应主导核心模型 |
| CLI / HTTP / Kafka / TCP 协议运行器 | **保留** | 真实项目需要覆盖这些边界 |
| 四类生命周期独立状态机 | **删除或合并为一条流程** | 降低模式和状态组合复杂度 |
| auto-approve / coverage signoff / scope ratchet | **删除** | 与“契约提交即审批”重复 |
| CHG 状态机 | **简化为契约变更记录** | 契约提交本身即审批事实 |
| known deviations 独立账本 | **移入契约审阅** | 让例外在同一个审批对象中可见 |
| L1/L2/L3 + bwrap + 路径保护 | **简化为 CI VM + 只读 oracle** | 自定义安全检查层不是可信边界，维护成本高 |
| bpack / factory 双包结构 | **保留** | 合仓不合进程仍然合理；不需要推倒重写 |

**不做的取舍**：

- 不重写整个仓库：保留 contract schema、comparator、frozen 机制、测试和 ADOPT 经验。
- 不把 Kafka / TCP mock 删除：用户明确选择零依赖。
- 不在 v2 恢复 holdout / coverage / discriminating：先靠契约审阅和冻结 oracle 建立最小闭环。

---

## 8. 分阶段落地

### Phase 0：冻结现状与设计确认

- 冻结当前 `factory-app` 版本，不再向旧状态机添加新能力。
- 确认本提案中的 CLI、schema 和目录可以大改。
- 明确 v2 的 supported / experimental / remove 清单。

### Phase 1：真实 Java 项目的 ADOPT + gate

- 选一个真实 Java / Spring / Gradle / JUnit 项目。
- ADOPT 读取文档、测试、源码；按模块无状态生成 behavior -> 测试类映射。
- ADOPT 只添加测试标签，不生成测试、不改断言。
- 映射测试、fixture、关键 trace、frozen suite 冻结。
- 人工确认契约。
- CI 专用 VM 运行：完整回归测试、trace corpus、frozen suite。
- 验收：ADOPT 1 小时内；契约审阅明显快于当前；映射测试和未映射测试的边界清晰。

### Phase 2：自动实现闭环

- Agent 只修改实现代码；映射测试不可变。
- 每轮先跑受影响模块；预算耗尽或失败时升级。
- 最终合并前跑整仓库测试。
- gate 报告展示测试变更摘要。
- 最终合并仍由人点击。
- 验收：自动修复收益大于人工成本；测试变更不被隐藏；无严重误报 / 漏报。

### Phase 3：扩展

- Node / TypeScript 测试框架确定后，增加对应 test runner adapter。
- 逐步补齐 Kafka / TCP / HTTP 的真实服务与 mock 适配。
- 再评估是否恢复 coverage、holdout、discriminating。

---

## 9. 风险与待确认事项

1. **未映射测试可被修改，与对抗性威胁模型冲突**
   这是当前决策中最重要的风险。自动修复 Agent 可能通过删除或弱化未映射回归测试来获得绿灯。建议 gate 至少检测所有既有测试修改，并在最终合并时展示测试 diff 摘要；否则“完整回归通过”不应被当作安全证明。

2. **新测试可以映射到 behavior，意味着最终人工审阅是第二次契约审批**
   如果最终合并时人只点击“合并”、不看映射变更，Agent 可以自行创建弱测试并映射到 behavior。建议最终合并至少展示新增测试和映射变更。

3. **本机无隔离**
   本机可以跑完整流程，但只在 CI 专用 VM 上产生可合并结果。不要在文档或 UI 中把本机结果描述为“已验证安全”。

4. **Node 测试框架尚未确定**
   先定义通用 test runner adapter 接口，不在核心代码中绑定 Jest / Vitest / Mocha / node:test。确定后按真实项目需求接入。

5. **现有测试标签现状未知**
   如果现有测试没有标签，ADOPT 需要先补标签 / 注解；这是人工可审阅的改动。不要依赖类名或注释猜测映射。

6. **零依赖 mock 的维护成本**
   Kafka / TCP mock 保留，但需要持续用真实客户端测试协议兼容性；它们应保持可选、可替换，不让协议细节渗透到 bpack 核心。

7. **完整回归测试可能耗时**
   每轮只跑受影响模块，最终合并前跑全量；受影响模块的判定由构建图 / 项目配置决定，不写自定义跨语言依赖分析器。

---

## 10. 决策记录

本提案基于设计与代码审查期间的问答，以下为关键决策摘要：

| 问题 | 决策 |
|---|---|
| 首要目标 | 验证门禁 + 自动 factory，两者并重 |
| 主线排序 | 先 ADOPT + gate 可信，再自动实现 |
| 威胁模型 | 需要对抗性隔离 |
| 本地 / CI | 本机可跑完整流程但无隔离；CI 使用专用 VM |
| 真实协议 | CLI、HTTP、Kafka、TCP、文件系统 / SQLite、外部服务 |
| 技术栈 | Java + Gradle + JUnit + Spring Boot；Node / TypeScript |
| 验证主轴 | 现有 JUnit 为主，trace corpus 只用于关键边界 |
| behavior 粒度 | 一个 behavior = 一个测试类 / 文件 |
| 测试映射 | 显式标签 / 注解 |
| 冻结范围 | 只冻结映射到 behavior 的测试及 fixture |
| 未映射回归测试 | 实现 Agent 可以修改 |
| 实现阶段补测试 | 可以新增；映射变更进入最终人工审阅 |
| 强制检查 | 完整现有回归测试、trace corpus、frozen suite |
| v2 非目标 | holdout、coverage、discriminating |
| 人工确认点 | 契约确认 + 最终点击合并 |
| 自动实现 | 自动修复直到通过或预算耗尽 |
| 回归时机 | 每轮受影响模块，最终全量 |
| 合并权限 | CI 通过后最终由人点击合并 |
| 兼容性 | 可以大改 CLI / 模式 / 状态机 |
| ADOPT 预算 | 1 小时内完成 |
| ADOPT 测试修改 | 只加标签，不生成断言或测试 |
| 治理 | CHG 作为记录；契约提交即审批；known deviations 放入契约审阅 |
| mock 策略 | 保留内置 mock / replay，保证零依赖 |

---

## 11. 建议结论

1. **不要全仓重写。** 保留 contract / behaviors / corpus / comparator / frozen 的数据模型，重做的是验证主轴、ADOPT、gate 和 factory 编排层。
2. **把测试 oracle 放在中心。** 映射测试冻结为不可变 oracle；trace corpus 只表达协议边界。
3. **先小闭环，后自动化。** 先在一个真实 Java 项目上验证 ADOPT + gate；通过后再接自动实现和自动修复。
4. **唯一安全边界是 CI VM。** 本机可以方便开发，但不能作为可信合并依据。
5. **用删除控制膨胀。** 先删除 holdout、coverage、discriminating、静态断言审计、多模式状态机等非核心能力；等真实需求出现再重新引入。

如果本提案被接受，下一步应产出一份更细的 v2 实施清单：模块删除表、契约 schema 变更、ADOPT 流水线和 CI VM gate 的验收标准。
