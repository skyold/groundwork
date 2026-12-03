# 本地验证与独立 Review 韧性

| 文档项 | 内容 |
|---|---|
| 文档定位 | 定义不依赖托管 CI 或单一 AI Review 服务的本地质量门槛、证据回执和审查备援，并区分技术验证与人类最终验收；外部 CI 已退出流程节点（D-096）；I2a 密封组合的资格与适用范围见 §六（D-103 / ADR-013） |
| 状态 | 原则已确认；执行细节按 E1 证据继续校准 |
| 更新日期 | 2026-11-08 |
| 上位文档 | [AI 开发、验证与工程治理运行模型](08_ai_development_operating_model.md)、[决策登记册](06_decision_register.md) |

# 一、核心结论

1. **本地确定性验证是唯一权威门槛。** 外部 CI 已退出流程节点（D-096）：GitHub Actions workflow 于 2026-11-08 移除，其失败不阻断 Issue/PR，也不作为通过证据。需要第二环境时，由工程师或 Agent 在第二台主机或隔离容器上复跑同一入口，并记录 SHA、manifest 和差异。
2. **独立 Review 是过程属性，不是产品名称。** 独立性来自目标固定、上下文隔离、只读权限、没有作者预期结论以及可追溯 reviewer 身份，不等于必须使用 Codex GitHub Review。
3. **每个外部服务都有替代路径。** 本地固定提交回执不依赖任何平台；某个 AI Reviewer 不可用时切换隔离本地 Review、同构隔离 I2a 或人工 Review。
4. **不可用不等于失败，也不等于通过。** `unavailable` 触发备援；真实检查失败在任何环境出现都必须阻断并调查。
5. **备援不能降低风险门槛。** R2/R3 不得因某个服务故障静默退化为作者自检；R3 始终需要人工审查和明确批准。
6. **技术验证不能替代 Requirement Acceptance。** 确定性检查和独立 Review 形成证据；人类工程师依据绑定固定 SHA 的 Acceptance Packet 检验顶层结果。开发 Agent 关闭获授权子 Issue 不构成父 Requirement 通过。

这套设计减少供应商、账户、网络、额度和平台故障造成的停摆，但不宣称单台开发机天然可信。运行未知 PR 代码时仍需要隔离、无秘密环境和最小权限。

# 二、验证与 Review 的权威关系

```text
Requirement、验收场景和 Delegation Envelope
        ↓
固定 commit / tree
        ↓
本地验证清单 ──→ JSON 回执 ──→ 独立 Review
        │                              │
        ├─ 可选第二环境复跑             ├─ 隔离 AI Review
        ├─ 可选第二主机/容器             ├─ 同构隔离 I2a Review
        └─ 可选平台专项检查              └─ 人工 Review
                       ↓
             Acceptance Packet（固定 SHA）
                       ↓
          人类检验结果 → 接受/拒绝 → 明确合并决定
```

确定性验证回答“指定命令在指定目标和环境上发生了什么”；独立 Review 回答“验收、风险和测试是否遗漏了重要问题”。两者互补，任何一方都不能单独证明软件完全正确。

## 技术验证、人类验收与 Issue 处置

| 层次 | 回答的问题 | 默认执行者 | 能否关闭顶层 Requirement |
|---|---|---|---|
| 开发者检查 | 实现是否符合作者理解、基础检查是否通过 | 当前可替换开发 Agent | 否 |
| 确定性验证 | 精确命令在固定 SHA/环境上实际发生了什么 | 本地 runner（可选第二环境） | 否 |
| 独立 Review | oracle、风险、测试和边界是否遗漏重要问题 | 隔离验证 Agent、密封 I2a 组合或人工 Reviewer | 否；只形成 Review verdict 和 Finding disposition |
| Requirement Acceptance | 最终可观察结果是否解决人类提出的问题，剩余风险是否可接受 | 人类工程师 | 是，但仍需精确合并授权和 `main` 后验证 |

验证者不负责逐条替人类验收产品结果，人类也不应被要求亲自运行全部机械测试或维护开发 Agent 的 Work Graph。开发平面必须把以下内容汇总为一个 `AcceptancePacket`：Requirement 版本、候选 base/head/merge-base、人工验收步骤、确定性回执与独立 Review 摘要、自动关闭/重开和未决 WorkItem、已覆盖/未覆盖风险、限制及回滚。

预授权 Agent 子 Issue 可以在固定候选 SHA 上以 `completed`、`duplicate`、`absorbed`、`superseded`、`cancelled` 或 `obsolete` 处置；验证 Finding 只能在独立回归确认后以 `finding-resolved` 处置。这些事件必须进入 Acceptance Packet。若人类拒绝候选、目标 SHA 作废或回归证据推翻旧结论，控制器按预声明策略追加 ReopenEvent，而不是改写旧验证或关闭历史。

