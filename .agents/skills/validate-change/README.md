# validate-change 的自治边界检查

本目录（及所有 skill scripts）的自治边界由
`.agents/skills/deliver-change/scripts/check_autonomy_boundary.py`
检查。该检查器位于交付 skill 之下，但扫描范围是 `src/**` 与全部
`.agents/skills/*/scripts/**`，包括本目录的 `run_sealed_review.py`。

## 设计：契约口径的语义扫描 + 唯一受控进程边界

该检查按 Issue #52 契约工作：扫描运行时代码、审计脚本与验证 manifest，
对合并、部署、凭证与资金语义失败关闭，并保证运行时代码只有一个受控进程
边界。它是结构性、语义性的扫描，不试图证明动态构造的 argv 安全，因此
不要求审计脚本的 argv 静态可证明。

- 运行时代码（`src/**`）默认不得导入或调用 subprocess、ctypes、pty，也不得
  调用 os.system、os.popen、os.exec*、os.spawn*。
- 唯一受控进程边界是 `src/groundwork/control_plane/worktrees.py` 与
  `src/groundwork/engines/local_patch.py`：它们可以整模块导入
  subprocess 并调用 run/Popen/check_output/check_call；argv 必须是字面量
  list/tuple、由字面量推导的局部变量或声明常量，其余 subprocess 成员、
  `shell=True`、`executable=`、`**` 解包、字面量 `git push` 与
  `gh pr merge` 仍违规。新增边界模块属于 L2 治理变更。
- 审计工具链允许动态 argv：变量、`list()`/`tuple()` 构造、`+` 拼接、
  `*` 解包与运行时解析的程序名都不违规；对静态可见的字面量 argv 仍检查
  程序与 git/gh 操作，命中 `git push`、`gh pr merge`、包装器、解释器
  `-c` 或白名单外程序即违规。动态元素只让该元素不可见，不使调用点本身
  违规。
- 执行器只能作为直接调用的被调用者出现：赋值给变量、作为参数传递、存入
  容器、经 `getattr`/`__import__` 取用，以及裸模块名（`m = subprocess`）
  一律违规。
- `shell=True`、字符串命令、`executable=`、`**` 解包、包装器程序、
  `os.exec*`/`os.spawn*`、`create_subprocess_shell` 与任何 `git push`、
  `gh pr merge` 一律违规。
- 验证 manifest 中的命令必须是 argv 数组，并拒绝 shell 元字符、包装器与
  危险 git 操作。
- 运行时代码与审计工具链中出现合并、部署、凭证与资金语义即违规：危险
  调用/属性名（merge_pull_request、merge、pr_merge、place_order、
  create_order、withdraw、terraform_apply、docker_push、kubectl/helm）、
  危险命令字符串（gh pr merge、git push、kubectl、helm、docker push、
  terraform apply）、敏感标识符（api_secret、private_key、secret_key，
  出现在名称、参数或字符串中）以及 AKIA/Bearer 形密钥字面量。
- 审计脚本只允许 `import subprocess`、`import asyncio`、`import os` 的
  整模块形式；别名与成员直接导入一律违规。
- 语法错误、编码错误与无法解析的输入记为违规，不当作 clean；扫描根缺失
  时退出码为 2。

## 已知残余风险

1. 审计脚本的动态 argv 无法静态证明，只能靠人工 Review。
2. 语义检测按名称、标识符与字面量匹配，刻意混淆（base64、字符串拼接、
   getattr 分发）可以规避。
3. manifest 命令只做语法层面校验，不判断命令的语义后果。
4. `check_autonomy_boundary.py` 与其测试文件以显式路径白名单豁免语义扫描；
   规则表、说明文字和测试夹具中的危险 token 不会被报告。这是自指豁免的
   已知残余风险，且只覆盖语义扫描：其余规则对该文件照常生效；豁免路径
   必须与检查器源码一起受 Review，不能由被测代码自行扩大。
