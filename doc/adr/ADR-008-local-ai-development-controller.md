# ADR-008：第一阶段本地 AI 开发控制器

| 字段 | 内容 |
|---|---|
| 状态 | `ACCEPTED`；E1 派发单位和 Issue 生命周期由 ADR-010 修订 |
| 日期 | 2026-10-30 |
| 决策人 | 项目用户 |
| 关联决策登记项 | D-080～D-086、D-088～D-089 |
| 替代的 ADR | 无 |
| 被替代于 | 无 |
| 修订于 | [ADR-010](ADR-010-requirement-delegation-and-agent-work-graph.md) |

> 2026-11-04 修订说明：本 ADR 关于单机薄控制器、Python＋SQLite＋GitHub CLI、可替换执行引擎、固定 SHA 验证、独立 Review 和人工授权边界继续有效。原“工程师显式派发单个 Change Issue”改为“工程师显式派发一个顶层 Requirement，开发 Agent 在 Delegation Envelope 内管理有界 Work Graph”；关闭权限和人类 Acceptance 以 ADR-010 为准。

## 背景

项目希望把自然语言需求转为可追溯 Issue，让 AI 在有界权限内自主完成开发，并由独立验证主动发现错误、功能缺口和边界问题。外部 CI、Codex Review、单一模型或单一 Agent 产品都可能因网络、账户、额度、供应商或工具故障不可用，因此不能成为控制面或唯一质量门槛。

现有 E0 已建立 Issue/PR 合同、本地验证入口、Review 独立性等级和人工合并边界，但尚未决定第一阶段由什么组件把准入、Claim、worktree、开发工具、验证、Review 和 Finding 回流串成一个可恢复闭环。现在需要固定 E1 的最小实现方向，避免同时试用多个大平台却没有统一状态、证据和停止语义。

本 ADR 只决定“如何开发本仓库”。它不决定交易系统的事务数据库、运行时 Agent、交易执行器、生产部署或实盘权限。本文中的 SQLite 是开发控制器的本地运行库，与 [产品最小实现架构](../04_minimal_implementation_architecture.md) 中的未来业务事务数据库没有继承或替代关系。

## 决策驱动因素

- 控制规则必须是确定性的，模型不能自行降低风险、改验收或扩大权限；
- 单人项目需要低组件数量、可本地运行、可检查和可恢复；
- GitHub 应保留人可见的需求、PR、Review 和合并事实，但网络中断不能抹掉本地运行状态；
- 开发工具迭代很快，控制面不能绑定某个模型、供应商或交互格式；
- 开发与验证需要真实职责隔离，且外部 CI/Review 不可用时仍有备援；
- 每次自动循环必须有预算、停止条件、幂等写回和完整审计；
- 第一阶段应先证明单 Requirement 的有界 Work Graph 闭环，再扩大到队列级自动选择和无人值守运行。

## 备选方案

### 方案 A：本地薄控制器＋可替换引擎

- 描述：使用 Python 实现确定性控制器，SQLite 保存本地事务性运行状态，通过 GitHub CLI 和 Git 管理 Issue/PR/commit/worktree；Codex、Claude Code、Aider、Goose、OpenHands、OpenCode、mini-SWE 等通过窄适配器接入。
- 优点：组件少；可离线保留状态；规则、数据和失败模式可直接检查；引擎可替换；不要求托管 CI 或常驻平台。
- 缺点：需要自己实现状态机、迁移、幂等、恢复和适配器契约；单机 SQLite 不能提供多主机全局租约。
- 风险：若控制器和 GitHub 状态职责不清，可能出现双重事实来源；通过明确优先级、单活动实例和强制对账控制。

### 方案 B：以 GitHub Actions 和托管 AI Review 为控制面

- 描述：主要依赖 GitHub 事件、Actions job 和托管 Reviewer 驱动开发与验证。
- 优点：事件和 PR 状态天然可见，少维护本地进程。
- 缺点：受账户、网络、额度和平台状态影响；秘密与不可信 PR 代码隔离更复杂；本项目已确认不能把外部 CI 或 Codex Review 作为单点依赖。
- 风险：平台不可用时整个闭环停摆，或为了继续交付而错误跳过门槛。

### 方案 C：采用一体化 Agent 平台作为核心编排器

- 描述：选择一个完整的 Agent 平台承载任务队列、工作区、模型调用和部分 Review。
- 优点：可以较快获得丰富界面、工具和多 Agent 能力。
- 缺点：平台的状态机、权限和升级节奏成为核心依赖；替换成本高；第一阶段会引入尚无证据需要的常驻服务和复杂度。
- 风险：把工具自身“任务完成”误当成项目验收，或难以证明 Claim、停止和恢复语义符合本仓库规则。