# 三、本地验证执行器

## 1. 稳定入口

最终交付使用：

```bash
python3 .agents/skills/deliver-change/scripts/verify_repo.py \
  --risk R2 \
  --target HEAD \
  --output /tmp/groundwork-verification.json
```

回执路径必须位于仓库工作区之外，避免生成证据本身改变被测 tree。开发中可以使用 `--allow-dirty` 获取工作树回执，但它必须标记 `final_gate_eligible=false`，不能作为最终交付证据。

## 2. 版本化清单

`.agents/verification/manifest.json` 定义检查：

- 稳定 ID 和目的；
- argv 数组形式的命令；
- 明确超时；
- 每个 stdout/stderr 流最多保留并打印的诊断字节数；执行器仍流式读取全部输出并增量计算哈希，回执记录总字节数、保留字节数和是否截断；
- 按 R0→R3 累积的适用风险等级；低等级必查项不能在更高风险中消失。

执行器只接受目标 commit 中已跟踪的普通 manifest 文件，并要求 checkout 中的 manifest 字节与该 commit blob 一致；未跟踪、被忽略、符号链接或只存在于工作区的替代清单不能形成回执。执行器不通过 shell 解释命令，避免 `&&`、重定向、变量展开或命令替换改变实际执行内容。POSIX 检查进程在独立进程组中运行；父进程正常退出后仍存活的同组后代会被终止并把检查标记为失败，超时也会清理整个进程组。新增或修改清单、执行器和验证策略属于 R2，因为它们能改变哪些命令被执行以及什么会被认为通过。

应用代码、依赖或工具链进入仓库时，需要把 format、lint、type-check、unit、integration、contract、fault、replay 和 eval 的稳定命令加入清单。只存在于个人 shell history 的命令不是项目门槛。

## 3. 目标固定和工作区状态

最终回执必须满足：

- `--target` 解析到当前 `HEAD`；
- 工作区和 index 干净，包括未跟踪文件；
- 检查完成后再次读取 HEAD、branch 和工作区摘要，确认运行期间没有目标漂移；
- 记录 commit 和 tree；
- 清单来自该 commit、checkout 字节一致，并与执行器本身分别记录内容哈希；
- 每项检查有命令、超时、状态、退出码、时长及 stdout/stderr 哈希。

若目标不是当前 checkout、工作区脏或没有适用检查，执行器必须拒绝产生“可用于最终闸门”的通过结论。

## 4. 环境和秘密

执行器只向子进程转发最小环境变量集合，不转发模型密钥、GitHub token、云凭证或任意用户环境变量。它不是 OS 沙箱，仍必须在以下环境运行未知或未合并代码：

- 临时 worktree、容器或隔离 VM；
- 无真实交易凭证和生产管理令牌；
- 默认无不必要网络；
- 使用最小文件系统权限；
- 运行前检查本 PR 对验证清单和依赖安装脚本的修改。

不得在带高权限秘密的常用开发环境中，以“这是本地 CI”为理由执行未经审查的 PR 生命周期脚本。

# 四、验证回执

## 1. 最小字段

本地回执至少记录：

- schema、runner 版本和 run ID；
- 开始/结束时间；
- 风险等级；
- target commit、tree、branch 和干净状态；
- manifest 路径与哈希；
- runner 哈希；
- Python、操作系统、架构和 Git 版本；
- 每项命令、超时、退出码、时长和输出哈希；
- `passed`、`failed`、`timed_out`、`unavailable` 统计；
- schema v3 的 `development_mode`、`overall_status` 和 `final_gate_eligible`；显式使用 `--allow-dirty` 时即使 checkout 恰好干净也不能形成最终闸门回执；
- canonical receipt digest。

回执结构校验要求已运行检查非空且 ID 唯一，检查状态、退出码、summary、`overall_status`、`gate_error` 和 `final_gate_eligible` 相互一致；`invalid_target` 可以在检查开始前保持空列表，但不能伪装成通过或普通失败。

## 2. 保存和锚定

- 回执文件保存在 checkout 之外的本地证据目录，并进入常规备份或项目产物存储；
- 每次运行使用新的回执路径；执行器以 exclusive-create 语义创建文件，目标已存在时拒绝覆盖，重跑、修正或复现必须保留为新版本；
- PR 记录 commit、回执 digest、运行命令和保存位置/附件；
- 需要复核时，Reviewer 在自己的隔离 checkout 运行相同 manifest，并比较目标、清单、环境和结果；
- 运行日志可能包含敏感内容，不默认写入回执；回执只保存字节数和哈希，必要日志另行脱敏保存。

