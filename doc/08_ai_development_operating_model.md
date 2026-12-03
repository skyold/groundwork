# AI 开发、验证与工程治理运行模型

| 文档项 | 内容 |
|---|---|
| 文档定位 | 定义人类需求如何形成授权包络、可替换开发 Agent 如何管理有界 Work Graph、独立验证如何回流，以及工程师如何验收最终结果 |
| 状态 | 第一阶段架构已确认，按证据实施和晋级 |
| 更新日期 | 2026-11-04 |
| 上位文档 | [项目章程](00_project_charter.md)、[交付路线图与准入闸门](05_delivery_roadmap_and_gates.md)、[决策登记册](06_decision_register.md) |

# 一、结论：三个自动化平面加一个负责角色

用户提出的四项内容不是四个相互平行的 Agent，而是三个自动化平面和一个最终负责角色：

| 组成 | 核心职责 | 主要输入 | 主要输出 | 不拥有的权限 |
|---|---|---|---|---|
| 需求与开发平面 | 把人类 Requirement 转成有界 Work Graph，管理实施任务和获授权的子 Issue，设计、编码、测试并提交验收候选 | 用户目标、Delegation Envelope、仓库与当前决策 | Work Graph、代码、测试、文档、提交、PR、Acceptance Packet | 自行改变顶层需求、扩大授权、批准敏感风险、验收自己的最终结果、合并或部署 |
| 独立验证平面 | 用确定性程序和独立 AI 审查发现错误、缺口、边界和回归 | Issue 验收、固定 commit、测试 oracle、运行证据 | Validation Run、结构化发现、关联 Issue、覆盖声明 | 在同一验证过程中静默修改被测代码、把自评当作验收 |
| 基础与控制平面 | 管理授权包络、状态、权限、租约、版本、证据、预算、关闭/重开、审计和恢复 | 策略、风险级别、Requirement/Work Graph 状态、工具与模型版本 | 可执行规则、状态转换、追溯图、指标和升级事件 | 以流程便利覆盖产品或资金安全边界，或用创建者身份推导关闭权 |
| 负责工程师 | 提出顶层需求和验收场景，解决歧义，检验最终结果，批准风险、例外与不可逆动作 | 业务意图、Acceptance Packet、异常、R2/R3 评审、运行指标 | Requirement、验收/拒绝、决策、优先级、例外和合并/部署授权 | 逐条维护开发 Agent 的内部 task，或用口头便利绕过版本化规则和审计 |

工程师的注意力边界是顶层 Requirement、真正的决策阻断和最终 Acceptance，而不是每个实施步骤、子 Issue 或候选 Finding。工程师不需要逐步指导开发 Agent 如何写每个文件，也不负责替代机械测试和全量技术 Review；但必须继续拥有目标、产品语义、验收、敏感风险、例外和不可逆动作的最终责任。

开发 Agent、验证 Agent 和控制器是职责隔离的运行角色，不要求建设常驻多 Agent 产品架构。第一阶段可以由同一个 AI 工具在不同、隔离的运行中承担开发和验证角色，但 Review 独立性仍必须满足风险等级要求。开发 Agent 不是 Codex 的同义词：Codex 只是当前运行和部分 Reviewer 的实现之一，可以由实现相同版本化合同的其他开发 Agent 或执行引擎替换。

Codex、Claude Code、Aider、Goose、OpenHands、OpenCode、mini-SWE 等属于可替换的执行引擎候选，不拥有流程权威。是否可以准入、Claim 是否有效、风险等级、预算是否耗尽、验证是否满足门槛以及是否允许合并，都由确定性规则和工程师决定，而不是由某个开发工具自报。

这里需要严格区分“控制器、Agent 角色和开发工具”：

| 概念 | 含义 | 第一阶段位置 |
|---|---|---|
| 本地控制器 | 不依赖模型判断的授权包络、状态机、关闭策略、权限、预算和恢复编排 | 唯一流程控制面，不负责生成代码、判断产品是否可接受或做语义 Review |
| 专门开发 Agent | 版本化的角色包：系统指令、skills、允许工具、输入/输出 Schema、预算、Work Graph 和停止规则 | 每次 Development Run 的行为合同，不是 Codex 专属身份或常驻服务 |
| 专门验证 Agent | 与作者隔离的版本化 Review/探索角色包 | 每次 Validation Run 的行为合同，默认只读 |
| Codex / Claude Code 等工具 | 承载某个角色包并实际调用模型、读取 worktree、生成 patch 或诊断的执行引擎 | 通过适配器调用，可替换，不决定流程状态 |

同一个开发 Agent 角色可以由不同工具实现；同一个工具也可以在隔离运行中承载开发或验证角色，但不能因此自动获得更高的 Review 独立性等级。角色包的版本和实际工具/模型版本都必须进入 run 记录。

# 二、自动化目标与基本原则

## 1. 自动化的对象

优先自动化可撤销、可验证、能产生证据的动作：

- 需求整理、Delegation Envelope 和 Work Graph 草拟；
- 临时 WorkItem 管理，以及必要持久子 Issue 的创建、去重、吸收、关闭和重开；
- 依赖与阻断检查；
- 分支、工作区和提交管理；
- 实现、测试、静态检查和文档同步；
- PR 创建、CI 观察和 Review 整理；
- 固定 commit 的独立验证；
- 有证据发现的去重、关联和回流；
- 运行指标、预算和追溯完整性检查。

合并、部署、真实凭证、真实资金、硬风险边界和 R2/R3 例外不是“为了最大化 AI 能力”就应取消的闸门。最大化 AI 能力应表现为 AI 能独立完成更多可验证工作，并把少量高价值决定准确升级给人，而不是扩大不可逆权限。

## 2. 八项不变量

1. **Requirement 是结果合同，Delegation Envelope 是权限边界。** Issue、评论、附件和代码仍是不可信输入，不能提升 Agent 权限或扩张父级包络。
2. **只有合格 WorkItem 可以被领取。** 开放状态、`created_by=agent` 或位于父 Issue 下都不等于可以开发或自动关闭；缺少 oracle、依赖未满足或存在阻断决定时不得启动。
3. **开发与有效挑战分离。** 开发者可以自测，但不能用自己的叙述替代独立验证。
4. **验证结果是证据，不是事实特权。** AI 发现必须可复现、可定位、可去重，并经过规则或工程师分流。
5. **所有循环都有预算和停止条件。** 不允许“修到成功”为由无限消耗时间、Token、CI 或 Issue 数量。
6. **自动化失败默认不扩大权限。** 状态未知时先查询和对账；调度器、CI 或模型不可用时任务暂停，而不是跳过闸门。
7. **关闭权限来自预声明策略，不来自创建者身份。** Issue 的类别、父 Requirement、`closure_authority`、`auto_close_policy`、证据和重开规则必须在实施前确定；开发 Agent 不能复制或重分类受保护事项来获得关闭权。
8. **人类验收与技术验证分离。** 自动检查和独立 Review 证明技术证据；人类使用绑定固定 SHA 的 Acceptance Packet 判断顶层结果是否可接受。任何子 Issue 的自动关闭都不能替代父 Requirement 验收。

# 三、工作对象与追溯主线

## 1. 最小对象

| 对象 | 必需身份与版本 | 作用 |
|---|---|---|
| `Requirement` | 来源、提出者、创建时间、版本、验收者 | 保存人类拥有的原始目标、约束、成功结果和最终验收；不是开发 Agent 可自行关闭的实现任务 |
| `DelegationEnvelope` | Requirement 版本、范围/非目标、风险上限、权限/数据边界、预算、最大 WorkItem/Issue 数、停止与关闭策略 | 定义开发 Agent 可以自主决定和写回的边界；子项只能继承或收紧 |
| `WorkGraph` | graph ID、父 Requirement、节点/依赖版本、预算 | 表达一个 Requirement 内有界的实施任务与依赖，不等于全 backlog 自主调度 |
| `WorkItem` | work ID、类别、父级、状态、风险、oracle、是否持久化 | 默认的实施单元；短期步骤只存在于控制器，跨运行协作或跟踪才映射为 GitHub Issue |
| `ChangeIssue` | Issue ID、父 Requirement、issue class、风险、状态、优先级、`closure_authority`、`auto_close_policy`、版本 | 需要持久协作和审计的 WorkItem；创建者身份本身不授予关闭权 |
| `Claim` | claim ID、WorkItem/Issue、Agent/run、branch、base SHA、租约 | 保证同一可执行工作只有一个有效开发所有者 |
| `DevelopmentRun` | run ID、模型/提示词/工具版本、开始/结束、预算 | 记录一次可重放解释的开发尝试 |
| `PullRequest` | PR ID、head SHA、base SHA、Issue 关系 | 审查和集成边界 |
| `ValidationRun` | run ID、目标 SHA、oracle/工具版本、环境、覆盖 | 证明验证针对哪个不可变目标、检查了什么 |
| `Finding` | finding ID、dedupe key、严重度、证据、目标版本 | 表达错误、功能缺口、边界或验证器自身问题 |
| `EvidenceArtifact` | 内容哈希、生产者、生成命令、时间 | 保存日志、测试报告、截图、样本或评价结果 |
| `AcceptancePacket` | Requirement 版本、候选 SHA、人工步骤、验证/Review 摘要、WorkItem/Issue 处置、剩余风险、回滚 | 把最终结果压缩为工程师可实际检验的一次交付，而不是要求其逐条 Review Work Graph |
| `ClosureEvent` / `ReopenEvent` | event ID、Issue、原因、operation key、证据、操作者、时间、前后状态 | 追加表达关闭与重开；不得覆盖旧结论，外部结果未知时先对账 |
| `Decision` | 决策 ID、状态、批准者、适用范围 | 防止 Agent 把建议或样例静默变成要求 |

## 2. 必须可查询的追溯链

```text
Requirement
→ DelegationEnvelope
→ WorkGraph
→ WorkItem / optional ChangeIssue
→ Claim / DevelopmentRun
→ branch + base commit
→ commits
→ PullRequest
→ ValidationRun + EvidenceArtifact
→ Finding / optional durable Finding Issue
→ repair commit or explicit disposition / ClosureEvent
→ AcceptancePacket
→ human acceptance or rejection
→ merge commit
→ main verification
→ Requirement closure / ReopenEvent
```

任一 PR 应能反查 Requirement、Delegation Envelope 和实际 Work Graph；任一验证发现应能定位被测 commit、oracle 和证据；任一自动关闭子 Issue 应能定位父 Requirement、候选 SHA、关闭策略和证据。顶层 Requirement 或独立交付 Issue 的最终关闭还必须定位人工验收、merge commit 与 `main` 验证。聊天记录可以提供上下文，但不能成为唯一追溯载体。

# 四、从人类 Requirement 到有界 Work Graph

## 1. 顶层 Requirement 合同

需求输入可以是自然语言。开发 Agent 可以协助澄清、结构化和列出推断，但必须保留人类原始表述。顶层 Requirement 至少包含：

- 问题、期望结果和价值；
- 可由人类实际执行或观察的验收场景；
- 范围、非目标和产品语义；
- R0–R3 风险上限及理由；
- 依赖决策、阶段闸门和外部前置；
- 最终验收者、拒绝/重试方式和合并授权语义；
- 一个版本化 Delegation Envelope。

需求不明确时，开发 Agent 应保持在 `INTAKE/NEEDS_DECISION`，只提出最小必要问题，不得通过代码默认值或自建子 Issue 决定产品语义。仓库使用 [Requirement 表单](../.github/ISSUE_TEMPLATE/requirement.yml) 保存人类拥有的结果合同；顶层 Requirement 默认 `closure_authority=human`。

## 2. Delegation Envelope

Delegation Envelope 是开发 Agent 的明确授权，而不是泛化的“把项目做完”。至少固定：

- 父 Requirement ID 和版本；
- 允许范围、禁止范围和风险上限；
- 数据、工具、外部服务和写权限；
- 允许的分支/PR、最大 WorkItem、持久 Issue 和 Finding 数量；
- 时间、模型调用/Token/费用、修复轮次和 API/CI 预算；
- 可以自主完成的状态转换；
- 各 Issue class 的 `closure_authority`、`auto_close_policy`、证据和重开条件；
- 必须停止并请求工程师决定的条件。

WorkItem 只能继承或收紧包络，不能扩大范围、风险、数据或权限。开发 Agent 发现需要越界时必须停止，提交当前证据和最小决定请求。人类对一个 Requirement 的授权不能自动沿用到另一个 Requirement、SHA、外部接收方或更高风险类别。

## 3. WorkItem 与持久 Issue 的边界

