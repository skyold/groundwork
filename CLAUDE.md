@AGENTS.md

# Claude Code 入口

本文件只是 Claude Code 的指令入口，不含规则正文：上面一行导入根 `AGENTS.md`，它是唯一规则来源。

- 通用交付流程见 `.agents/substrate-rules.md`；其中“Agent 适配约定”说明各开发 Agent 的接入方式。
- 交付与验证 skill 的正文在 `.agents/skills/`，`.claude/skills/` 下是指向它们的薄入口。
- 分支使用 `claude/<number>-<short-slug>`；前缀不授予任何权限。
- 不要在本文件加入规则、风险等级或授权内容；这类变更属于根 `AGENTS.md` 的 L2 流程。