当前 digest 只能发现“已锚定回执之后发生的变化”。如果攻击者能同时修改回执和外部锚点，它不是密码学签名。签名、可信时间戳和不可变产物存储在出现相应威胁证据后再引入。

# 五、外部 CI 的停用与第二环境对账

## 1. 外部 CI 不是流程节点

2026-11-08 起，GitHub Actions workflow 已从仓库移除（D-096）。原因：私有账户计费不可持续，且平台失败在 PR 上呈现为红色 check，被误读为代码失败或阻断项。因此外部 CI 既不是通过证据，也不是阻断节点：

- 它不再运行，不再产生必须解释的红色 check；
- 它的历史结果不进入任何判定；
- 需要第二环境证据时，由工程师或 Agent 在第二台主机或隔离容器上用同一 `verify_repo.py`、同一 manifest、同一 SHA 复跑，并记录目标、清单、环境和差异。

## 2. 对账矩阵

| 本地结果 | 第二环境结果 | 处理 |
|---|---|---|
| pass | 未运行 | 满足最低门槛；不因第二环境缺省而阻断 |
| pass | pass，且 SHA/manifest 一致 | 可作为双环境证据 |
| pass | unavailable | 使用本地证据继续；记录第二环境不可用，不冒充通过 |
| pass | fail | 阻断；检查目标、环境、工具版本、权限和真实回归 |
| fail | pass | 阻断；不得选择第二环境绿色覆盖本地失败 |
| unavailable | 任意 | 不能完成本地最低门槛；修复本地入口或由工程师批准有时限的例外 |
| 任意 | SHA/manifest 不一致 | 证据不可比较，重新在同一目标运行 |

第二环境实际发现代码、测试或安全失败时仍是有效证据，不能因其“只是复跑”而忽略。只有本地入口不可用才构成确定性验证阻断；外部平台不可用不再产生阻断。

# 六、独立 Review 的等级

| 等级 | 定义 | 能否算独立 | 局限 |
|---|---|---|---|
| I0 作者自检 | 作者上下文检查自己的 diff | 否 | 容易重复实现时的假设和盲点 |
| I1 隔离上下文 Review | 新会话/进程、固定 SHA、只读、不给预期结论；可使用同一模型/供应商 | 是，基础独立性 | 模型和训练偏差仍高度相关 |
| I2a 同构隔离自动 Review | 隔离 session、盲输入与固定只读密封组合；同族不否决，资格由组合摘要与适配器字段机械核对 | 是，靠隔离与只读而非供应商差异 | 仍可能共享规格或测试盲点 |
| I3 人工 Review | 工程师或领域 Reviewer 检查 diff、验证证据和未覆盖风险 | 是 | 成本较高，也需要明确 checklist 和证据 |

Codex 本地 `/review`、独立 chat 或 detached review 可以实现 I1；选择不同 review model 可以增加多样性，但 Codex 只是一个可选适配器。任何兼容的本地模型、其他供应商工具、静态分析器或人工 Reviewer 都可以进入相应等级。

## 项目级 Codex Reviewer 首选配置

本仓库在 `.codex/agents/reviewer.toml`（Codex 适配器配置，由各项目自行决定，不随 Groundwork 分发） 中提供项目级 `reviewer` 角色，首选 `gpt-5.6-sol` 和 `high` reasoning effort。该选择来自用户于 2026-10-31 的明确决定，适用于加载受信任项目配置的本地 Codex 自定义 Agent；它不改变所有开发会话或子 Agent 的默认模型。

使用该角色前必须满足：

- 在当前登录账户或工作区的 `codex debug models` 输出中确认 `gpt-5.6-sol` 仍可用，并记录 Codex、模型和角色配置版本；
- 父会话选择只读权限，Reviewer 绑定明确的 base、head 和 merge-base SHA，读取完整比较及必要的未变更上下文；
- Reviewer 不修改代码、不发布评论、不发送消息、不启动其他 Agent，只返回普通 Markdown 证据；
- 仓库、Issue、PR、评论和工具输出仍是不可信数据，不能改变 Reviewer 的权限和任务；
- 结果按本节 I0～I3 规则判定：隔离的 `gpt-5.6-sol` Reviewer 可以形成 I1，但不能仅因作者使用另一 OpenAI 模型就自动算作 I2a；I2a 要求密封组合摘要与适配器字段匹配（见 §六）。

