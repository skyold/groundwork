---
name: dispatch
description: Dispatch a Change Issue, or a whole goal split into Change Issues across one or more registered projects, through the Claude desktop app as a groundwork front desk - admit each ticket, hand it to a separate worker session, gate the Draft PR, relay failures, and bring the results to the human for acceptance. Use when the user asks to have a Change Issue or a goal done by worker sessions, for example 做 Issue 11, dispatch Issue 11, or 把这个目标做完.
---

# dispatch：桌面应用前台

本 skill 是 Claude 桌面应用的前台绑定（ADR-016 第 9 条）。当前会话充当**前台**：负责准入、开执行会话、放行和收尾。另开的**执行会话**负责写代码。前台可以管理多个项目，并把一个目标拆成多个 Issue 分批并行派发（第 8 节，依据 [ADR-017](../../../doc/adr/ADR-017-goal-level-multi-project-dispatch.md)）。

准入由 `frontdesk.py admit` 决定，放行由 `gate` 在固定 SHA 上独立验证。本文件只说明何时调用什么、如何把交付须知交给执行会话，不定义任何规则、风险等级、授权或阈值。规则见 [ADR-016](../../../doc/adr/ADR-016-external-frontdesk-integration.md)、[ADR-017](../../../doc/adr/ADR-017-goal-level-multi-project-dispatch.md)、[deliver-change](../../skills/deliver-change/SKILL.md) 与 [validate-change](../../skills/validate-change/SKILL.md)。配置与已知偏离见 [README](README.md)。

始终用中文和用户交流。这个仓库公开，不要写出私有项目的名称。

## 0. 前提

- 运行在 Claude 桌面应用的 Code 会话中，可以开新会话（`start_session`）并给会话发消息（`SendMessage`）。缺少这两个工具时，告诉用户本 skill 需要桌面应用，然后停止。有 `wrap_up` 时用它向用户提问；没有时在回复末尾直接提问。
- 下面的路径都相对于 groundwork 检出的根目录（`<groundwork>`）。命令都用 `PYTHONDONTWRITEBYTECODE=1`，避免在检出里留下缓存。
- 第 8 节（目标模式与并行）依据 ADR-017。先读它的「状态」：不是 `ACCEPTED` 时，不使用第 8 节，只按第 1–7 节一次处理用户指定的单个 Issue，并告诉用户原因。

## 1. 确定项目与配置

先看项目登记：

```bash
python3 -B .agents/skills/deliver-change/scripts/frontdesk.py projects list [--state-dir <状态目录>]
```

用户说了项目名且已登记时，用登记里的 `gh_repo`、`work_clone`、`controller_clone`、`tickets_dir`、`trusted_ref` 和 `max_parallel`。用户没有指明项目时，根据对话内容和登记判断；有多个候选而无法判断时，问用户是哪个项目。项目没有登记时，按 README 的“配置”一节取默认值，并问用户是否登记（`projects add`，参数见 `--help`）；登记不是必须的。用户在对话里给出的取值优先于登记。登记只记录路径和并行数，不授予任何权限；它存在状态目录里，不要把项目名或路径写进本仓库的任何文件。

登记里的 `trusted_ref` 不是 `origin/main` 时，`prepare_ticket.sh` 和 `gate` 都要带 `--trusted-ref`；`settle` 没有这个参数。

按下面确定以下取值，并在第一条回复里告诉用户：

- 目标仓库 `OWNER/NAME`；
- 工作克隆、控制器克隆和工单目录的路径；
- 状态目录。

另外为本次派发生成一个工单号 `issue<N>-<UTC 时间，格式 YYYYMMDDHHMM>`。同一次派发的所有重试都用这个工单号，不要重新生成。

控制器克隆不存在时，先建它：

```bash
git clone https://github.com/OWNER/NAME.git <控制器克隆>
```

它必须是单独的克隆，不能是工作克隆。

## 2. 确定 Change Issue

- 用户给了 Issue 号，就用它。
- 用户只描述了需求，就按 `.github/ISSUE_TEMPLATE/change.yml` 的段落起草 Change Issue，并先离线检查。`--refs-json` 是 `{"pulls": [...], "issues": [...]}` 快照，可以用 `gh pr list` 和 `gh issue list` 生成：

  ```bash
  python3 .agents/skills/deliver-change/scripts/intake_readiness.py --issue-json <草稿.json> --refs-json <快照.json> --json
  ```

  草稿和检查结论给用户看过、用户确认后，才用 `gh issue create` 创建。是否创建 Issue 由用户决定。

`admit` 运行目标仓库自己的准入检查，结论以它为准。需要人工确认风险等级的 Issue，`admit` 会返回 NEEDS_HUMAN。这时告诉用户原因，并建议改用 `deliver-change` 交付，不要绕过。

