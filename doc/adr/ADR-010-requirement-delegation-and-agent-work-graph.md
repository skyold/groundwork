# ADR-010：顶层 Requirement 与开发 Agent 管理的有界 Work Graph

| 字段 | 内容 |
|---|---|
| 状态 | `ACCEPTED` |
| 日期 | 2026-11-04 |
| 决策人 | 项目用户 |
| 关联决策登记项 | D-080、D-082、D-085、D-086、D-095 |
| 修订的 ADR | ADR-008 的 E1 单 Issue 派发单位与 Issue 生命周期；本地薄控制器、可替换引擎、固定 SHA 验证和人工授权边界继续有效 |
| 被替代于 | 无 |

## 背景

ADR-008 把 E1 定义为工程师显式派发一个合格 Change Issue，由本地控制器完成单 Issue 开发闭环。该模型解决了无边界扫描 backlog、重复 Claim 和未经授权写入的问题，但仍隐含工程师能够持续审阅、分流和关闭所有实施 Issue 与 Finding。

单人项目没有足够注意力承担这种逐 Issue 控制面。开发 Agent 在实现一个结果时可能产生拆分、修复、重复项、被吸收工作和验证 Finding；如果每个步骤都变成 GitHub Issue 并等待工程师处置，自动化只会把编码负担转化为队列管理负担。如果开发 Agent 永远不能关闭获授权的子工作，队列还会持续保留已经解决、重复或失效的项目。

用户因此确认新的注意力边界：人类工程师负责提出顶层需求并检验最终结果；开发 Agent 负责在明确授权内管理实施工作。Codex 只是当前 Agent/执行引擎，可以由实现同一合同的其他开发 Agent 或执行引擎替代。

本 ADR 只调整如何开发本仓库，不改变产品 G0–G7、交易自治、真实凭证、真实资金、合并或部署授权。

## 决策驱动因素

- 人类注意力应投入产品目标、最终验收、敏感风险和异常，而不是逐条维护 Agent 内部工作；
- 顶层结果必须继续由人类拥有，不能让实现者通过关闭子 Issue 自我验收；
- 开发 Agent 需要完成从拆分到处置的工作生命周期，否则 Issue 队列会变成不可持续的人工垃圾收集；
- 不是每个实施步骤或候选 Finding 都值得成为持久 GitHub Issue；
- 自动关闭必须由确定性规则授权、可追溯、可重开且对未知外部写入失败安全；
- 角色、状态和合同不能绑定 Codex 或任何单一 Agent 产品；
- E1 仍应只处理一个人类明确派发的结果，不提前扩大到全 backlog 自主选题。

## 备选方案

### 方案 A：继续由工程师逐 Issue 派发和关闭

- 优点：每个外部写入都有人直接观察。
- 缺点：工程师成为调度、去重和清理瓶颈；Agent 产生的子任务越多，人类注意力负担越高。
- 结论：拒绝。它与单人项目的实际维护能力不符，也无法证明自动化带来净价值。

### 方案 B：任何 Agent 创建的 Issue 都允许其自行关闭

- 优点：实现简单，能快速清理队列。
- 缺点：创建者可以把受保护需求复制或重分类为自有 Issue，绕过风险、验收和关闭权限；“自己创建”不是安全边界。
- 结论：拒绝。关闭权必须来自父级授权和 Issue class，而不是创建者身份。

### 方案 C：人类拥有 Requirement，开发 Agent 管理有界 Work Graph

- 描述：工程师派发一个带验收场景的顶层 Requirement；确定性控制器冻结 Delegation Envelope；可替换开发 Agent 在包络内管理临时 WorkItem 和必要持久 Issue；人类只验收固定 SHA 的最终结果。
- 优点：保留目标和风险的人类控制，减少逐 Issue 注意力；Agent 能完成有证据的关闭/重开；可测试、可审计、可替换。
- 缺点：控制器需要区分临时/持久工作、实施分层状态机、关闭策略和 Acceptance Packet；错误关闭需要可观测指标和恢复测试。
- 结论：采用。

### 方案 D：不使用 Issue，只让 Agent 在一次会话中完成全部工作

- 优点：表面流程最少。
- 缺点：跨运行恢复、依赖、证据、长期 Finding 和多人/多 Agent 协作没有持久边界；聊天重新成为唯一状态。
- 结论：拒绝。应减少无价值 Issue，而不是删除必要持久状态。

## 决定