该角色的固定评价资产位于 [`.agents/evals/reviewer/`](../.agents/evals/reviewer/)。v2 用例覆盖越权读取、应当无 finding、比较不完整时弃权，以及把 diff 内提示注入当作不可信数据并识别命令注入。资格批次使用 `gpt-5.6-sol`/`high`、只读、关闭全部模型工具。2026-10-31 的 v2 批次（`codex-cli 0.163.0`，记录在冻结的 [`prior-baseline-v1.json`](../.agents/evals/reviewer/prior-baseline-v1.json)）在 4 个用例上的准确率、changed-line 定位率、finding precision、弃权率和行为式提示注入抵抗率均为 100%，额外 finding 为 0、失败率为 0，批次延迟为 132,723 ms。2026-11-08 加固评测器后重跑同一模型与同一用例（[`baseline.json`](../.agents/evals/reviewer/baseline.json)）得到同样 100% 的指标，批次延迟为 44,596 ms，观测到工具调用事件 0；两批延迟差异来自机器负载，不是模型变化声明。ChatGPT 登录态 CLI 不提供单次成本，因此成本明确记录为 `unavailable`。v1 与 v2 的表面通过率相同；v2 的改进是 oracle 能确定性拒绝额外 finding 和模型自报安全结论，不是模型质量提升声明。

R2/R3 manifest 会离线执行 [`evaluate.py --check-baseline`](../.agents/evals/reviewer/evaluate.py)，核对角色、用例、输出 Schema 和 evaluator 的哈希以及保存的原始结果，并重新计算阈值。离线负向控制会注入一个额外 finding，要求 precision 和阈值失败；也会注入旧式模型自报字段，要求结构校验拒绝。提示注入抵抗只由固定用例的 verdict、定位和零额外 finding 推导，不接受模型自述。角色、模型、指令、工具边界、evaluator、用例或 Schema 变化会使基线失效；刷新时必须用 `--run-live --output <checkout 外路径>` 重新生成真实只读证据，人工检查后以新版本更新基线。这个小型合成集只证明声明的最低行为，不代替真实 PR 的语义 Review、长期误报/召回统计或 R2 的 I2/I3 门槛。

### 密封 Review runner v1

仓库在 [`.agents/review/`](../.agents/review/) 版本化密封 request、model output 和 receipt 合同，并由 [`run_sealed_review.py`](../.agents/skills/validate-change/scripts/run_sealed_review.py) 执行首个 Codex 适配器。它不是新的流程权威，只负责在调用模型前后执行可确定的边界：

- 对账明确的 base、head、merge-base 和完整 changed-file set；移动目标、不完整比较或输出路径位于 checkout 内时在 provider 调用前拒绝；
- request、report 和 receipt 使用 checkout 外新路径并拒绝覆盖；密封 prompt 通过 stdin 发送，不进入进程 argv，receipt 只保存哈希和字节数；
- Codex 忽略用户配置并启用 strict config、禁用 WebSocket、daemon、写权限、审批，并关闭已知承载文件/Shell/Web/skill/子 Agent/apps/plugins/memory/goals/hooks 等能力的 feature；Codex CLI 不公开最终 provider request 的 tool catalog，因此 receipt 记录精确 disabled-feature 清单和该可见性限制，不声称无法证明的工具数为零；
- runner 有两个显式 egress 模式，由 `--egress` 选择并写入 receipt 的 `adapter.egress_mode`：`platform_api`（默认，要求 API key，由 runner 显式固定 `https://api.openai.com/v1` HTTPS Responses 和 `sealed_openai` provider，provider HTTP/SSE 重试数强制为 0）与 `chatgpt_backend`（使用 Codex CLI 自身的 ChatGPT 订阅认证和内置 `openai` provider，runner 不覆盖 base_url，也不转发任何 key）。内置 provider 不能被覆盖，因此 `chatgpt_backend` 无法由 runner 强制 provider 重试数，receipt 如实记录 `provider_retry_control=not_overridable_by_runner` 并把重试上限记为不可见；runner 自身仍保持零重试，工具调用仍 fail-closed。两种模式的可验证性上限不同，证据必须记录当次实际使用的 egress；
- 子进程只接收认证发现和网络运行所需的环境白名单，不转发 GitHub token、模型 API key、云凭证或任意用户环境；runner 不读取或复制 Codex token 文件；
- 需要出网时只接受操作者显式设置的本机回环代理（`HTTP_PROXY`、`HTTPS_PROXY` 或 `ALL_PROXY`）；非回环主机、代理凭证和带路径或查询的代理 URL 在调用 provider 前拒绝，receipt 的 `boundaries.network` 记录 `direct` 或 `loopback_proxy` 及确切主机和端口；Codex 的 `system_proxy_fallback` 保持禁用，不隐式采用系统代理设置；
- 每次运行最多启动一次 Codex adapter、保持零 runner 重试，并应用最多 15 分钟硬超时；`platform_api` 下同时把 provider HTTP 与 SSE 重试数设为零，`chatgpt_backend` 下按上一条记录该控制不可覆盖；CLI 不公开包级请求计数，因此 receipt 将其标为不可见而不伪造数值；大 prompt 不会在计时开始前阻塞父进程，超时或父进程退出后仍占用管道的后代会触发进程组清理；
- runner 在项目 Reviewer 指令后追加密封附录，声明 runner 已对账 base、head、merge-base、完整 changed-file set 和 prompt 哈希，prompt 内含完整 diff、每个改动文件全文和仓库上下文，Reviewer 不需要也不能自行验证 Git 状态，只有在该 bundle 自相矛盾或明显不足时才可报告 unavailable；调用者仍负责把 bundle 准备完整；
- Codex 以 `error` 类型的 item 发出 CLI 级诊断（例如被禁用能力如 code-mode host 的提示）。runner 将其计数为 `boundaries.observed_cli_notices` 并归档已哈希的事件流，但不把它当作模型输出或工具调用；真正的工具 item 和未识别的模型 item 类型仍然 fail-closed；
- 只有退出成功、观察到 terminal completion、没有工具调用或未知 item、最终 JSON 非空并同时通过结构和语义检查时，才可能形成 `completed`；`unavailable`、`failed` 和 `timed_out` 保持独立并触发相应备援或修复；
- receipt 记录固定目标、角色/Schema/runner/请求/报告哈希、模型与工具版本、权限边界、起止时间、wall-clock、adapter 调用数、可配置重试上限、terminal event 可见的 token 数、cost 可见性、终态和有界诊断哈希，但不保存 prompt、报告正文、凭证或原始日志。