### 方案 D：继续使用人工脚本和聊天约定

- 描述：工程师手工创建 worktree、调用 AI、运行验证并更新 PR，不保存统一控制状态。
- 优点：无需新增控制器代码，短期最灵活。
- 缺点：无法可靠自动恢复、限制预算、阻止重复 Claim 或衡量流程；聊天容易成为唯一状态。
- 风险：随着 Issue 数量增加，遗漏、重复和不可审计行为会快速增加。

## 决定

选择方案 A，作为 E1 第一阶段目标：

```text
工程师
  → Requirement＋验收场景＋Delegation Envelope
  → 本地确定性控制器（Python + SQLite + GitHub CLI）
  → 可替换开发 Agent / 执行引擎＋有界 Work Graph
  → verify_repo.py 固定 SHA 本地验证
  → 独立 Review
  → Finding 去重和 Issue 回流
  → Acceptance Packet
  → 人工验收和明确合并决定
```

具体边界如下：

1. **单机单活动控制器。** E1 同一仓库同时只允许一个控制器实例拥有调度写权限。SQLite 事务、唯一约束和进程级互斥共同防止本机重复 Claim。多主机不在本 ADR 范围内。
2. **确定性控制面。** Python 控制器只执行版本化规则允许的状态转换。模型可以草拟和建议，但不能决定 `ready-for-agent`、风险、例外、验收变更、Review 通过或合并。
3. **分层事实来源。** 仓库规则和人工决定定义政策；GitHub Issue/PR 与 Git 保存人可见合同和不可变代码事实；SQLite 保存本地 Claim、租约、run、预算、operation key、待对账写入和追加式事件；工具输出在通过 Schema 和规则校验前只是未可信输入。
4. **查询优先恢复。** GitHub 写入超时、SQLite 记录丢失、租约过期或进程崩溃后，先按 operation key、Issue、branch 和 PR 查询并对账。状态未知时不得重发外部写入或把 Claim 视为空闲。
5. **隔离 worktree。** 每个 Claim 绑定 base SHA、branch 和独立 worktree。控制器不得覆盖用户工作区；脏状态、SHA 漂移和不安全清理都触发停止。
6. **角色与工具分离。** 专门开发 Agent 是版本化的系统指令、skills、允许工具、输入/输出 Schema、预算和停止规则；Codex、Claude Code 等是承载该角色的执行引擎。开发工具只通过窄适配器接收固定输入、受限工作目录、预算、取消信号和最小环境，并返回归一化状态、产物和诊断。候选工具名称不构成必须全部支持或已经验证的声明。
7. **验证和 Review 分离。** `verify_repo.py` 在干净、固定 head SHA 上生成 checkout 外回执。语义 Review 使用新上下文和默认只读权限；同一工具的隔离运行最多证明 I1，R2 仍需 I2 异构自动 Review 或 I3 人工 Review，R3 强制 I3。
8. **有界 Finding 回流。** Finding 必须有 oracle、复现、证据、目标 SHA 和 dedupe key。写回使用稳定 operation key；低置信度候选进入待分流区，不自动污染开发队列。
9. **人工验收与合并。** 控制器最多创建 Draft PR、收集 Acceptance Packet 并进入 `READY_FOR_ACCEPTANCE`。开发 Agent 不能验收自己的最终结果；合并、部署、真实凭证和真实资金动作没有自动路径。
10. **渐进扩大。** E1 只处理工程师显式派发的单个合格 Requirement，并按 ADR-010 在其 Delegation Envelope 内管理 Work Graph 和预授权子 Issue。E2 才读取完整 Requirement 队列做只读选择演练；E3 经过证据评审后才能跨 Requirement 自动领取批准类别的 R0/R1 工作。

## 理由

该方案把最稳定的部分——状态机、权限、预算、Git/worktree、验证和审计——留在小型确定性控制器中，把变化最快的模型和编码产品放在适配器之后。即使某个开发工具、外部 CI 或 Reviewer 不可用，Issue、Git 历史、本地运行状态和验证入口仍然存在，可以安全暂停、切换或由工程师接管。

Python、SQLite 和 GitHub CLI 构成验证单机单 Requirement/Work Graph 核心语义所需的最小组合，避免在没有多主机、吞吐或长流程证据前引入 Temporal、Jenkins、Kubernetes、消息队列或常驻多 Agent 平台。它也避免把某个开源项目的热度、维护状态或产品路线变成本项目的不可替换基础。

## 后果

### 正向

