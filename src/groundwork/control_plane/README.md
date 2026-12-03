# 控制状态库、worktree 生命周期与 run 记录（E1 证据 2、3 与 5）

本包是 E1 本地控制器的持久化与工作区边界：纯标准库的 SQLite 状态库、单活动
实例锁、Work Graph、唯一 Claim 与租约、预算计数、closure policy、operation
key，从记录 base SHA 创建和维护的临时 worktree，以及绑定固定 base SHA 的 run
记录（阶段转换与产物摘要）。它不联网、不写 GitHub、不读取环境变量或凭据，也不
实现 Issue 选择、开发 Agent 调度或 GitHub 写回（这些属于后续证据）。除
`worktrees.py` 调用本地 `git` 外，其余模块不启动进程。

## 边界

- 数据库与锁文件必须位于 checkout/worktree 之外；相对路径或 checkout 内路径
  直接拒绝（`UnsafeDatabasePath`）。
- 单活动实例：`ControllerInstance` 对 `<db>.lock` 取非阻塞 `flock`，
  第二个实例以 `ControllerInstanceLocked` 失败。
- 所有写操作在一个 `BEGIN IMMEDIATE` 事务内完成；失败整体回滚，不留半成品。
- worktree 只能由 `WorktreeManager` 创建和清理：路径必须是绝对路径、位于已登记的
  worktree 根内且在 checkout 之外，不得是符号链接；删除不使用 `--force`，脏工作区、
  已跟踪或未跟踪改动、被忽略文件（`--ignored=matching`）、HEAD 漂移都使删除失败并
  保留现场。
- 每次 git 调用都以 `GIT_NO_REPLACE_OBJECTS=1` 与 `--no-replace-objects` 拒绝
  `refs/replace/*` 改写对象含义，并以 `-c` 中和仓库级配置：`core.hooksPath` 与 `core.attributesFile`
  指向空设备、`core.fsmonitor=false`、`submodule.recurse=false`；base 树里声明
  `filter=` 的 `.gitattributes`、仓库本地 `filter.*.smudge/clean/process` 配置以及
  ``$GIT_DIR/info/attributes`` 中的 filter 声明都会被识别并拒绝（且在第一次 `git status`
  之前检查，因为 status 本身会执行 clean filter），避免 checkout 触发器、fsmonitor 或
  外部 filter 启动进程或访问网络。
- 创建成功的 worktree 在其 gitdir 内写入所有权 marker（claim id、分支、base SHA）；
  `verify`/`record_head`/`remove` 只认这个 marker，因此无法把一个既有 worktree
  冒充成控制器创建的 worktree 再删除。
- `events`、`closure_events`、envelope 与 WorkItem 行由 SQLite 触发器保证
  不可被 `INSERT OR REPLACE` 重写；已冻结（`frozen=1`）的 envelope 既不可更新
  也不可删除。运行事实用追加或新版本表达。
- WorkItem 的授权列（`issue_class`、`closure_authority`、`closure_policy`）在创建后
  不可更新：授权只来自登记时与已冻结 envelope 的交叉校验。
- `runs`、`run_transitions`、`run_artifacts` 同样只追加：run 的身份列不可更新，
  终态 run 不可再改，阶段与产物行不可更新或删除（含 `INSERT OR REPLACE`）。

## Schema v2

证据 9 的关闭/重开实现不改变 schema：该变更落地时 `SCHEMA_VERSION` 仍为 2，没有新增迁移（当前版本为 3，见下节「Schema v3」）。operation key
与 `ClosureEvent` 的关联保存在既有 `operations.result_json` 的版本化
`local_consumption` 封装（`version`、`event_id`、`event_kind`、`operation_key`）以及
追加式 `events` payload 中，`closure_events` 表不新增列。
回滚方式是对本 PR 做单提交 revert：本地 kind、operation 结果与事件 payload 都是追加
数据，schema 未变，无需逆向迁移；revert 后的旧代码读取同一 v2 库不会遇到未知版本。

| 表 | 作用 |
|---|---|
| `schema_migrations` | 已应用版本与时间；代码版本低于库版本时 fail-closed |
| `requirements` | Requirement 标识、版本、合同 digest |
| `envelopes` | Delegation Envelope：risk_ceiling、容量、预算、允许的 issue class、closure authority 与预授权 policy、冻结时间 |
| `work_graphs` | Requirement 下的 Work Graph，绑定同一 envelope |
| `work_items` | 工作项、issue_class、从 envelope 交叉校验得到的 closure_authority/policy 与状态机（PLANNED→READY→CLAIMED→IN_PROGRESS→VALIDATING→RESOLVED→CLOSED） |
| `claims` | run 身份、base SHA、分支、worktree、租约与状态（active/expired/released） |
| `budgets` | 按 (envelope, run, kind) 唯一的原子计数与上限 |
| `closure_events` | 预授权 class 的关闭记录（唯一权威）；operation key 由 `operations` 结果中的 `local_consumption` 封装与 `work_item.closed` 事件 payload 关联，不新增列 |
| `operations` | 外部副作用与本地转换的幂等钥匙与 pending/unknown/reconciled/succeeded 状态 |
| `events` | 追加式审计日志 |