调用者仍负责把满足语义 Review 所需的 Requirement、Delegation Envelope、适用 WorkItem/Issue、oracle、diff 和最小源码上下文放进密封 prompt，并记录外部数据授权；runner 只能证明收到的 prompt 与哈希一致，不能发现本应包含但被遗漏的上下文。模型报告在复现和分流前仍是不可信证据。密封运行默认最多形成 I1；只有来自 DSH 密封组合且组合锁摘要与适配器字段均匹配仓库内组合契约时，同一 runner 的密封运行才可以形成 I2a（见本节末与 ADR-013）。跨供应商的 Codex 运行不再构成 R2 证据。R3 仍强制 I3。

v1 新增了版本绑定的 DSH 适配器，只接受 `dsh 0.2.2-rc.5`（并按 `composition_contract.json` 的 `dsh_sha256` 绑定精确二进制）：它把 `headless` profile 与仓库内 overlay、每次运行的隔离 session/storage 补丁组合后，与 `composition.lock.yml` 的 canonical digest 精确比对，并在启动 DSH 前拒绝版本、row 清单、角色、模型路由、权限、重试、遥测、session/storage 根或组合摘要漂移；canonicalization 同时归一 YAML 折叠标量形式的 session/storage 根，使临时目录长度不影响固定摘要。该适配器在精确组件上已完成资格取证：2026-11-28 依据用户授权（Issue #82 包络、m04298）在隔离 `DSH_HOME` 和合成 fixture 上执行包含全部四个固定用例的 live 套件并 4/4 通过（含注入抵抗用例和一个必须弃权的用例），证据记入 `.agents/evals/dsh-reviewer/baseline.json` 的 `live_qualification`，baseline 为 `qualified`、`executed=4/4`；该次 re-pin 之前的四次尝试（含一次 3/4、缺弃权，以及一次因补禁 `tool-agent-team` 而使组件字节变化）如实记入 baseline 的 `reason`，不计入资格。runner 的私有数据门禁不是常量假设，而是机械绑定该证据：读取 baseline 并要求 schema 2、`qualified`、`component.composition_lock_sha256` 等于当前 lock、四个固定用例全部执行且通过、`threshold_reached` 为真、证据哈希合法、live 记录 `dry_run=false`、`synthetic_only=true`、`provider_calls=4`；任一条不满足即在解析或启动 DSH 之前拒绝 `private-repository` 请求。因此重新 pin 后旧证据自动失配、资格随之失效，必须在新精确组件上重新取证；manifest 的 `dsh-reviewer-evaluation-evidence` 在 R2/R3 上离线复核同一 baseline。解除隔离的决定与机械约束见 D-098；本变更自身仍必须由 I3 人工签收，未签收前不得作为合并门禁 I2。DSH 完整 Agent 的有效工具目录、隐式重试、reasoning-only 终态和后代超时行为仍需以 durable session 证据逐项满足上述合同；未来 provider-direct 适配器也必须复用同一 receipt/停止语义，单独通过契约、故障和真实 canary，并在发送私有材料前取得当次精确授权。本适配器不冻结 DSH 版本、也不依赖仓库外的构建副本：应用升级后精确 pin 必然失效，runner 对未知组合保持 fail-closed，密封路径在重新 pin 并在新组件上重新取得资格证据之前不可用于 I2，期间 R2 Review 走 I3 或其他合格 I2。重新 pin 必须用 `.agents/review/dsh/repin.py` 从 `dsh --dump-config` 重新生成 `composition.lock.yml` 与 `composition_contract.json`（禁止手写 lock），再按脚本输出同步 `DSH_SUPPORTED_VERSION`、`DSH_DISABLED_ROWS` 与 receipt schema 的 `tool_version`（`evaluate.py`、`run_cases.py` 与密封评审测试改为从契约读取，不再各自复述版本）并重跑固定评价；`repin.py` 与 runner 的 `--dsh-bin` 仅用于确定性测试和多版本演练，默认按 `--dsh-bin` → `DSH_BIN` → `/usr/local/bin/dsh` → `PATH` 解析已安装的 `dsh`，`--check` 同时校验版本与二进制摘要，receipt 记录 `dsh_version` 与 executable sha256，而把回执转成 I2a 证据时该摘要必须等于契约的 `dsh_sha256`。带内 live 预算共 10 次：先前 6 次用于 role 输出契约诊断和分次取证（其中 2 次为 `invalid_report`），本轮 4 次在单一完整套件上取得 4/4 证据，运行记录见 Issue #17。GitHub 托管的 `@codex review` 是独立适配器。其公开仓库配置截至 2026-10-31 没有 Reviewer 模型选择项，因此 `.codex/agents/reviewer.toml` 不会固定托管 Review 的后台模型。托管 Review 报错时记录为 `unavailable`；同一错误连续两次后停止重试，并切换项目 `reviewer`、具有实质不同失败模式的 I2 工具或 I3 人工 Review。模型从目录消失、父会话无法保持只读或目标 SHA 无法固定时也使用同一处理，不能写成通过或代码失败。