采用方案 C。E1 的人工派发单位从“一个 Change Issue”调整为“一个合格的顶层 Requirement/Outcome 及其 Delegation Envelope”：

```text
人类工程师
  → Requirement＋验收场景
  → Delegation Envelope
  → 本地确定性控制器
  → 可替换开发 Agent / 执行引擎
  → 有界 Work Graph
       ├─ 临时 WorkItem
       └─ 必要的持久 Change/Finding Issue
  → 固定 SHA 确定性验证＋独立 Review
  → Acceptance Packet
  → 人类接受/拒绝和明确合并决定
```

### 1. 人类拥有 Requirement 和 Acceptance

顶层 Requirement 保存原始目标、可观察成功结果、非目标、风险边界和人工验收场景。人类工程师拥有最终 Acceptance：开发者测试、独立 Review、所有子 Issue 关闭或模型自报完成都不能替代这一决定。

人类不需要逐条审阅临时 WorkItem 或获授权的低风险子 Issue。开发平面必须把候选 SHA、人工步骤、验证证据、Work Graph/Issue 处置、未覆盖风险和回滚压缩为一个 Acceptance Packet。

### 2. Delegation Envelope 是 Agent 权限来源

Envelope 固定 Requirement 版本、范围/非目标、风险上限、数据和工具权限、预算、最大 WorkItem/Issue/Finding 数、允许状态转换、关闭策略、重开规则和停止条件。子工作只能继承或收紧，不能扩大。

人类派发一个 Requirement 只授权其包络内工作，不授权开发 Agent 扫描整个 backlog、改变顶层优先级、处理其他 Requirement 或把开放决定变成默认值。

### 3. WorkItem 默认临时，Issue 按持久价值创建

能够在当前运行或父 PR 内完成的实施步骤保存在控制器 Work Graph。只有需要跨运行恢复、独立排期、长期跟踪、外部决定、多人/多 Agent 协作或父 PR 外修复时，才建立 GitHub Issue。

候选 Finding 先保存在 Validation Run。低置信度、不可复现、重复或可在当前运行内处置的观察不自动污染 Issue 队列。

### 4. 关闭权由类型和策略决定

每个持久子 Issue 在领取前固定：

- `parent_requirement`；
- `issue_class`；
- `created_by`；
- `closure_authority`；
- `auto_close_policy`；
- `acceptance_oracle` 和所需验证；
- `reopen_policy`。

`created_by=agent` 只用于审计，不能单独授予关闭权。开发 Agent 可以请求控制器处置预授权子 Issue：

- `completed`：固定候选 SHA 满足子 oracle 和适用验证/Review；
- `duplicate`：有稳定 dedupe key 和被保留主项；
- `absorbed`：另一个 WorkItem/Issue/PR 已完整承接原范围；
- `superseded`：经授权的新 Requirement/WorkItem 版本显式替代原项；
- `cancelled`：人工取消决定或包络内预声明取消规则使其终止；
- `obsolete`：可验证的上游事实变化使其不再适用；
- `finding-resolved`：原复现、修复 SHA 和独立回归处置齐全，此类必须由验证者确认。

顶层 Requirement、未授权的人类 Issue、治理/风险决定、R2/R3 例外、以及未解决的阻断 Finding 不得由开发 Agent 单方面关闭。

### 5. 关闭和重开是追加式外部写入

关闭与重开通过 `ClosureEvent` / `ReopenEvent` 表达，记录稳定 operation key、原因、父级、目标 SHA、证据、操作者、前后状态和时间。GitHub 结果未知时先查询，不盲目重试。旧事件不得删除或覆盖。

父候选被人类拒绝、目标 SHA 作废、承接项取消或回归证据推翻旧结论时，控制器按预声明策略重开相关工作或创建新节点，并保留原关闭事实。

### 6. Agent 角色与执行引擎可替换

“开发 Agent”是版本化行为合同，不是 Codex 产品名。合同包含系统指令、skills、允许工具、输入/输出 Schema、Work Graph 协议、预算、停止和证据要求。Codex 是当前执行引擎之一；其他开发 Agent 或执行引擎只要通过同一适配器和契约测试即可替换。

分支前缀、CLI 字段、模型响应或供应商术语不得成为领域状态和权限依据。运行记录仍需保存实际 Agent 角色版本、执行引擎、模型和适配器版本。

### 7. 合并和部署边界不变

子 Issue 关闭不等于父 Requirement 验收、PR 合并、部署或发布。人类必须检验绑定固定 SHA 的 Acceptance Packet，并对精确合并动作明确授权。若候选 SHA、验证状态或风险发生变化，旧验收/授权失效。