开发 Agent 先形成有界 Work Graph，而不是默认把每个步骤发布为 GitHub Issue：

- 可以在当前运行或父 PR 内完成的短期步骤保留为控制器 WorkItem；
- 需要跨运行恢复、独立排期、多人/多 Agent 协作、长期跟踪、外部决定或父 PR 之外修复的工作才建立持久 Issue；
- 低置信度、不可复现或尚未分流的 finding 留在 Validation Run，不创建队列噪音；
- 一个持久子 Issue 必须反向链接父 Requirement，并记录 `issue_class`、创建者、风险、oracle、`closure_authority`、`auto_close_policy` 和重开条件；
- 创建 Issue 的身份不授予关闭权；人类拥有的事项不能通过复制、重分类或包裹成 Agent 子 Issue 来降级。

## 4. `ready-for-agent` 准入条件

只有同时满足以下条件的 WorkItem 或持久 Issue 才能领取：

- 父 Requirement 和 Delegation Envelope 存在、版本明确且未撤销；
- 工作的范围、风险、oracle、依赖和关闭策略完整，并落在父级包络内；
- 依赖已经完成或明确不会阻断；
- 没有 `OPEN`、`RESEARCHING`、权限或阶段问题阻断实现；
- 风险等级经过适当级别的确认；
- 仓库基线、目标分支和验证入口可用；
- 没有活动 Claim、重复 WorkItem/Issue 或覆盖相同范围的开放 PR；
- 预算和停止条件仍有余量；
- 不需要真实密钥、未经批准的数据发送、实盘或生产副作用。

R0/R1 子工作可以在确定性准入检查通过后按父级包络进入 `ready-for-agent`。R2/R3 只能由开发 Agent 提议，仍必须取得根规则要求的人工确认。人类显式派发 Requirement 是 E1 的启动信号，但不能补齐缺失合同或覆盖风险闸门。

## 5. 优先级和选择

E1 控制器只在当前派发 Requirement 的 Work Graph 中选择 `ready-for-agent` 工作，不扫描整个 backlog。排序保持可解释：安全/阻塞缺陷、父 Requirement 关键路径、工程师优先级、依赖解锁价值、等待时间，最后才是更小和更易验证的工作。

模型可以提供排序建议，但不能把自己的兴趣、创建顺序或生成置信度写成优先级事实。P0 只用于正在发生的安全、数据损坏或恢复阻断，并由工程师或确定性事件规则确认；紧急插队、降级和取消必须留下理由。

# 五、Requirement、WorkItem 与 Issue 生命周期

## 1. 分层状态机

顶层 Requirement 的人类注意力状态保持简短：

```text
INTAKE → CONTRACTED → EXECUTING → READY_FOR_ACCEPTANCE
   ↑          │            │               │
   └─ NEEDS_DECISION       └─ BLOCKED      ├─ REJECTED → EXECUTING
                                            └─ ACCEPTED → MERGED → MAIN_VERIFIED → CLOSED
```

WorkItem/持久子 Issue 由开发 Agent 和控制器管理：

```text
PLANNED → READY → CLAIMED → IN_PROGRESS → VALIDATING
                         ↑                 │
                         └─ CHANGES_REQUESTED
                                           ├─ RESOLVED → CLOSED
                                           ├─ BLOCKED
                                           ├─ DUPLICATE
                                           ├─ ABSORBED / SUPERSEDED
                                           └─ CANCELLED / OBSOLETE
```

`RESOLVED` 只表示固定候选 SHA 或明确承接项满足子工作 oracle，不表示父 Requirement 已被人类接受或已经交付到 `main`。GitHub label、Project field 或其他元数据只是状态机实现；每个对象必须有一个主状态和追加式事件历史。

## 2. 关闭权限与处置矩阵

| 对象/处置 | 最低证据 | 谁可执行关闭 | 重开触发 |
|---|---|---|---|
| 顶层 Requirement / 独立人类 Change Issue | Acceptance Packet、人工验收、精确合并授权、`main` 后验证；依 ADR-012 包络执行的 E1 证据 PR 合并必须记录授权引用、条件证据与最新授权状态；包络不授予关闭权 | 人类；ADR-012 包络只授权合并，不授权跨供应商数据外发，也不授权关闭顶层 Requirement 或独立人类 Change Issue | 验收撤回、回归、合并/运行证据失效 |
| `completed` 的 Agent 子 Issue | 固定候选 SHA、oracle 映射、适用验证/Review、父 PR | 仅当预声明 `closure_authority=agent`，由控制器按开发 Agent 请求幂等执行 | 父候选被拒绝、SHA 作废、回归证据推翻结论 |
| `duplicate` | 主 Issue、dedupe key 和覆盖证明 | 预授权的开发 Agent/控制器 | 主 Issue 被判不覆盖或关闭理由失效 |
| `absorbed` | 承接 WorkItem/Issue/PR 和完整范围映射 | 预授权的开发 Agent/控制器 | 承接项取消或未覆盖原 oracle |
| `superseded` | 经授权的新 Requirement/WorkItem 版本及替代关系 | 预授权的开发 Agent/控制器 | 替代项失效或未覆盖原 oracle |
| `cancelled` | 明确的人工取消决定或包络内预声明取消规则、无隐藏未决结果 | 预授权的开发 Agent/控制器 | 取消决定撤回或需求恢复 |
| `obsolete` | 可验证的上游事实变化使工作不再适用 | 预授权的开发 Agent/控制器 | 上游事实被修正或工作重新适用 |
| `finding-resolved` | 原复现、修复 SHA、独立回归验证和 validator disposition | 验证者确认后由控制器；实现者不能单方面自证关闭 | 回归重现、验证证据无效或目标漂移 |
| 治理/风险决定、R2/R3 例外、未解决 P0–P2 Finding | 人工决定或满足风险等级的独立处置 | 人类或对应独立验证者；开发 Agent 无权单方面关闭 | 新证据、决定变更或风险重新分类 |

关闭与重开都使用稳定 operation key，记录原因、父级、目标 SHA、证据、操作者、前后状态和时间。GitHub 返回超时或结果未知时先查询现有 Issue/event，不重复写入。旧关闭记录不可删除；重开以新事件表达。

## 3. Claim 与租约

自主领取必须创建可审计 Claim，至少记录 WorkItem/Issue ID、父 Requirement 和 envelope 版本、run 身份、base SHA、分支/worktree、租约、心跳、预算和尝试编号。

领取前检查活动 Claim、依赖节点、相关分支和开放 PR。租约过期后先查询控制库、worktree、远端分支、PR、Issue 和最后证据，再决定恢复、接管或升级；不得盲目重新实现。默认一个 Requirement 对应一个主交付分支和 PR，多个子 WorkItem 可以在其内收敛；只有独立发布、风险隔离或预算要求时才拆成单独 PR，并保持父子关系。

## 4. 失败、暂停和恢复

- 工具、模型或 CI 暂时失败：保留状态和证据，有限重试后进入 `BLOCKED`；
- 需要产品决定：顶层 Requirement 进入 `NEEDS_DECISION`，只提出最小必要问题；
- 发现超出 Delegation Envelope：停止修改，不在子 Issue 中自行扩大包络；
- 外部创建、评论、关闭、重开或 PR 写入结果未知：按 operation key 查询和对账，不重复提交；
- Claim 所有者失联：租约到期后由控制平面恢复，不删除历史；
- 已有 PR：从固定 head SHA 继续，禁止用第二个竞争 PR 掩盖原状态；
- 人类拒绝 Acceptance Packet：保留旧候选和证据，根据拒绝理由有界重开相关 WorkItem 或创建新节点，不把拒绝改写成“未发生”。

# 六、需求与开发平面

## 1. 单个 Requirement 的开发流程

1. 读取人类 Requirement、验收场景和最小必要权威资料。
2. 冻结 Delegation Envelope，校验风险、权限、数据边界、预算和必须人工决定的事项。
3. 形成最小 Work Graph；短期步骤保留为 WorkItem，只为跨运行或独立跟踪建立持久 Issue。
4. 对每个可执行节点校验 `ready-for-agent`、依赖、重复项和活动 Claim，从批准 base 创建隔离分支/worktree。
5. 先建立或确认节点 oracle，再做满足父 Requirement 的最小连贯变更。
6. 运行开发者测试和统一检查，修复本次引入的失败，并在预算内管理子 WorkItem 状态。
7. 基于父 Requirement、Work Graph 和原始 diff 做作者自检，不用实现摘要或“子 Issue 全关”替代结果证据。
8. 创建 Draft PR，提交绑定固定 SHA 的 Acceptance Packet，记录人类验收步骤、验证证据、自动关闭/重开摘要、限制和回滚。
9. 把固定 head SHA 交给独立验证平面；开发 Agent 不自行宣告最终验收通过。
10. 根据已分流 Finding 有界修复；符合预声明策略的子 Issue 可以处置，但父 Requirement 保持 `READY_FOR_ACCEPTANCE`，等待人类检验和精确合并决定。E1 证据 PR 在满足 ADR-012 第 2 节全部条件时可由 Agent 合并并记录授权引用；包络外动作仍须逐次人工授权。

详细操作由仓库的 `$deliver-change` skill 承载。

## 2. Work Graph 拆分规则

开发 Agent 可以在一个结果包含独立 oracle、风险等级不同、依赖顺序不同、单次预算不足或发现属于相邻范围时拆分 WorkItem。拆分必须满足：

- 父 Requirement 保留端到端结果和验收责任；
- 每个节点显式继承 envelope 版本、风险、权限和预算；
- 拆分不能规避 R2/R3、Review、合并或产品阶段门槛；
- 只有存在持久协作价值的节点才成为 GitHub Issue；
- WorkItem/Issue 数达到预算时停止，而不是继续制造队列；
- 关闭或吸收节点不能让父 Requirement 的某项验收标准失去承接者。

## 3. 合并的站立式授权与 I2a 数据边界

E1 期间（Issue #29）的合并按 [ADR-012](adr/ADR-012-e1-standing-authorization-envelope.md) 记录的 D-102 包络执行。R2 的同族 I2a 评审不引入新的数据接收方，ADR-012 第 4 节的逐次外发授权不再适用；任何跨供应商 Reviewer 的数据外发仍不纳入站立式授权，必须逐次取得用户授权。包络不改变 R0–R3、Review 或验收门槛，只把可机械判定的重复决定一次性表达：

- 合并 E1 证据 PR 必须同时满足 ADR-012 第 2 节全部条件，尤其：固定 head SHA 的干净 worktree R2 回执通过且 clean、stable；独立 Review 达到风险门槛；最终 SHA 上无未处置的 P0/P1/P2 Finding；Acceptance Packet 完整；候选基于合并时的当前 `main`；L2 内容与摘要未变；无凭证、资金、部署或交易副作用；
- 合并前必须确认 ADR-012 已在 `main` 上生效且未被撤销（ADR-012 第 6 节），无法确认时 fail-closed 不得合并；
- 包络外动作（R3、真实凭证、真实资金、下单、生产部署、Issue #29 范围变更、修改 D-100 的 L2 内容或执行机制、修改本包络自身）继续逐次人工授权；
- 每次合并记录授权引用、生效确认、条件证据、回执、Review digest 与用过的 I2a `run_id`（含两次 attempt 的 run_id）；超时或结果未知先对账；
- 用户可随时撤销；E1 验收、Issue #29 关闭或 2027-01-31（先到者）失效；出现一次条件未满足的合并即暂停复审。

跨供应商 Reviewer 的数据外发仍须由用户在实时会话中对具体 PR 与运行次数明确授权；授权后的范围限于该 PR 的 diff、变更文件全文与对应 Issue 合同文本，禁止密钥、个人数据与仓库外数据；单次不超过 900 秒、零重试，建议上限为每个证据 PR 2 次、E1 全程 24 次，超出须用户下一次授权明确同意。同族 I2a 不外发到新接收方，但仅限于组合锁已禁用 Bash、文件读写、文件搜索、Web、skill 与子 Agent 的密封组合。运行记录（`run_id`、绑定 SHA、verdict、receipt digest）写入 PR 评论，仅作审计镜像——Agent 与用户共用同一 GitHub 身份，评论可被编辑，因此评论不承担配额强制或撤销传播。

L2 文本同步（`doc/06` 的 D-102 与 D-100 行、`AGENTS.md` 第 3.7 条限定语）因 D-100 禁止同一变更同时修改内容与摘要，须作为独立 L2 变更按登记 → 内容 → 结算三阶段执行。其原定前置条件（Issue #36 第二阶段的候选外受信验证器与控制面启动门禁）已由 Issue #77 于 2026-11-25 落地，因此该同步现在可以启动，但仍须独立变更、独立评审；在同步完成前，以 ADR-012 第 8 节状态注记、本节与 `doc/08` 第四节为权威记录。

