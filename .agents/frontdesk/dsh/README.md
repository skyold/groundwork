# DSH 前台绑定

把 DSH superagent 作为外部前台接入 groundwork 的薄绑定（ADR-016，Requirement #5 W4）。DSH 负责接单、调度和执行；groundwork 负责准入（`admit`）和放行（`gate`），并且不信任 DSH 的自报。

本目录只有接线：何时调用 `admit`、如何把交付须知交给 agent、安装与运维说明。它不包含任何规则、风险等级、授权或阈值（ADR-016 规则 9）；这些都在 groundwork 的通用层和目标仓库的 L2 规范里。本目录也不是 DSH 插件：DSH 只是在准备工单时调用 groundwork 的命令行。

| 文件 | 作用 |
|---|---|
| `prepare.sh` | DSH 的 prepare 命令。校验 DSH 给出的工单信息后，交给所有绑定共用的 [`../prepare_ticket.sh`](../prepare_ticket.sh)。调用 `frontdesk.py admit`；准入则在 DSH 的工作克隆里按准入的分支和基线建工单目录，并写下交付须知；不准入则让 prepare 失败，DSH 随之让工单失败并显示原因。 |
| `delivery-requirements.md` | 粘贴进 DSH worker 提示词的一段文字，告诉 agent 去哪里读交付须知。 |
| `README.md` | 本文件：安装、配置、试点期操作和待 W5 核实的事实。 |

## 前提

- DSH superagent 及其要求的 `dsh` 版本、Node、git 2.32+、tmux、gh 2.48+，按 DSH 的 SETUP 文档安装。
- groundwork 的一个本地检出（`prepare.sh` 从自身位置找到 `frontdesk.py`，不需要另行配置路径），以及 groundwork 脚本所用的 Python 作为 `python3`（或用 `GROUNDWORK_PYTHON` 指定解释器）。
- 目标仓库已有已密封的 L2 策略锁和 `intake_readiness.py`、`verify_repo.py`（首个消费项目满足）。
- 仓库已有的 DSH Review 适配器钉死了自己的 `dsh` 二进制（`.agents/review/dsh/`）。superagent 需要的版本与之不同时，两者分开安装，Review 继续用 `DSH_BIN` 指向钉死的那一份。

## 一次性准备

1. **控制器克隆**：给 groundwork 单独克隆一份目标仓库，只由 `admit` / `gate` / `settle` 使用，不在其中工作，也不加本地 hooks、alternates 或额外 git 配置（`gate` 会拒绝有风险的本地配置）。它的 `origin` 指向目标仓库。
2. **DSH 工作克隆**：DSH 的 agent 在自己的克隆里工作，工单目录是它的 worktree。它不能和控制器克隆是同一个仓库（`prepare.sh` 会检查）。
3. **两个 GitHub 账号**：
   - DSH 的 agent 账号：对目标仓库有写权限，但没有合并权限，不能绕过分支保护；
   - `gate` 运行时 `gh` 登录的账号：与 agent 账号不同。`gate` 只认这个账号写下的评论标记，所以 agent 账号无法伪造放行结论。
4. **目标仓库设置**：默认分支开启分支保护，关闭仓库级自动合并。
5. **控制面状态目录**：选定一个目录（默认 `~/.local/state/groundwork`），`prepare.sh` 用 `--state-dir` 显式传入，之后手动运行的 `gate` / `settle` 也用同一个目录。DSH 运行 prepare 命令时的环境可能与你的终端不同，所以不要依赖默认值。

## DSH 配置

按 DSH 当前文档的配置项（名称以你安装的版本为准，W5 核实）：

