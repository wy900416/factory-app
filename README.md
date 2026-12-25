# factory-app

精简合并版 **Behavior-Pack + Software Factory** 单仓库双包工程：

- **`bpack`（`bp` CLI）**：确定性黑盒行为契约验证器与裁判（6 种比较器、4 分类回归判定、冻结套件哈希保护、CLI/HTTP/Kafka 三协议、隔离 `fs`/`sqlite` 状态、离线 HTTP 与本地 Kafka Mock Broker 回放、简化单段式 `bp protect` 与 fail-closed `bp gate`）。
- **`factory`（`factory` CLI）**：精简 5 阶段 Software Factory 编排器（`CONTRACT -> APPROVAL -> IMPLEMENT -> VERIFY -> DELIVER`），隔离调度外部 Coding/Contract Agent，并通过 **`python -I` 独立子进程**调用受信任 `bpack` 执行全部判定（合仓不合进程）。

详细设计文档见 [`docs/DESIGN.md`](docs/DESIGN.md)。

## 环境要求

- Python 3.10+
- `PyYAML>=6.0`
- Git
- 可选：`bwrap`（bubblewrap，启用 `policy.sandbox: bwrap` 时使用；开启后若缺失将 fail-closed 拒绝降级）、`gh`（`deliver: pr` 模式）

## 安装

```bash
python3 -m pip install -e .
# 可选：若被测 Python 服务需要第三方 Kafka 客户端，可安装 [kafka] extra
# （bpack 自身的本地 Mock Kafka Broker 为纯标准库实现，零额外依赖）
python3 -m pip install -e ".[kafka]"
bp --version       # bp 0.3.0
factory --version  # factory 0.2.0
```

## 快速开始

### 1. 直接使用 `bp`（行为验证器）

```bash
bp init --root /path/to/repo --owner tony
bp new "Echo CLI" --root /path/to/repo --owner tony
bp check-contract --root /path/to/repo --json
bp trace --root /path/to/repo --feature 001-echo-cli
bp freeze --root /path/to/repo --feature 001-echo-cli --verify-discriminating
bp gate --root /path/to/repo --base <contract_commit> --head HEAD --checkout-head --format json
```

### 2. 使用 `factory` 编排开发闭环

```bash
# 1. 在目标仓库初始化 factory.yaml（默认自动发现同仓受信任 bpack，也可传 --bp-home 指向外部固定版本）
factory init --repo ~/apps/taskhub --owner tony

# 2. 存量系统基线接入（ADOPT）
factory adopt --repo ~/apps/taskhub --source src/app.py

# 3. 需求驱动开发（GREENFIELD / INCREMENT / MODIFY）
factory run request.md --repo ~/apps/taskhub

# 4. 查看状态 / 两阶段人工审批 / 恢复 / 清理
factory status --repo ~/apps/taskhub
# 若存在 Open Questions：先回答并 resume 重新收敛契约
factory approve 2026-12-25-0001 --answer OQ-001="return empty list" --repo ~/apps/taskhub
factory resume 2026-12-25-0001 --repo ~/apps/taskhub
# 待决问题清零后批准 CHG（单段式契约提交 + 实现 + 验证 + 交付）
factory approve 2026-12-25-0001 --accept-chg --repo ~/apps/taskhub
factory resume 2026-12-25-0001 --repo ~/apps/taskhub

# 如遇升级（escalated），可显式重试并追加预算；交付后可清理临时 worktree
factory resume 2026-12-25-0001 --retry --extend-budget 2 --repo ~/apps/taskhub
factory cleanup --repo ~/apps/taskhub
```

## 架构要点