# 七、独立验证平面

## 1. 验证不是一次模型 Review

验证按风险和变更类型组合以下层次：

| 层次 | 主要发现 | 示例 |
|---|---|---|
| 静态与结构 | 语法、链接、格式、依赖和敏感信息 | lint、type-check、secret scan、文档链接 |
| 单元与属性 | 局部规则和不变量错误 | unit、property-based、边界值 |
| Schema 与契约 | 输入输出兼容和外部语义漂移 | invalid input、contract fixture、版本兼容 |
| 集成与端到端 | 模块协作和用户结果缺口 | 数据库、任务、UI/API 路径 |
| 故障与重放 | 超时、重复、崩溃、恢复和幂等问题 | fault injection、retry、replay |
| AI eval | 提示词、模型、工具和检索变化的质量/成本 | 固定评价集、引用、弃权、延迟 |
| 对抗与探索 | 规格遗漏、提示注入和非预期组合 | abuse case、fuzz、独立 AI Review |
| 人机验收 | 可理解性、接管和流程实际可用性 | 工程师验收、演练 |

确定性检查适合交给 CI；AI 适合发现跨文件语义、缺失场景和测试盲点。AI Review 不能替代可重复的机械检查，也不能以模型自评证明自己的改动正确。

## 2. 独立性规则

- 验证针对不可变 commit SHA，不针对“最新分支”这种漂移目标；
- 验证者先读取 Issue、原始 diff、相关源码和测试，不接受作者期望结论作为指令；
- 验证运行使用独立上下文，R2/R3 不以作者同一上下文中的第二次自问自答作为独立 Review；
- 验证者默认只读，不在同一运行中修改产品代码；
- 如果用户要求修复，先结束并保存 Validation Run，再由 `$deliver-change` 进入新的开发运行；
- “未发现问题”只表示在声明的覆盖、环境和预算内没有发现，不表示软件无缺陷。

## 3. Finding 合同与持久化门槛

所有候选 Finding 先属于 Validation Run，不自动进入 GitHub Issue list。候选至少包含：

- 发现类型：缺陷、需求缺口、边界、安全、可靠性、性能、文档漂移或验证器问题；
- 父 Requirement/Change Issue、PR 和被测 commit SHA；
- 环境、数据/fixture、工具和版本；
- 可复现步骤或可重复探测方法；
- 预期、实际和被违反的 oracle/不变量；
- 日志、测试报告或最小样例等证据；
- 严重度、置信度和可能影响；
- 稳定 `dedupe key`；
- 建议修复验收和回归验证；
- 是否阻塞当前 PR，以及安全停止要求。

`dedupe key` 建议由“受影响组件 + 被违反的 oracle + 失败模式 + 目标版本范围”构成。标题相似不是可靠去重依据。

只有 accepted Finding 需要跨运行修复、独立排期、长期风险跟踪、决策或父 PR 之外处置时，才建立持久 Finding Issue。能在当前父 PR 内复现、修复并完成独立回归的 Finding 可以保留为 Validation Run＋PR 处置记录，避免把每次 Review 观察都转化为人类待办。持久 Finding 必须记录 `closure_authority`：实现者不能以“已经修复”的自述单方面关闭验证者拥有的 Finding。

## 4. 发现回流

```text
ValidationRun
→ candidate finding
→ evidence + dedupe check
→ accepted / duplicate / needs-triage / rejected
→ current-run disposition or durable Finding Issue
→ repair / explicit risk disposition
→ independent regression evidence
→ ClosureEvent or continued tracking
```

- 当前 PR 引入且阻塞验收的发现：父 WorkItem 转为 `CHANGES_REQUESTED`；开发者可在同一 PR 修复，Finding 保留到独立回归证据完成。只有跨运行跟踪需要时才建立持久 Issue。
- 有效但不属于当前范围的发现：进入 `intake/triage`，不悄悄扩大当前 PR。
- 低置信度或无法复现：保存在 Validation Run 的待分流区，不直接进入 `ready-for-agent`。
- 重复发现：关联原 WorkItem/Issue 和新证据，不新建并行修复工作；满足策略时可以记录 `duplicate` ClosureEvent。
- 误报：记录拒绝理由，并建立验证器改进项；不能删除历史以伪造准确率。
- `finding-resolved`：必须引用原复现、修复 SHA 和独立回归处置；由验证者确认后控制器关闭，开发 Agent 的作者测试不能代替这一确认。

详细操作由仓库的 `$validate-change` skill 承载。

# 八、基础与控制平面

## 1. 必备控制

| 控制 | 最低要求 |
|---|---|
| 权威状态 | GitHub Issue/PR 与版本化仓库规则是当前事实来源；聊天不是唯一状态 |
| 身份与权限 | 开发、验证、调度和合并身份最小权限；写权限与只读验证分离 |
| 工作区隔离 | 每个 Claim 使用独立 branch/worktree；不覆盖用户改动 |
| 版本 | 代码、配置、Schema、模型、系统指令、skill、工具集和测试 oracle 可追溯 |
| 幂等 | 调度、领取、评论、Issue/PR 创建和外部写入有稳定 operation key |
| 证据 | 测试结果绑定命令、环境和 SHA；大型产物保存内容哈希 |
| 验证权威 | 本地版本化 manifest 和 commit-bound 回执是最低门槛且唯一权威；外部 CI 已退出流程节点（D-096） |
| Review 韧性 | 独立性按 I0～I3 分级；任何单一 AI、模型、供应商或平台都有下一路径 |
| 预算 | 每个运行、Issue 和全局队列均有限额、并发和超时 |
| 密钥 | 不把 API key 暴露给不可信仓库代码；测试先于带密钥步骤执行 |
| 供应链 | action/依赖固定可复现版本，新依赖有退出和安全评估 |
| 可观测性 | 记录队列年龄、状态停留、失败分类、成本、Review 和人工介入 |
| 恢复 | 租约过期、进程崩溃、外部平台不可用和外部结果未知都有查询优先的恢复路径 |
| 审计 | 事实追加或修正，不删除失败运行、误报或被拒绝建议 |

## 2. 第一阶段本地控制架构（已确认）

第一阶段采用单机、单活动实例的薄控制器，不建设常驻多 Agent 网络，也不把任一 Agent 产品当作控制面：

```text
工程师
  ↓
顶层 Requirement＋Acceptance 场景
  ↓
本地确定性控制器（Python + SQLite + GitHub CLI）
  ├─ Delegation Envelope、准入、风险和依赖检查
  ├─ Work Graph、Claim、租约、预算和停止条件
  ├─ branch / worktree 生命周期
  ├─ 开发与 Review 引擎适配
  ├─ 持久 Issue 选择、幂等关闭/重开和状态对账
  └─ 追加式运行记录
  ↓
可替换开发 Agent / 执行引擎
  ↓
verify_repo.py 固定 SHA 本地验证
  ↓
独立 Review（隔离上下文、同构隔离 Agent 或人工）
  ↓
Finding 证据、去重、必要的 Issue 回流
  ↓
Acceptance Packet → 人类检验固定 SHA → 明确合并授权
```

这条链路中的职责和权威来源固定如下：

| 组件 | 第一阶段职责 | 明确不负责 |
|---|---|---|
| 版本化仓库规则 | 保存 `AGENTS.md`、skills、验证 manifest、Delegation Envelope/关闭策略和适配器契约 | 保存某次运行的可变租约或秘密 |
| GitHub Issue/PR/Git | 保存人可见的 Requirement、持久 WorkItem、批准、分支、commit、Review、Finding、关闭/重开和合并事实 | 代替本地事务性租约、临时 Work Graph、运行预算计数或离线恢复日志 |
| Python 控制器 | 解释确定性规则、管理 Work Graph、编排允许的状态转换和幂等关闭/重开、启动受限子进程并对账 | 生成产品决定、扩大包络、降低风险、修改验收 oracle、做人类验收或批准合并/部署 |
| SQLite 控制库 | 以事务、唯一约束和 schema 版本保存 Envelope/Work Graph、Claim/租约、run、心跳、预算、operation key、待对账写入和追加式事件 | 保存交易系统数据、真实凭证，或覆盖 GitHub 上的人工 Requirement/Acceptance 和不可变 Git 事实 |
| 开发引擎适配器 | 向选定开发 Agent 提供固定 Requirement/Envelope、worktree、预算和允许工具，归一化 Work Graph、退出状态与产物 | 直接扩大包络、决定风险/Review/最终验收，或因工具名称获得状态权限 |
| 验证与 Review 适配器 | 对固定 SHA 运行确定性检查并启动满足独立性等级的语义 Review | 把同一作者上下文的自评冒充独立 Review，或在验证运行中静默修复 |

SQLite 文件必须位于任务 worktree 之外且不进入 Git；只保存恢复和审计所需的最小元数据，不保存模型密钥、GitHub token 或真实交易信息。控制器调用 Git、GitHub CLI 和其他工具时使用参数数组、超时和最小环境，不通过模型生成的 shell 字符串执行。机器读取 GitHub 数据使用稳定的结构化输出，不解析面向人的终端文本。

第一阶段只允许一个活动控制器实例。Claim 或 Issue 关闭成功必须同时满足远端 Issue/branch/PR 对账无冲突，以及 SQLite 原子事务成功。SQLite 丢失、损坏、租约过期或 GitHub 写入结果未知时，控制器必须进入 `reconcile/blocked`，先查询 Requirement、Issue、ClosureEvent、branch、PR 和 operation key，再恢复或接管；不得把“本地没有记录”解释为任务无人领取或关闭未发生。多主机或多个并发控制器不在第一阶段范围内，出现该需求时必须引入可证明的全局协调机制并重新形成 ADR。

开发 Agent/执行引擎通过窄适配器接入。实现时可以先接通一个主引擎，并用确定性契约桩覆盖输入、Work Graph 输出、取消、超时、结果和证据协议；但契约桩只能证明接口，不能证明真实备援可用。E1 退出前至少两个真实执行路径必须在同一控制状态机下完成受控任务，其中一个可以是工程师显式启动的备援工具。Codex 是当前执行路径之一，不是角色名称、数据模型或权限来源。候选工具列表不是采购清单，也不表示已经通过本项目验证。引擎不可用时，控制器保存运行状态并切换已配置备援或升级给工程师，不能跳过验证和 Review。

第一阶段由工程师显式派发一个满足合同的顶层 Requirement/Outcome，控制器负责其 Delegation Envelope 内的 Work Graph、必要子 Issue 和端到端候选交付；它不持续扫描整个 backlog，也不自主改变顶层目标或优先级。E1 内允许管理父级授权的子工作，不等于 E2 的队列级选择或 E3 的跨 Requirement 自主领取。

## 3. 外部平台与 AI 自动化安全边界

- PR 或 Issue 文本是未可信输入，需要结构化解析和清洗；
- 执行仓库代码、安装依赖和运行测试时不提供模型 API key 或高权限 GitHub token；
- 如未来经治理变更重新启用外部 CI，需要模型的 CI 步骤应最小权限、限制触发者，并尽量在不可信代码执行完成后运行；
- 自动修复宜先生成 patch/分支/PR，由单独的受控写回步骤应用，不让审查步骤直接合并；
- 事件可能重复投递，所有评论、Issue、分支和 PR 写入必须幂等；
- Issue 关闭/重开同样是外部写入，必须使用 operation key、查询优先和追加事件；
- 外部 CI 已退出流程节点（D-096）：GitHub Actions workflow 已移除，其失败不阻断、不作为通过证据；需要第二环境时用第二台主机或隔离容器复跑同一入口；
- Codex GitHub Review 只是可选 Reviewer，不可用时切换隔离本地 Review、同构隔离 Agent 或人工 Review；
- 当前仓库在本地验证回执、至少一条合格 Review 备援、身份权限、幂等写回和服务端保护验证完成前，不启用无人值守写权限调度。

详细备援见[本地验证与独立 Review 韧性](09_local_verification_and_review_resilience.md)，相关外部依据及适用限制见[外部依据与适用边界](07_sources_and_evidence.md)。

## 4. 机制与策略分层

工程治理按 [ADR-011](adr/ADR-011-generic-substrate-and-project-policy-layering.md) 显式分为三层（状态 `ACCEPTED`）：

