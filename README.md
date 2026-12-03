# Groundwork

Groundwork 是一套 **AI 驱动的开发工程体系**，用来辅助 1–2 个开发者做软件开发，目标是尽量少用人类稀缺的注意力：人只定义最顶层的需求、检验最终结果、批准不可逆动作；中间的实现、验证、Review 与整理由开发 Agent 在确定性门槛内完成。

当前状态：**可分离、已端口化、已独立版本化**（`substrate_version` 见 [`.agents/substrate.json`](.agents/substrate.json)）。它目前只被一个私有项目真实使用过；在第二个真实项目端到端跑通并经独立 Review 之前，本仓库不声称对任意项目普遍适用。

## 它提供什么

| 部分 | 位置 | 作用 |
|---|---|---|
| 交付与验证规则 | [`.agents/substrate-rules.md`](.agents/substrate-rules.md) | 合同形状、交付步骤、Review 等级 I0–I3、验证入口 |
| 章程与里程碑 | [`.agents/substrate-charter.md`](.agents/substrate-charter.md) | 目标、不做什么、北极星指标（每个合并变更的人工介入次数）、v1 完成点 |
| 交付 / 验证 skill | [`.agents/skills/`](.agents/skills/) | `deliver-change`、`validate-change` 两个 Agent 工作流及其确定性脚本 |
| 本地验证 | [`.agents/verification/manifest.json`](.agents/verification/manifest.json) | 版本化检查清单；`verify_repo.py` 在干净固定 commit 上生成 checkout 外回执 |
| 项目规范锁 | [`.agents/policy/`](.agents/policy/) | 项目专有规范（L2）的摘要锁，三步变更（登记 → 内容 → 结算），无跳过开关 |
| 密封 Review | [`.agents/review/`](.agents/review/) | 隔离、只读、盲输入的自动 Review 请求与回执合同 |
| 本地控制器 | [`src/groundwork/control_plane/`](src/groundwork/control_plane/)、[`engines/`](src/groundwork/engines/) | Requirement → Work Graph → Claim → worktree → 验证 → Acceptance Packet 的状态机与引擎适配 |
| 派生工具 | [`scripts/port_substrate.py`](scripts/port_substrate.py) | 从 Groundwork 的一个固定版本派生新项目仓库 |
| 设计依据 | [`doc/`](doc/README.md) | 运行模型、验证与 Review 备援、分层说明、ADR |

只依赖 Python 标准库与本地 git；没有服务、队列或常驻进程。

## 两层结构

- **E（本仓库）**：与具体项目无关的机制与形状，独立版本：修错字、加测试、加可选能力升次版本；改变通过条件、schema 或退出码升主版本。
- **G（每个项目自己的仓库）**：项目不变量、风险分级、阶段闸门与阈值。G 固定消费 E 的某个版本，升级是 G 自己的显式变更。

边界由一条可执行断言维持：`E_PATHS ∩ L2_PATHS = ∅`（`check_substrate_boundary.py --enforce`）。

## 快速开始

```bash
python3 .agents/skills/deliver-change/scripts/check_repo.py
python3 .agents/skills/deliver-change/scripts/verify_repo.py --risk R0 --target HEAD --output /tmp/groundwork-receipt.json
```

派生一个新项目（从一个 tag 固定派生）：

```bash
python3 scripts/port_substrate.py --substrate v1.0 --target ../myproject \
  --name "My Project" --package myproject --confirmed-by <你>
```

派生物的六个项目规范文件是 `DRAFT` 骨架，必须由项目所有者确认后才构成规范；工具不会替你填写风险映射、阈值或验收 oracle。详见 [`doc/templates/substrate_porting_guide.md`](doc/templates/substrate_porting_guide.md)。

## 本仓库自身的项目规范

本仓库也是用自己开发的：根目录的 `AGENTS.md` 与 `doc/00`–`doc/07` 是 Groundwork 作为一个项目的 L2 骨架，当前为 `DRAFT`。

## v1.0 的已知限制

- **I2a（同构隔离自动 Review）不可用。** 密封 Reviewer 的组合已按本仓库内容离线重钉，但固定评测用例尚未在新组合上重跑，因此 `.agents/evals/` 的两份 Reviewer 基线不再匹配，对应两项检查不在本版验证清单中。按规则 `unavailable` 既不算通过也不算失败：R2 变更的独立 Review 回退到 I3 人工。
- **控制器不随派生分发。** `src/groundwork/control_plane/` 与 `engines/` 在本仓库内有完整测试，但派生工具目前只分发 `.agents/` 等规则与脚本；派生项目要使用控制器，需等包命名方案确定。
- **`.codex/agents/reviewer.toml`** 是密封 Review 与 Acceptance Packet 读取的项目 Reviewer 角色定义，暂放在此路径，计划迁到 `.agents/review/` 下的中性位置。

## 来源说明

Groundwork 抽取自它的首个消费项目（私有）。`doc/adr/` 中的 ADR 与 `doc/08`–`doc/11` 是在该项目中写成的，保留作为设计依据；其中的 Issue / PR 编号指首个消费项目的仓库，不指本仓库。

## 许可证

[MIT](LICENSE)