迁移 1 建立 v1 状态库，迁移 2 追加 run 记录（`runs`、`run_transitions`、
`run_artifacts`、`run_budgets`）及配套审计触发器。Issue #42 的证据 4 不修改 schema：
该变更落地时 `SCHEMA_VERSION` 保持 2，也没有新增迁移（当前版本为 3，见下节「Schema v3」）。v2 触发器已经机械保证`成功必有 head`
（`runs_succeeded_needs_head` 拒绝把 running 行改成 succeeded 且 head_sha 为空），
身份不可变（`runs_identity_immutable` 冻结 `model_identity`、
`role_package_version`、`toolset_version`、`base_sha` 等列），终态不可改写
（`runs_finished_no_update`），行只追加（`runs_no_replace`/`runs_no_delete`）。
v1/v2 数据库原地升级，已有行保留。

## Schema v3：L2 策略门禁

迁移 3（Issue #77）只做两件事：`runs` 增加可空列 `l2_policy_digest`，以及两个触发器
（`runs_policy_digest_shape` 要求值存在时为 64 位小写十六进制，
`runs_policy_digest_immutable` 拒绝任何 UPDATE）。没有表重建、没有列删除，历史 run 的该列为
NULL 且不阻断回读或后续阶段。

`policy_gate.py` 是纯标准库的只读加载器：重算六个受约束 L2 文件的摘要、与
`.agents/policy/l2-policy.bundle.json` 逐条比对、再与
`.agents/policy/l2-policy.lock.json` 的 sealed 或已登记 `pending` 摘要比对。文件缺失、摘要
不符、未知键、路径非法、schema 版本是布尔值或策略包文件集合被缩窄时抛
`PolicyGateRejected`；它没有跳过开关，不读环境变量，也不接受 root 重定向。
`ControlStore.start_run` 在写任何行之前调用它：拒绝时零行写入，接受时把摘要写入
`runs.l2_policy_digest` 并记入 `run.started` 事件（含 `l2_policy_accepted_by`，取值
`sealed` 或 `pending`，以及 `l2_policy_source`，取值 `checkout` 或 `detached`）。
`ControlStore(..., policy_root=...)` 只为测试与临时 worktree 指定另一棵受约束树：当 checkout
自身带 `.agents/policy/l2-policy.bundle.json` 时，脱离的 policy root 直接被拒（
`PolicyGateRejected`），因此干净的策略树不能替被篡改的 checkout 背书；被引用的树仍须满足
自己的锁。


| 表 | 作用 |
|---|---|
| `runs` | 一次执行的身份（Requirement/Envelope/Graph 版本、WorkItem、claim、固定 base SHA、agent 角色、引擎与版本、`model_identity`/`role_package_version`/`toolset_version`、prompt digest、允许的权限）与终态（succeeded/failed/cancelled/timed_out/crashed/partial）；触发器要求 succeeded 必须有 40 位 head SHA，终态行及其身份列不可再改 |
| `run_transitions` | 执行内阶段序列（started→implementing→validating→reviewing→handing_off），`(run_id, seq)` 唯一、只追加 |
| `run_artifacts` | 产物摘要（diff/test_log/receipt/report/patch/transcript/other 的 SHA-256），`(run_id, label, sha256)` 唯一、按 label 幂等 |
| `run_budgets` | 终态时冻结的预算快照（每个 kind 的授权上限与已消耗值），`(run_id, kind)` 唯一、只追加 |

索引 `claims_one_active_per_work_item`（`WHERE state='active'`）与
`UNIQUE(work_item_id, run_id)` 是「同一 WorkItem 只有一个活动 Claim」和
「同一 run 重复 claim 幂等」的机械保证。run 记录不改变 Claim 语义：一个 `run_id`
仍可在不同 WorkItem 上持有 Claim，`claims.run_id` 上没有全局唯一约束。

## Claim 与租约

- `claim(work_item_id, run_id=..., base_sha=..., branch=..., worktree=..., lease_seconds=...)`：
  WorkItem 必须处于 READY；同一 run 重复调用返回同一 `claim_id` 且不新增行。
  Claim 只受 WorkItem 状态与租约约束，不查询、不改写 run 记录。
- `heartbeat(claim_id, lease_seconds=...)` 只延长、不缩短租约（取
  `max(现有到期时间, now+lease)`）；已过期则先把 claim 置为 expired 再以
  `ClaimExpired` 失败（该状态写入可见）。