- **只观察**：`observeIssues`、`observePulls`、`observeComments`、`observeCi` 保持关闭，工单只来自显式请求。
- **白名单**：`github.allowed` 只放项目所有者。
- **准入方式**：未列入白名单的请求不接受；列入的也只接受显式 @ 的请求（`{"unlistedAddressed": "explicit"}` 一类的准入行）。
- **prepare 命令**（Settings → Execution）设为一行：

  ```sh
  sh /path/to/groundwork/.agents/frontdesk/dsh/prepare.sh --controller /path/to/controller-clone --work-clone /path/to/dsh-clone --gh-repo OWNER/NAME --state-dir /path/to/groundwork-state
  ```

  可选参数：`--trusted-ref`（默认 `origin/main`），`--no-refresh`（准入前不 fetch 控制器和工作克隆的 `origin`；控制器的 fetch 由 `admit --refresh` 在 groundwork 内完成，有超时）。
- **交付须知**：把 `delivery-requirements.md` 分隔线之间的段落放进 worker 的提示词；不要启用任何让 agent 合并、开自动合并或标 ready 的提示词段。

## 一个工单的流程

1. 所有者在 Change Issue 上显式请求 DSH，DSH 建工单并运行 prepare 命令。
2. `prepare.sh` 校验 DSH 给出的工单信息：仓库必须是 `--gh-repo`；工单必须来自 Issue（由 PR 发起的工单在试点期不准入）。
3. `admit` 以 `dsh/<工单号>` 为外部引用做准入。准入时分支为 `dsh/<Issue 号>/<DSH 工单短名>`：最后一段等于 `DSH_SUPERAGENT_NAME`，DSH 据此把 agent 开的 PR 绑定到工单，PR 的合并或关闭事件会回到工单。
4. 工单目录建为 DSH 工作克隆的 worktree，位于准入的分支、从准入的基线开始。交付须知写在该 worktree 的 git 目录里（`$(git rev-parse --absolute-git-dir)/groundwork-delivery.md`），不在工作区，不会被提交。
5. agent 按交付须知提交、推送同名分支、开 Draft PR，正文写 `Refs #<Issue 号>`。
6. 试点期由所有者手动放行和收尾（ADR-016 规则 10）：

   ```sh
   python3 -B /path/to/groundwork/.agents/skills/deliver-change/scripts/frontdesk.py gate --repo-root /path/to/controller-clone --state-dir /path/to/groundwork-state --gh-repo OWNER/NAME --pr <PR 号>
   ```

   `gate` 在 groundwork 自己的 worktree 里对 PR 的固定 head SHA 重新验证，并在 PR 上写评论。通过后由人验收、合并，然后：

   ```sh
   python3 -B /path/to/groundwork/.agents/skills/deliver-change/scripts/frontdesk.py settle --repo-root /path/to/controller-clone --state-dir /path/to/groundwork-state --gh-repo OWNER/NAME --pr <PR 号>
   ```

   运行 `gate` / `settle` 的终端里，`gh` 登录的是上面第 3 步的 gate 账号。

DSH 重试工单时，`prepare.sh` 可以再次运行：同一工单的准入会重放，已存在且属于本工单的 worktree 会原样复用，agent 已有的提交不受影响；工单目录被删掉的，会重新建出来。

`prepare.sh` 在准入之前先检查本地条件（两个克隆不同、工单目录为绝对路径且不存在、为空或已是工作克隆的 worktree），这些不满足时什么都不登记。准入之后仍可能失败（例如工作克隆里拿不到基线、同名分支不从基线出发），这时标准错误里会写明 `the admission stands`：准入已登记，修正原因后在 DSH 中重试同一工单即可重放准入并建好目录。若 DSH 无法重试该工单（W5 核实），这条准入会一直占住该 Issue，直到租约到期后按 `admit` 给出的原因收尾，再用新工单请求。

## 安全边界与残余风险