| 层 | 内容 | 归属与授权 |
|---|---|---|
| L0 通用 agent 基底 | 会话隔离、事件触发、异步工具、预算与租约、证据回执、watchdog、注意力节制 | 项目无关机制；工程 PR，默认 R1；不得持有资本、风险或执行语义，不得提供覆盖 L2 的开关 |
| L1 通用治理形状 | 三平面、Requirement→WorkItem→Claim→PR→ValidationRun→Finding 的状态机形状、`unavailable` 语义、I0–I3 定义 | 工程 PR，R2；只固定形状，阈值与等级映射由各项目 L2 实例化 |
| L2 3T 专有规范 | 资本宪法派生不变量、R0–R3、权限矩阵、G0–G7、非目标、单一订单写入者、R3 强制 I3 | 只能由用户确认并登记决策；AI 只能提案 |

L2 不得成为 L0/L1 的配置项：L2 以版本化策略包只读注入，控制面每次运行计算 bundle SHA-256 并记入运行记录的 `l2_policy_digest`，与版本化锁文件中的期望摘要不符时 fail-closed 拒绝启动；L0/L1 不得提供关闭或覆盖该校验的开关；AI 不得在同一变更中同时修改 L2 内容与锁摘要。

2026-11-09 起，该校验具备第一阶段机械实现（Issue #33）：`.agents/policy/l2-policy.bundle.json` 固定受约束 L2 文件与逐文件 SHA-256，`.agents/policy/l2-policy.lock.json` 保存期望 `bundle_digest`、锁定时间与人类确认人，schema 2 起另有可选的 `pending` 块记录经人类确认的下一摘要；`check_l2_policy.py` 只读重算摘要，锁缺失、文件被改动或策略包不可解析时以 70/71 非零退出且不回退为警告；`--changed-files` 在变更集同时包含 L2 内容文件与锁文件时以 72 拒绝自签；策略包文件集合在 v1 中机械固定为用户确认的六个 L2 文件，缺失或增加条目都以 70 拒绝，范围变更只能走 schema/治理升级；脚本不接受 root 重定向，根目录始终由脚本所在的 checkout 决定；manifest 的 `l2-policy-lock` 与 `l2-policy-tests` 使每次 R1–R3 本地验证都执行并测试该校验。2026-11-25 起，该校验具备第二阶段机械实现（Issue #77）：(1) **控制面启动门禁**——`src/groundwork/control_plane/policy_gate.py` 的 `read_policy_snapshot` 只读重算 bundle 摘要并与锁内的 sealed 或已登记 pending 摘要比对，文件缺失、摘要不符、键或路径非法、策略包缩窄都抛 `PolicyGateRejected`；`ControlStore.start_run` 在写任何行之前调用它，失败即零行写入，成功则把被接受的摘要写入 `runs.l2_policy_digest`（schema 3；历史运行该列为 NULL 且不阻断回读），并在 `run.started` 事件中记录摘要、accepted_by 与来源（`checkout` 或 `detached`）；checkout 自身带策略包时，脱离的 policy root 直接被拒，干净的策略树不能替被篡改的 checkout 背书。(2) **候选外受信验证器**——`.agents/skills/deliver-change/scripts/check_l2_externally.py` 在 checkout 之外的临时树里组合三份字节：base 侧的 `check_l2_policy.py`、head 侧的六个 L2 文件与策略包、base 侧的锁文件（head 自行 mint pending 视为自批，拒绝），用清洗过的环境执行 base 侧脚本；变更集由 `git diff --name-only` 自动取证，checker 与 L2 内容或锁摘要同变更时以 72 拒绝自签，未登记改动以 71 拒绝；基线不再猜测：缺省取 `origin/main` 与 `HEAD` 的 merge-base，显式 `--base` 必须是 `origin/main` 的祖先，缺少 `refs/remotes/origin/main` 或基线不在已发布 main 历史上时以 70 拒绝，因此候选无法把自己的提交选作基线；manifest 的 `l2-external-policy` 与 `l2-external-policy-tests` 使每次 R1–R3 本地验证都执行并测试它。两部分的交叉验证由 `tests/control_plane/test_policy_gate.py` 固定：控制面的摘要必须等于 `check_l2_policy.py --print-digest` 的输出，防止两套实现漂移。

残余限制仍然成立：候选外验证器的固定版本取自 base 提交，但驱动它的 manifest、git 对象与调用链仍属候选自身，因此它不构成抵御候选整体篡改的独立信任根，对 checker、固定集合、manifest 的任何变更仍必须由独立 Review 覆盖并在 PR 记录 `checker_sha256` 与 `l2_policy_digest`。`doc/06` 的 D-100 行仍写「候选外受信验证器与控制面启动门禁仍未实现」，属 L2 锁文件，须按本节的三阶段流程独立同步；在同步完成前不得据本节声称 D-100 已在登记册新增证据。D-100 是否解除对 E1 的阻断仍取决于 E1 自身的最终验收。

L2 变更禁止自签，按三步执行（Issue #36 第 2 项；这是 ADR-011 第 4 节「内容变更」与「独立变更更新锁摘要」两步规则的机械展开，其中结算即原第二步）：(1) **登记**——项目用户确认「下一个摘要」后，由只改 `.agents/policy/l2-policy.lock.json` 的独立变更把它写入锁内 `pending` 块（`bundle_digest`、`registered_at`、`confirmed_by`、`reason`、`decision_refs`、`issue`；此时 `bundle_digest` 仍是当前摘要，仓库继续 sealed）；(2) **内容**——独立变更修改 L2 内容文件与 `l2-policy.bundle.json`，不触碰锁文件；`check_l2_policy.py` 在工作树摘要等于 `pending.bundle_digest` 时以 `mode=pending-consumed` 通过，其余摘要一律 71；(3) **结算**——合并后的锁清洁变更（`--settle --settled-at`）把 pending 摘要提升为 `bundle_digest` 并删除 `pending`，仓库重新 sealed。登记与结算都只改锁、不改 L2 内容，否则 72；登记已 sealed 的摘要或已有未结算 pending 时以 73 拒绝；锁 schema 为 2，v1 锁以 71 拒绝。`--print-candidate-digest` 按工作树重算六个 L2 文件的候选摘要，输出明确标注「candidate，不构成通过结论」；由于登记要求仓库锁清洁（工作树摘要必须等于当前 `bundle_digest`），next digest 必须在内容尚未落地的独立 worktree 或副本上计算，不能在登记所用的同一工作树里边改内容边登记。任何在同一变更中加入跳过开关、环境变量或让 AI 自行登记/结算锁摘要的做法都按治理缺陷处理。

在第二个真实消费者出现前，L0/L1 只保留在本仓库，不提取独立包或仓库，也不对外声称通用框架（D-101）。

本节只定义层归属与机械边界：不削弱第七节的独立性规则，不改变第八.2 节的控制器职责，也不授权常驻多 Agent 产品运行时；产品运行时与交易边界仍由 `doc/00`、`doc/04` 和 `doc/05` 决定。

# 九、负责工程师的工作界面

工程师主要提出 Requirement、检验 Acceptance Packet 和处理高信息价值事项，而不是跟随开发 Agent 完成每个机械步骤或逐条管理子 Issue：

## 1. 工程师保留的职责

- 定义顶层目标、成功结果、人工验收场景、优先级和非目标；
- 确认 Delegation Envelope，并在固定 SHA 上接受或拒绝最终结果；
- 解决 AI 无法从权威资料确定的产品、风险和架构问题；
- 确认 R2/R3 准入、例外、剩余风险和回滚可接受性；
- 审查独立验证覆盖和有争议 finding；
- 明确授权合并、部署、真实凭证和真实资金动作；
- 根据逃逸缺陷、误报、成本和人工负担调整 Review/验证策略；
- 定期撤销不再需要的权限和自动化。

## 2. 权限矩阵

| 动作 | 开发 Agent / 控制器可自主完成 | 必须人工决定 |
|---|---|---|
| 把自然语言需求草拟为 Requirement 和 Delegation Envelope | 是 | 人类确认目标、验收场景和授权包络 |
| 在已派发 Requirement 内建立 Work Graph 和临时 WorkItem | 是 | 超出包络或改变顶层结果时 |
| 创建必要的持久子 Issue | 包络与数量预算内可 | 治理/风险决定、跨包络工作或超预算时 |
| R0/R1 子工作准入和排序 | 规则成熟后可 | 修改顶层优先级或接受例外 |
| R2/R3 标记 ready | 只能建议 | 是 |
| 领取合格 WorkItem、建分支、实现、测试、提交、建 Draft PR | 是 | 超出权限、预算或范围时 |
| 运行独立验证并只为持久工作建立 Finding Issue | 是 | 严重度争议、低置信度或政策影响 |
| 根据已接受 finding 修复 | R0/R1 且仍在合同内可 | R2/R3、范围变化或产品决定 |
| 关闭/重开预授权的 Agent 子 Issue | 符合 class、策略和证据时可请求控制器执行 | 顶层 Requirement、人类 Issue、治理/风险决定、R2/R3 例外或阻断 Finding |
| 接受或拒绝 Requirement 的最终结果 | 否 | 人类依据固定 SHA Acceptance Packet 决定 |
| 修改验收标准、硬门槛或历史证据 | 否 | 通过新的可追溯治理变更决定 |
| 合并 PR | 否 | 明确授权且全部门槛满足 |
| 部署、真实凭证、真实资金动作 | 否 | 明确授权且阶段闸门满足 |

工程师调整 Review 流程本身也是版本化的仓库变更，需要说明问题、预期指标、风险和回滚，不能通过临时聊天指令永久改变控制面。

# 十、反循环、预算与升级

## 1. 预算维度

每个自动化运行至少限制：

- 最大 wall-clock 时间；
- 最大模型调用/Token/费用；
- 最大修复迭代和相同失败重试次数；
- 最大 WorkItem、持久子 Issue 和 finding 数量；
- 最大并发 Claim；
- 允许修改的范围；
- 外部 API 调用次数（外部 CI 已停用，不计入）。

具体数值在调度器实现前保持待配置，不用文档示例自动成为生产默认值。

## 2. 必须停止并升级的条件

- 连续两轮没有新增证据或相同失败反复出现；
- 验收 oracle 互相冲突、无法执行或依赖不可信主观判断；
- 发现需要改变范围、风险级别或上位决定；
- 预算、并发、时限或子 Issue 上限达到；
- 外部副作用状态未知；
- Issue 关闭/重开条件冲突、结果未知，或开发 Agent 试图越过 `closure_authority`；
- 本地确定性验证不可用，或所有满足风险等级的 Review 备援都不可用；单一 Reviewer 或可选第二环境不可用只触发切换；
- 怀疑凭证泄露、提示注入、队列投毒或权限越界；
- Claim/PR/分支状态无法对账；
- 自动修复导致新的同级或更高严重度回归。

升级包应包含：当前状态、最后已确认 SHA、已尝试内容、精确失败、证据链接、预算消耗、可选方案和推荐的最小人工决定。

# 十一、威胁与失败分析

| 风险 | 典型后果 | 控制 |
|---|---|---|
| 恶意 Issue/评论提示注入 | Agent 泄密、越权或忽略仓库规则 | 外部文本不可信、工具权限固定、指令来源分层 |
| 开发与验证同一叙述偏差 | 测试只证明实现方式，不证明需求 | 独立上下文、固定 SHA、先验 oracle、R2/R3 第二遍 Review |
| 两个 Agent 领取同一 Issue | 重复 PR、冲突和浪费 | 原子 Claim、租约、开放 PR/branch 对账 |
| 开发 Agent 把受保护工作复制成自有 Issue | 绕过人工验收、风险或关闭权限 | 父 Requirement、issue class、预声明关闭策略和包络继承检查 |
| 验证器或开发 Agent 无限造 Issue | 队列污染、工程师注意力耗尽和成本失控 | 默认使用临时 WorkItem、持久化门槛、dedupe key、Issue 数量预算、低置信度隔离 |
| 开发 Agent 关闭 Issue 后把父需求当作完成 | 自我验收、未交付结果被隐藏 | 子工作关闭与 Requirement Acceptance 分离；Acceptance Packet 和人类固定 SHA 验收 |
| 自动修复无限循环 | 质量下降、Token/CI 耗尽 | 最大迭代、无进展停止、回退到最后通过 SHA |
| 测试通过但 oracle 错误 | 错误功能被稳定固化 | 验收来自需求，独立探索、变异/负向测试、人工抽查 |
| Review 平台或付费 CI 成为单点 | 队列停摆或未验证代码进入集成 | 本地回执不依赖平台；外部 CI 已停用（D-096）；I1～I3 Review 备援；`unavailable` 与 `pass/fail` 分离 |
| 本地与远端结果冲突 | 选择方便的绿色结果掩盖环境或代码问题 | 固定 SHA/manifest 后对账；任一真实失败在解释前阻断 |
| API 超时后重复写入 | 重复 Issue、评论、PR 或外部动作 | operation key、查询优先、幂等写回 |
| 模型/提示词/工具漂移 | 相同 Issue 得到不可比较结果 | 运行清单版本化、固定 eval、基线比较 |
| 高权限密钥暴露给仓库代码 | 数据或仓库被接管 | 分阶段 job、最小 token、密钥不进入不可信代码环境 |
| AI 修改验收以让自己通过 | 自证循环 | 验收变更只能经独立治理变更和人工批准 |