- `take_over(claim_id, run_id=..., ...)` 只允许在租约确实过期后由不同 run 接管，
  接受 CLAIMED/IN_PROGRESS/VALIDATING/CHANGES_REQUESTED 等 claim 拥有的状态并保留
  工作项进度（不把 IN_PROGRESS 重置为 CLAIMED）；旧 claim 记为 expired，新 claim
  为 active。一次接管只追加一条 `claim.taken_over` 事件，payload 记录被接管的
  `previous_claim_id` 与 `previous_state`，以满足「每个成功写操作恰好一条事件」。
  接管是 Claim 层操作：它不读取、不终止、不改变旧 run，也不因旧 run 的存在而拒绝
  新的 `run_id`；旧 run 仍以 running 状态留在记录中，直到它自己的执行者调用
  `finish_run`。接管演练属于 Issue #38 的非目标。
- `active_claim(work_item_id)` 返回该 WorkItem 当前的活动 Claim（没有则为 `None`）。
- `release_claim(claim_id, run_id=..., reason=...)` 在单事务内把活动 Claim 置为
  `released` 并追加 `claim.released` 事件；只有当前租约持有者才能释放：run_id 必须
  匹配且 `utc_now() < lease_expires_at`。同一 run 重复释放幂等且不重复追加事件；
  已过期 Claim（含租约已过但状态仍 active 的遗留行）抛 `ClaimExpired`。遗留行只能由
  controller/human 经显式 `take_over()` 接管，或由内部维护入口
  `_cleanup_expired_claim()` 清理——后者把行置为 expired 并只追加一条
  `claim.expired`，不创建继任 Claim。
- 租约时间由调用方给出，控制器不实现后台时钟；过期判定发生在调用时。

## 预算

`increment_budget(envelope_id, run_id=..., kind=..., amount=...)` 在单事务内读-判-写；
上限来自已冻结 envelope 登记时写入的 `budget`（未冻结的 envelope 不能消费预算，
抛 `EnvelopeNotFrozen`）。超过上限时整体回滚并抛 `BudgetExhausted`，计数不变；
envelope 未授权该 kind 时抛 `BudgetLimitMismatch`，调用方不能自带或替换上限。
预算计数按 `(envelope_id, run_id, kind)` 隔离，只受 envelope 冻结状态、授权 kind 与
上限约束；它不查询 run 记录，也不校验 claim 租约或 run 所属 envelope。run 记录里的
`run_budgets` 只是终态时的被动快照，不参与预算判定。

## Closure policy

closure authority 与 policy 先由 `register_envelope(..., allowed_issue_classes=...,
closure_authority=..., closure_policies=...)` 写入 Delegation Envelope，再在
`add_work_item(..., issue_class=..., closure_authority=..., closure_policy=...)` 时
按 envelope 交叉校验（未显式给出时继承 envelope 的 authority）：issue class 必须在
envelope 允许列表内；envelope 为 `human` 时不得委派 `agent` authority，也不得带
policy；envelope 为 `agent` 时必须携带 envelope 预授权的 policy。登记后授权列不可改。
`close_preauthorized(work_item_id, policy=..., evidence_digest=..., evidence=...,
requester=..., operation_key=..., claim_id=..., disposition='completed')` 只从数据库读取预登记值，
不接受调用方自报 authority：仅当登记为 `agent`、issue class 在
`PREAUTHORIZED_ISSUE_CLASSES` 内、policy 匹配登记值（当前仅
`agent-implementation`）、`disposition='completed'`、证据 digest 非空、结构化证据形状
合法且 WorkItem 处于 VALIDATING/RESOLVED 时允许关闭。关闭必须携带结构化
`evidence`：`head_sha`（40 位小写 hex）、`parent_pr`（正整数）、`oracle_id` 与
`receipt_digest`（64 位小写 hex）必填，`review_receipt_digest`（64 位小写 hex）可选，
任何缺失、多余或形状非法字段一律 `ClosureDenied` 且零写入；规范化后的证据同时进入
operation payload digest 与 `work_item.closed` 审计 payload。关闭事务还要求
`evidence_digest` 与规范化 evidence 的 `receipt_digest` 完全一致，因此
`closure_events.evidence_digest` 被 operation payload digest 间接绑定；不一致时
`ClosureDenied` 且零写入。`operation_key` 是必填的稳定身份，缺失或空白
直接 `ClosureDenied` 且零写入（也不会顺手创建 operation 行）。requester 授权、
operation key 的 namespace、kind、payload digest 与状态检查、活动 Claim 收尾以及
CLOSED 写入集中在 `ControlStore._close_preauthorized_work_item()` 的同一个
`BEGIN IMMEDIATE` 事务内；`ControlStore` 不再暴露无 requester/无 operation 检查的
公开关闭入口。存在活动 Claim 时必须传入该 Claim 的 `claim_id`，关闭事务会同时把它
置为 `released` 并追加 `claim.released` 事件；未传或传入其他 Claim 时抛
`ClaimConflict` 且零写入。其余情况 `ClosureDenied` 或 `OperationConflict` 且零写入。

