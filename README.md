# factory-app

Software Factory 调度器：人只写需求和拍板歧义，Agent 负责写契约和实现，`behavior-pack` 负责验证“没有改坏不该改的东西”。

设计文档见 [`docs/DESIGN.md`](docs/DESIGN.md)。

## 环境要求

- Python 3.10+
- `PyYAML>=6.0`
- Git
- 外部受信任的 `behavior-pack` 仓库（`>= master@a964b87`）

## 安装

```bash
python3 -m pip install -e .
factory --version
```

## 快速开始

```bash
# 1. 在目标仓库初始化 factory.yaml
factory init --repo ~/apps/taskhub --owner tony --bp-home ~/Documents/deepseek-harness/behavior-pack --bp-commit a964b87

# 2. 存量系统基线接入（ADOPT）
factory adopt --repo ~/apps/taskhub --source src/app.py

# 3. 需求驱动开发（GREENFIELD / INCREMENT / MODIFY）
factory run request.md --repo ~/apps/taskhub

# 4. 查看待决事项 / 审批 / 恢复 / 度量报表
factory status --repo ~/apps/taskhub
factory approve 2026-12-23-0001 --answer Q-001=A --accept-chg --repo ~/apps/taskhub
factory resume 2026-12-23-0001 --repo ~/apps/taskhub
factory report --repo ~/apps/taskhub --last 20
```

## 架构要点

- **受信任裁判**：`factory/gate.py` 永远不 in-process import `cli`/`engine`/`sdd`，而是以 `cwd=bp_home` + `PYTHONPATH=bp_home` 调起外部 `bp`。
- **契约隔离**：`GREENFIELD`/`INCREMENT`/`MODIFY` 模式下，Contract-Agent 仅在导出的白名单目录（无 `.git`、无 `src/`）中工作；回写只接受白名单路径且强制 `CHG` 的 `status: proposed`。
- **L2 + L3 防线**：Coding-Agent 每轮结束后校验受保护路径相对契约提交的 diff 与未跟踪文件（以及历史祖先关系），违规则整轮回滚；最终交付前通过三段式落地（审批提交 → 契约提交 → 实现提交）与受信任 `bp gate`。
- **Driver 层**：支持 `copilot-headless`、`grok-headless`、`copilot-acp`（M4 stdio JSON-RPC）、`script`（测试/自定义适配器），以及可选 `bwrap` 只读挂载（L1）。

## 目录结构

```text
factory/
  cli.py           # CLI 入口 (init/adopt/run/status/approve/resume/report)
  config.py        # factory.yaml 解析与校验
  models.py        # RunState / Escalation / Decision 数据模型
  store.py         # .factory/runs/<id>/ 持久化与事件日志
  gate.py          # 受信任 bp 外部调用器
  workspace.py     # worktree、契约导出、L2 检测回滚、三段式提交
  feedback.py      # gate / spec check 失败摘要与重复循环检测
  escalation.py    # HUMAN_ESCALATION (JSON + Markdown) 与回答解析
  holdout.py       # 留出 trace 提取与反过拟合校验 (M3)
  probe.py         # 双供应商歧义探针与成对 diff (M3)
  report.py        # M5 运行统计报表
  orchestrator.py  # 完整状态机
  drivers/         # copilot-headless / grok-headless / copilot-acp / mock
  prompts/         # adopt.md / contract.md / coding.md
tests/             # unit + E2E + 可选真实 behavior-pack 集成测试
```

## 测试

```bash
python3 -m unittest discover -s tests -t . -v

# 真实 behavior-pack 集成测试
FACTORY_REAL_BP_HOME=/path/to/behavior-pack python3 -m unittest tests/test_real_bp_integration.py -v
```