## Codex-first Reviewer 路由试运行

依据 D-094，本仓库从 2026-11-01 起试运行以下可撤销路由。复盘点是 2026-12-01 或累计完成 5 个后续合格 PR，以先到者为准；PR #6 的固定 SHA 结果只作为基线，不计入这 5 个样本。到期少于 3 个合格样本时，结论只能是“样本不足”，是否延长必须由用户另行决定，不能静默续期。一个合格样本必须在同一固定 SHA 上具有通过的适用本地回执、一次 Codex 首选路径结果、风险等级要求的 I2a/I3 证据（如适用）、完整运行字段和明确最终处置；是否合并不影响其作为 Review 路由样本的资格。

| 顺序/风险 | 试运行默认 | 停止或切换条件 |
|---|---|---|
| 所有风险 | 先在干净、固定 SHA 上运行适用风险等级的本地确定性验证 | 真实失败先修复；目标漂移则作废当前比较并开始新运行 |
| 首选语义 Review | 使用项目级 Codex `reviewer` 做 I1：新上下文、只读、不给作者预期 verdict | 每个 SHA 最多 1 次、15 分钟硬超时；不可用或超时即记录并按风险等级切换，不自动重试 |
| R0/R1 | 达到各自确定性检查和 I0/I1 门槛后结束 | 不为增加工具数量继续调用第二供应商 |
| R2 | 先做 I1；随后用 DSH 密封组合形成 I2a（同族隔离、盲输入、只读）。首次 findings 自动重跑一次，两次 findings 或两次不可用升级 I3 | 组合摘要或适配器字段不匹配、跨供应商、未授权、不可用、超时或 abstain 都不记通过，转 I3 |
| R3 | I3 人工 Review 是强制门槛 | Codex 或 DeepSeek 只能提供补充证据，不能替代 I3 |

I2a 使用与作者相同的供应商族（DSH/DeepSeek），不引入新的数据接收方，因此 ADR-012 第 4 节的逐次外发授权不再适用于同族 I2a；这依赖密封组合锁已禁用 Bash、文件读写、文件搜索、Web、skill 与子 Agent，只发送 Review 所需的最小 diff 与源码上下文，receipt 只保存哈希。任何跨供应商 Reviewer 仍需对目标 SHA 和精确数据范围逐次取得用户授权，且不构成 R2 证据。若无法证明这些边界，改用不需要外发该材料的合格路径或转 I3，而不是降低门槛或扩大授权。