## Operation key

外部副作用先 `begin_operation(key, kind=..., payload=...)`：同 key 同 payload 幂等返回，
不同 payload/kind 抛 `OperationConflict`。结果未知时 `mark_operation_unknown`，
必须先 `reconcile_operation(outcome=...)` 才能推进；`unknown` 未对账前
`complete_operation` 抛 `OperationNotReconciled`。未知 key 抛 `UnknownRecord`。

## Worktree 生命周期

`WorktreeManager(store, checkout_root=..., worktree_root=..., git_executable="git")`
管理一个 Claim 的临时工作区，事实只来自追加式 `worktree.*` 事件：

- `create`：Claim 必须 active；checkout 必须干净（含未跟踪与被忽略文件）且其
  toplevel 与登记的 checkout 一致；记录的 base SHA 必须可解析、是当前 HEAD 的祖先，
  且等于 Claim 上记录的 base SHA；分支名、分支存在性、目标路径存在性和在 checkout
  外/根内/非符号链接均先校验；分支名还须先通过 `git check-ref-format --branch`，格式非法时在写入任何意图前失败；base 树、git 目录 `info/attributes` 与仓库本地 filter
  配置均不得声明 checkout filter；verify 与 remove 在调用 status 前重复检查。
  执行 `git worktree add` 前先在数据库旁的侧车意图日志写入一条 pending 创建意图：
  `<db_path>.worktree-intents/` 下每个 claim+kind 一个 JSON 文件（claim、work item、
  目标路径、分支、base SHA、创建时间、状态与失败/关闭原因），写入以临时文件 +
  fsync + `os.replace` + 目录 fsync 原子落盘，目录级 `flock` 跨进程互斥；关闭记录
  移入 `closed/` 长期保留，schema v1 与迁移均不变；
  每条 `worktree.created` 必须关闭该 Claim 的有效 pending 意图，没有 pending 的创建
  事实（含直接写入的事件）一律按伪造拒绝，不存在无意图创建的兼容路径；意图不占
  事件流，成功创建恰好追加一条 `worktree.created`。崩溃或
  记录失败后重试会按 Git 实态续做（目录已在且 HEAD==base 则补记 created；只有分支
  在 base 则重建后补记，补记前重新核对实际 HEAD 与分支，被并发推进时保留意图并要求
  显式对账；两者都无则把意图标记为 abandoned（failed）后重新创建；目录已在但缺少与 Claim 相符的所有权
  marker 时保留意图并要求显式对账，不会认领外部 worktree）。已有目标目录早于本次
  调用，补记 created 失败时保留该目录与 pending 意图并失败关闭，绝不删除；只有本次
  调用实际执行并成功的 `git worktree add` 才允许在失败清理时删除。add 之后必须 HEAD==base
  且分支名相符，否则只删除刚建的 worktree 并失败；本地分支保留在磁盘上以便审计。
  成功后写入所有权 marker；add 结果不明确时只在目标已带该 marker 时才清理，否则保留
  pending 意图进入显式对账，绝不删除无法证明由本次调用创建的目录。
- `verify`：只读分类为 `active`/`missing`/`dirty`/`drift`/`unknown`，附带记录值与
  实际 HEAD，不修改状态库；缺少或与记录不符的所有权 marker 归为 `unknown`。
- 内容级证据：每次创建与 head 推进都记录一个 `evidence_digest`，覆盖 HEAD、分支、
  `git status -z` 原文、索引快照、每个 tracked 条目的 tree 记录与文件内容（含可执行位、
  符号链接、缺失与非常规文件）以及 git 目录 attributes 的字节。`verify` 在 status 干净后
  仍比较该摘要，内容与记录不符即判 `dirty`；`remove` 在摘要缺失或不符时拒绝；迁移前
  写入的、没有摘要的旧事件按 `unknown` 与拒绝移除失败关闭。git 前缀参数固定
  `core.fileMode=true`、`core.trustctime=true`、`core.checkStat=default`、
  `core.ignoreStat=false`、`diff.ignoreSubmodules=none`，但判定以内容摘要为准，因此
  `core.trustctime=false`、`core.fileMode=false`、`core.ignoreStat=true` 这类本地配置
  或陈旧 stat 缓存无法把改动伪装成干净。
- `record_head`：只接受恰好等于当前 HEAD、且是记录 head 后代的完整 40 位小写 SHA；
  记录一次 `worktree.head_recorded` 事件；存在 pending 移除意图时拒绝推进（先取消意图）。
- `remove`：只清理记录路径一致、所有权 marker 相符、HEAD 与分支未漂移、无已跟踪/
  未跟踪/被忽略改动的 worktree；执行前先在侧车意图日志写入 pending 移除意图，
  成功后分支与提交保留并追加 `worktree.removed`。若崩溃发生在 Git 删除之后，重试看到
  pending 且目录已消失时，先用 `git worktree list --porcelain -z` 确认 Git 不再登记该路径才补记 removed（路径按字节比较，特殊字符不会被 C 引用误判）；仍登记或查询失败
  则保留 pending 并要求显式对账。目录在无 pending 时消失仍一律停止：缺失的目录不是
  安全移除的证据。没有前置 pending 移除意图的移除一律被拒绝，既有事件流里
  出现无意图的 removed 视为伪造并 fail-closed。