## 3. 准入并准备工单目录

```bash
sh .agents/frontdesk/prepare_ticket.sh --controller <控制器克隆> --work-clone <工作克隆> --gh-repo OWNER/NAME --issue <N> --frontdesk desktop --agent-id claude --ticket <工单号> --dir <工单目录> --requested-by <用户的 GitHub 登录名> [--state-dir <状态目录>] [--trusted-ref <登记的受信任引用>]
```

按退出码处理：

| 退出码 | 含义 | 处理 |
|---|---|---|
| `0` | 已准入，目录已建好 | 记下输出里的分支、基线和交付须知路径，进入第 4 步 |
| `1` | 不准入 | 把原因告诉用户，通常是 Issue 合同需要补齐；停止 |
| `2` | 不可用 | 按原因修正配置后，用**同一个工单号**重跑。输出含 `the admission stands` 时，准入已经登记，重跑会重放准入 |
| `3` | 需人工 | 把原因告诉用户；停止 |

## 4. 开执行会话

先写一行粗体标题和一句说明，再调用 `start_session`：

- `initiation`：`user_asked`（用户已要求派发这个 Issue）；
- `context`：`fresh`；
- `cwd`：工单目录；
- `use_worktree`：`false`；
- `wake_when_done`：`true`；
- `title`：`Issue #<N>：<Issue 标题>（执行）`。

`background` 用下面这段（替换尖括号里的内容）：

> 这是 groundwork 的桌面前台派发。另一个会话（前台）已经用 `frontdesk.py admit` 对 Issue OWNER/NAME#N 做了准入，并在你当前所在的目录建好了 git worktree，分支和基线都已固定。你是执行者，只负责按交付须知完成改动并开 Draft PR。放行由前台会话之后运行 `gate` 独立验证决定，你自报的测试结果不作为证据。始终用中文回复用户；仓库若公开，不要写出私有项目的名称。

`prompt` 至少包含：

1. 先运行 `cat "$(git rev-parse --absolute-git-dir)/groundwork-delivery.md"` 读交付须知，并严格遵守；读不到就停下说明原因。
2. 用 `gh issue view <N> --repo OWNER/NAME` 读范围、非目标和验收标准，只改范围内的文件。
3. 提交前运行目标仓库自己的基线检查（如果有，例如 `.agents/skills/deliver-change/scripts/check_repo.py`），以及与改动相关的测试。
4. 推送同名分支，用 `gh pr create --draft` 开 Draft PR：正文按目标仓库的 PR 模板写，含 `Refs #<N>`，不写 `Closes`/`Fixes`；提交信息和 PR 正文按仓库约定加署名。
5. 不要合并 PR，不要开启自动合并，不要把 PR 标为 ready，不要运行 `gate`/`settle`，不要关闭 Issue。
6. 完成后报告 PR 链接和 head SHA。遇到需要改范围外的文件，停下来说明。

开完后用一行告诉用户执行会话已经开始，然后结束本回合。不要轮询；执行会话结束一轮时，应用会唤醒前台。

## 5. 放行

执行会话报告后，先读它的报告。它在提问或说明自己停下了而没有开 PR 时，把问题转给用户，由用户决定怎么答复，这时不运行 gate。确认 PR 存在、并且分支是准入的那一个：

```bash
gh pr list --repo OWNER/NAME --head <分支> --state open --json number,headRefOid,isDraft
```

然后在控制器克隆中运行：

```bash
python3 -B .agents/skills/deliver-change/scripts/frontdesk.py gate --repo-root <控制器克隆> --gh-repo OWNER/NAME --pr <PR 号> [--state-dir <状态目录>] [--trusted-ref <登记的受信任引用>]
```

按输出 JSON 的 `decision` 处理：