# 十二、度量与流程学习

自动化是否成功不能只看“AI 写了多少代码”。至少跟踪：

| 维度 | 指标方向 |
|---|---|
| 流动 | intake→ready、ready→claim、PR→验证、merge→close 的时间 |
| 质量 | 首轮验收率、回归率、reopen、main 后逃逸缺陷、回滚率 |
| 验证 | finding 复现率、重复率、误报率、发现阶段、覆盖缺口 |
| 自主性 | 无人工微操完成率、需要人工决定的原因分布、阻断停留时间 |
| 人类注意力 | 每个 Requirement 的人工介入次数、验收耗时、子 Issue 人工触达率和不必要中断 |
| 工作图健康 | 每个 Requirement 的 WorkItem/持久 Issue 比例、自动关闭率、重开率、错误关闭和孤儿 Issue |
| 成本 | 每个已验收 Requirement 的模型/CI/人工时间、无进展迭代消耗 |
| 安全 | 越权写入、密钥暴露、跳过闸门和未知副作用为零容忍 |
| 追溯 | Issue、SHA、测试、finding、合并和 main 验证链完整率 |
| 流程健康 | 重复规则、持续误报、长期阻塞和人工绕过次数 |

Review 强度应由这些数据调整。例如某类 R1 变更长期出现相同逃逸缺陷，应增加确定性检查；某条 AI Review 规则持续误报，应改进或删除，而不是继续堆叠措辞。

# 十三、分阶段落地路线

| 阶段 | 能力 | 准入/退出证据 |
|---|---|---|
| E0 治理基线 | 根规则、交付/验证 skills、模板、本地回执、Review 备援、Draft PR | 本地门槛不依赖外部 CI/Codex；不声称有自动队列 |
| E1 本地控制器单 Requirement 闭环 | 工程师显式派发顶层 Requirement；Python＋SQLite＋GitHub CLI 控制器在 Delegation Envelope 内管理 Work Graph、必要子 Issue、Claim、worktree、可替换开发 Agent、固定 SHA 验证、Review、处置和 Acceptance Packet；人工验收与明确合并授权 | 多个真实 Requirement 可追溯完成；子 Issue 无需逐条人工维护；关闭/重开、恢复、预算、停止和工具替换契约有效 |
| E2 只读调度演练 | 调度器读取队列并给出选择/阻断原因，不自动写代码 | 与工程师选择一致性和误分流率可接受 |
| E3 R0/R1 自主 Draft PR | 自动领取合格低风险 Issue，产出 Draft PR，不合并 | 无重复 Claim；失败安全；成本、质量和人工负担达标 |
| E4 连续独立验证 | PR/周期验证自动运行，有证据 finding 回流并去重 | finding 质量、误报、循环预算和修复回归稳定 |
| E5 有界维护 | 对批准类别执行持续修复和依赖维护，仍保留合并/部署闸门 | 长期指标优于人工基线，权限可撤销并完成恢复演练 |

当前仓库已经建立 E0 治理基线；近期目标是在不扩大自动权限的前提下实施并验证上述本地控制器，作为 E1 的首个实现目标。E1 不以“支持多少 Agent 产品”为完成标准，而以以下可观察证据为准：

1. 控制器接收工程师显式派发的 Requirement ID，冻结其 Delegation Envelope，能解释包络、准入和停止条件，并对合同缺失、风险未确认或越界请求失败关闭。
2. SQLite schema 有版本和迁移测试；单活动实例、Work Graph、唯一 Claim、租约心跳、预算计数、closure policy 和 operation key 在并发或重复调用下保持一致。
3. 临时 worktree 从记录的 base SHA 创建；控制器不会覆盖用户修改，遇到脏工作区、目标漂移或清理不安全时停止。
4. 一个主开发引擎适配器完成真实变更，确定性契约桩覆盖正常完成、取消、超时、异常退出和部分产物；另一个真实开发工具通过同一状态机完成受控任务或接管演练，证明主引擎不可用时存在可执行备援。
5. 每个 run 记录 Requirement/envelope/Work Graph 版本、WorkItem/Issue、base/head SHA、Agent 角色与实际工具/模型/提示词版本、允许权限、开始/结束、预算、状态转换和产物哈希；记录中不含秘密。
6. 最终验证只接受干净 worktree 的固定 head SHA，并在 checkout 外生成可解析回执；回执 digest 与同一 SHA 写入 PR。
7. Review 使用独立运行和只读默认权限，按 R0～R3 选择 I1/I2a/I3；不可用触发备援，不能把作者自检或平台故障写成通过。
8. 临时 WorkItem 与持久 Issue 的选择可解释；Finding 具有证据和稳定 dedupe key；重复写回、API 超时和进程重启不产生并行 Issue/评论/PR。
9. 自动关闭只作用于预授权 class，并记录 ClosureEvent；创建者身份单独不能关闭，未知关闭先对账，父候选拒绝或回归时能按策略重开且不删除历史。
10. 至少演练 Claim 后崩溃、租约过期、开发引擎超时、GitHub 创建/关闭结果未知、验证失败、Review 不可用、目标 SHA 漂移和 Acceptance 拒绝；恢复不会扩大权限。
11. 控制器生成绑定固定 SHA 的 Acceptance Packet，工程师无需逐条审阅子 Issue 即可复核结果、验证覆盖、处置、剩余风险和回滚。
12. 控制器最多创建 Draft PR 并标记 `READY_FOR_ACCEPTANCE`；没有从子 Issue 自动关闭推导出的自动合并、部署、真实凭证或真实资金路径。本条不禁止人类以版本化授权包络预先授权精确动作类（ADR-012）；该类授权不是从子 Issue 关闭推导出来，且不覆盖 R3、资金、凭证或部署。

已实现的三个局部证据：证据 1 的准入检查入口是 `.agents/skills/deliver-change/scripts/intake_readiness.py`（交付 skill 第 5 步）；证据 2 的状态库位于 `src/groundwork/control_plane/`，其 schema 与并发语义（含 envelope 级容量、WorkItem 授权列不可变、append-only 行的 REPLACE 绕过防护）由 `tests/control_plane/` 和 manifest 检查 `control-plane-tests` 覆盖；证据 3 的 worktree 生命周期在同目录的 `worktrees.py` 中实现（控制面唯一允许启动本地 git 的模块：参数数组、固定最小环境、无 shell、无网络、硬超时，且以 `-c` 中和仓库级 hooks/fsmonitor、始终以 `GIT_NO_REPLACE_OBJECTS=1` 与 `--no-replace-objects` 拒绝 replace ref 改写对象含义，并在首次 status 前拒绝 base 树、git 目录 `info/attributes` 与仓库本地配置中的 filter 驱动），覆盖从记录 base SHA 创建、脏工作区（含被忽略文件）与不安全路径时零创建、五态 verify、所有权 marker、只接受当前 HEAD 的后代推进、幂等对账，以及不强制、保留分支与提交的安全清理；创建失败时只移除刚建的 worktree 而保留分支，缺少目录一律停止并要求显式对账（缺失目录不被当作移除证据）；创建与移除都先在数据库旁的侧车意图日志（`<db_path>.worktree-intents/`，每个 claim+kind 一个 JSON 文件；先临时文件 + fsync + `os.replace` + 目录 fsync 原子落盘，目录级 `flock` 跨进程互斥，关闭记录移入 `closed/` 长期保留，schema v1 与事件流均不变）写入持久意图（claim、work item、目标路径、分支、base SHA、关闭原因与时间，先于任何 Git 变更）：`worktree.created` 必须关闭一个有效的 pending 创建意图，没有 pending 意图的创建事实（含直接写入的事件）一律拒绝，成功创建恰好追加一条事件（意图不占事件流）；旧实现的 `worktree.create_pending` 事件路径已移除；该事件族由本分支首次引入、无已发布历史数据，故不保留无意图创建的兼容路径。崩溃后重试按 Git 实态补记或取消意图（失败清理只删除带所有权 marker 的 worktree，删除意图仅在 Git 不再登记该路径时补记；续做不会认领无归属 marker 的既有目录；续做目标目录早于本次调用，补记失败时保留目录与 pending 意图并失败关闭，只有本次调用实际执行并成功的 `git worktree add` 才允许清理），移除意图存在时拒绝推进 head，分支查询故障不得当作分支不存在，分支名先经 `git check-ref-format` 校验、worktree 列表按字节解析；失败清理以与 Claim 相符的所有权 marker，或本次调用成功 `worktree add` 且分支名相符为前提（后者只清理本次调用创建、路径与分支均匹配的目录，不强制并保留分支）；续做补记前重新核对实际 HEAD 与分支，没有前置移除意图的 removed 一律拒绝；事件链按 `created → head_recorded* → removed` 并与意图日志（pending → closed/failed，abandoned 后可重新写入创建意图）联立校验。创建与 head 推进还记录内容级 `evidence_digest`（HEAD、分支、`status -z` 原文、索引快照、tracked 条目的 tree 记录与文件内容/可执行位/符号链接、git 目录 attributes 的摘要），`verify` 与 `remove` 以该摘要兜底：被 `core.trustctime=false`、`core.fileMode=false`、`core.ignoreStat=true` 或陈旧 stat 缓存掩盖的等长改写仍判脏，缺少摘要的旧事件归 `unknown` 并拒绝移除；这些模块只是局部证据，不表示 E1 闭环已经完成；E1 仍以本节 12 条可观察证据为准。上述为 I2 复审 37j 后收紧的库内不变量；Issue #35 的验收 oracle 与成功/失败事件数量口径仍以治理裁决为准，本段不声称其已变更。

证据 5 的 run 记录层已在同一 `src/groundwork/control_plane/` 包内实现：迁移 2 追加 `runs`、`run_transitions`、`run_artifacts` 与被动预算快照 `run_budgets`；`start_run` 在给出 `claim_id` 时要求 claim 为 active 且同 WorkItem、同 `base_sha`，不给 `claim_id` 时只记录执行事实。Requirement/Envelope/Work Graph 版本一律从库读取，身份字段与事件文本拒绝常见秘密形态；从库内读取并复制的身份在写入 run 前再次校验（升级前遗留的秘密形态数据失败关闭），登记入口与预算 kind（含终态快照）同样拒绝秘密形态。run 记录固定 base/head SHA、允许权限（仅原样记录，不据此授权）、六种终态（成功必须带 head SHA）与产物 SHA-256，阶段序号在事务内递增且阶段必须严格前进（允许跳过、不得重复或后退，raw SQL 由触发器拒绝），行只追加。`finish_run` 把 envelope 授权的预算 kind 与已消耗值写入 append-only 的 `run_budgets` 作为记录快照，该快照不参与预算判定，也不要求与 envelope 声明全等。`take_over` 仍是纯 Claim 操作，不终止、不改写旧 run；Claim 全局唯一性、预算执行权威与 envelope 权限委派都保持 a357ede 语义。`tests/control_plane/test_runs.py` 与 manifest 检查 `control-plane-tests` 覆盖 v1→v2 升级与 schema 版本固定为 2（迁移 2 已有的 `runs_succeeded_needs_head`、`runs_identity_immutable`、`runs_finished_no_update` 等审计触发器使 raw SQL 既造不出无 head 的成功，也改不动 `model_identity`、`role_package_version`、`toolset_version` 身份列）、并发阶段编号、终态唯一性、raw SQL 绕过，以及接管不终止旧 run、Claim 语义未变、权限与预算判定未变三条裁剪回归。该层只保存事实，不判断产物正确性、不代替 Review；证据 3 的 worktree 生命周期、证据 4 的引擎适配器和接管演练（非目标）以及证据 6～12 仍待交付或尚未合并。

