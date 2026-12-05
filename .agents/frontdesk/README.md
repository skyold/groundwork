# 外部前台总览

外部前台（接单、调度并让 coding agent 干活的系统）通过 groundwork 的一个通用命令行接入：
[`frontdesk.py`](../skills/deliver-change/scripts/frontdesk.py)，实现位于
`src/groundwork/frontdesk/`。前台负责接单与执行，groundwork 负责准入（`admit`）与放行（`gate`）。
这一分工的决定、约束与理由见
[ADR-016](../../doc/adr/ADR-016-external-frontdesk-integration.md)；本文只说明接口怎么用，不复述也不新增其中的规则。

## 通用接口

四个命令与具体前台无关，每次在标准输出写一个 JSON 对象，退出码固定。命令从 groundwork 检出运行，用 `--repo-root` 指向目标仓库的检出（试点中为单独的控制器克隆），控制面状态放在目标检出之外的 `--state-dir`（默认 `$GROUNDWORK_STATE_DIR`，否则 `~/.local/state/groundwork`）。同一目标的 `admit`、`gate`、`settle`、`status` 应使用同一个状态目录。各命令的完整参数以 `frontdesk.py <命令> --help` 为准。

| 命令 | 作用 | 调用时机 | 退出码 |
|---|---|---|---|
| `admit` | 对一个 Change Issue 运行目标仓库受信任引用（`--trusted-ref`，默认 `origin/main`）上的 `intake_readiness.py`；契约通过时登记 Requirement、Envelope、Work Graph、Work Item 与 Claim，并在输出中给出分支（`branch`）、基线（`base_sha`）和交付须知片段（`delivery_fragment`）。 | 前台建好工单、agent 开始干活之前。同一个 `--frontdesk`/`--external-ref` 重复调用会返回已有准入，不再重新评估，所以前台重试工单时可以再次调用。 | `0` ADMITTED，`1` NOT_ADMITTED，`2` UNAVAILABLE，`3` NEEDS_HUMAN |
| `gate` | 对前台开的 PR 在其固定 head SHA 上独立重新验证，并在 PR 上写一条幂等评论，内容为结论、receipt 摘要和所需 Review 等级。 | agent 推送并开出 Draft PR 之后；head 变化（推送修复）后需再次运行。每次都重新验证，不采信任何自报结果。 | `0` PASSED，`1` FAILED，`2` UNAVAILABLE，`3` NEEDS_HUMAN，`4` REFUSED |
| `settle` | 在 PR 合并或关闭后收尾该准入：释放 Claim，清理 `gate` 的验证 worktree。 | PR 已合并或已关闭之后。PR 仍打开、或找不到对应准入时返回 REFUSED；有 worktree 未能清理时返回 NEEDS_HUMAN，检查后可再次运行。 | `0` SETTLED，`2` UNAVAILABLE，`3` NEEDS_HUMAN，`4` REFUSED |
| `status` | 只读列出目标仓库的前台准入及其 Claim；`--active` 只列出持有活动 Claim 的准入。 | 任何时候，用于查看占用和排查。 | `0` 成功，`2` UNAVAILABLE |

补充说明：

- UNAVAILABLE（`2`）表示命令此次无法得出结论，例如控制器锁在 `--lock-wait-seconds` 内拿不到、`gh` 或 git 失败、从缺少运行时包的检出运行。它不是否定结论，恢复输入后可以重试。
- 参数本身错误时由 argparse 在标准错误打印用法并以 `2` 退出，此时标准输出没有 JSON。
- `frontdesk.py` 从不推送、从不合并；它对 GitHub 的唯一写操作是 `gate` 的 PR 评论（`--no-comment` 可关闭）。
- `gate` 与 `settle` 的每个结论会在控制数据库旁的 `northstar.jsonl` 追加一行去重记录。

## REFUSED（退出码 `4`）