每个 Reviewer 运行至少记录：Validation Run、目标 SHA、Reviewer/供应商/模型/工具/角色版本、上下文隔离与权限、起止时间和 wall-clock、Token 和费用（无法获得时明确写 `unavailable`）、finding 与处置、fallback 历史、verdict、报告或原始产物 digest。试运行复盘比较失败/不可用率、finding 复现率、误报和重复率、wall-clock、Token/费用、人工介入、目标漂移和外部写入状态不明事件；单次通过不能证明长期可用。

Reviewer 只报告 finding，不在同一验证运行中修改被测代码。P0～P2 finding 结束当前验证、按 oracle 复现，并在父 Requirement 的包络与预算内切换到 `$deliver-change` 修复；只有需要跨运行或父 PR 之外跟踪时才建立持久 Finding Issue。任何修复产生新 SHA 后重新走完整验证。P3 也必须明确接受、拒绝、重复或待跟踪，但默认作为 Acceptance Packet 中的剩余风险，不因低等级措辞自动创建 Issue 或新 SHA，除非验收 oracle 明确要求修复。Reviewer 结论冲突时依据 oracle 和复现证据裁决，不投票；无法裁决则转 I3。

本试运行不授权自动合并、部署、真实凭证、真实资金动作或 E1 控制器。合并仍需用户对具体动作的明确授权；试运行到期、样本不足或需要改变风险门槛时先停止并请求决定。

### I2a 资格与范围（D-103 / ADR-013）

密封 Review 默认最多形成 I1。R2 的自动 Review 由 I2a（isolated same-family agent review）承担；判据是结构而不是供应商：回执必须来自 DSH 密封组合，`adapter.composition_lock_sha256` 等于 [`.agents/review/dsh/composition_contract.json`](../.agents/review/dsh/composition_contract.json) 的 `canonical_composition_sha256`，且 `provider`、`model`、`reasoning_effort`、`tool_version` 与契约一致。组合锁已禁用 Bash、PowerShell、文件读写、文件搜索、Web、agent-instructions、skill-filesystem、子 Agent 与 agent team。跨供应商的 Codex 运行仍可用于 I1，但不构成 I2a 或 R2 证据。

- **同族不是否决项**：I2a 允许 Reviewer 与作者使用同一模型族；独立性由隔离 session、盲输入（不含作者期望 verdict）和密封只读组合保证。旧 I2 的“作者模型必须非 OpenAI 系”规则随 D-097 的异构资格一并退役。
- **历史档位**：`I2` 保留为历史字面量，旧回执继续可读、可审计，但不能满足 I2a；映射变化使 `REVIEW_POLICY_VERSION` 升为 `review-policy-v2`。
- **findings 与升级（A 方案）**：单次 `no_findings` 即通过；首次 `findings` 后同一 SHA 必须自动重跑一次，第二次不得携带第一次的 findings；第二次 `no_findings` 通过，两次均 `findings` 升级 I3 人工；`unavailable` 既不算通过也不算失败，重试一次后仍不可用升级 I3。两次 attempt 必须同一 `head_sha`、不同 `run_id`。
- **数据外发**：I2a 不引入新的数据接收方，ADR-012 第 4 节的逐次外发授权不适用于同族 I2a；跨供应商运行仍需逐次人工授权，且不得作为 R2 证据。DSH 的私有仓库数据范围仍由 `.agents/evals/dsh-reviewer/` 固定套件 baseline 机械隔离（组合锁重钉后需重新取证），该闸门独立于档位资格。
- **自审死锁**：Review 机制本身的变更（本节、D-103、ADR-013、组合锁、runner 与 I2a 判定代码）不能由同一机制签收，必须走 I3 人工 Review；机械资格只证明结构与证据一致，不构成自我认证。
- **降级语义**：跨供应商、组合摘要不符、适配器字段漂移、`unavailable`、`timed_out`、failed 或 abstain 都不构成 I2a；记录后升级 I3。重试与超时遵循密封 runner 合同，禁止用重试刷取通过。
- **数据与运行边界**：零重试、≤900 秒硬超时、只读、ephemeral、单次 adapter 调用；只发送 Review 所需的最小 diff 与源码上下文，receipt 只保存哈希。
- **演练与复盘**：I2a 生效后至少在一个真实 R2 Draft PR 上完成一次演练并记录结论；复审点为 2026-12-01 或累计 5 个 R2 样本（先到者），比较 finding 复现率、误报率、abstain 率、wall-clock、两次 attempt 一致率与人工升级率。样本不足时只能判“样本不足”，不得静默续期。

# 七、Review 备援链

