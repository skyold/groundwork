# ADR-019：控制器运行时从首个消费项目迁出，由 Groundwork 唯一承载

| 字段 | 内容 |
|---|---|
| 状态 | `PROPOSED` |
| 日期 | 2026-12-06 |
| 决策人 | 待项目所有者 skyold 确认；提案人：开发 Agent |
| 关联决策登记项 | 暂无。`doc/06` 仍是未确认的 L2 派生骨架，登记推迟到该骨架经所有者确认之后，按 L2 三步机制独立提交 |
| 修订的 ADR | 无。本 ADR 不修改 ADR-014、ADR-015、ADR-016 的任何「决定」，也不授予任何新权限 |
| 被替代于 | 无 |

> 本文是提案。确认之前，其中的归属判断、顺序和风险评估都不构成规范、授权或阈值。本文自身不改变风险等级、Review 要求或合并权限，也不修改首个消费项目（`3tcapital`）的任何文件。

## 背景

Groundwork 抽取自它的首个消费项目 `3tcapital`（README「来源说明」）。ADR-014、ADR-015 处理的是 **E（`.agents/` 下的规则、脚本、检查器）** 的分离：E 有独立版本，消费项目以固定版本快照消费它（ADR-015 §3 做法 a，所有者尚未确认），C3 把消费项目的 `.agents/` 内 E 路径改为只读。

但 **控制器运行时**（`src/<package>/` 下的 `control_plane/`、`engines/`、`drills.py`）不在这条线上。以下是 2026-12-06 在本机两个检出里核对到的事实。

### 已核对的事实

1. **E 路径集合不含 `src/`。** `.agents/substrate.manifest.json` 的 `e_paths` 是 `.agents/` 下的若干目录与文件、`.claude/skills`、`.codex`、`.github`、`CLAUDE.md`。控制器源码既不在 E 内，也不属于任一 L2 槽位。
2. **现有 ADR 没有覆盖它的迁出。** 在 `3tcapital` 的 ADR-014、ADR-015 全文中按 `control_plane`、`控制器`、`src/` 搜索，没有命中；C3 原文只涉及 `.agents/`。这是关键字检索，不是逐条通读，所有者复核时请以通读为准。
3. **两边各有一份，且已在漂移。** 两个仓库的 `src` 下都是 22 个 Python 文件，`control_plane/` 的文件清单相同。按标识符归一化（`three_t_capital`→`groundwork`、`3T Capital`→`Groundwork`）后：
   - `store.py`、`review.py` 逐字相同；
   - `worktrees.py` 有约 425 行差异，**Groundwork 领先**：差异是 ADR-016 引入的固定 SHA 验证 worktree（Groundwork 的提交 `b1c947b`、`5f1fdc6`），加上对不可信树的 `core.protectHFS/protectNTFS` 设置；
   - 其余模块未逐个核对。
4. **Groundwork 还有 `3tcapital` 没有的部分。** `src/groundwork/frontdesk/` 与 `tests/frontdesk/`。
5. **首个消费项目的验证清单绑定了这些代码。** `3tcapital` 的 `.agents/verification/manifest.json` 里，`control-plane-tests`、`engine-adapter-tests`、`drill-tests` 三项分别运行 `tests/run_control_plane_tests.py`、`tests/run_engine_tests.py`、`tests/run_drill_tests.py`；清单对它们的描述把它们称为 E1 的 evidence 4、evidence 10 等。`control-plane-tests` 在本机实测约 139 秒，清单超时为 120 秒（`3tcapital` Issue #127）。
6. **产品切片与控制器无引用关系。** `3tcapital` 的 `g1_slice/`（约 2,209 行）不引用 `control_plane`、`engines`、`drills`；`engines/` 以相对导入使用 `control_plane`；控制器、引擎与演练合计约 12,487 行。`g1-vertical-slice-tests` 等三项 G1 检查属于产品切片，不属于控制器。
7. **前台不需要目标仓库里有控制器。** `frontdesk.py` 从 Groundwork 检出运行，用 `--repo-root` 指向目标仓库，状态放在目标检出之外（`.agents/frontdesk/README.md`）。
8. **Groundwork 当前没有被消费的形状。** README「已知限制」：控制器不随派生分发，派生项目要使用它需等包命名方案确定；`doc/templates/substrate_porting_guide.md` 说明派生仓库里引用控制器测试的检查项会失败。

