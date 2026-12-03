# ADR-013：退役异构 Review 资格，R2 改由同构隔离 Agent 评审（I2a）

| 字段 | 内容 |
|---|---|
| 状态 | `ACCEPTED`（用户于 2026-11-20 确认方向与实施路径，见「状态变更记录」） |
| 日期 | 2026-11-18 |
| 决策人 | 项目用户（2026-11-18 m00315「异构审核不可靠，但并非需要人工审核，可以在同构下使用其他 agent 审核，减少注意力是核心诉求」；m00322 选择 A 方案：单次 findings 自动重跑一次，两次一致才升级人工） |
| 关联决策登记项 | D-103（方向已确认；`AGENTS.md` 与 `doc/06` 属 D-100 的 L2 锁文件，按三阶段机制独立同步，见「实施和验证」） |
| 修订的 ADR | ADR-012 第 4 节（I2 逐次数据外发授权）对本 ADR 的 `I2a` 不再适用；ADR-012 的合并包络条款继续有效 |
| 被替代于 | 无；本 ADR 替代 D-093、D-094、D-097、D-098 中关于异构资格的条款 |

## 背景

Issue #60 的原始需求是「移除流程中对另外一个 AI 的需求」。其来源会话
`session-d4b3f43d-8749-4b53-9652-d736ff247314`（2026-11-08 → 11-16）记录了该形态
的成本：144 个 `VR-i2-*` run id、20 轮 final/hardening 密封评审、14 次授权询问，
反复因 Codex CLI 1,048,576 字符上限报 `input_too_large` 整轮作废，且每次机械失败
都消耗一份绑定 head SHA 的外发授权。

按原需求形成的方案（R2 收为 I3 人类签收）会带来第二个成本：每个 R2 变更都占用一次
人工注意力，与「减少注意力」的核心诉求相反。用户因此修订需求：**保留自动评审，
但取消异构资格**，改用同构（同一模型族）的另一个 Agent 实例评审。

关键观察：该会话里真正昂贵的是**装配一个跨供应商审查运行**——第二家供应商的
额度、CLI 输入上限、seed 隔离、资格 baseline 漂移、逐次数据外发授权。这些成本
全部来自「异构」，而不是来自「密封评审」本身。

## 决策驱动因素

- 人工注意力应花在顶层需求、验收、敏感风险与不可逆动作上，而不是每个 R2 的例行复核；
- 评审结论必须可复现：资格判定不能依赖会漂移的供应商 baseline；
- 独立性应由**结构**保证（密封组合、盲输入、只读、独立会话），不依赖供应商差异；
- 不得改写历史：已发出的 `I2` 回执保持有效；
- 不得外扩数据外发范围。

## 决定

### 1. 退役异构资格，保留密封评审

异构资格相关资产删除：`I2_SUITE`（`i2-heterogeneity-v1`）、
`CODEX_I2_BASELINE_REL`、`DSH_I2_BASELINE_REL`、`codex_i2_qualification_problem`、
`dsh_i2_qualification_problem`、`.agents/evals/i2-reviewer/` 及其 manifest 检查。

保留 `.agents/evals/dsh-reviewer/`：它约束的不是评审档位，而是**私有仓库代码能否
进入 DSH 请求**的数据边界。该 baseline 绑定精确的 `composition_lock_sha256` 并记录
四个固定用例的实跑结果，组合锁重钉时必须重新生成，因此不随供应商版本漂移；
`run_sealed_review.py` 仍以它作为 `private-repository` 数据范围的隔离闸门。

密封评审机制保留：`.agents/review/`（request、receipt、output 合同与 `dsh/` 组合锁）、
`.agents/skills/validate-change/scripts/run_sealed_review.py` 及其测试、
`manifest.json` 的 `sealed-review-runner-tests` 检查。

### 2. 新增 `I2a`，准入条件由结构而非供应商证明

`I2a`（isolated same-family agent review）的资格条件是**密封组合固定**，而不是
"来自另一家供应商"：

