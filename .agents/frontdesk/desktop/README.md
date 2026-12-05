# 桌面应用前台绑定

这个绑定让 Claude 桌面应用充当 groundwork 的前台（ADR-016，Issue #13）：

- **前台会话**：一个 Code 会话加载 `dispatch` skill，负责准入、开执行会话、放行和收尾；
- **执行会话**：另开的 Code 会话，在工单 worktree 里写代码，最后开 Draft PR。

首次试用的过程和结论见 Issue #11 的记录。

| 文件 | 作用 |
|---|---|
| `SKILL.md` | `dispatch` skill 正文，即前台会话的操作步骤。`.claude/skills/dispatch/SKILL.md` 是它的发现入口。 |
| `README.md` | 本文件：配置和已知偏离。 |

准入和建工单目录用的是所有绑定共用的 [`../prepare_ticket.sh`](../prepare_ticket.sh)。本绑定不含规则、风险等级、授权或阈值，这些以 [ADR-016](../../../doc/adr/ADR-016-external-frontdesk-integration.md) 和目标仓库的 L2 规范为准。

## 使用

在 groundwork 检出中打开一个 Claude 桌面应用的 Code 会话，说“做 Issue N”（或 `/dispatch`），并告诉它目标仓库。目标就是 groundwork 自己时可以省略。之后你只需要：

- 在需要时确认 Issue 草稿；
- 看到 `gate` 通过和 Review 结论后，验收并授权合并某个 SHA；
- 决定是否归档执行会话。

`gate` 失败后转给执行会话修复，由前台自动完成，不需要你介入，除非达到 Issue 规定的修复轮次上限。

## 配置

前台会话按下面的默认值取值；你在对话里指定其他值时以你的为准。

| 项目 | 默认值 |
|---|---|
| 目标仓库 `OWNER/NAME` | 工作克隆 `origin` 指向的 GitHub 仓库 |
| 工作克隆 | 目标仓库在本机的开发检出。目标是 groundwork 时，就是当前会话所在的检出 |
| 控制器克隆 | 与工作克隆同级的 `<仓库名>-controller`，不存在时从 GitHub 克隆。只给 groundwork 用，不在里面工作，不加本地 hooks 或额外 git 配置 |
| 工单目录 | 与工作克隆同级的 `<仓库名>-tickets/issue-<N>`，必须是绝对路径 |
| 状态目录 | `$GROUNDWORK_STATE_DIR`，未设置时为 `~/.local/state/groundwork`。`admit`、`gate`、`settle` 用同一个 |
| 前台名 / 分支前缀 | `desktop` / `claude`，分支为 `claude/<N>-<slug>` |

目标不是 groundwork 时，当前会话需要能访问目标仓库的工作克隆；目录不在会话的文件夹里时，桌面应用会请你授权。

## 已知偏离与残余风险

- **同一个 GitHub 账号。** ADR-016 的确认记录要求前台（执行者）与运行 `gate` 的账号不同：`gate` 只认 `gh` 登录账号本人写的评论标记，执行者若用同一个账号，就能伪造标记。本绑定中，执行会话和前台会话都用你本机的 `gh` 登录，所以 `gate` 的 PR 评论只能作为参考；放行依据是前台会话直接读到的 `gate` 输出。要消除这一偏离，需要让执行会话使用单独的 agent 账号（例如为它单独设置 `GH_CONFIG_DIR`），本绑定暂不提供。
- **同一个系统用户。** 执行会话与 groundwork 以同一个系统用户运行，执行会话能写控制器克隆和状态目录。和 DSH 绑定一样，试点期接受这一点，放行仍由 `gate` 独立验证把关。
- **工作克隆的 git 配置。** `prepare_ticket.sh` 在工作克隆上运行 git 时关闭了 hooks、文件系统监视、自动维护和 `ext::` 传输，但工作克隆的其他配置仍可能在 fetch 或检出时执行命令（详见 [DSH 绑定的说明](../dsh/README.md)）。
- **前台会运行 PR 的代码。** `gate` 失败后，前台会话会在临时 worktree 里重跑失败的检查来取得报错，这与 `gate` 的验证一样以同一个系统用户运行 PR 代码，不是沙箱。命令取自控制器克隆里受信任引用上的清单，不取自执行者可改写的回执。
- **适用范围。** 前台准入有自己的风险上限（`src/groundwork/frontdesk/admission.py` 的 `FRONTDESK_RISK_CEILING`），超过它、或需要人工确认风险等级的 Issue 会得到 NEEDS_HUMAN，应改用 `deliver-change` 交付。
- **与 ADR-016 第 10 条的偏离（项目所有者已确认，见 ADR-016「项目所有者确认记录」2026-12-05 桌面应用前台一行）。** 第 10 条规定首个前台为 DSH、首个仓库为首个消费项目；试点期 `gate` 与 `settle` 由人手动执行并计入介入次数，不自动触发；复盘前不扩大到其他仓库。本绑定与它有三处不同：
  - 前台会话被唤醒后自己运行 `gate` 和 `settle`，你只做验收和合并授权；
  - 介入次数按章程第三节的口径记录，不把 `gate` 和 `settle` 计入；
  - 目标可以是本机任何仓库，包括 groundwork 自己。

  这一确认只适用于本绑定。同一账号的偏离随 PR #14 作为试用期条件一并被接受，记录在同一行。