### 问题

- 同一份控制器在两个仓库维护，漂移已经发生，且方向只靠人记。
- `3tcapital` 的 R2 回执被一套与它自己业务无关的 12,000 多行代码的测试拖慢（#127 的超时就是实例），同时这套代码的修改又是 R2，使该项目几乎没有「小而安全」的变更。
- 新项目没有办法获得控制器。

## 决策驱动因素

- **单一来源**：同一份代码只在一个地方演进。
- **证据不丢**：迁出不能让既有的 E1 证据、ADR-012 范围内的授权依据或已发出的回执失效或不可复现。
- **离线可复现**：任何消费项目的干净 clone 在无网络下仍能生成回执（ADR-015 §2）。
- **不扩张授权**：迁出是结构调整，不借此放宽风险或 Review。
- **可回滚**：每一步独立可退。

## 备选方案

### 方案 A：保持双份

- 优点：无需改动。
- 缺点：漂移继续；新项目仍拿不到控制器；`3tcapital` 的验证成本不降。
- 结论：不采用。

### 方案 B：Groundwork 为唯一来源，目标仓库不持有控制器，以 `--repo-root` 从 Groundwork 检出调用

- 优点：与现有前台形态一致（事实 7）；目标仓库无副本、无漂移；`3tcapital` 的验证清单可去掉三项控制器检查。
- 缺点：这三项检查对应的 E1 证据要改由 Groundwork 仓库出具，`3tcapital` 对它们的引用要重新指向；需要 Groundwork 的包命名与调用约定先定下来。
- 风险：若 `3tcapital` 的阶段闸门或授权文本把这些检查当作自己的证据，删掉它们会让该证据在 `3tcapital` 内不可复算（待核实，见「未决问题」）。

### 方案 C：目标仓库以固定快照消费控制器（对 `src/` 复制 ADR-015 §3 做法 a）

- 优点：目标仓库内仍可离线跑控制器测试；快照摘要把漂移变成可检查的失败。
- 缺点：每个消费项目仍带一份 12,000 多行副本和相应测试；`3tcapital` 的验证慢与 R2 负担不变；与「前台不需要目标仓库里有控制器」的现状相比没有收益。
- 结论：不采用，除非未决问题 1 的答案是目标仓库必须自带可运行的控制器。

## 决定（提案）

1. **归属**：控制器运行时（`control_plane/`、`engines/`、`drills.py` 及其测试）以 Groundwork 为唯一来源。`g1_slice/` 及其检查是 `3tcapital` 的产品代码，不在迁出范围。
2. **方式**：采用方案 B。目标仓库不持有控制器副本，前台以 `--repo-root` 指向目标仓库。
3. **顺序**（每一步另立 Issue，在拥有被修改文件的仓库里；每一步独立可回滚，不得合并成一步）：

   | 步骤 | 仓库 | 内容 | 预期风险 |
   |---|---|---|---|
   | M0 | Groundwork | 逐文件核对 22 个文件两边的差异；把 `3tcapital` 独有的改动（若有）回流；产出差异清单作为证据 | R1 |
   | M1 | Groundwork | 定包命名与调用约定，使控制器能被固定版本消费；更新 README「已知限制」第二条。**这一步就是已有的 Issue #3**（「控制器的分发方式与 E 包命名」，R2，I3，已要求写 ADR 并比较包名固定、移入 `.agents/`、独立安装包三种方案），不另建 Issue；本 ADR 不替它做方案选择 | R2 |
   | M2 | `3tcapital` | 先做未决问题 1、2 的核实；把三项控制器检查从验证清单移出，并说明其 E1 证据由谁出具；本变更必须独立于被它解锁的变更审批（同 #127 的要求） | R2 + I3 |
   | M3 | `3tcapital` | 删除 `src/three_t_capital/control_plane/`、`engines/`、`drills.py` 与对应测试，修正文档引用 | R2 + I3 |
   | M4 | 两者 | 复盘：干净 clone、无网络下两个仓库的回执仍可复算 | R1 |