- 事实事件按 `created → head_recorded* → removed` 状态机校验，并与意图表联立：
  created 必须关闭一个路径/base 相符的有效 pending 创建意图、唯一且最先，无 pending 的
  created 直接 fail-closed；head 必须逐次前进且与记录的 previous head 相符，removed 必须
  关闭 pending 移除意图、恰好一次且在创建之后；意图只能 pending → closed/failed 单向
  关闭，关闭记录移入 `closed/` 长期保留，被外部删除时事件链因缺少支撑而 fail-closed；
  乱序、伪造或缺少意图支撑的事件链 fail-closed。

每个成功写操作恰好追加一条事件（pending 意图写入侧车日志，不占事件流）；
失败路径保留 pending 意图并记录失败原因，同样不追加事件。git 调用使用参数数组、固定最小
环境（无继承代理/凭据/GPG/编辑器配置）、无 shell、无网络和硬超时。

## Run 记录

- `start_run(run_id, ...)`：先重算并接受 checkout 的 L2 策略摘要（见「Schema v3」），
  拒绝时零写入；随后要求 WorkItem 存在；若给出 `claim_id`，要求 claim 为 active、
  同 WorkItem、同 `run_id` 身份与同 `base_sha`（不匹配时在写 run 前失败，零写入）。
  版本号一律从数据库读取，调用方不能自带。身份字段校验
  格式（`base_sha` 为 40 位小写 SHA，`prompt_digest` 为 64 位小写 SHA-256），
  `allowed_permissions` 取白名单（`none` 只能单独出现）并原样记录；权限是否可用仍由
  调用方与 envelope 决定，run 记录不据此授权。身份字段与事件文本拒绝常见秘密形态；
  从库内读取并复制进 run 的 Requirement/Envelope/Work Graph 身份在写入前再校验一次，
  升级前遗留的秘密形态数据因此失败关闭而不是进入 run 记录。Requirement、Envelope、
  Work Graph 的登记入口与预算 kind 同样拒绝秘密形态；旧 v1 预算 kind 在写入计数器或
  终态快照前复验。重复 `run_id` 抛 `DuplicateRecord`。`model_identity`、
  `role_package_version`、`toolset_version` 为必填身份字段，写入后由触发器冻结。
- `record_run_transition(run_id, state=..., detail=...)`：只允许对 running 的 run
  追加下一个阶段，`seq` 在事务内取 `MAX+1`，并发调用仍连续唯一；阶段必须严格
  前进（`started`→`implementing`→`validating`→`reviewing`→`handing_off`，允许
  跳过但不能重复或后退，raw SQL 也由触发器拒绝）。
- `finish_run(run_id, status=...)`：只允许六种终态之一且只能发生一次；`succeeded`
  必须带 40 位 `head_sha`，其余终态可选。终态之后阶段与 finish 都被拒绝
  （`InvalidRunTransition`）。终态在同一事务内把 envelope 授权的每个预算 kind 及其
  已消耗值写入 append-only 的 `run_budgets` 作为记录快照；快照不参与预算判定，也不
  要求与 envelope 声明全等（历史 kind 只做秘密形态校验）。
- `record_run_artifact(run_id, label=..., kind=..., sha256=...)`：先按
  `(run_id, label, sha256)` 查询既有记录，命中即幂等返回（kind 不同抛
  `ControlPlaneError`）；未命中才要求 run 为 running。摘要不同则作为新产物追加，
  不覆盖历史；终态后新增产物抛 `InvalidRunTransition`，raw SQL 也由触发器拒绝。
- `run_record(run_id)` 在单个事务快照内读取 run、阶段、产物与预算快照，返回
  `RunDetail(run, transitions, artifacts, budgets)`；
  `runs_for_work_item(work_item_id)` 按开始时间列出该 WorkItem 的全部 run。
- 记录层只保存事实，不判断产物是否正确、不代替 Review，也不写回 GitHub；
  `take_over` 不产生 run 事件，接管演练不在本 Issue 范围内。

