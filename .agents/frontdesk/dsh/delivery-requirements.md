# DSH 交付须知注入段

本文件是 DSH 绑定的一部分（ADR-016 规则 9，Requirement #5 W4）。下面分隔线之间的文字原样粘贴到 DSH 中 worker 会读到的提示词段（例如 Settings 里的 delivery requirements 段，或团队级 worker 指令），用来把 groundwork 的交付须知交给 agent。

这里不定义任何规则：分支、基线、PR 形式、禁止事项都以 `prepare.sh` 为每个工单写下的交付须知文件为准；本段只告诉 agent 去哪里读它，以及 DSH 侧需要注意的操作细节。交付须知的正文由 `frontdesk.py admit` 生成，随 groundwork 更新而更新，不要把它的内容抄进 DSH 配置。

---

## groundwork 交付须知

这个仓库的工单由 groundwork 准入。开始任何改动之前，先在工单目录里运行：

```sh
cat "$(git rev-parse --absolute-git-dir)/groundwork-delivery.md"
```

并严格按其中的交付须知工作。要点（以该文件为准）：

- 只在当前检出的分支上提交，不新建、不切换、不重命名分支；推送时保持同一个分支名，DSH 依靠分支名的最后一段把 PR 绑定到本工单。
- 只开 Draft PR，正文写 `Refs #<Issue 号>`，不要写 `Closes`/`Fixes`。
- 不要合并 PR，不要开启自动合并，不要把 Draft PR 改为 ready。
- 交付须知文件在 git 目录里，不在工作区里；不要把它复制进仓库或提交。
- 找不到该文件时停止工作，并在工单中说明“未找到 groundwork 交付须知”，不要自行猜测分支或基线。

---

## DSH 侧配置提醒

- 不要启用 DSH 中任何会让 agent 合并 PR、开启自动合并或把 PR 标为 ready 的提示词段或设置；验收和合并只属于人工。
- 如果 DSH 的默认交付提示词要求 agent 自建分支或从默认分支开工，用本段替换那部分内容，否则会与 `prepare.sh` 建好的分支冲突。