4. **前置**：M2、M3 不早于 ADR-015 C3 的第 4 节第 4 项（消费方式）得到所有者确认，也不早于 M1 完成。
5. **明确不做**：不改 `3tcapital` 的 L2 文件、风险分级、Review 等级与阈值；不借迁出处理 `worktrees.py` 的行为差异之外的任何功能变化；不在本 ADR 内删除任何文件。

## 理由

事实 7 说明目标仓库运行前台并不需要自己带控制器；事实 3 说明副本已在漂移；事实 1、2 说明现有 ADR 没有给出迁出的授权，因此需要这份独立的提案。方案 B 与已有形态一致，改动最小。

## 后果

### 正向

- 控制器只有一份，ADR-016 起新增的固定 SHA 验证能力不再需要手工同步。
- `3tcapital` 的验证清单变短，R2 回执不再被控制器测试的耗时拖累。
- 新项目不必拷贝一份控制器。

### 负向和接受的权衡

- `3tcapital` 在 M3 之后无法在自己的检出里单独运行控制器测试，对控制器的信任要经过 Groundwork 的回执。
- M2、M3 需要所有者对精确 SHA 做 I3 人工 Review，注意力成本不低。
- 迁出期间有一段时间两处并存，漂移窗口不会因本 ADR 立即消失。

## 未决问题（必须由所有者回答，开发 Agent 不能判定）

1. `3tcapital` 的 `doc/05` 阶段闸门、ADR-012 的授权包络或已发出的验收是否把这三项检查当作**它自己**的证据？若是，M2 要先决定这些证据如何继续成立。
2. 控制器的包名与调用约定（M1）：由 Issue #3 的 ADR 回答（包名固定、移入 `.agents/`、独立安装包三选一）。本 ADR 只要求它先于 M2、M3 完成。
3. 是否要求迁出后 `3tcapital` 仍保留一次「在自己检出里跑完整控制器测试」的能力？若要求，则退回方案 C。
4. 本 ADR 与 ADR-015 §3 的消费方式（a 或 b）如何排序：本文假设后者先确认。

## 实施和验证

- 每个 M 步骤的验收条件、回滚方案由对应 Issue 给出；本 ADR 只给边界与顺序。
- M0 的差异清单是本 ADR 事实 3 的复核证据，结果与事实不符时先修订本文。
- M3 的回滚：从迁出前的固定 SHA 恢复被删文件与验证清单条目；已发出的回执不改写。
- `check_autonomy_boundary.py --enforce`、`check_substrate_boundary.py --enforce` 与 `verify_repo.py` 在每一步都应保持通过。

## 追踪方式

本 ADR 是仓库内文档，不是 Issue。落到 GitHub 时：

- 起草与确认本 ADR 本身，是 Groundwork 的一个独立 Change Issue，经 PR 合并；
- M0 到 M4 各是一个独立 Issue，建在拥有被修改文件的仓库里（M0、M1 在 Groundwork，M2、M3 在 `3tcapital`），均须父 Requirement 与依赖先写清楚；其中 M1 已存在，即 Groundwork 的 Issue #3；
- 这些 Issue 的创建属于对外动作，需所有者授权后才创建。

## 项目所有者确认记录

| 日期 | 事项 | 记录 |
|---|---|---|
| 待填 | 本 ADR 状态 `PROPOSED` → `ACCEPTED` / `REJECTED` | |
| 待填 | 未决问题 1 至 4 | |
