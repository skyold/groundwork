---
name: dispatch
description: Dispatch a Change Issue through the Claude desktop app as a groundwork front desk - admit it, hand it to a separate worker session, gate the Draft PR, relay failures, and bring the result to the human for acceptance. Use when the user asks to have a Change Issue done by a worker session, for example 做 Issue 11 or dispatch Issue 11.
---

# dispatch：桌面应用前台

本 skill 是 Claude 桌面应用的前台绑定（ADR-016 第 9 条）。当前会话充当**前台**：负责准入、开执行会话、放行和收尾。另开的**执行会话**负责写代码。

准入由 `frontdesk.py admit` 决定，放行由 `gate` 在固定 SHA 上独立验证。本文件只说明何时调用什么、如何把交付须知交给执行会话，不定义任何规则、风险等级、授权或阈值。规则见 [ADR-016](../../../doc/adr/ADR-016-external-frontdesk-integration.md)、[deliver-change](../../skills/deliver-change/SKILL.md) 与 [validate-change](../../skills/validate-change/SKILL.md)。配置与已知偏离见 [README](README.md)。

始终用中文和用户交流。这个仓库公开，不要写出私有项目的名称。

## 0. 前提

- 运行在 Claude 桌面应用的 Code 会话中，可以开新会话（`start_session`）并给会话发消息（`SendMessage`）。缺少这两个工具时，告诉用户本 skill 需要桌面应用，然后停止。有 `wrap_up` 时用它向用户提问；没有时在回复末尾直接提问。
- 下面的路径都相对于 groundwork 检出的根目录（`<groundwork>`）。命令都用 `PYTHONDONTWRITEBYTECODE=1`，避免在检出里留下缓存。

## 1. 确定配置

按 README 的“配置”一节确定以下取值，并在第一条回复里告诉用户：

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
sh .agents/frontdesk/prepare_ticket.sh --controller <控制器克隆> --work-clone <工作克隆> --gh-repo OWNER/NAME --issue <N> --frontdesk desktop --agent-id claude --ticket <工单号> --dir <工单目录> --requested-by <用户的 GitHub 登录名> [--state-dir <状态目录>]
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
python3 -B .agents/skills/deliver-change/scripts/frontdesk.py gate --repo-root <控制器克隆> --gh-repo OWNER/NAME --pr <PR 号> [--state-dir <状态目录>]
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

## 停止条件

出现以下情况时停止，把情况和需要的决定交给用户：

- `admit` 或 `gate` 返回 NEEDS_HUMAN、REFUSED，或者 `admit` 返回 NOT_ADMITTED；
- 修正后仍因同一原因 UNAVAILABLE；
- 执行会话停下提问，或没有开出 PR；
- 修复轮次达到上限；
- 执行会话需要改动 Issue 范围以外的文件；
- 需要修改验证面文件（`.agents/verification/`、`.agents/policy/`、`verify_repo.py`、L2 规范文件）；
- 任何超出本 skill 的动作：合并（未获该 SHA 的授权时）、关闭 Issue、改动范围外的仓库。