本地关闭/重开转换使用明确的本地 kind：`closure.local-close` 与
`closure.local-reopen`，不会写入 `closure.github-close`/`closure.github-reopen`。
`github-*` kind 只能由外部适配器在实际写入前 `begin_closure_operation()` 创建；本地
方法只在该 operation 已由适配器记为 `succeeded`，或 `unknown` 经查询对账为
`reconciled` 且结果为成功后消费它，并在同一本地事务里写入版本化
`local_consumption` 封装（`version`、`event_id`、`event_kind`、`operation_key`），
绝不自行把远端 operation 标成成功。只有该封装中的 `event_id` 同时满足「事件存在、
属于同一 Work Item、且事件审计 payload 的 `operation_key` 与 operation key 一致」
才算已消费；外部响应顶层即使带有 `closure_event_id`/`reopen_event_id` 也不被信任。
消费时不覆盖适配器记录的远端响应：原 `result_json` 原样嵌套在 `external_result` 下
（如 GitHub Issue 编号、查询证据），与本地 `work_item_id`、`local_consumption` 等
关联字段共存；只有适配器未记录结果时才省略该字段。

## Closure policy, reconciliation and reopen（E1 证据 9）

`closures.py` 把自动关闭限制在预授权 class（`PREAUTHORIZED_ISSUE_CLASSES` 与
envelope 预登记 policy）：`close_preauthorized()` 只接受 controller/human 请求者，
creator 身份单独不能关闭。关闭与重开都要求稳定 `operation_key`，并在同一事务内把
key、事件与 operation 结果一起写入；无 key 或空白 key 抛 `ClosureDenied` 且零写入。
关闭 key 必须是 `closure:<work_item_id>:<token>`，重开 key 必须是
`reopen:<work_item_id>:<token>`（token 仅限字母、数字、点、下划线、连字符）；
前缀扫描只处理完整满足「当前 Work Item 前缀 + 一个 token」的记录，因此 WorkItem id
含冒号时（如 `a` 与 `a:b`）不会互相混淆或阻断。

同 key 重试幂等：若该 key 已成功证明过一次关闭/重开，且当前状态仍与那次转换的效果
一致（关闭重放要求 Work Item 仍为 `CLOSED` 且该关闭事件仍是其最新生命周期事件；
重开重放要求仍为 `READY`、该重开事件仍是其最新生命周期事件，且其后没有同一 Work Item
的状态事件——`work_item.transitioned`/`work_item.claimed` 等，即使状态已回到 `READY`，
例如 `READY→PLANNED→READY`），重试返回原结果
（关闭返回原 `ClosureEvent`，重开返回 `READY`）且不追加事件；若其后发生过反向
生命周期事件或其他状态转换，旧 key 抛 `OperationConflict` 而不是返回已被推翻的
成功结果。同 key 携带不同证据、policy/reason 或指向其他 Work Item 时抛
`OperationConflict`。`begin_closure_operation()` 对同一 key 已
`succeeded`/`reconciled` 且 kind 与 payload digest 一致的 operation 直接返回原记录，
即使 Work Item 已 `CLOSED`；适配器丢失响应后可安全重试，不会得到 `ClosureDenied`。
新 key 仍要求可关闭状态，携带不同 evidence 仍抛 `OperationConflict`。
关闭结果未知时先 `begin_closure_operation()` →
`record_closure_unknown()` → `reconcile_closure()`；只有用于证明本次关闭的 operation
必须成功，pending/unknown 仍阻断，已终结为 failed 的历史尝试不阻断另一个独立成功的
新 operation。begin、unknown、reconcile 与最终关闭路径都核对请求 key 的 operation
`payload_hash` 与 `payload_digest({"work_item_id": ..., "policy": ..., "evidence": ...})`；
关闭路径先按终态与消费状态分类：已带版本化 `local_consumption` 标记的历史关闭和
`reconcile=failed` 的尝试不参与新关闭的 payload 冲突（close → reopen 后携带新
`head_sha`/`receipt_digest` 的再次关闭不被旧证据阻断），pending/unknown 与尚未被消费的
外部成功仍 fail closed。用通用 `begin_operation()` 伪造其他 Work Item/policy 的合法
key/kind 会在对账或关闭时以 `OperationConflict` 拒绝。同一 Work Item 若存在同 payload、已 `succeeded`
或经对账确认成功、但尚未被版本化 `local_consumption` 标记消费的外部 operation，新 key 关闭抛
`OperationConflict` 并返回该 operation 的 key，调用方必须复用原 key；同 key 重放还
校验最新 `work_item.closed` payload 的 `operation_key` 与当前 key 一致，指向其他 key
的历史关闭不能被冒认。关闭事务在同一 `work_item.closed` 审计 payload
中持久化 `requested_by`（`ClosureRequester.identifier`）、`requester_kind`
（`ClosureRequester.kind`）与规范化 `evidence`，同 key 重试不会新增该事件；`closure_events` 仍是唯一
权威关闭记录，其 operation key 关联保存在 `operations.result_json` 的
`local_consumption` 封装与事件 payload，
未引入 schema v2 迁移。