`gate` 和 `settle` 在 PR、准入与 Claim 的对应关系或状态不成立、命令因此不能继续时返回 REFUSED。它不是对代码的结论，也不同于另外两种结果：FAILED 表示验证已执行但未通过；NEEDS_HUMAN 表示对应关系成立，但交付违反了前台已接受的交付规则（例如 PR 不是 Draft、正文缺少 `Refs #<Issue>` 或带有会在合并时关闭 Issue 的引用），或 head 处的验证面与受信任引用不一致，需要人工决定。REFUSED 的原因逐条列在输出的 `reasons` 里；原因不消除，重跑得到的仍是 REFUSED，也不要换一种调用方式绕过它。

`gate` 在验证开始前返回 REFUSED 的情况：

- 目标仓库的控制数据库还不存在，即尚无任何准入；
- 没有以该 PR 的 head 分支命名的准入；
- PR 来自另一个仓库（fork）；
- PR 的创建时间早于该准入的 Claim（视为更早的旧 PR）。创建时间取自 GitHub，Claim 时间取自运行命令的主机，两者允许一小段时钟偏差；若本机时钟偏快，需先校正；准入没有记录认领时间时同样拒绝；
- PR 不是 OPEN；
- Claim 不是 active（例如已释放），或其租约已过期。

此外，验证在 groundwork 的 worktree 里运行期间，若准入被改动、Claim 失效或租约过期、或 PR 不再是 OPEN，`gate` 也返回 REFUSED，这次验证的结果不予采用。

`settle` 返回 REFUSED 的情况：

- 目标仓库的控制数据库不存在，或没有以该 PR 的 head 分支命名的准入；
- PR 来自 fork，或创建时间早于该准入的 Claim（与 `gate` 相同的判断）；
- PR 的状态不是已合并（MERGED）或已关闭（CLOSED），也就是仍然打开。

遇到 REFUSED 时，把 `reasons` 交给人工并停止。其中 `settle` 因 PR 仍打开而拒绝的，PR 合并或关闭后再运行即可；其余情形需先处理 `reasons` 指出的问题。

## 信任边界

- 前台不拥有流程权威。放行只以 `gate` 在 groundwork 自己的 worktree 里对 PR 固定 head SHA 的独立验证为准；前台或 agent 自报的测试结果、截图和日志都不作为证据。
- `gate` 的结论是 Review 的输入，不是批准；验收、合并与关闭 Issue 仍属于人工。
- `gate` 不是沙箱：被验证的代码以运行者的系统用户身份执行。运行账号、GitHub 账号分离等前提见 `frontdesk.py` 文件开头的说明和各绑定的运维说明。
- 准入、放行与收尾涉及的规则、风险等级、授权和阈值，一律以 [ADR-016](../../doc/adr/ADR-016-external-frontdesk-integration.md) 和目标仓库的 L2 规范为准。

## 绑定目录约定

每个前台在 `.agents/frontdesk/<name>/` 下有一个薄绑定目录，`<name>` 与 `admit --frontdesk` 使用的前台名一致。绑定目录只放接线：

- 前台何时、以什么参数调用 `admit`，以及如何处理它的退出码；
- 如何把交付须知交给 agent（例如写到工单 worktree 的 git 目录，再在提示词里指向它）；
- 安装、配置与运维说明，以及该前台尚待核实的事实。

绑定目录不放规则、风险等级、授权或阈值，也不复制通用层的逻辑；需要这类内容时引用 ADR-016 或目标仓库的 L2 规范。

所有绑定共用 [`prepare_ticket.sh`](prepare_ticket.sh) 来准入并准备工单目录：它先检查本地条件，再调用 `admit`，然后在前台自己的克隆里按准入的分支和基线建工单 worktree，并把交付须知写进该 worktree 的 git 目录。绑定只负责把各自前台的工单信息映射成它的参数（参数说明见脚本开头）。

## 现有绑定

| 绑定 | 前台 | 状态 |
|---|---|---|
| [`dsh/`](dsh/README.md) | DSH superagent | W5 暂停 |
| [`desktop/`](desktop/README.md) | Claude 桌面应用（`dispatch` skill） | 试用 |