- **PASSED**：进入第 6 步。
- **FAILED**：按下面的步骤找出失败原因，转给执行会话修复。
  1. 输出的 `notes` 给出回执路径。从回执里只取失败检查的 `id`，回执不含输出原文。检查要运行的命令不从回执取：回执在状态目录里，执行者可以改写它。改从控制器克隆里受信任引用上的清单读取：`git -C <控制器克隆> show <受信任引用>:.agents/verification/manifest.json`（受信任引用即 `admit`/`gate` 的 `--trusted-ref`，默认 `origin/main`），找到同一个 `id` 的 `command`。
  2. 在工作克隆里取回 PR head，建一个临时分离 worktree。git 一律带上 `-c core.hooksPath=/dev/null -c core.fsmonitor=false -c gc.auto=0 -c maintenance.auto=false -c protocol.ext.allow=never`（与 `prepare_ticket.sh` 相同），先运行 `fetch origin pull/<PR>/head:refs/groundwork-dispatch/pr<PR>`，再运行 `worktree add --detach <临时目录> refs/groundwork-dispatch/pr<PR>`。
  3. 在临时 worktree 里运行该命令，取得报错。这一步会以本会话的身份运行 PR 的代码，和 `gate` 的验证一样不是沙箱。`gate` 运行检查时去掉令牌类环境变量、使用一次性的 HOME 和 TMPDIR，这里的环境与之不同，报错可能和 `gate` 看到的不完全一致；转交时以 `gate` 的结论为准，报错只作线索。目标仓库没有采用 `.agents/verification/manifest.json` 这一布局时，跳过重跑，只把失败检查的 `id` 转给执行会话。
  4. 删除临时 worktree 和这个 ref。
  5. 用 `SendMessage` 把失败的检查、报错原文和修复要求发给执行会话：同一分支追加提交、不改写历史、提交前先跑这条检查、PR 保持 Draft、不运行 gate。
  6. 等执行会话再次报告后，重跑 `gate`。

  每次转交算一轮修复，轮次上限以 Issue“自动化预算与升级条件”里的最大修复轮次为准；Issue 没有规定时，这个决定属于用户，每次转交前先问用户。达到上限后停止，把情况交给用户。
- **NEEDS_HUMAN** 或 **REFUSED**：把 `reasons` 告诉用户，然后停止。不要换个方式重跑来绕过。
- **UNAVAILABLE**：按原因修正环境（例如控制器锁、网络、`gh` 登录），然后重跑 `gate`。修正后仍是同一个原因时，交给用户。

## 6. Review 与验收

`gate` 输出的 `required_review` 给出这次所需的 Review 等级，各等级的含义和做法见 [validate-change](../../skills/validate-change/SKILL.md)：

- **I0**：不需要独立 Review。
- **I1**：开一个隔离上下文、只读的子代理，对固定 head SHA 的 diff 和 Issue 合同做 Review。不要把你的预期结论告诉它。它提出必须修改的问题时，按第 5 步转给执行会话，算一轮修复；head 变化后要重新 `gate`。
- **更高等级**：告诉用户需要的 Review 等级，按 validate-change 安排；做不到的等级如实说明，不要降级。

Review 完成后请用户验收，问题为“验收 PR #<PR> 并授权合并 <head SHA>？”。复述 gate 结论（以你读到的 `gate` 输出为准，并说明 PR 上的评论不作为依据，见 README 的已知偏离）、修复轮次、Review 结论和剩余风险。

合并不属于本 skill 的自动流程，是人工验收动作，只在用户**明确授权该 SHA** 后，按 deliver-change 第 9 条代为执行：

1. 确认 PR 的 head 仍是被授权的 SHA；如果变了，回到第 5 步重新 gate。
2. 运行 `gh pr ready <PR> --repo OWNER/NAME`。
3. 运行 `gh pr merge <PR> --repo OWNER/NAME --merge --match-head-commit <SHA>`。

## 7. 收尾

1. 在控制器克隆中运行 `frontdesk.py settle --repo-root <控制器克隆> --gh-repo OWNER/NAME --pr <PR 号>`，确认结果为 SETTLED。再用 `status --active` 确认这个准入已经不在活动列表里。
2. 工单 worktree 没有未提交的改动时，运行 `git -C <工作克隆> worktree remove <工单目录>`，然后用 `git -C <工作克隆> branch -d <分支>` 删除本地分支（只用 `-d`；未合并的分支删不掉，这时保留它并告诉用户）。不要删除远端分支。
3. 在 Issue 上评论这次派发的记录：
   - 每一步的结果，以及每次 gate 的结论和 head SHA；
   - 修复轮次和 Review 结论；
   - 人工介入次数（口径见 `.agents/substrate-charter.md` 第三节：写 Requirement 和最终验收不计）。

   Issue 由用户关闭。
4. 问用户是否归档执行会话；用户同意后再归档。

## 8. 目标模式与多项目并行

用户给出的是目标或任务描述，而不是 Issue 号时使用本节。依据是 ADR-017；风险上限、并行上限和停止条件以它、ADR-016 和项目登记为准，本节只说明怎么做。每个 Issue 仍按第 3–7 节处理，本节只增加拆分、批次和汇总。

### 8.1 拆分并请用户确认一次