`reopen_work_item()` 只对已有 `ClosureEvent` 的 `CLOSED` Work Item 按
`REOPEN_POLICIES`（父候选拒绝、回归证据）重开为 `READY`；重开前必须验证该 Work Item
的最新生命周期事件是 `work_item.closed` 且其 `closure_event_id` 等于选中的最新
`ClosureEvent`，否则 `ClosureDenied`。通用 `transition_work_item()` 禁止直接进入
`CLOSED`（抛 `InvalidWorkItemTransition`），`CLOSED` 只能由上述受控关闭事务写入。追加
`work_item.reopened` 事件（含 `operation_key` 与 requester 身份），原有 closure 事件
保持不变；本地重开 operation 使用 `closure.local-reopen` kind，旧 `github-*`
operation 只有已被外部适配器写为成功或经对账确认成功后才被消费。重开 operation 的
payload 固定为 `payload_digest({"work_item_id": ..., "reason": ..., "evidence_digest": ...})`，
外部适配器必须以同一 payload 开启；消费前更换 `evidence_digest` 抛
`OperationConflict`。重开事务扫描完整 `reopen:<work_item_id>:` 命名空间：其他 key 的
pending/unknown 外部重开分别以 `OperationConflict`/`OperationNotReconciled` 阻断本地
新 key，未消费的外部成功要求复用原 key，已失败或已消费的历史 operation 才跳过。底层 `_reopen_closed_work_item()` 不公开，并在事务内再次验证
`ClosureRequester` 与 `AUTHORIZED_CLOSURE_REQUESTER_KINDS`；creator 直接调用同样
`ClosureDenied` 且零写入。仍被持有的活动 Claim 继续阻断重开，正常
`claim → work → close(claim_id) → release → reopen` 生命周期由测试覆盖。

## Acceptance handoff（E1 证据 12）

`mark_ready_for_acceptance(work_item_id, pr_url=..., head_sha=..., packet_digest=...)`
只在「持久化事实核验通过且 WorkItem 处于 VALIDATING/RESOLVED」时才追加一条
`work_item.ready_for_acceptance` 事件。核验读取事件日志中最新的 verification
（`work_item.verification_recorded`）、Review（`work_item.review_recorded`）与
Acceptance Packet（`work_item.acceptance_packet_recorded`）事实，要求它们与同一
head SHA 和 packet digest 绑定，且每条事实指向的 run 都属于该 Work Item、状态为
`succeeded` 且 head SHA 一致；调用方自传的门禁字符串不能替代这些持久化事实。每条
事实还必须绑定同一 run 上的产品事实：verification 对应 label `verification-receipt`、
kind `receipt`，Review 对应 `review-report`/`report`，Acceptance Packet 对应
`acceptance-packet`/`report`，且 artifact 的 sha256 与事实 digest 完全相同；artifact
只能在 run 仍 running 时写入，之后冻结，因此记录顺序必须是
`record_run_artifact → finish_run → record_*_fact`。没有该绑定的事实（包括升级前写入
的旧事实）在写入与读取路径都失败关闭，事件本身仍保留为历史。事件
绑定 Draft PR URL、40 位 head SHA 与 64 位 packet digest，并携带从 1 开始递增的
`version`；Work Item 在被标记后出现生命周期事件（transition/claim/close/reopen）
时旧标记失效，新候选以 `supersedes=<上一事件 id>` 追加新版本。存在活动 Claim 时标记
额外绑定 `claim_id`：Claim 被 release、租约过期或被接管后该标记立即失效；只要该 Work
Item 曾有过 Claim，没有活动 Claim 时就不允许写入新标记（必须先重新 claim）。读取路径
还会按「标记写入时刻之前」的事实重新核验，因此事后追加的、属于另一候选的事实不会
追溯改写旧标记，而升级前没有 artifact 绑定的旧标记直接不可读。
`handoff_record(work_item_id)` 只返回最新仍有效的标记（失效后返回 `None`）。无生命
周期事件时，相同事实重复调用幂等返回原记录，不同 head 或 digest 抛
`HandoffConflict` 且零写入。标记只表示“等待人工验收”，不授予合并、部署、凭证或
下单能力；边界脚本 `check_autonomy_boundary.py` 对控制面与交付脚本做失败关闭的
静态扫描。

## Review 证据派生

`review_evidence.py` 是 Review 事实的可信来源派生层，只接受两种输入，其余一律抛
`InvalidReviewInput`、不猜、不降级：

- `derive_sealed_evidence(receipt, report_bytes, *, composition, head_sha, base_sha,
  author_run_id, reread=None)`：密封 DSH I2a 回执加它交付的报告字节。校验 receipt
  `schema_version==1`、`status=="completed"`、`result.diagnostic_code=="completed"`；
  适配器必须是 `dsh`，`composition_lock_sha256` 必须等于传入契约的
  `canonical_composition_sha256`（当前是 `.agents/review/dsh/composition_contract.json`
  的 e09c8704…73d1），provider/model/reasoning_effort/tool_version 必须与契约一致，
  且回执的 `adapter.executable_sha256` 必须等于契约的 `dsh_sha256`；
  `boundaries.sandbox=="read-only"`、`approval_policy=="never"`、观测到的工具调用为 0；
  target 的 head/base/merge_base 必须分别等于本次评审对象，`complete_comparison` 为真、
  `changed_files` 非空且不重复；reviewer run id 不得等于作者 run id（同族允许，同
  session 不允许）。报告字节必须与 `result.report_sha256`/`report_bytes` 一致，JSON
  `schema_version==1`、verdict 与回执一致；`findings` 的 file/line/title 经 NFKC、
  空白折叠与 casefold 归一化后去重，重复、超过 5 条、`no_findings` 却列 findings、
  `findings` 却为空、`unavailable` 一律拒绝。传入 `reread` 时在校验后重读报告，字节
  变化抛 "the review report changed while it was being read"（读写重检）。