| 条件 | 机械核对方式 |
|---|---|
| 同族 | `receipt.adapter.name == "dsh"`；Codex 适配器不再被接受为 R2 证据 |
| 组合固定 | `receipt.adapter.composition_lock_sha256` 等于 `.agents/review/dsh/composition_contract.json` 的 `canonical_composition_sha256` |
| 盲输 | 组合锁已禁用 `tool-fs`、`tool-fs-search`、`web`、`agent-instructions`、`skill-filesystem`、`tool-subagent`；评审进程无法读取作者会话或工作树之外的上下文 |
| 只读 | 组合锁禁用 `tool-bash`、`tool-pwsh`、`tool-plugin-manager` 与文件写入工具；`receipt.execution.adapter_invocation_count == 1` |
| 结构化 | `receipt.result.verdict` ∈ {`findings`, `no_findings`, `unavailable`}，findings 绑定文件与行 |
| 适配器一致 | `receipt.adapter` 的 `provider`、`model`、`reasoning_effort`、`tool_version` 与组合契约的 `provider`、`model`、`reasoning_effort`、`dsh_version` 相等 |
| 可复现 | 资格证据来自固定组合摘要，不来自会漂移的外部 baseline |

### 3. 必需 Review 映射

| 风险 | 必需 Review | 变化 |
|---|---|---|
| R0 | I0 作者自检 | 不变 |
| R1 | I1 隔离上下文 Review | 不变 |
| R2 | **I2a 同构隔离 Agent Review** | 由「I2 异构」改为「I2a 同构隔离」 |
| R3 | I3 人类 Review | 不变 |

`I2` 保留为历史档位字面量：历史回执继续合法，但**不能**满足 `I2a` ——
`I2a` 要求 §2 的组合摘要与适配器字段，历史 `I2` 回执没有这些字段。

### 4. findings 升级规则（A 方案）

| attempt 1 | attempt 2 | 结果 |
|---|---|---|
| `pass` | 不重跑 | `I2a` 成立 |
| `findings` | `pass` | `I2a` 成立，保留两份回执；不一致计入 `verdict_agreement` |
| `findings` | `findings` | 升级人工 |
| `unavailable` | 备援一次 | 仍不可用则升级人工（不计通过、不计失败） |
| `findings` | `unavailable` | 升级人工 |

两次 attempt 必须绑定同一 `head_sha`，且第二次不得携带第一次的 findings；
不同 SHA 视为新评审，不是重跑。

### 5. 数据外发

`I2a` 使用与作者相同的供应商族（`dsh`），不引入新的数据接收方，因此
ADR-012 第 4 节的逐次外发授权不再适用于 `I2a`。该豁免仅限同族适配器：
任何跨供应商评审仍需逐次人工授权，且不构成 R2 的通过证据。

## 被否决的备选

- **R2 收为 I3 人类签收**：完全自动可满足，但每个 R2 占用一次人工注意力，与核心诉求相反。
- **保留异构、只修授权与重试语义**：不解决根因（CLI 输入上限、baseline 漂移、跨供应商装配成本）。
- **R2 降为 I1**：违反 `AGENTS.md` 第 5 节，属于实质降低门槛。
- **复用 `"I2"` 字面量表示同构评审**：历史回执为异构运行且缺组合字段，复用会使证据语义不可判定。

## 后果

正面：R2 保持自动；资格判定不再依赖会漂移的外部 baseline；装配成本从"跨供应商运行"
降到"固定组合 + 一次模型调用"；人工注意力只消耗在 R3 与两次一致的 findings 上。

负面：同族模型盲区相关，`I2a` 通过不等于缺陷不存在；同族评审与作者共享同一类推理
失效模式；findings 后多一轮修复循环，`queue_age_p95` 会变差。

残余风险：同族同盲。缓解不是换模型（那会回到不可复现），而是证据绑定与
`verdict_agreement` 度量。

另有一项过渡期漂移：`AGENTS.md` §5 与 `doc/06` 的 L2 文本要等 D-100 三阶段
同步后才能写 `I2a`；在此之前，机械判定（`review.py` 与验收包）已按 `I2a` 执行，
而 L2 文本仍写 `I2`。这不降低门槛——`I2` 回执没有组合摘要，在机械判定下只能算
`I1` 并因此被 R2 拒绝——但读者可能误以为旧的异构资格仍然有效。