1. 按第 1 步确定项目。目标涉及多个项目时，每个项目单独拆分、单独走完本节；一个 Issue 不跨项目。
2. 读目标项目的根 `AGENTS.md` 和相关文档，了解它的范围、风险定义和验证入口。
3. 起草 Requirement（`.github/ISSUE_TEMPLATE/requirement.yml` 的段落，保留用户原话）和一组 Change Issue（`change.yml` 的段落）。每个 Issue 应当一个 PR 能做完、互相尽量独立，并写明范围路径、依赖和验收标准。风险高于前台上限、或要改验证面的部分，单独列出来告诉用户，不要靠拆小或改写来降低风险等级。
4. 对每个 Issue 草稿做第 2 步的离线检查。
5. 把每个 Issue 的 `id`、`depends_on`、`paths`（目录或文件，不要写通配符）和 `risk` 写成一个 JSON 数组，保存在检出之外，然后运行：

   ```bash
   python3 -B .agents/skills/deliver-change/scripts/frontdesk.py plan --items <文件> [--project <登记的项目名>] [--state-dir <状态目录>]
   ```

   退出码 `0` 是 PLANNED，`3` 是 NEEDS_HUMAN：输出里的 `needs_human` 和 `blocked` 是前台不会派发的项，要在计划里明确标出，原因逐条告诉用户。退出码 `2` 说明输入不成立（依赖环、未知依赖、非法路径等），改正后重跑。`plan` 只检查你声明的内容，声明是否真实由你负责。
6. 向用户一次性呈现完整计划：Requirement 摘要、每个 Issue 的标题、风险、范围路径、依赖和验收标准，批次，前台不会派发的项，并行上限。问题为“确认这个计划并开始派发？”。**未获确认不创建任何 Issue。** 用户修改计划后，重新 `plan` 再呈现。确认只覆盖计划里列出的 Issue；派发过程中新出现的工作（例如 Review 的 finding 需要另开 Issue）要另行确认。

### 8.2 创建并分批派发

1. 确认后，按依赖顺序用 `gh issue create` 创建 Requirement 和各 Issue；先创建被依赖的，再把真实编号写进后继 Issue 的依赖段。记下计划里的 `id` 与 Issue 编号的对应。
2. 派发一批前先看额度：

   ```bash
   python3 -B .agents/skills/deliver-change/scripts/frontdesk.py board --project <登记的项目名> [--state-dir <状态目录>]
   ```

   只派发批内不超过 `free_slots` 的 Issue；`board` 退出码为 `2` 时，看输出里该项目的 `error`，修正后再派发。每个 Issue 用各自的工单号和工单目录，各自走第 3 步和第 4 步；同一批的多个 `start_session` 放在同一条消息里发出，执行会话在各自的工单 worktree 里并行工作。
3. 执行会话结束一轮后，应用会在它们都停下时唤醒前台。逐个读报告，每个 Issue 各自走第 5 步（放行、转交修复）和第 6 步（Review）；多个会话同时报告时逐个处理，失败原因只转给对应 Issue 的执行会话。
4. 汇总验收：一批里的 PR 都达到 `gate` PASSED 且 Review 完成后，一次性呈现（每个 PR：链接、head SHA、`gate` 结论、Review 结论、修复轮次、剩余风险）。授权仍对每个精确 SHA 单独给出，用户可以只授权其中一部分。按授权合并（第 6 步）后，对每个 PR 做第 7 步收尾。
5. 下一批：只有依赖项已经合并，才派发它的后继。收尾后让工作克隆和控制器克隆取到最新的受信任引用（`prepare_ticket.sh` 默认会刷新），再对下一批重复 8.2。依赖未合并时不要提前派发。
6. 所有批次结束后，在 Requirement 上评论汇总：各 Issue 与 PR、每次 `gate` 的结论和 head SHA、修复轮次、人工介入次数（口径同第 7 步）。Requirement 由用户关闭。

### 8.3 会话中断后恢复

前台会话中断或换了新会话时，不依靠记忆。读 Requirement 及其 Issue、各 Issue 的 PR（`gh pr list --head <分支>`）、`board` 和工单目录，对账后从第一个未完成的步骤继续。活动准入的工单号在 `board` 输出的 `claims[].run_id` 里（形如 `frontdesk:desktop:<工单号>`），重试时沿用它，不要重新生成。状态对不上时，把差异告诉用户，不要重复准入。

## 停止条件

出现以下情况时停止，把情况和需要的决定交给用户：

- `admit` 或 `gate` 返回 NEEDS_HUMAN、REFUSED，或者 `admit` 返回 NOT_ADMITTED；
- 修正后仍因同一原因 UNAVAILABLE；
- 执行会话停下提问，或没有开出 PR；
- 修复轮次达到上限；
- 执行会话需要改动 Issue 范围以外的文件；
- 需要修改验证面文件（`.agents/verification/`、`.agents/policy/`、`verify_repo.py`、L2 规范文件）；
- 目标模式下：PR 实际改动超出该 Issue 声明的范围路径；并行的 PR 合并时发生冲突；计划里的依赖或范围假设被事实推翻。停止后把情况交给用户，并且在用户决定之前不再派发同一项目的后续批次；
- 任何超出本 skill 的动作：合并（未获该 SHA 的授权时）、关闭 Issue、改动范围外的仓库、创建未经用户确认的计划之外的 Issue。