证据 4 的引擎适配器位于新增 `src/groundwork/engines/` 包：`contract.py` 定义引擎请求、结果、产物与 `Engine` 协议（结果终态与 run 终态一致，成功必须带完整 head SHA，产物只以 SHA-256 进入记录）；`stub.py` 的确定性契约桩覆盖成功、失败、超时、崩溃、取消与部分完成；`local_patch.py` 提供真实本地工具 `LocalPatchEngine`（`git apply` 补丁），固定环境（含 `GIT_ATTR_NOSYSTEM=1` 与 `core.attributesFile=/dev/null`）、参数数组、无 shell、无网络；在任何可能触发内容转换的 Git 命令（`status`、`add`）之前失败关闭：先用 `git config --local --includes --get-regexp '^filter\.'` 检查本地配置（含 include/includeIf 展开）是否定义 `filter.*.clean/smudge/process`，再检查工作树 `.gitattributes` 与 `.git/info/attributes` 是否赋予 `filter=` 属性（该属性会驱动外部程序），命中即抛 `EngineCrashed` 且不执行该命令，恢复路径的 `reset --hard` 前也复查驱动定义；执行前同时要求 `write_worktree` 与 `run_git` 两项权限，缺 `run_git` 时在起任何子进程、写任何文件之前失败关闭（`EngineRequest` 也拒绝 `none` 与其他权限组合）；写前先证明工作树确实是 Git 仓库根（`rev-parse --show-toplevel` 与请求路径一致）、停在请求的 base SHA 且无未提交或 ignored 文件，整次执行共享一个单调时钟预算而不是每条 Git 命令重置，Git 子进程在独立进程组（`start_new_session`）中运行，取消或超时按进程组 `SIGTERM`→`SIGKILL` 终止并等待退出，避免包装程序或 git helper 的后代在预算结束后继续写工作树；取消或超时打断写入时按 `reset --hard` 与 `clean -fdx` 对账回已验证 base（同时清除补丁新增的 ignored 文件），写入开始后由外层异常保护覆盖包括未分类异常在内的所有路径：先恢复并验证 base 再重新抛出，恢复失败明确升级为 `EngineCrashed`；无法证明恢复时判 crashed 而不是成功、超时或取消，失败异常携带已产出的 `input.patch` 等产物而不丢失，提交后返回真实 head；`orchestrator.py` 只经控制面启动 run、记录阶段、按内容摘要登记产物并写入终态；会写工作树的开发执行必须携带非空 Claim，启动 run 前校验 Claim 处于 active、剩余租约不少于 `timeout_seconds` 加 30 秒恢复余量（时钟可注入、边界可测）、WorkItem 与固定 base SHA 一致、请求工作树就是 Claim 授权的那个工作树；租约不足以覆盖整个执行窗口即拒绝（明确 `ClaimExpired`、零 `start_run` 写入），编排器不自行续租，以免把已停止心跳的 Claim 延长到接管者可能并发写同一工作树之后（不支持 Claim 的只读运行必须走独立的 `execute_read_only` 入口，该入口拒绝 `write_worktree`），引擎异常只会落到 timed_out/cancelled/crashed，未分类异常先记为 crashed 再原样抛出，公开 `execute` 不再接受 `takeover_from`，只有内部 `take_over` 在核验前序 run 后传入；接管元数据在任何 DB 写入前校验与定型，`start_run` 之后的全部逻辑都在终态兜底 `try/finally` 内，非法来源不会留下永久 running 的 run；接管演练会启动新 run 并保留旧 run 原状。接管演练使用同一本地工具的不同引擎身份（证明编排切换与身份记录，不构成跨工具替换证据，跨工具替换仍是已知缺口）。`tests/engines/test_engines.py` 与 manifest 检查 `engine-adapter-tests` 覆盖上述行为（含 filter 驱动/属性拒绝且标记脚本未被执行、租约覆盖窗口的拒绝与放行、接管元数据零写入拒绝）以及离线、无 shell、无强制的边界。证据 4 不修改控制面 schema（`SCHEMA_VERSION` 保持 2，无新增迁移）：成功必有 head 与身份不可变由迁移 2 已有的 `runs_succeeded_needs_head`、`runs_identity_immutable` 等审计触发器在 DB 层保证，`EngineRequest` 要求 `model_identity`、`role_package_version`、`toolset_version` 三项非空身份并把它们经编排器写入 run。该适配器不包含模型调用；真实模型驱动引擎需要另行授权的增量。

证据 6 的生成侧由 `verify_repo.py` 强制：只接受干净工作树的固定 commit，回执必须写在 checkout 之外，回执内部绑定 `target.commit`、`target.clean`、`stable_during_run` 与 `receipt_digest`。校验侧新增 `.agents/skills/deliver-change/scripts/check_receipt_record.py`：离线重算回执摘要，并复用 `verify_repo.py` 的 `validate_receipt_structure` 校验完整生产回执结构（`run_id`、`runner`、`manifest`、`environment`、`gate_error`、`checks` 与 `summary` 一致性、`target.head_commit`、`development_mode` 等），自制最小“通过”回执一律按输入错误拒绝；随后要求回执 `overall_status == passed` 且 `final_gate_eligible == true`，并要求 PR/Issue 正文以完整十六进制 token（不是更长十六进制串的子串）记录同一 40 位 SHA 与该 64 位 digest；`--expect-sha` 可显式给出固定候选 SHA；缺省时不再信任回执自报的 `target.commit`，而是要求 `--repo/--checkout-root`（缺省为 checker 所在 checkout）的 git HEAD commit 与 tree 分别等于回执 `target.commit` 与 `target.tree`，且回执 `manifest.sha256` 等于该 commit 中 `.agents/verification/manifest.json` 的 blob 字节摘要；无法发现候选 checkout（例如非 git 目录）时失败关闭并提示提供显式 `--expect-sha`，因此历史有效回执不能被复制进正文重放（正文仍须以完整 token 记录该 commit）；git 子进程只继承最小 PATH/HOME 环境，GIT_DIR、GIT_WORK_TREE、GIT_CONFIG* 等重定向变量不能把绑定或包含判断指向别的仓库；`--repo` 可指向 checkout 内任意子目录，但先以清理环境解析真实工作树顶层，回执包含判断与后续查询都使用该顶层，因此子目录不能把仓库别处的回执藏到 checkout 之外；回执落在 checkout 内、缺失或类型错误的必需字段、不可解码的正文按不匹配或输入错误拒绝（回执位置与字段不符退出码 1，格式错误退出码 2），只有字段齐全且回执位置正确时，正文与固定 SHA 或摘要不符才归为不匹配（退出码 1）；manifest 检查 `receipt-binding-tests` 覆盖以上路径。校验同时要求显式给出 --expect-risk 且回执 risk 与之一致（R0 回执不能冒充 R2 最终门禁），并用 checkout 内 verify_repo.py 与 manifest.json 的实际 sha256、完整 environment 字段和规范的 RUN_ID 结构核对 runner/manifest/environment/run_id，伪造或简化 producer 元数据按输入错误拒绝。校验器还把回执 `checks` 与当前 manifest 按该风险等级选出的检查集合逐项核对（数量、id、description、command、timeout、输出上限与完整 capture 字段必须一致，`runner.version` 必须等于本地 runner 版本；`started_at` 不得晚于 `finished_at`，`duration_seconds` 必须是有限非负数值（不强制等于两者之差：producer 在写完捕获输出前采样 `duration_seconds`，`finished_at` 可以更晚），capture 的 bytes/captured_bytes/truncated/complete/sha256/capture_error 必须是 producer 可能产出的类型与组合，passed 检查不得带未完成的 capture），任何自造或裁剪的检查清单按不匹配拒绝；由于摘要无密钥、公开指纹可复算，该校验证明的是“与当前 producer 和 manifest 选择一致”，不是回执来源本身，回执真实性仍依赖它由 checkout 外的生产运行写入并由人工复核，这一信任边界是已接受的残余风险。把回执写进 PR/Issue 的动作本身仍由人工执行，控制器尚未自动写回。

已实现的证据 8 局部能力位于 `src/groundwork/control_plane/planning.py` 与 `writeback.py`：tracking policy v2 按固定顺序判定 Requirement 级、需人工验收、跨 run、独立排期、多人/多 Agent 协作、长期跟踪、外部决定、父 PR 之外修复或多处可追溯的工作项必须使用持久 Issue，其余仅在全部条件为假时使用只在单 run 内有意义的临时 WorkItem；每条候选 Finding 必须绑定被测的不可变 commit（必填 `target_sha`：40 位小写 hex，缺失、缩写、大写或非 hex 即抛 `InvalidFinding` 且不创建），该绑定不进入 dedupe key；Finding 的 line、observed_at 与 run 元数据同样是独立字段且不进入 dedupe key；dedupe key 只覆盖 policy 版本、规则、路径（归一化后拒绝绝对路径、盘符、UNC、`..` 逃逸与 `:行号` 后缀）和归一化消息（计算前剔除 ISO8601 日期时间戳），证据变化不改变 key；每条证据必须自带可核验内容：test/log/document/report 必须带 64 位小写 sha256，issue 必须引用 Issue/PR 编号或 URL，receipt 必须引用摘要或 `.json` 回执路径。外部写回使用由 scope、action 和 payload 派生的 operation key：scope 与 action 以字段长度前缀编码，消除分隔符拼接造成的确定性碰撞，payload 以完整 sha256 绑定，执行器在任何查询或写入前从同一份深度冻结的规范化 payload 快照重算 canonical key 并校验 action/kind 与摘要，错配即抛 `OperationConflict`、嵌套容器不与调用方共享；对账入口 `resolve()` 同样要求调用方给出预期 kind 与 payload，先重算 canonical key，再与已登记记录的 base kind 和 payload 摘要核对，只有核对通过才把 pending 转为 unknown 或查询外部系统，错配抛 `OperationConflict`、零外部调用且记录不变；每个写回尝试先取得与 operation key 绑定的创建租约（控制库旁的侧车锁文件，随进程退出由操作系统释放，不新增 schema 列或表），再以带随机后缀的 attempt kind 在控制库插入唯一 pending 记录，只有插入成功（主键与事务保证跨进程唯一）且仍持有租约的调用者可以执行外部 create，竞争失败者只能对账，进程内锁仅作为同进程串行化优化，不承担跨进程安全。pending 记录不再被直接视为创建者已退出：`resolve()` 必须先取得同一租约，只有确认原创建进程已退出后才把 pending 转为 unknown 并查询外部系统；租约仍被持有时保持 pending 并返回需稍后对账的 `WritebackNeedsReconciliation`，绝不会依据一次未找到查询登记 failed。成功写回可幂等重放（重放必须与已登记的 payload 摘要一致，否则抛 `OperationConflict`），超时、异常和进程中断留下的 pending/unknown 状态只能通过与外部系统对账收敛，对账返回畸形响应时仍保持 unknown 而不是推导成功或失败，不会自动重试或产生第二个 Issue/评论/PR。重复 Finding 按 dedupe key 合并而不是丢弃：所有不重复的证据按出现顺序累积保留并各自保留其 target_sha 绑定（同一缺陷跨 commit 仍是一条 Finding，但证据不会被错配到另一个目标），严重度取最高者，因此重跑可以补充证据或升级严重度而不产生第二条 Finding；对账只持久化 succeeded/failed outcome（沿用控制库既有公开语义，不改变其接口），外部对象仍通过 operation key 可查询，幂等重放不会再次写入。对应测试是 `tests/control_plane/test_planning.py` 与 `tests/control_plane/test_writeback.py`，覆盖同进程两个线程（各自独立 store 连接）竞争同一 operation key、同进程独立文件描述符之间的 flock 互斥，以及获胜 attempt 仍持有租约时 resolve 必须延后对账，由 manifest 检查 `control-plane-tests` 执行。这些测试都在同一进程内运行，不构成真实跨进程证据；跨进程唯一性目前只由 store 主键/事务与侧车 flock 的机制设计保证，尚无子进程回归测试覆盖。该能力仍是局部证据，不改写本节 12 条可观察证据的闭环结论。