## 实施和验证

同一变更内完成：`review.py` 的档位与映射（`REVIEW_POLICY_VERSION` 升为 v2）、
`build_acceptance_packet.py` 的 `REQUIRED_REVIEW`/`TIER_RANK`/`review_tier`/
`load_reviews`、`drills.py` 的档位、异构资格资产的删除、`doc/08`、`doc/09` §六、
`doc/README`、`manifest.json` 与相关测试。

### L2 同步（已完成，2026-11-22）

`AGENTS.md` 与 `doc/06` 属 D-100 的 L2 锁文件（`.agents/policy/l2-policy.lock.json`）。
本 ADR 按三阶段机制独立同步：

1. **登记**（PR #70）：锁记录 pending `8670583dbd64002545d7c9c58c40f1ca4ddf6fdf0a424a4a79f7e4b6f65137e3`，`confirmed_by skyold`、`decision_refs [ADR-013]`、`issue #60`；
2. **内容**（PR #71）：`AGENTS.md:71/90/91/144` 的 `I2` 判据改为 `I2a`，`doc/06:139` 的 D-091 补 I2a 说明、`:150` 新增 D-103 行，bundle 同步两个哈希；
3. **结算**（PR #72）：pending 提升为封存摘要，`locked_at 2026-11-22`，`decision_refs` 追加本 ADR。

锁现在封存 `8670583d…`，L2 文本与已合并的代码一致；后续任何 L2 修改仍须重新走
「登记 → 内容 → 结算」，不得与锁同时移动。

负向测试必须存在：

- `I2` 回执不再满足 R2；
- 缺 `adapter.composition_lock_sha256` 或摘要不等于组合锁的 `I2a` 回执被拒；
- `adapter.name == "codex"` 的回执不被接受为 R2 证据；
- 第二次 attempt 携带第一次 findings 被拒（非盲）；
- 单次 findings 不升级人工，两次 findings 升级；
- `unavailable` 既不计通过也不计失败。


## 状态变更记录

| 日期 | 状态 | 依据 |
|---|---|---|
| 2026-11-18 | `PROPOSED` | Issue #60 合同修订；用户 m00315 修订需求、m00322 选择 A 方案 |
| 2026-11-20 | `ACCEPTED` | 用户确认 I2a 方向、I3 人工 Review 路径与后续 L2 三阶段同步（m00824「确认 1 和 2」）；本 ADR 随 PR #61 提交，合并后生效 |

`ACCEPTED` 只表示决策生效；L2 文本同步、I3 Review 与合并授权仍是各自独立的动作。

## 状态注记（2026-11-28，Issue #82 重钉）

- 密封组合从 DSH `0.2.2-rc.1` 重钉到 `0.2.2-rc.5`：`canonical_composition_sha256 = e09c8704…73d1`（旧 `8b807d45…`），`composition_contract.json` 记 `dsh_sha256 = 61647349…66af`、`max_tokens = 64000` 不变，禁用的 row 由 30 增至 31；旧 pin 指向的 rc.1 二进制只存在于已删除的临时目录，干净 clone 无法解析。
- rc.5 新增的 `tool-agent-team` 是模型可见的 spawn 面，overlay 已把它与 `tool-subagent` 等行一并固定为禁用；否则密封会话可以自行开子 Agent，盲评审与只读边界都会失效。该发现来自本 Issue 的首轮密封 I2a。
- 四个固定用例在新组合上重跑并 4/4 通过（含必须弃权的用例），`.agents/evals/dsh-reviewer/baseline.json` 已按新组件重写并记录四次尝试的历史；只有 4/4 那次计入资格。
- 本 ADR 的 I2a 判据未变：同族允许，资格由组合锁摘要、适配器身份一致性、二进制摘要三者共同构成。`dsh_sha256` 的相等性在生成 Acceptance Packet（`i2a_qualification_problem`）与 `review_evidence.derive_sealed_evidence` 时强制执行，版本字符串本身不再足以扩展资格。
- 仍未完成：`doc/06` 的 D-098 行仍写 `0.2.2-rc.1`，属 L2 文件，须走登记 → 内容 → 结算三阶段独立变更。
