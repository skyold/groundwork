# 新人入门：这套系统是什么，怎么用

| 文档项 | 内容 |
|---|---|
| 文档定位 | 面向新加入者的通俗导读：这套工程治理设施保证什么、由哪些部件构成、一次需求如何走完，以及新人第一天可以做什么 |
| 状态 | 生效；仅作既有约束的通俗解读，不创设任何新规则 |
| 更新日期 | 2026-11-28 |
| 上位文档 | [AI 开发、验证与工程治理运行模型](08_ai_development_operating_model.md)、[本地验证与独立 Review 韧性](09_local_verification_and_review_resilience.md)、[仓库级 Agent 指令](../AGENTS.md) |

# 一、一句话

它不负责让 AI 更聪明。它让 AI 干的活**可查、可停、可追责**。

如果只记住一句：**在这里，"我觉得没问题"不算证据，能被人重算一遍的东西才算。**

# 二、三个部件

把 AI 开发想象成一条流水线。常见做法是：你交代任务，它交代码，你凭感觉看两眼；出了问题以后，谁也说不清哪一步错了。本仓库在这条流水线上加了三样东西。

| 部件 | 通俗说法 | 代码位置 |
|---|---|---|
| 账本 | 谁在什么时候干了什么、结果如何，按顺序追加记录，不可原地改写 | `src/groundwork/control_plane/store.py`（SQLite 单写者状态库） |
| 独立工位 | 每个任务在自己的工位上改文件，不会踩到别人的改动 | `src/groundwork/control_plane/worktrees.py`（git worktree） |
| 闸机 | 想过关必须交证据；证据不齐就停在原地，不会"大概没事"放行 | `.agents/skills/deliver-change/scripts/verify_repo.py`（本地验证入口）与 `src/groundwork/control_plane/review.py`（Review 强度判定） |

三者缺一不可：只有账本没有闸机，就是一本好看的日记；只有闸机没有账本，事后无法解释任何决定。

# 三、一次需求是怎么走完的

假设你说："把这个 bug 修一下。"主干的八步如下。这里省略了建分支与记录 base SHA、Delegation Envelope 与 Work Graph 的细化、作者自检、finding 的复现去重分流，以及关闭与重开的追加记录；完整步骤以 [AGENTS.md 第 4 节](../AGENTS.md) 为准。

1. **立合同。** 先确认三件事写清楚了：要什么结果、怎么算成功、不许碰什么。没写清就被判"不准入"，任务原地不动。判定由 `.agents/skills/deliver-change/scripts/intake_readiness.py --issue <N>` 执行，退出码 0 才表示准予进入；退出码 1 是不准予或需人判断，退出码 2（不可用）永远不算通过。
2. **领工牌。** 任务领一个 Claim，相当于带租约的工牌。租约一过工牌自动失效，避免任务卡死还占着位置。
3. **开工位。** 只有手持有效工牌，才能开一个独立工位。绝不在 `main` 上直接动手。
4. **动手。** 引擎在工位里干活。它可以是确定性的桩（用于演练故障），也可以是真实 `git apply` 的补丁引擎。
5. **提交候选并开 Draft PR。** 先有固定的 head commit 与指向它的 Draft PR，后续证据才有可绑定的对象。
6. **在干净固定 SHA 上出回执。** 跑统一验证入口，产出回执文件。回执必须落在**代码仓库之外**：路径写在仓库里会在预检阶段直接失败（exit 2，根本不生成回执）。工作区不干净或 HEAD 不是请求的那个 commit 时，回执结果是 `invalid_target`，这时才是一项检查都不跑。
7. **找人复核。** 复核绑定同一个 commit，按风险等级决定谁来看：小改动作者自检即可；普通改动要"没参与写代码的上下文"来看；敏感的至少 I2a 隔离自动评审，或 I3 人工评审；涉及真实资金与实盘的强制 I3 人工签字，不能用 I2a 补位。
8. **验收包与人来拍板。** 生成验收包（Acceptance Packet）：固定 SHA、回执摘要、验证了什么、没覆盖什么、怎么回滚，写进 PR。生成脚本已存在，但它只产出 Markdown、不写回 PR；PR 正文由交付方按 [AGENTS.md 第 4 节](../AGENTS.md) 填写。**最终验收与合并由人执行**，E1 控制器的自动闭环仍是后续实现目标。