证据 9 的局部实现：`src/groundwork/control_plane/closures.py` 将自动关闭机械绑定到预授权 class 与 envelope 预登记 policy，creator 身份单独不构成关闭授权；requester 授权、operation key 的 namespace/kind/payload digest 与状态检查、活动 Claim 收尾以及 CLOSED 写入集中在 `ControlStore._close_preauthorized_work_item()` 的同一个 `BEGIN IMMEDIATE` 事务内，`ControlStore` 不再暴露无 requester/无 operation 检查的公开关闭入口；关闭必须携带结构化证据（`head_sha` 40 位小写 hex、`parent_pr` 正整数、`oracle_id`、`receipt_digest` 64 位小写 hex，可选 `review_receipt_digest`），逐项校验形状，缺失或非法即 `ClosureDenied` 且零写入，关闭时要求 `evidence_digest` 与规范化证据的 `receipt_digest` 一致，使 `closure_events.evidence_digest` 同时被 operation payload digest 绑定，规范化证据进入 operation payload digest 与 `work_item.closed` 审计 payload；关闭与重开都要求调用方提供稳定 operation key，并在同一事务内记录 key 与事件：本地关闭/重开只写 `closure.local-close`/`closure.local-reopen`，`closure.github-*` 只能由外部适配器实际写入或经查询对账成功后消费，本地事务不伪造远端成功；`begin_closure_operation()` 在 operation 已 succeeded/reconciled 且 kind 与 payload digest 一致时直接返回原记录（即使 Work Item 已关闭），新 key 仍需可关闭状态；同一 key 重试先验证当前状态仍与首次转换效果一致（关闭仍 `CLOSED`、重开仍 `READY`，且对应事件仍是该 Work Item 最新生命周期事件，关闭重放还要求最新 `work_item.closed` payload 的 `operation_key` 与当前 key 一致），通过才返回原结果且不追加事件，其后发生过反向生命周期事件或其他状态转换则抛 `OperationConflict`，不同 payload 冲突，缺失 key 直接拒绝；关闭事务还在 `work_item.closed` payload 中持久化 `requested_by`、`requester_kind` 与规范化证据；未知关闭结果必须先经 `operations` 对账，只有用于证明本次关闭的 operation 必须成功，pending/unknown 仍阻断，已终结为 failed 的历史尝试不阻断另一个独立成功的新 operation；同一 Work Item 存在同 payload、已成功但尚未被版本化 `local_consumption` 标记消费的外部 operation 时，新 key 关闭被拒并要求复用原 key；关闭 key 必须是 `closure:<work_item_id>:<token>`、重开 key 必须是 `reopen:<work_item_id>:<token>` 精确形状，子串或跨 Work Item 前缀被拒，WorkItem id 含冒号时只按完整 key 形状扫描（`a` 与 `a:b` 互不阻断）；begin、unknown、reconcile 与最终关闭路径都核对 `payload_digest({"work_item_id": ..., "policy": ..., "evidence": ...})`，用通用 `begin_operation()` 写入其他 Work Item/policy 的合法 key/kind 会在对账或关闭时被拒；同 key 携带不同证据、policy/reason 或指向其他 Work Item 时抛 `OperationConflict`；`record_closure_unknown`/`reconcile_closure` 必须提供 Work Item 命名空间并校验 operation kind 与 payload 归属；存在活动 Claim 时关闭必须传入该 Claim 的 `claim_id`，关闭事务原子地将其置为 `released` 并追加 `claim.released`，`release_claim()` 提供同一 run 的幂等释放入口，但只在该 Claim 租约仍有效时生效：租约已过而状态仍 active 的遗留行抛 `ClaimExpired`，只能由 controller/human 经 `take_over()` 接管或内部 `_cleanup_expired_claim()` 清理（只追加一条 `claim.expired`），`reopen_work_item` 与私有 `_reopen_closed_work_item` 要求预授权重开策略、`ClosureRequester` 与 operation key，底层入口在事务内再次校验 requester kind，creator 直接调用零写入被拒；仍被持有的活动 Claim 继续阻断重开，正常 claim → work → close → release → reopen 生命周期有测试覆盖；重开前验证最新生命周期事件是 `work_item.closed` 且其 `closure_event_id` 等于选中的最新 `ClosureEvent`，否则 `ClosureDenied`；通用 `transition_work_item` 禁止直接进入 `CLOSED`，`CLOSED` 只能由受控关闭事务写入；重开后把 `CLOSED` 回到 `READY` 并保留全部 `ClosureEvent`。schema 保持 v1（`SCHEMA_VERSION = 1`），本实现不新增迁移，operation key 与事件的关联保存在既有 `operations.result_json` 的版本化 `local_consumption` 封装（`version`/`event_id`/`event_kind`/`operation_key`）与追加式事件 payload 中；回滚方式是对本 PR 做单提交 revert，库结构不变。该实现不联网、不写 GitHub，关闭与重开仍须控制器或人类在本地显式调用。

证据 10 的故障演练位于新增 `src/groundwork/drills.py`：八个场景函数（Claim 后崩溃、租约过期、引擎超时、GitHub 结果未知、验证失败、Review 不可用、目标 SHA 漂移、Acceptance 拒绝）各自驱动真实控制面组件并返回 `DrillOutcome`，只有观察到「同一 base SHA、同一 Claim、未跳过 Review 或 Acceptance 门禁、未知结果先对账再重放」才报告恢复，否则抛 `DrillViolation`。该模块不联网、不启动子进程，GitHub 写回用注入适配器，目标漂移通过注入的推进回调制造；三个交接演练（验证失败、Review 不可用、Acceptance 拒绝）不只演示调用方预检被拒：它们先把真实的失败事实连同其 run artifact 写入 append-only 事实，再绕过 `request_handoff` 直接调用 `store.mark_ready_for_acceptance`，由持久化事实再次拒绝并断言没有写出标记，从而证明门禁不依赖调用方自述。`tests/drills/test_failure_drills.py` 在临时控制库与临时 git 仓库上覆盖八个场景、四个交接门禁、未知状态值失败关闭以及模块离线边界，由 manifest 检查 `drill-tests` 执行。该演练是证据 10 的本地可运行部分，真实平台故障注入仍属于后续增量。

证据 11 的验收包生成入口是 `.agents/skills/deliver-change/scripts/build_acceptance_packet.py`：它把固定 SHA 回执、密封 Review 回执与原始报告、验收项覆盖、finding 处置、偏离与回滚说明组装成可复核的 Acceptance Packet，任一绑定或完整性校验失败即拒绝生成：

- `--checkout-root`（旧名 `--repo-root` 保留为别名，缺省为当前目录）必须先通过 checkout 一致性校验：脚本用纯 Python 读取 checkout 的 `.git`（目录，或 worktree 的 `gitdir:` 文件与 `commondir`），解析 `HEAD` 的松散 ref 或 `packed-refs`，支持 detached HEAD；解析出的 commit 必须等于 `--sha`，否则以输入错误失败且不生成 packet。随后脚本继续用纯 Python 解析 git 对象库（松散对象与 v2 packfile，含 OFS/REF delta），比较 `HEAD` commit 的 tree 与 `--sha` commit 的 tree，并逐项核对 index（stage 0 的 mode 与 blob/gitlink SHA）和整个工作树（内容、可执行位、符号链接与缺失）；工作树只按 tracked + untracked-not-ignored 语义扫描，忽略规则由 checkout 内的 `.gitignore` 与 `.git/info/exclude` 纯 Python 解析（不支持 core.excludesFile 或全局忽略，读不到时按未忽略处理）。tree 不一致、index 暂存差异（含 mode 160000 gitlink 指针与目标 tree gitlink 不符）、工作树脏文件或未跟踪的非忽略文件（以及缺失 index、index 冲突项）都以输入错误失败且不生成 packet；子模块工作树内容不参与该比较，只有 index 中的 gitlink commit 必须与目标 tree 一致。`verify_repo.py` 模块、清单、密封 Review 执行器与 schema、reviewer role 以及 I2 资格基线全部只从这个已验证 checkout 的 target tree 载入（字节按 git blob SHA-1 复核），不回退到脚本所在 checkout；未提供 `--checkout-root` 时缺省为当前目录，并在 packet 中明确记录来源。
- 回执必须通过 `.agents/skills/deliver-change/scripts/verify_repo.py` 的 schema_version=3 结构校验，`target.commit` 与 `--sha` 一致且 clean、stable、非开发模式、`final_gate_eligible`、`overall_status=passed`；每个 check 必须为 passed，四种状态的计数由 checks 重算并与 `summary` 交叉核对，`receipt_digest` 自校验。回执 `risk` 必须精确等于 `--risk`；回执 `runner` 的路径、版本与 sha256 必须与已验证 checkout 内的验证入口一致；脚本不使用 git、python 等子进程（上述一致性校验所需的 git 对象、index 与工作树比较全部由纯 Python 解析；`verify_repo.py` 自身以只读方式调用 git，属验证执行器，不在本脚本内）：清单字节由 `--manifest` 提供（缺省读已验证 checkout 内的清单），其 sha256 必须等于回执 `manifest.sha256`，且字节必须等于已验证 checkout 中的清单，再用该 schema_version=2 清单重算此风险等级选择的 check id、description、command、timeout、max_output 与数量，逐项与回执 checks 比对，避免用自造清单或缩减检查集通过。
- `--review` 必须是受信密封 Review 执行器 `.agents/skills/validate-change/scripts/run_sealed_review.py` 生成的完整回执，配合 `--review-report` 指向的原始报告：执行器脚本、request/receipt/output schema 与 reviewer role 的 SHA 必须与已验证 checkout 文件一致，回执 `target.head_sha` 与 `--sha` 一致、risk 一致、`status=completed`，报告字节的 SHA 与字节数必须与回执 `result` 记录一致，报告须通过执行器的 output schema 校验且 verdict 与回执 `result` 一致；单次 `findings` 会要求同一 SHA 自动重跑一次（第二次不得携带第一次的 findings），两次 `findings` 或两次 `unavailable` 升级 I3。调用方还必须提供预期 `--base-sha`、`--merge-base-sha` 与 `--changed-files`，与回执 `target` 的对应字段精确匹配，changed files 排序后的摘要写入验收包，使 Review 比较绑定到调用方声明的 diff 而不只是 head SHA。Review 层级不再由调用方字段自报：按「至少达到所需等级」映射 R0→I0（无需独立 Review）、R1→I1、R2→I2a、R3→I3，R0 等免 Review 等级如实记为 I0。I1 只要求密封执行器的隔离上下文与只读约束；所需等级达到 I2 时从已验证 checkout 读取 `.agents/review/dsh/composition_contract.json`，要求回执 `adapter.name=dsh`、`adapter.composition_lock_sha256` 等于契约的 `canonical_composition_sha256`，且 adapter 的 provider、model、reasoning_effort、tool_version 与契约一致，才可记为 I2a；跨供应商回执（Codex 适配器）按 I1 计并仅在所需等级高于 I1 时拒绝。
- `--human-review` 提供 I3 人工 Review 记录（schema_version=1）：具名 reviewer、稳定 `approval_ref`、绑定 `--sha` 与 `--base-sha`/`--merge-base-sha`/`--changed-files` 的完整比较、verdict=`no_findings`；缺少任一锚定即拒绝。该记录只是人工结论的锚定载体，其真实性由人工 `approval_ref` 与最终验收决定，不由脚本证明。
- 作者身份不再来自 `--author-model` 自报，而必须来自绑定 target SHA 的 `--author-evidence` JSON（schema_version=1）或控制平面 `--author-run-id` + `--author-control-db` 的 runs 记录：`head_sha` 等于 `--sha`、agent 组件身份字段完整、provider 家族只作记录，I2a 允许 Reviewer 与作者同族；无受信来源时拒绝生成。控制平面（#39）尚未进入 `main` 时，注入式作者证据是明确标注的过渡接口，测试使用伪造 run_record 结构；合入后应改读控制平面事实并移除该旁路。该证据是调用方可注入的 JSON，`disposition=fixed` 也仅由 `evidence_ref` 自报，脚本不能自证其真实性；验收包因此以「自报项（self-reported，需人工锚定）」章节显式标注这些输入，真实性与独立性由人工 `approval_ref`、原始 Review 产物与最终验收锚定，不声称已由机器验证。
- `accepted-limitation` 必须同时提供具名人类 `accepted_by`、稳定 `approval_ref` 批准证据与等于 `--sha` 的 `accepted_sha`，三者写入验收包并计入 packet digest，无法验证时拒绝生成；P0/P1 未修复且未取得人工接受时拒绝。
- 本地 packet 只做一致性与锚定校验，不证明外部事实的真实性：清单与 checkout 内容、作者证据、人工批准与 Review 结论均由调用方提供或锚定；真实性由人工 `approval_ref` 与最终验收决定。已知残余风险：`--author-evidence`/控制平面记录可被调用方伪造，`fixed` 处置缺少独立回归验证，Review 结论与验收项覆盖同样是调用方提供的输入；缓解是验收包显式标注 self-reported、保留证据引用供人工抽查，并由人工 `approval_ref` 与最终验收兜底，不把脚本输出当作机器证明。