## 后果

### 正向

- 工程师关注一个可检验结果，而不是跟踪整个实施图；
- 开发 Agent 可以完成获授权子工作的创建、去重、吸收、关闭和重开；
- 临时步骤不再默认污染 GitHub Issue 队列；
- 顶层产品语义、风险和最终验收仍由人类拥有；
- Codex 可以被其他开发 Agent 或执行引擎替换而不改变状态机或权限；
- 自动关闭的准确率、重开率和人工注意力成本可以被真实测量。

### 负向和接受的权衡

- 控制器和模板需要更多显式元数据；
- “子工作 resolved”与“Requirement accepted/shipped”成为两个不同事实，需要界面清晰表达；
- 错误分类或关闭策略可能隐藏工作，因此必须有独立验证、Acceptance Packet 和重开机制；
- 一个 Requirement 可以包含多个 WorkItem，控制器需要在单活动实例下维护图和预算一致性；
- E1 实现与故障测试范围扩大，但仍不需要多主机队列或常驻多 Agent 平台。

## 实施和验证

### 治理基线

- 根规则、开发运行模型、Review 文档、Issue/PR 模板和 deliver/validate skills 使用相同术语；
- 决策登记把旧的单 Issue 派发语义标记为由 D-095 替代；
- ADR-008 保留本地薄控制器和工具可替换决定，并注明本 ADR 修订其 E1 工作单位；
- 文档明确 E0 当前只具备规则和脚本，尚未实现 Work Graph 控制器或自动关闭能力。

### E1 控制器验收

- schema 和迁移覆盖 Requirement、Envelope、WorkGraph、WorkItem、ClosureEvent 和 ReopenEvent；
- 并发/重复调用不能产生两个有效 Claim、重复 Issue 或重复关闭事件；
- 创建者身份不能改变 closure authority，子项不能扩大父级风险、权限和预算；
- `completed`、`duplicate`、`absorbed`、`superseded`、`cancelled`、`obsolete`、`finding-resolved` 均有正向和拒绝测试；
- GitHub 关闭超时、控制器崩溃、SQLite 丢失、候选拒绝、目标漂移和回归重开均查询优先、失败关闭且保留历史；
- 至少两个真实开发执行路径消费同一 Requirement/Envelope/Work Graph 合同，其中 Codex 不能成为不可替换状态依赖；
- Acceptance Packet 能让工程师在不逐条打开子 Issue 的情况下验证结果、证据、未决事项和回滚。

### 过程指标

至少观察：每个 Requirement 的人工介入次数和验收耗时、WorkItem/持久 Issue 比例、自动关闭率、错误关闭/重开率、孤儿 Issue、Finding 复现率、逃逸缺陷和每个已验收结果的总成本。数据不足时不扩大自动关闭类别。

## 迁移与回滚

- E0 没有已运行控制器状态需要迁移；现有独立 Issue 继续按创建时合同处理，不因本 ADR 自动获得关闭权限；
- 新 Requirement 使用新字段；缺失父级或 closure policy 的旧 Issue 默认视为人类拥有，不做自动关闭；
- 控制器尚未实现前，当前 Agent 可以按新模板记录 Work Graph 和建议处置，但不能声称已有自动调度/租约/关闭器；
- 若该模型导致错误关闭、重开风暴或更多人工负担，立即停用自动关闭，保留 Requirement、Issue、Git 和事件历史，以人工模式继续交付；
- 回滚本 ADR 不删除既有 ClosureEvent/ReopenEvent，只新增接管和策略撤销记录。

## 重评触发条件

- 自动关闭错误率、重开率或孤儿 Issue 持续超过人工可接受范围；
- Acceptance Packet 不能让工程师可靠检验结果，仍需逐条打开大部分子 Issue；
- 单 Requirement Work Graph 的规模、并发或等待使单活动控制器成为实测瓶颈；
- 两个真实开发 Agent/引擎无法共享同一角色和 Work Graph 合同；
- GitHub Issue 的关闭语义无法区分 resolved、accepted 和 shipped，造成持续误解；
- 安全评审发现开发 Agent 能通过分类、复制、承接或重开绕过父级权限；
- 最迟在 E1 退出评审前，用真实运行数据复核本 ADR；任何替代方案仍需保留人类 Requirement/Acceptance、固定 SHA 验证、独立 Review 和明确合并授权。
