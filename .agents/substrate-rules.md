# Substrate 交付规则

本文件承载与具体项目无关的通用交付形状：合同结构、交付步骤、Review 等级定义、验证入口与指令维护。它属于 substrate，改动不触发 L2 三步。

本文件不引入也不重新解释项目边界。安全边界、风险等级、授权与关闭权限在根 `AGENTS.md`；两者冲突时以 `AGENTS.md` 为准。

## 注意力节制

不要为简单拼写修复读取全部文档。按根 `AGENTS.md` 的资料表只加载会改变决策的上下文。

## 合同

对仓库产生持久修改时使用 `$deliver-change` skill；对 PR、commit 或验收结论做独立验证时使用 `$validate-change` skill。只读解释和不留下工作区变化的简单诊断不要求创建 Issue。

交付以人类明确派发的顶层 `Requirement`/Outcome 为注意力边界。它必须定义成功结果、验收场景、风险和一个 `Delegation Envelope`：允许范围、非目标、权限、数据边界、预算、最大子工作数量、停止条件和关闭策略。开发 Agent 可以在该包络内管理有界 `Work Graph`，但不能扩张顶层需求、风险或权限。

只有需要跨运行协作、独立排期、持久决策或后续跟踪的工作才建立 GitHub Issue；短期实施步骤保留为 run 内 `WorkItem`，不得为了形式完整制造 Issue。持久子 Issue 只有满足 `ready-for-agent` 合同且无阻断项才能领取。

## 交付步骤

1. 查找或创建顶层 Requirement 或独立 Change Issue，记录原始需求、范围、非目标、风险、验收 oracle、依赖、验证计划、Delegation Envelope、预算和停止条件。用户已授权明确修改时，Agent 可以在该范围内创建合同，无需再次询问。
2. 领取前检查重复 Requirement/Issue、活动 Claim、相关分支/PR、依赖和阻断决定；同一持久 WorkItem 只能有一个有效所有者。状态不明时先查询和对账。
3. 检查工作区、当前分支和远端基线。保留用户已有修改，不覆盖或顺手整理无关内容。
4. 从 `main` 创建由版本化适配器策略配置的独立分支并记录 base SHA；分支格式为 `<agent-id>/<number>-<short-slug>`，`<agent-id>` 是执行该工作的开发 Agent 标识（如 `codex`、`claude`、`dsh`，新 Agent 自行选用单段小写标识）。前缀只用于追溯，不授予任何权限；重复/Claim 检查对任意前缀一视同仁。禁止直接向 `main` 提交或推送。
5. 非平凡工作先记录实施方案、关键假设、Work Graph、预算和停止条件。范围、风险、验收或关闭权限变化时停止修改，先更新顶层合同并重新准入。
6. 开发 Agent 可以在 Delegation Envelope 内建立临时 WorkItem，或创建必要的持久子 Issue；子项只能继承或收紧父级范围、风险和权限，不能用拆分、复制或重分类绕过人工门槛。
7. 完成满足验收标准的最小连贯改动及必要测试、文档、迁移和运行手册；运行统一校验和适用测试，修复本次引入的失败并重跑。
8. 以顶层 Requirement、子工作处置和完整 diff 做作者自检，重点检查结果、行为回归、安全边界、并发/幂等、错误处理、缺失测试和文档漂移。
9. 创建关联 Draft PR，正文使用 `Refs #<top-level-number>`，并提供绑定固定 SHA 的 `Acceptance Packet`：人类验收步骤、验证证据、子 Issue 处置、未覆盖风险、限制和回滚。
10. 在干净、固定的 head commit 上运行本地验证入口，生成 checkout 外的 JSON 回执并在 PR 记录 digest。工作树回执、旧 SHA 结果和任何平台状态都不能代替最终本地回执。
11. 按风险将同一 SHA 交给独立 Review。Codex/GitHub Review 只是可选适配器之一；不可用时按 I1 隔离上下文 → I2a 同构隔离自动 Review → I3 人工 Review 切换。哪个风险等级需要哪一级在根 `AGENTS.md`。
12. Finding 先在 Validation Run 中复现、去重和分流；只有需要跨运行持久处理的 accepted finding 才建立 Issue。修复产生新 SHA 后重新运行适用验证和 Review。

## Review 等级

- **I0**：作者自检。作者本人对完整 diff、验收映射和回归面负责，无独立方参与。
- **I1**：隔离上下文 Review。Review 方不共享作者在本次工作中累积的结论，只读绑定固定 SHA 的 diff 与 Acceptance Packet。
- **I2a**：同构隔离自动 Review。由同族模型在隔离上下文中执行，资格与适用范围见 `doc/09` §六，按密封组合摘要与适配器一致性判定，同族不是否决项。I2a 的结论必须绑定固定 SHA 并可复核。
- **I3**：人工 Review。人工工程师阅读 diff、验收映射与验证证据并给出结论，不由自动流程代替。