- 信任锚点在 `gate`：无论工单目录里发生了什么，放行只看 groundwork 在自己的 worktree 里对 PR 固定 head SHA 的重新验证。
- `prepare.sh` 对工作克隆和工单目录运行 git 时关闭 hooks、文件系统监视、自动维护和 `ext::` 传输；控制器克隆只由 `frontdesk.py` 操作。
- 残余风险一：工作克隆的 git 配置由 agent 掌控（所有工单 worktree 共用它）。上面的措施只缩小、不消除 agent 让命令在 prepare 中运行的途径：`core.sshCommand`、`credential.helper`、`url.*.insteadOf`、`remote.*.uploadpack` 等配置可以在 fetch 时执行命令，`filter.*` 过滤器可以在建 worktree 检出时执行命令。prepare 的上下文知道控制器路径和状态目录，所以 agent 与 prepare 之间若没有隔离，这一层挡不住它。
- 残余风险二：DSH 的 agent 与 groundwork 如果以同一个系统用户运行，agent 本来就能写控制器克隆和控制面状态目录。
- 试点期接受这两点（ADR-016 的确认记录）；放行仍由 `gate` 独立验证把关。要消除它们，需要让 agent 以独立用户或在沙箱中运行，并且不与 prepare 共享可写的工作克隆配置，而不是改本绑定。
- 工作克隆的 fetch 没有超时；git 不会提示输入凭据，私有仓库拿不到凭据时 fetch 直接失败。

## 退出码与排查

`prepare.sh` 的退出码沿用 `admit`：`0` 准入并已备好目录，`1` 不准入，`2` 不可用（包括配置错误和 git 失败），`3` 需人工。非零时原因打印在标准错误里，以 `groundwork prepare:` 开头，DSH 会显示为“The prepare command failed: …”。修正原因后在 DSH 中重试工单。

常见原因：

- `ticket was started from pull request`：工单由 PR 发起，试点期只接受由 Issue 发起的工单。
- `not the bound repository`：工单所在仓库与 `--gh-repo` 不一致。
- `ticket not admitted (NOT_ADMITTED)` / `(NEEDS_HUMAN)`：Issue 没有通过准入评估，按原因修改 Issue 后重试。
- `ticket directory exists and is not this ticket's worktree`：工单目录里有别的内容，清理后重试。
- `DSH_SUPERAGENT_DIR is not an absolute path`：DSH 给出的工单目录不是绝对路径（W5 核实其形式）。
- `the admission stands`：准入已登记，按上一节修正后重试同一工单。
- 重试时 `admit` 报 `git fetch failed`：默认每次运行都会 fetch 控制器的 `origin`，重放准入时也是；网络或凭据暂时不可用时，可在该次重试用 `--no-refresh`（重放沿用已登记的基线，不受影响）。
- `the controller and the work clone are the same repository`：给 groundwork 单独准备控制器克隆。

## 待 W5 核实的事实

W5（DSH 摸底）在首个消费项目上逐项确认，结果以评论写进 Requirement #5；与本文件不符的，随后修改本绑定：

- prepare 命令的工作目录和环境：是否就是清洗过的 worker 环境；`gh` 是否为 DSH 的 shim，`intake_readiness.py` 读取 Issue 用的 `gh issue view` 是否会被拦截；`HOME` 和 `GROUNDWORK_STATE_DIR` 是否保留。
- 运行 prepare 时 `DSH_SUPERAGENT_DIR` 是否已经存在（`prepare.sh` 接受不存在或为空的目录）。
- 工单重试时 prepare 是否重新运行，以及 prepare 的超时时间。
- 在 worker 的 git 配置下，控制器和工作克隆 fetch 私有仓库时能否拿到凭据；拿不到时改用 `--no-refresh` 并由所有者另行更新控制器克隆。
- `DSH_SUPERAGENT_NAME` 的格式和字符集是否总能作为一个 git 分支段（`admit` 拒绝不能作为单个分支段的名字）；`DSH_SUPERAGENT_TICKET` 是否满足外部引用的字符集。
- PR 按分支最后一段绑定工单的规则，对 `dsh/<Issue 号>/<短名>` 这种多段分支是否成立。
- `DSH_SUPERAGENT_DIR` 是否总是绝对路径；prepare 命令运行时的当前目录是否可被 agent 写入。
- DSH 是否把 agent 与 prepare 命令隔离（不同用户、沙箱），以及 agent 能否写工作克隆的 git 配置（见“残余风险一”）。
- superagent 要求的 `dsh` 版本与 Review 适配器钉死的版本是否冲突。
- agent 是否会遵守“只在当前分支提交”，以及 DSH 默认提示词中有无与之冲突的分支指令。