- 控制面不依赖单一模型、Agent 产品、外部 CI 或 Review 服务；
- 所有关键转换、预算和失败可以通过 SQLite 与 GitHub/Git 证据对账；
- 工程师只需处理目标、歧义、敏感风险、异常和最终合并；
- 开发工具可以逐个接入和淘汰，不改变验收与安全语义；
- 第一阶段可以在本机、无生产秘密的环境中完成故障演练。

### 负向和接受的权衡

- 项目需要维护少量编排代码、SQLite schema 和工具适配器；
- GitHub 与本地数据库之间不存在跨系统事务，必须实现 operation key、查询优先和显式 `reconcile`；
- 单机控制器是有意限制，不支持多个机器同时自主领取；
- SQLite 文件损坏或丢失时不能仅凭本地状态恢复，需要从 GitHub、Git 和外部回执重建并由工程师处理歧义；
- 同一开发工具即使开新会话也不自动满足 R2 的异构 Review 要求；
- 第一阶段仍需人工合并，不能获得完全无人值守的吞吐。

## 实施和验证

### 需要的实现变化

- 建立版本化控制器 CLI、SQLite schema/migration 和单实例互斥；
- 实现 Requirement/Delegation Envelope 读取、Work Graph、Issue 持久化策略、准入解释、Claim/租约、关闭/重开、branch/worktree、run/事件、预算/停止和恢复状态机；
- GitHub 写操作使用允许列表、结构化请求/响应、最小权限、稳定 operation key、超时和查询优先对账；Git 子进程使用固定参数数组、精确 ref、退出码检查和操作后状态核验；
- 定义开发引擎与 Review 引擎的版本化适配器协议，不把供应商专属字段泄漏到领域状态机；
- 记录开发/验证 Agent 角色包版本与实际工具、模型和适配器版本；E1 退出前用至少两个真实执行路径完成主路径和备援演练，契约桩不计作真实备援；
- 把控制器 format、lint、type-check、unit、integration 和故障测试加入本地验证 manifest；
- PR 记录 run ID、目标 SHA、回执 digest、Review 路径、Finding 处置和剩余风险。

### 测试和验收

- 契约测试覆盖适配器成功、拒绝、取消、超时、异常退出和部分输出；
- 并发测试证明同一 WorkItem/Issue 不能获得两个有效 Claim，重复调用不能产生重复 ClosureEvent；
- 故障测试覆盖 Claim 后崩溃、SQLite 事务回滚、租约过期、重复事件、GitHub 创建/关闭超时且结果未知、引擎失联、目标 SHA 漂移和 Reviewer 不可用；
- 恢复测试证明重启后先对账，不重复创建 branch、comment、Issue、关闭/重开事件或 PR；
- 安全测试证明外部 Issue 文本不能提升权限，子进程拿不到不必要秘密，模型不能改变风险或验收；
- 端到端演练至少覆盖多个真实、低风险、工程师显式派发的 Requirement，并生成完整 Requirement → Envelope → Work Graph/Issue → Claim/run → commit → PR → verification/review → Finding/disposition → Acceptance 追溯链；
- E1 的详细退出证据以 [AI 开发运行模型](../08_ai_development_operating_model.md) 为准。

### 迁移与回滚

- E0 期间不存在需要迁移的生产控制状态；首次实现从空 schema 开始；
- schema 变更必须有前进迁移、备份和失败恢复测试，不允许静默重建抹掉运行历史；
- 控制器可随时停用，工程师仍可依据 GitHub Issue/PR、Git 历史和验证命令手工完成交付；
- 回滚控制器版本不能删除或改写已完成 run，必要时以新事件记录接管和修正。

### 文档更新

- [AI 开发、验证与工程治理运行模型](../08_ai_development_operating_model.md) 固化流程、状态职责和 E1 闸门；
- [本地验证与独立 Review 韧性](../09_local_verification_and_review_resilience.md) 继续定义回执与 I0～I3 门槛；
- [决策登记册](../06_decision_register.md) 保存确认状态和后续重评入口；
- 根 `AGENTS.md` 只保留跨阶段不变量，不复制控制器实现细节。

## 重评触发条件

- 有证据需要多个主机或多个控制器并行领取同一仓库任务；
- SQLite 的锁、容量、备份或恢复成为已测量瓶颈；
- GitHub CLI 无法提供需要的结构化接口、身份隔离或幂等对账能力；
- 两个以上真实引擎因适配器过薄而持续泄漏不兼容语义；
- 长运行、人工等待或补偿流程已经无法用现有状态机可靠恢复；
- 外部平台在权限、可移植性、离线恢复和成本上有证据显著优于自维护薄控制器；
- 安全评审发现本地控制器无法隔离不可信代码和高权限写回身份；
- 最迟在 E2 退出评审前，使用真实运行数据复核本 ADR；任何替代方案仍需保留本地验证、独立 Review 备援和人工合并边界。