- **合仓不合进程（Anti-Shadowing）**：`factory/` 从不 `import bpack`。`factory/gate.py` 始终通过 `python -I`（isolated mode，屏蔽 `cwd`、`PYTHONPATH` 与用户站点包）并在 `cwd=trusted_bp_home` 下以子进程运行受信任 `bpack.cli`，目标仓库中即使存在恶意 `bpack/cli.py` 或 `cli/bp.py` 也无法劫持裁判。
- **降维后的契约校验（保留 `FR -> BEH -> TR`）**：砍掉重型 Markdown 表格/6 级状态阶梯/constitution/plan/validation/AST 扫描，仅校验 `specs/systems/*.boundary.yaml`、`behaviors.yaml`、`corpus.jsonl`、`runner.yaml` 及 `spec.md` 中未勾选的 `## Open questions`，并通过 `bp trace` 保留 `behaviors.yaml` 中 `requirements: [FR-...]` 到 `BEH` 与 `TR` 的机器可追溯映射。
- **单段式契约落地**：审批通过后一次完成 `CHG(accepted)` + `bp freeze` + 契约提交，并用 `bp protect --allow-inline-chg` 校验；编码阶段的候选提交再用严格 `bp gate --checkout-head`（不含 `--allow-inline-chg`）校验，禁止候选提交修改 `changes/`、`tests/frozen/` 或放宽 `ledger/known-deviations.yaml`。
- **L1 + L2 + L3 纵深防线**：
  - **L1（可选 fail-closed 沙箱）**：`policy.sandbox: bwrap` 只读挂载受保护路径，并以 `--tmpfs` 遮蔽 `$FACTORY_STATE_DIR/runs`、`locks`、`~/.ssh`、`~/.aws`。
  - **L2（必需机械回滚）**：每轮编码后校验受保护路径 diff、未跟踪/gitignored 文件及 git 祖先链，违规则整轮回滚并反馈。
  - **L3（必需受信任门禁）**：干净树 `bp gate --checkout-head`（`protect` + `contract-check` + `check` + `reconcile` + `frozen` + 可选零泄漏 `--holdout`）。
- **轻量 Driver 层**：保留 `copilot-headless`、`grok-headless` 与 `mock`/`script`（测试与自定义适配器）。

## 目录结构

```text
bpack/                 # 精简行为契约验证器 (bp CLI)
  cli.py               # bp CLI (init/new/check-contract/trace/prompt/discover/check/reconcile/freeze/run-frozen/accept/protect/gate/regen/diff)
  compare.py           # 6 种比较器 (exact/normalized/invariant/membership/distributional/sequence)
  validate.py          # boundary & behaviors.yaml 校验
  corpus.py            # JSONL trace 加载与筛选
  classify.py          # 变更范围、已知偏差账本与 4 分类 diff
  state.py             # mode: inside 隔离状态 (fs + sqlite + SeedCache)
  replay.py            # 离线 localhost HTTP 下游 stub 回放
  kafka_broker.py      # 离线 localhost Mock Kafka Broker（Kafka 二进制协议）与下游捕获
  runner.py            # CLI 执行器与统一调度
  http_runner.py       # HTTP/1.1 服务执行器（临时端口 + 多步请求）
  kafka_runner.py      # Kafka Consumer/Worker 执行器（上游预置消息 + drain/commit 观测）
  reconcile.py         # 接口/结果/行为/存储覆盖对账
  discriminating.py    # 平凡 stub 反过拟合判别性校验
  check.py             # bp check 评估与声明式不变量
  frozen.py            # 冻结套件生成、SHA-256 校验、audit 与 holdout 剥离
  contracts.py         # 轻量特征发现、FR->BEH->TR 追溯矩阵与 Open Questions 提取
  protect.py           # 单段式/严格候选模式 Git 级冻结保护
  gate.py              # 统一 fail-closed 门禁（含 --checkout-head 与零泄漏 holdout）
  regen.py             # 多实现复现提示与成对 diff

factory/               # 精简 5 阶段编排器 (factory CLI)
  cli.py               # factory CLI (init/adopt/run/status/approve/resume/cleanup)
  config.py            # factory.yaml 解析与校验（bp_home 可选，holdout 默认关闭）
  models.py            # 精简 RunState / Escalation / Decision 数据模型
  store.py             # 外部 $FACTORY_STATE_DIR 状态持久化、事件日志与 flock 锁
  gate.py              # python -I 隔离进程调用受信任 bpack
  workspace.py         # worktree、契约导出/白名单回写、SHA-256 摘要、L2 回滚、单段式提交
  feedback.py          # 门禁失败摘要压缩、字节截断与死循环检测
  escalation.py        # HUMAN_ESCALATION (JSON + Markdown) 与回答解析
  orchestrator.py      # 5 阶段状态机与 fail-closed 调度
  drivers/             # base (bwrap) / copilot_headless / grok_headless / mock
  prompts/             # adopt.md / contract.md / coding.md

tests/                 # 全量单元测试 + CLI E2E + 属性/对抗安全测试 + 真实 bpack 集成测试
```

## 测试

```bash
python3 -m unittest discover -s tests -t . -v
```