至于"禁止越权"：合并、部署这类动作只有人能按。在被扫描的 `src/`、`.agents/skills/*/scripts/` 与验证清单（见 §七）范围内，`.agents/skills/deliver-change/scripts/check_autonomy_boundary.py` 会按名称与字面量拦截合并、下单、提币，拦截 `git push`、`gh pr merge`，以及 `kubectl`/`helm`/`docker push`/`terraform apply` 这类部署调用，越权写法会被直接判失败。

# 四、回执：为什么"我说测过了"不算数

作者自报"我测过了"是 I0，也就是自检，不算独立验证。所以要的是**别人能复算的证据**。

回执里记录的是：哪个 commit（40 位哈希）、跑了哪些检查、每项耗时与输出摘要、用的什么 Python 与 git 版本，以及整体结论。它的摘要值再写进 PR 正文。

好处很直接：三天后有人问"这版真的测过吗"，不用回忆，把回执拿出来重算一遍摘要，对得上就是真的，对不上说明有人改过内容。

# 五、状态不止两种，而且分三层

普通 CI 只有通过和失败。这里有三个不同的层面，新人最常犯的错就是把中间那种当成绿灯。

**第一层：单项检查的状态（四种）**

| 状态 | 含义 |
|---|---|
| passed | 真的跑通了 |
| failed | 真的跑挂了 |
| timed_out | 超时未跑完，按不通过处理 |
| unavailable | 跑不起来（环境缺依赖、快照取不到等），同样按不通过处理 |

**第二层：整份回执的状态（三种）**

| 状态 | 含义 |
|---|---|
| passed | 选中的检查全部通过。要成为正式回执还需四项：没用 `--allow-dirty`、运行前工作区干净、运行后仍然干净、目标在运行期间没漂移；四项全满足才 `final_gate_eligible=true` |
| failed | 任一项 failed / timed_out / unavailable 都会把它收敛成 failed |
| invalid_target | 目标不合法：工作区不干净或 HEAD 不是请求的那个 commit——这种情形一项检查都不跑。目标在运行**期间**漂移也会判成它，那时检查其实已经跑完了 |

这一点必须记住：**单项 `unavailable` 在回执整体上等同失败、不放行**。但它不等于代码真的坏了——按 [本地验证与独立 Review 韧性](09_local_verification_and_review_resilience.md)，不可用触发备援，或由工程师批准一份有时限的例外。真正"既不算通过也不算失败"的语义属于第三层的 Review 结论。

**第三层：Review 结论（三种，外加阻塞）**

| 结论 | 含义 |
|---|---|
| pass | 复核通过 |
| findings | 有发现项，必须处理并重新复核 |
| unavailable | 评审器不可用：不算通过也不算失败，重试一次仍不可用就升级到人工 |

若没有任何合规等级的 reviewer 可用，Review 状态是 `blocked`。把"评审器没响应"当成"评审器没意见"，是这套系统里最典型的事故起点。

# 六、第一天可以自己跑的三条命令

```bash
# 1. 看这套设施当前是否健康（约 3 分钟；今天 R1 选 18 项、清单共 20 项，另 2 项仅 R2/R3；以 manifest 为准）
python3 -B .agents/skills/deliver-change/scripts/verify_repo.py \
  --risk R1 --target HEAD --output "/tmp/my_receipt_$(date +%s).json"

# 2. 看唯一可跑的端到端业务样例（只读，无资金副作用）
python3 -B scripts/run_g1_slice_demo.py \
  --fixture examples/g1_readonly_slice/fixture.json \
  --decision REQUEST_MORE_EVIDENCE \
  --reason "newcomer smoke test" --replay

# 3. 看策略基线有没有被人偷改过
python3 -B .agents/skills/deliver-change/scripts/check_l2_policy.py --json
```

