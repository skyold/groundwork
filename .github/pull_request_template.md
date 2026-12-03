## 结果摘要

<!-- 说明用户可见或工程结果，不要只罗列修改文件。 -->

## 范围

- Refs #
- 父 Requirement：
- Delegation Envelope 版本：
- 风险等级：R0 / R1 / R2 / R3
- 变更类型与优先级：
- 范围内：
- 范围外：

## Claim 与追溯

| 项目 | 值 |
|---|---|
| Claim / Development Run |  |
| Base branch / SHA |  |
| Head branch / SHA |  |
| 模型、系统指令、skill、工具版本 |  |
| 相关 Decision / ADR |  |

## Work Graph 与 Issue 生命周期

- 临时 WorkItem 摘要：
- 新建的持久子 Issue 及其必要性：
- `completed` 自动关闭：
- `duplicate` / `absorbed` / `superseded` / `cancelled` / `obsolete` 处置：
- `finding-resolved` 及独立回归证据：
- ReopenEvent 或仍未决工作：
- 关闭操作的 operation key / 未知写入对账：

- 重复 Issue、活动 Claim 和开放 PR 检查：
- 依赖与阻断项状态：

## 验收标准

<!-- 逐项复制 Issue 验收标准并记录证据。 -->

- [ ] 标准：
  - 证据：

## Acceptance Packet

- 绑定的固定候选 SHA：
- 人类验收者：
- 可直接执行的验收步骤与预期结果：
- 自动验证与独立 Review 摘要：
- 未覆盖风险、已知限制和拒绝条件：
- 回滚方式：
- 请求的人类决定：接受 / 拒绝 / 补充证据 / 对精确 SHA 授权合并

## 决策与安全影响

- 决策/ADR 变化：
- 阶段闸门影响：
- 影响的安全不变量：
- 真实凭证或真实资金副作用：无 / 说明明确授权
- 回滚或恢复：

## 验证

### 开发者证据

| 本地命令或检查 | 结果 | 目标 SHA/状态 | 覆盖范围 |
|---|---|---|---|
| `python3 .agents/skills/deliver-change/scripts/verify_repo.py --risk R? --target HEAD --output <checkout外路径>` |  |  |  |

- 本地回执 digest 与保存/附件位置：
- Manifest / runner hash：
- `final_gate_eligible`：

跳过或无法执行的检查及原因：

### 独立验证

- Validation Run：
- 固定目标 SHA：
- Review 独立性：I1 隔离上下文 / I2a 同构隔离自动（密封组合）/ I3 人工
- Reviewer 类型、模型/供应商/工具或人工身份：
- 与开发者上下文和权限的隔离：
- Reviewer 路由、触发条件和风险分支：
- 各次运行起止时间 / wall-clock / Token / 费用状态：
- 外部供应商接收的精确数据范围、逐次用户授权和模型侧禁用工具：
- 单 SHA 尝试次数、超时、停止原因和产物 digest：
- 首选路径不可用时的切换记录：
- 结论：pass within stated coverage / changes requested / blocked / inconclusive
- 已覆盖和未覆盖的风险：
- Finding Issues、重复项和处置：

## 作者自检与 Review

- [ ] 基于 Issue 检查了完整 diff，而不只是实现摘要。
- [ ] 按适用范围检查了行为、兼容性、安全、授权、错误路径、幂等和恢复。
- [ ] 检查了缺失测试、文档漂移、敏感信息和无关修改。
- [ ] 没有修改验收标准、风险等级或 oracle 来使实现通过。
- [ ] 验证 finding 已记录、去重并处置；范围外 finding 未被静默塞入本 PR。
- [ ] 子 Issue 关闭权来自父 Requirement 和预声明策略；没有把子 Issue 全关当作父 Requirement 自我验收。
- [ ] 已达到风险等级要求：R1≥I1；R2≥I2a/I3（I1 单独不满足）；R3 强制 I3。

Review 发现及处理：

## 自动化预算与停止

- 时间、模型/Token/费用和外部 API 消耗：
- 修复轮次与 finding 数量：
- Reviewer 路由试运行样本编号 / 是否合格 / 是否到达复盘点：
- 是否触发无进展、超预算、目标漂移或外部状态未知停止条件：
- 需要工程师作出的最小决定：

## 第二环境与剩余风险

- 外部 CI：已停用（D-096），不作为合并前置
- 第二环境证据（可选）：未运行 / 主机或容器、同一 SHA 与 manifest、结果（未运行不阻断）
- 本地回执与第二环境是否同一 SHA/manifest，结果是否一致：
- `main` 合并后本地回执：待合并 / digest 与位置
- 剩余风险或后续 Issue：
- 合并/部署授权：未请求 / 已由谁明确授权：