- `derive_human_evidence(approval, *, head_sha, base_sha, author_run_id)`：人工 I3 批准
  记录，要求 `tier=="I3"`、`decision=="approved"`、head/base/author run 与本次一致、
  reviewer 非空且不等于作者 run、`approval_ref`/`approved_at` 非空、report digest 为
  64 位 hex。

派生结果是不可变 `ReviewEvidence`（`tier`、`verdict`、`head_sha`、`base_sha`、
`author_run_id`、`reviewer_id`、`report_digest`、归一化 `findings`、可选
`receipt_digest`/`composition_digest`/`approved_by`，`approved` 仅在
`no_findings`/人工批准时为真）。`verify_evidence(evidence, *, risk, head_sha, base_sha,
author_run_id)` 是读取路径的重检：绑定漂移即拒，档位弱于 `REQUIRED_REVIEW[risk]`
（R0→I0、R1→I1、R2→I2a、R3→I3）即拒，因此派生当时的结论不能被搬到另一个 SHA 或
另一个 risk 上复用。该模块只做纯计算，不读文件、不发网络、不起进程。

## 测试

`python3 -B tests/run_control_plane_tests.py`（manifest 检查 `control-plane-tests`，
R1/R2/R3 必需）。测试覆盖迁移与回滚、单实例、冻结包络、并发 claim、租约与接管、
并发预算、envelope 级容量、closure 拒绝零写入、operation payload 绑定、Claim
release 与 `claim → work → close → release → reopen` 生命周期、operation key、审计
触发器（含 raw SQL 的 REPLACE/UPDATE 绕过尝试）、v1→v3 升级与 schema 版本固定为 3
（raw SQL 造不出无 head 的成功，也改不动 identity 三列）、L2 策略门禁的接受与拒绝路径
（`test_policy_gate.py`：篡改后零行写入、摘要不可更新、历史 NULL 行可读、控制面摘要等于
`check_l2_policy.py --print-digest`）、run 身份/阶段/终态/产物、
并发阶段序号、预算快照与 append-only 触发器（含 raw SQL 的 REPLACE/UPDATE/序号跳跃
绕过尝试），以及「接管不终止旧 run、Claim 语义未变、权限与预算判定未变」三条裁剪
回归，并静态断言本包没有网络/子进程导入与环境变量读取；`test_worktrees.py` 用真实
临时 git 仓库覆盖创建、脏工作区（含被忽略文件）、不安全路径、仓库 hook 不执行、
base 树/git 目录/本地配置中的 filter 声明被拒、所有权 marker、五态 verify、head
推进、幂等对账与安全删除（不误删并发推进的分支）、等长改写与可执行位变化在
`core.trustctime=false`/`core.fileMode=false`/`core.ignoreStat=true` 下仍被判脏、
无摘要旧事实的失败关闭，并静态断言 `worktrees.py` 是唯一使用 `subprocess` 的模块、
不启用 shell、git 配置已中和 hooks/fsmonitor/filter 并固定 stat 语义；
`test_review_evidence.py` 覆盖密封回执与人工批准的派生、组合锁/适配器身份/只读边界/
target 绑定/作者 run 冲突/报告字节与 verdict 不一致/归一化重复 finding/读写重检等
拒绝路径，以及 `verify_evidence` 的绑定漂移与档位不足。

## 已知限制

- 单机单实例；不做分布式选主，跨主机互斥依赖文件系统语义。
- 触发器只能约束同一数据库内的一致性；拥有数据库文件直接写权限的进程可以绕过
  触发器伪造完整行或审计事件。记录身份、阶段前进与快照写入由 `ControlStore` 方法在同一
  事务内校验，直接 SQLite 写入不在信任边界内。
- Work Graph 只记录结构与状态，不实现 E2 的队列排序或 E3 的自主领取。
- 一个 Claim 最多记录一个 worktree；重试或恢复需要新的 Claim 或人工对账。
- run 记录只覆盖状态与摘要；开发 Agent 适配器、GitHub 写回和 Acceptance Packet
  仍未接入（E1 证据 4 及以后）。
- `READY_FOR_ACCEPTANCE` 只记录交接事实；本包不执行合并、部署或凭证操作。