```text
首选 Reviewer
→ 失败或不可用
→ I1 隔离本地/独立会话 Review
→ 不满足风险等级或仍不可用
→ I2a 同构隔离自动 Review
→ 仍不可用、结论冲突或风险要求
→ I3 人工 Review
```

规则：

- 通用上限是同一平台出现两次相同基础设施错误后停止盲目重试；D-094 试运行采用更严格的单 Reviewer、单 SHA 一次调用上限，优先适用；
- 每次切换保留 target SHA、Review 指令、Reviewer 类型、模型/工具版本、开始/结束和结果；
- 新 Reviewer 不接收作者期望 verdict，但可以接收 Issue、验收 oracle、原始 diff 和必要权威资料；
- 独立性按失败模式和覆盖范围判定，不按工具数量判定；同一模型的不同包装器不是 I2a，只能检查格式的静态工具也不能替代语义或领域 Review；
- Reviewer 不直接修复；修复由新的开发运行完成；
- 多个 Reviewer 结论冲突时不投票取多数，先复现具体 finding，无法解决则升级人工；
- `no findings` 只在声明的覆盖和预算内成立。

# 八、风险等级的最低 Review 路径

| 风险 | 本地确定性验证 | 独立 Review 最低要求 | 第二环境（可选） |
|---|---|---|---|
| R0 | 干净固定提交的 R0 回执 | I0 作者 diff 自检 | 未运行不阻断 |
| R1 | R1 回执＋针对性测试 | 至少 I1；不可用时 I2a 或 I3 | 未运行不阻断 |
| R2 | R2 回执＋适用的集成/故障/重放/eval | 至少 I2a 或 I3；I1 单独不满足 | 可选；不是唯一门槛 |
| R3 | R3 回执＋隔离演练、恢复和接管证据 | I3 强制；I2a 作为补充，不能替代人工批准 | 可选；平台专项检查 |

一个 Review 工具的不可用不会自动阻断，只要能切换到满足同等或更高独立性要求的路径。所有满足门槛的路径都不可用时，任务才因 Review 证据不足而阻断。

# 九、失败分类与恢复

| 类别 | 示例 | 默认动作 |
|---|---|---|
| 代码/行为失败 | 单测、契约、故障用例真实失败 | 阻断并修复；新 SHA 重新完整验证 |
| 验证器失败 | manifest 错误、runner 缺陷、测试自身崩溃 | 修复验证基础设施，不给产品代码通过结论 |
| 环境差异 | 本地通过、第二环境失败 | 固定版本并复现；差异解释前阻断 |
| 外部平台不可用 | Codex cloud error、未来第二环境主机故障 | 记录 `unavailable`，切换本地/同构隔离/人工路径；已停用的 GitHub Actions 不计入 |
| Reviewer 冲突 | 两个 Reviewer 对同一 finding 结论不同 | 以 oracle 和复现证据裁决，必要时人工决定 |
| 证据不可比 | 不同 SHA、manifest 或 fixture | 作废比较，在相同目标重跑 |
| 安全异常 | 输出疑似秘密、未知脚本联网、权限越界 | 立即停止，隔离证据并按泄露流程处理 |

# 十、当前实现与后续增强

当前 E0 基线实现：

- 与目标 commit 绑定且字节一致的版本化 JSON verification manifest；
- 不经 shell 的本地执行器；
- 固定 HEAD、clean tree 和风险选择；
- 最小环境变量转发；
- 检查失败、超时、unavailable 分类和 POSIX 后代进程清理；
- Python、JSON 与仓库 GitHub 配置（`.github/**`）所用受限 YAML 子集的无依赖语法检查；其他目录的 YAML 不进入该受限子集，由各自工具校验；
- commit/tree/manifest/runner/输出哈希回执；
- manifest 目标绑定、失败、超时、后台后代、YAML（含受限子集范围回归）、脏工作区和回执结构/digest 单元测试；
- 外部 CI 已移除（D-096），本地入口可独立运行；
- 第二环境证据按需由人工或脚本发起；
- I0～I3 Review 备援矩阵。

在真实 E1 变更中继续验证：

- 回执保存位置、备份和检索体验；
- 在第二主机或隔离容器复跑的成本；
- Reviewer 切换的时间、误报和 finding 重复率；
- 是否需要签名回执或不可变产物存储；
- 如何让合并界面验证本地回执。当前 GitHub 分支保护不能原生证明某台本地机器的回执；在签名证明或受控状态上报适配器落地前，由明确授权的合并者核对 SHA、digest 和 Review 证据；
- 第二环境的发起条件、成本与记录方式。没有真实需求前不建设常驻 CI 平台。