第 1 条如果报 `working tree is dirty`，那不是 bug：工作区不干净时它**拒绝出具正式回执，连一项检查都不跑**，这串文字出现在回执 JSON 的 `gate_error` 里（终端只看到整份 JSON，没有单独的一行提示）。先 commit 或 stash，再重来。回执文件是独占创建的，同一路径跑第二次会直接报 `receipt output already exists`，所以上面用了带时间戳的路径（或先删旧文件）。

# 七、它明确不做什么

这一节最容易被误解，务必读完。

- 它不会自动合并代码，也不会自动部署。合并与部署需要人类对该动作的明确授权。
- 它不认识任何交易密钥、资金接口或下单能力；在被扫描的范围内，相关名称与字面量在静态检查层面就会被拦。
- 它不保证业务正确。它保证的是**过程可追溯、失败不放大**；策略好不好是另一件事。
- 产品侧目前只有只读切片样例。产品阶段的 G0 闸门尚未关闭，所以"能跑"不等于"能上实盘"。
- 越权检查有两重局限：只扫 `src/`、`.agents/skills/*/scripts/` 与验证清单，`tests/`、仓库根 `scripts/`、`examples/` 不在扫描面内；且它是名称与字面量匹配，刻意混淆（拼接、编码、间接调用）可以绕。它是刹车片，不是防弹玻璃。

# 八、几个常见误解

**"红灯太吵了，能不能跳过？"** 没有跳过开关，这是刻意的。所有检查都是 fail-closed：宁可停下，也不放行。真觉得某项检查错了，应当通过独立 Issue 修正检查本身，而不是在本地绕开它。

**"我自己写、自己看一遍，算独立验证吗？"** 不算，那是 I0 自检。独立验证要求换上下文、绑死那个 commit、只读，并且**不告诉 reviewer 你希望的结论**。

**"改个文档也要走整套流程？"** 要，但级别取决于文档性质。没有权威含义的文档按常规改动（R1）走，代价是一次本地验证加一次独立 Review；章程、风险、自治、验证与 Review 政策这类规范文档属于 R2，最低要 I2a 或 I3，因为改它们会改变"什么算通过"。本文件只是导读，不改变任何风险分类。

**"状态库放项目目录里行不行？"** 不行。状态库必须在 checkout 之外且用绝对路径，否则会被当成仓库内容一起提交与回滚（实现见 `src/groundwork/control_plane/README.md` 与 `store.py` 的 `UnsafeDatabasePath`）。

# 九、三句心法

1. **失败时默认不加风险。** 出问题的第一反应是停下，而不是"再试一次看看"。
2. **结果不明时先对账，不许重试。** 外部操作超时意味着"不知道成没成"，得去查；盲目重试会写两次。
3. **作者自检不是独立验证。** 包括让 AI 检查自己刚写的代码。

# 十、读完往哪走

- 想知道规矩为什么这么定：[仓库级 Agent 指令](../AGENTS.md) 与 [项目章程](00_project_charter.md)。
- 想知道这套治理怎么运转：[AI 开发、验证与工程治理运行模型](08_ai_development_operating_model.md)。
- 想动手验证一次改动：[本地验证与独立 Review 韧性](09_local_verification_and_review_resilience.md)。
- 想理解机制与策略为什么分层：[ADR-011](adr/ADR-011-generic-substrate-and-project-policy-layering.md)。
- 想知道当前哪些决定还没定：[决策登记册](06_decision_register.md) 与 [交付路线图与准入闸门](05_delivery_roadmap_and_gates.md)。
- 想看全部文档顺序：[文档导航](README.md)。