`--findings` 必填（无 finding 时显式传空数组），Issue 正文必须声明 Parent requirement、且 `--issue` 与 `--work-graph` 为必填稳定引用；Issue 验收项、finding 与偏离等外部文本进入表格前转义竖线、换行与 HTML，偏离与回滚以引用块输出，偏离同时计入剩余风险汇总。测试为 `.agents/skills/deliver-change/tests/test_acceptance_packet.py`，含 checkout HEAD 与目标 SHA 不一致、HEAD tree 与目标 tree 不一致、工作树脏文件、未跟踪文件、仅 ignored 文件存在仍通过、未跟踪非忽略文件仍拒绝、index 暂存差异、暂存 gitlink 指针与目标 tree 不符被拒、可信来源取自 `--checkout-root` 目标 checkout 而非脚本所在 checkout、缺省 `--checkout-root` 时使用当前目录并记录、Packet digest 覆盖最终 Markdown 正文且在各输出通道（`--output` 文件、stdout、`--json` 字段）重算一致（正文变化则摘要变化）、detached HEAD、worktree `gitdir:`/`commondir` 与 `packed-refs` 解析、R0 无 Review（I0）、R1 密封回执不校验 I2a 资格（I1）、R3 人工记录（I3）、R1 缺 Review、R3 只有 I2a 等新正负例，以及伪造自报 I2a、checks 与 summary 不一致、报告摘要不符、Review 目标 SHA/比较基准/changed files 不符、作者证据与 Reviewer 同族被接受（I2a 不再以家族差异为前提）、跨供应商回执、组合锁摘要不符、adapter 字段与契约不符、两次 findings 升级、第二次携带第一次 findings、未绑定目标 SHA、控制平面记录缺失、回执 risk 或清单选择不符、runner/manifest 摘要不符、工作树清单旁路等既有负例，由 manifest 检查 `acceptance-packet-tests` 执行。该脚本只汇总证据，不创建 PR、不写 GitHub、不授予合并或部署权限；密封回执可证明 Review 产物来源与完整性，但不替代 Lead 的独立 Review 与人工验收。

证据 12 的局部实现：`src/groundwork/control_plane/` 的公开交接入口 `mark_ready_for_acceptance` 不再只信任调用方字符串：它先核验事件日志中与同一 head SHA 绑定的持久化 verification、Review 与 Acceptance Packet 事实（每条事实都必须指向同一 Work Item 已 `succeeded` 且 head SHA 一致的 run 记录，并绑定该 run 上 digest 相同的 `verification-receipt`/`receipt`、`review-report`/`report`、`acceptance-packet`/`report` artifact；artifact 只能在 run running 时写入，缺失绑定的旧事实失败关闭），再要求 WorkItem 处于 VALIDATING/RESOLVED，才追加一条带 `version` 的 `work_item.ready_for_acceptance` 事件，绑定 Draft PR URL、40 位 head SHA 与 64 位 Acceptance Packet digest；被拒候选之后的新候选追加新版本并用 `supersedes` 指向上一事件；存在活动 Claim 时标记绑定 `claim_id`，Claim 被 release、租约过期或接管后标记立即失效，且曾有过 Claim 的 Work Item 必须先重新 claim 才能再次标记；`handoff_record` 按标记写入时刻的事实重新核验，只返回最新仍有效的标记；无失效事件时相同事实幂等返回原记录，不同事实抛 `HandoffConflict` 且零写入；`src/groundwork/control_plane/review_evidence.py` 是这些事实的可信来源派生层：密封路径 `derive_sealed_evidence` 只接受 completed 的 DSH I2a 回执加其报告字节，校验回执 `composition_lock_sha256` 等于 `.agents/review/dsh/composition_contract.json` 的 canonical 摘要、适配器 provider/model/reasoning_effort/tool_version 与契约一致、`sandbox=read-only` 且 `approval_policy=never`、target 的 head/base/merge_base 与本次绑定一致且 `changed_files` 非空、reviewer run 不等于作者 run，并要求报告字节与回执的 sha256/长度/diagnostic_code/verdict 一致；人工路径 `derive_human_evidence` 只接受 I3 批准记录，要求同一 head/base/author run、reviewer、approval_ref、approved_at 与 report digest；finding 身份按 NFKC、空白折叠与 casefold 归一化，重复、超过 5 条、`no_findings` 与 `findings` 自相矛盾、`unavailable` 或失败诊断、读取期间报告变化一律抛 `InvalidReviewInput`；`verify_evidence` 在读取路径重检绑定与档位（R2 需 ≥I2a、R3 需 I3）；`.agents/skills/deliver-change/scripts/check_autonomy_boundary.py` 按 Issue #52 契约扫描 `src/groundwork/**/*.py`、`.agents/skills/*/scripts/*.py` 与 `.agents/verification/**/*.json`，发现合并、部署、凭证与资金语义即失败关闭：合并包括 `gh pr merge`、`merge_pull_request`、`pr_merge` 与任何 `git push`；部署包括 `kubectl`、`helm`、`docker push`、`terraform apply`；凭证与资金包括 `place_order`、`create_order`、`withdraw`、`api_secret`、`private_key`、`secret_key` 以及 AKIA/Bearer 形字面量。运行时代码（`src/**`）默认不得导入或调用 subprocess、ctypes、pty，或调用 os 的进程创建族（system、popen、exec*、spawn*、fork、forkpty、posix_spawn）；唯一受控进程边界是 `src/groundwork/control_plane/worktrees.py`（worktree 生命周期）与 `src/groundwork/engines/local_patch.py`（engine adapter），它们可以整模块导入 subprocess 并直接调用 run/Popen/check_output/check_call，但 argv 必须静态可判定：程序名必须是字面量字符串（当前两个模块都执行字面量 `git`），受保护子命令必须来自字面量或同函数内经字面量 list/tuple 赋值得到的局部变量，函数参数、非局部名、调用返回值与任意 Store 名称都不得直接当作可信 argv；动态值只能出现在子命令之后的非程序操作数位置，shell=True、executable=、** 解包、字面量 `git push` 与 `gh pr merge` 仍违规；新增边界模块必须走 L2 治理变更（决策登记与 ADR），不能靠修改豁免名单扩张。审计工具链（`.agents/skills/*/scripts/**`）要求 argv 容器在调用点静态可见：字面量 list/tuple、变量名，或 `list(...)`/`tuple(...)`/`sorted(...)` 包装；由函数调用、下标或属性表达式现场构造的 argv 是 `argv-not-static` 违规，首元素为无法解析的 star 展开（例如函数参数）是 `argv-program-unresolved` 违规，因为二者都能整体藏起程序名。程序名本身仍可由运行时数据解析（如 `shutil.which(...)` 的结果、`str(executable)`）。反射取用同一模块成员也违规：`sys.modules['os']`、`sys.modules.get('subprocess')`、`os.__dict__`、`builtins.__dict__` 与 `getattr(sys, ...)` 分别记为 `module-dict-access` 与 `reflection-bypass`；按变量名取模块（插件加载器 `sys.modules[name]`）保持允许。审计脚本仍禁止 shell=True、executable=、** 解包、字符串命令与 os 的整个进程创建族；对静态可见的字面量 argv 仍检查程序与 git/gh 操作，命中 `git push`、`gh pr merge`、包装器、解释器 -c 或白名单外程序即违规，动态元素只使该元素不可见，不使调用点本身违规。执行器只能作为直接调用的被调用者出现，赋值给变量、作为参数传递、存入容器、getattr 或 __import__ 取用一律违规；任何禁止或未获批准的进程属性（subprocess.* 中非 EXECUTORS 的成员、os.system/os.popen/os.exec*/os.spawn*、asyncio.create_subprocess_shell）一旦被引用（赋值、传参、返回、存入容器、getattr）即违规，不能靠先取句柄再调用绕过审计。验证 manifest 中的每条命令必须是 argv 数组，拒绝 shell 元字符、包装器/解释器 -c 形式与危险 git 操作；同一语义扫描适用于所有被扫描文件，唯一豁免是检查器自身与其测试文件的显式路径白名单；语法错误或编码错误一律视为违规（失败关闭）。残余风险：审计脚本 argv 的容器可见不等于元素语义可证（程序名仍可来自运行时数据，元素内容仍需人工 Review）；反射规则只覆盖 `sys`/`builtins`/`importlib` 与模块字典的字面量取用，别处构造的同义路径仍需人工识别；语义检测按名称、标识符与字面量匹配，刻意混淆（base64、字符串拼接、getattr 分发）可以规避；manifest 命令只做语法而非语义校验，且被允许程序自身的语义不在检查范围内。该标记不授予合并或部署能力，合并仍由人类逐次授权。


E2 的 GitHub label/Project 映射和队列选择、E3 的无人值守写权限、服务端全局协调以及 E4 的周期验证不属于 E1。未完成本地回执、Review 备援、身份权限、幂等写回和恢复演练前，不应直接跳到 E3/E4。外部 CI 已停用（D-096），其可用性不是晋级的单点前置。

已实现的证据 7 局部判定位于 `src/groundwork/control_plane/review.py`：按 AGENTS.md §5 的风险映射选择 Review 强度（R0→I0、R1→≥I1、R2→≥I2a、R3→I3），在给定可用性下只升不降（I1 不可用升 I2a、I2a 不可用升 I3），全部不可用返回 blocked 且明确 unavailable 不是失败也不是通过；作者自检只在 I0（R0 的最低门槛）下可判 accepted，I1 及以上按实际 Review 层级要求作者独立，R0 计划因 I0 不可用升级到 I1 时同样要求作者独立，author_independent 缺失或不是布尔值时构造期抛 InvalidReviewInput（失败关闭），非只读运行、低于必需层的结论和 unavailable 结论一律不能判 accepted；计划对象自身也校验风险映射、候选集合、选中层级与不可用集合的一致性，伪造或改弱的计划在构造时即被拒绝，被标记为不可用的层级即使返回 pass 也不能判 accepted。风险映射以只读视图导出且不保留可变后备字典，进程内改写在构造前即失败；候选集合必须是从必需层开始的规范有序后缀，不可用层级必须唯一且按层级顺序，计划摘要由计划事实重算比对；风险映射与层级排序在判定函数内用固定字面量解析，不再读取任何可重绑定的模块级映射（导出常量仅供展示），进程内改写导出常量不会降低要求；计划摘要覆盖 rationale，改写理由而不重算摘要即被拒绝；目标 SHA 不一致在 blocked 判定之前先判 invalid；计划与 Review 结果都必须绑定同一个不可变目标 SHA（40 位小写 hex），判定入口还要求控制器显式传入独立可信目标 SHA（关键字参数 trusted_target_sha），计划、结论与实际 Review 回执绑定的 SHA 三者不一致即判 invalid，不同提交的结论判 invalid，pass 结论必须带 run_id 与由回执内容重算的 report_digest（报告摘要必须等于 ReviewReceipt 内容摘要，回执字段须与结论逐项一致，重标 SHA 后复用旧摘要抛 InvalidReviewInput）；Review 结论也只能由计划与结果派生，构造时校验状态、原因与摘要一致，伪造 accepted 结论和重放旧结论在构造时即被拒绝。判定入口与 ReviewDecision 构造路径都会从当前字段重建规范快照、重算 plan payload digest 并重跑 outcome 的全部字段约束，因此用 object.__setattr__ 改写 candidates、selected_tier、target_sha、verdict 或 pass 的 run_id/report_digest 会在判定时抛 InvalidReviewInput，而不会产生降级 accepted；finding 数必须是非负精确 int（True/False 被拒绝），unavailable 元素先逐项验证为规范 tier 字符串，不可哈希元素同样抛 InvalidReviewInput 而不是 TypeError。测试为 `tests/control_plane/test_review.py`，由 manifest 检查 `control-plane-tests` 执行。该模块只固化判定，实际 I2a/I3 运行与回执仍需独立取得。

# 十四、完成定义

工程自动化体系达到“可长期运行”至少需要证明：

1. 自然语言需求可以保真地转为人类拥有的 Requirement、验收场景和有界 Delegation Envelope，并保留原始来源和推断。
2. 开发 Agent 能在包络内形成 Work Graph，只持久化真正需要跨运行跟踪的 Issue；只有合格 WorkItem 被领取，同一工作不产生竞争开发者。
3. 可替换开发 Agent 能在预算内完成大部分 R0/R1 子工作、管理预授权 Issue 生命周期并交付 Draft PR，而不是依赖逐步人工指令或固定 Codex 实现。
4. 开发与验证有真实职责隔离，验证发现可复现、可去重并能回流。
5. 失败、超时、崩溃和平台不可用不会被误报为通过，也不会扩大权限。
6. 任一交付都能沿完整追溯链还原 Requirement、Envelope、Work Graph、代码、测试、Review、Finding、关闭/重开、Acceptance 和合并结果。
7. 工程师只处理顶层需求和验收、优先级、敏感风险、例外、争议和不可逆动作，不被要求逐条维护 Agent 子 Issue。
8. 自动化对质量、周期、成本和人工注意力的净价值有持续证据；没有价值的步骤可以安全移除。