历史 I2 记录仅可读，不作为当前路径。降级顺序为 I3 → I2a → I1；升序不可跳级，且降级不得让更高风险等级失去它需要的最低 Review。

## 关闭与重开

Issue 的关闭和重开都是追加式 `ClosureEvent`/`ReopenEvent`，不得删除或改写旧事实。父 Requirement 被拒绝、候选 SHA 失效或回归证据推翻旧结论时，控制器按预声明策略重开相关子项或创建新 WorkItem，并保留原关闭证据。

预先标记为 `closure_authority=agent` 的子 Issue，在其关闭 oracle、固定 SHA 证据和独立验证条件满足后，可以由开发 Agent 请求控制器幂等关闭。关闭必须记录 `completed`、`duplicate`、`absorbed`、`superseded`、`cancelled`、`obsolete` 或 `finding-resolved` 原因、证据和重开条件；未知写入先查询，不得盲重试。

## 停止条件

所有自动循环都必须限制时间、成本、尝试和 finding 数量。连续两轮无新增证据、预算耗尽、相同失败反复出现、外部写入结果未知、目标 SHA 漂移或必须检查不可用时，停止并向工程师提交证据包。

## 验证入口

当前仓库最终本地验证入口：

```bash
python3 .agents/skills/deliver-change/scripts/verify_repo.py \
  --risk <R0|R1|R2|R3> \
  --target HEAD \
  --output <checkout 外的回执路径>
```

回执必须来自干净、固定的 head commit；工作树回执、旧 SHA 结果和任何平台状态都不能代替它。需要第二环境证据时，由工程师或 Agent 在第二台主机或隔离容器用同一入口、同一 manifest 复跑，并记录 SHA 与差异。任一真实失败或本地/第二环境冲突在解释前都阻断。

人类接受结果并授权合并后，PR 合并且在干净 `main` 上重新生成通过回执，顶层 Requirement 或独立 Change Issue 才能关闭；验收依赖部署或运行证据时继续保持开放。

## Agent 适配约定

开发 Agent 是可替换的执行引擎（D-086、ADR-010）。任何 coding agent（Codex、Claude Code、DeepSeek Harness 或其他工具）按下表接入，不需要修改流程或权限；工具名称、创建者身份或自报结果都不是权限来源。

| 关注点 | 中立约定 | 说明 |
|---|---|---|
| 指令入口 | 根 `AGENTS.md` 是唯一规则正文 | 不读取 `AGENTS.md` 的工具用薄入口导入它，不复制内容；当前只有 Claude Code 需要（根 `CLAUDE.md`） |
| Skill | `.agents/skills/<name>/SKILL.md` 是唯一流程正文 | 文中的 `$deliver-change`、`$validate-change` 是 Codex 的调用语法；其他工具直接读取并遵循对应 `SKILL.md`。有自己 skill 发现路径的工具只放薄入口（仅 frontmatter 与指向正文的一句话），当前为 `.claude/skills/<name>/SKILL.md`；`check_repo.py` 校验入口与正文的 name/description 一致 |
| 分支与 Claim | `<agent-id>/<number>-<short-slug>` | `intake_readiness.py` 对任意单段前缀识别活动 Claim；前缀不授予权限 |
| 验证 | `verify_repo.py` 只依赖 `python3` 与 `git` | 与 Agent 无关，作者自报不能代替回执 |
| 独立 Review | 按 I0/I1/I2a/I3 的结构性判据，不按产品名 | 现有密封适配器只有 `codex` 与 `dsh`；其他 Agent 作为作者没有问题，作为 Reviewer 的证据格式尚未定义，在此之前 R1 的 I1 走人工 Review（I3 可降级满足，见上文降级顺序），不得用未密封自报冒充 |
| 角色文件 | `.codex/agents/reviewer.toml` 当前是 Reviewer 角色唯一来源 | 属 Codex 密封适配器；不是 Agent 中立契约 |

接入新 Agent 的最小清单：

1. 确认它能读取 `AGENTS.md` 与 `.agents/skills/`；不能时只加薄入口，并在本表登记。
2. 选定 `<agent-id>` 前缀，并确认不与已有 Agent 重复。
3. 在隔离分支上跑 `verify_repo.py` 取得回执；不得在入口文件里放权限、风险或授权内容。
4. 需要它承担 Reviewer 时，另立 Requirement，经 I3 签收；不得借接入顺手改动 Review runner、schema 或 I2a 判定。

## 指令维护

- 根 `AGENTS.md` 只保存项目边界、路由和门槛；本文件保存通用流程。
- 重复且较长的工作流放在 `.agents/skills/`；确定性检查写成脚本并由本地与可选第二环境复用。
- 只有某目录存在真正不同的约束时才新增嵌套 `AGENTS.md`，并保持作用域狭窄。
- 规则导致持续误报、重复上下文或无法执行时，在独立 Issue 中用真实案例修正或删除，不累积防御性措辞。
