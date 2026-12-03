# 本文件同时是仓库级路由入口和被 L2 策略锁覆盖的项目规范文件。（派生骨架）

状态：`DRAFT` — 由 substrate 派生生成，尚未由项目所有者确认。

待项目所有者填写：

- 仓库级不变量与安全边界；
- 风险分级 R0–R3 与各自的最低门槛；
- 授权、关闭权限、Review 映射与项目事实。

通用交付流程见 `.agents/substrate-rules.md`。
本地验证与 Review 韧性见
[doc/09](doc/09_local_verification_and_review_resilience.md)。

确认之前，本文件中的任何陈述都不构成已确认的规范、授权、阈值或决定。
L2 策略锁记录的是本占位内容的哈希，不是已批准的规范。
确认与刷新流程：`.agents/policy/` 的三阶段变更
（`--register` → 修改内容与 bundle → `--settle`），
且不得由同一变更同时写入内容和锁。
