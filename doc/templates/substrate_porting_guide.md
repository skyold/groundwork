# 基底派生指南（阶段 A 之后）

状态：`IMPLEMENTED`（ADR-011 阶段 A，Issue #86；固定版本派生与 E 版本字段，ADR-015 C1，Issue #120）。本文件描述当前仓库真实的派生方式，不是计划。

## 零、先纠正三个前提

**一、基底与项目已经分层标记，但没有物理分离。**
ADR-011 把工程治理分成 L0（通用 agent 基底）、L1（通用治理形状）、L2（项目专有规范）三层。这三层现在是**标签**，不是目录：`AGENTS.md` 既是 L0 的路由入口，又是被 L2 策略锁覆盖的项目文件。阶段 B 才做目录分离。

**二、派生的四步不是"拷贝 → 描述 → 生成 → 完成"。**
真实顺序是六步：拷贝 → **清零** → **上锁** → 描述 → 生成 → 验收。缺"清零"和"上锁"两步，新项目第一天就是一套无法通过的验证器。

**三、L2 内容只能由项目所有者确认。**
六个 L2 槽位（`AGENTS.md`、`doc/00`、`doc/01`、`doc/03`、`doc/05`、`doc/06`）派生后是 `DRAFT` 骨架。AI 可以提案，不能确认。L2 锁记录的是骨架的哈希，不是已批准的规范。

## 一、一条命令派生

推荐形式是**固定版本派生**：指定 E 的一个 git ref（tag、分支或 commit），工具用 `git archive` 从该 ref 导出可移植集，不读当前工作树。

```bash
python3 scripts/port_substrate.py \
  --target ../newproject \
  --name "新项目名" \
  --package newproject \
  --confirmed-by <确认人> \
  --substrate <git-ref>
```

省略 `--substrate` 仍可从当前工作树拷贝（历史形式），但工具会在 stderr 打印警告 `非固定版本派生：从当前工作树拷贝，派生物不记录 E 版本`，且派生物的 `.agents/substrate.json` 不含版本字段。两种形式的具体差别见第一·一节。

参数：

| 参数 | 必需 | 作用 |
|---|---|---|
| `--target` | 是 | 目标目录，必须为空或不存在，且不能在源仓库内部 |
| `--name` | 是 | 项目显示名，替换 `Groundwork` |
| `--package` | 是 | 单一 Python 标识符，替换 `groundwork` |
| `--confirmed-by` | 是 | 首个 L2 锁的确认人。**没有默认值**，空值直接拒绝 |
| `--reason` | 否 | 锁的 `reason` 字段，默认 `initial L2 lock for a derived repository` |
| `--issue` | 否 | 锁的 `issue` 字段，默认 `substrate-bootstrap` |
| `--source-root` | 否 | 运行时根目录，默认 `src` |
| `--substrate` | 否（推荐） | E 的 git ref（tag、分支或 commit）。给出时用 `git archive` 从该 ref 导出，不读工作树；派生物记录 `substrate_version` 与 `substrate_commit`。ref 不存在、ref 下没有 `.agents/substrate.json`、或该文件没有合法 `substrate_version`，都直接拒绝 |
| `--dry-run` | 否 | 只打印计划（含派生源模式与解析出的 commit），不写任何文件 |

工具做五件事，顺序不可交换：

1. 拷贝可移植集（`.agents/`、`.github/`、`.codex/`、`.claude/skills/`、`doc/`，跳过 `doc/archive/`、`__pycache__` 与 L2 锁文件本身）。固定版本派生时，拷贝源是 `git archive <ref>` 导出的快照，路径集为该 ref 下 `.agents/substrate.manifest.json` 的 `e_paths` 并上述可移植集；
2. 按 `--name`/`--package` 改写三个标识符：`Groundwork`、`groundwork`、`groundwork.local`；
3. 写骨架：六个 L2 槽位、`doc/02`、`doc/04`、`doc/07`、`README.md`、`doc/README.md`、`src/<package>/__init__.py`、`.agents/substrate.json`（固定版本派生时含 `substrate_version` 与 `substrate_commit`）；
4. **L2 bootstrap**：算六个槽位的候选摘要 → 写 bundle → 写 lock；
5. **标识符复查**：按字节扫描整棵派生树，任一源项目标识符仍存在（例如非 UTF-8 文件被原样拷贝）即删除派生目录并以退出码 2 失败。派生物里不能有源项目的名字、包名或域名，这是 `doc/11` §七「派生不等于复制」的机器判据。

第 4 步是原本没有入口的动作。`check_l2_policy.py` 的 `--register` 要求已有 sealed 摘要，`--settle` 要求已有 pending 块，两者都不能给一个全新仓库建立第一份锁。

### 一·一、固定版本派生与 E 版本字段

E 的版本由 `.agents/substrate.json` 的两个字段承载（ADR-014 §3、ADR-015 §2）：

| 字段 | 格式 | 含义 |
|---|---|---|
| `substrate_version` | `MAJOR.MINOR` | E 的版本号。改错字、加测试、加可选能力升次版本；改任何通过条件、schema 或退出码升主版本 |
| `substrate_commit` | 40 位小写 hex | **该版本号开始生效的 commit**：它自己的 `substrate.json` 已经写着这个版本号。它是封印，不是「上次改动的 base」 |

`check_substrate_version.py`（登记在验证清单，R1 起必跑）核对四件事：两字段存在且格式合法；`substrate_commit` 在本地可解析（`git cat-file -e`，离线）且是 HEAD 的祖先；该 commit 下的 `substrate.json` 与当前树声明同一版本号；自该 commit 以来 `e_paths` 下没有任何文件变化——唯一例外是 `substrate.json` 本身的 `substrate_commit` 字段。沿封印链回看一层，版本号必须递增。没有跳过开关，也不认环境变量。

因此**改 E 永远是两个 commit**：

```bash
# 1. 改 E 文件，同时把 substrate_version 升一级；此时检查器会失败，这是设计
git commit -am "feat(substrate): ... ; bump substrate_version to 1.1"
# 2. 把刚才那个 commit 记为 substrate_commit，再提交一次；最终回执在这个 commit 上生成
python3 - <<'PY'
import json, pathlib, subprocess
p = pathlib.Path(".agents/substrate.json")
d = json.loads(p.read_text())
d["substrate_commit"] = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
p.write_text(json.dumps(d, indent=2) + "\n")
PY
git commit -am "chore(substrate): seal substrate_version 1.1"
```

为什么不用「bump PR 的 base commit」做锚点：base 的版本号比当前旧，之后任何 E 改动都会被判成「版本已相对 base 变过」，漂移永远查不出来。封印语义下，这个窗口不存在。

固定版本派生时，`--substrate <ref>` 解析出的 commit 与该 ref 下的 `substrate_version` 一并写入派生物的 `substrate.json`。注意派生仓库的 git 历史里没有这个 commit，所以 `check_substrate_version.py` 在派生仓库里（R1 起）会报「commit 不可解析」：消费方对 E 版本的核对（快照树摘要）是 ADR-015 C3 的内容，C1 不提供。派生仓库的 R0 回执不受影响，见下节。

`.agents/substrate-charter.md`（随 PR #118 引入）第四节第 2、3 条的「现状」列在本节实现合并后应改为「已实现」。

## 二、派生后立刻做的三件事

```bash
cd ../newproject
git init && git add -A && git commit -m "Derived from substrate"
python3 .agents/skills/deliver-change/scripts/check_repo.py
python3 .agents/skills/deliver-change/scripts/check_l2_policy.py
python3 .agents/skills/deliver-change/scripts/verify_repo.py \
  --risk R0 --target HEAD --output /tmp/receipt.json
```

生成器自检里 `check_repo` 会报 `unavailable: target has no git repository`。这不是跳过检查，而是明确未运行：`check_repo.py` 会调 `git ls-files` 与 `git diff --check HEAD`，工具不替使用者创建版本库历史。`git init` 之后必须自己跑一次。

实测基线（`--name "Acme Research" --package acme`）：`check_repo` 通过 77 文件 / 60 本地链接；`check_l2_policy --json` 的 `mode=verify`、`overall=passed`、`lock_digest == l2_policy_digest`。固定版本派生在 `tests/run_port_substrate_tests.py` 里以临时仓库复现：派生仓库 `git init` 并提交后 `verify_repo.py --risk R0` 回执 `passed`、`final_gate_eligible`；`grep` 不到 `Groundwork`、`groundwork`、`groundwork.local`。

## 三、你会得到什么

| 类别 | 内容 | 状态 |
|---|---|---|
| 通用验证器 | `check_repo.py`、`check_l2_policy.py`、`check_l2_externally.py`、`check_autonomy_boundary.py`、`verify_repo.py` | 原样可用 |
| Review 与回执工具 | `run_sealed_review.py`、`build_acceptance_packet.py`、`intake_readiness.py` | 原样可用，项目名已替换 |
| 通用治理文档 | `doc/08`、`doc/09`、`doc/adr/*`、`doc/templates/*` | 原样，标识符已替换 |
| 声明文件 | `.agents/substrate.json` | 指向新项目；固定版本派生时记录所消费的 `substrate_version`/`substrate_commit` |
| L2 六槽位 | `AGENTS.md`、`doc/00/01/03/05/06` | `DRAFT` 骨架 |
| 项目文档槽位 | `doc/02`、`doc/04`、`doc/07` | `DRAFT` 骨架 |
| 运行时 | `src/<package>/__init__.py` | 空包 |

## 四、你不会得到什么

- 已确认的项目规范。六个 L2 文件与三个项目文档都是占位内容。
- 任何 ADR、G 阶段闸门、实盘授权、真实凭证。
- 已裁剪的验证清单。`.agents/verification/manifest.json` 原样拷贝，其中指向 `tests/run_control_plane_tests.py`、`tests/run_engine_adapter_tests.py`、`tests/run_drill_tests.py`、`tests/run_g1_slice_tests.py` 与 `examples/g1_readonly_slice/` 的检查项在派生仓库里**会失败**，因为它们依赖尚未生成的运行时。这是有意为之：那些检查项是新项目实现后的验收门槛，不是基底缺陷。`substrate-version` 检查项在派生仓库里同样会失败（E 的 commit 不在派生仓库历史里），消费方核对留给 ADR-015 C3。
- 对 E 的本地修改权。派生物记录的是它消费的 E 版本；在派生仓库里直接改 `.agents/` 不会回流到 E，也不会被任何检查发现——那是 C3 的快照树摘要要解决的事。
- 已填好的 `doc/templates/` 实例。模板是起点，不是批准。

## 五、包重命名为什么安全

派生前，边界检查器把两个 L0 边界模块写成绝对路径常量：

```
src/groundwork/control_plane/worktrees.py
src/groundwork/engines/local_patch.py
```

改包名后这两个路径全部失效，合法的 git 调用被判违规（实测：`runtime-process-import`）。

现在常量拆成两半：

| 部分 | 位置 | 谁能改 |
|---|---|---|
| 槽位路径 `control_plane/worktrees.py`、`engines/local_patch.py` | `check_autonomy_boundary.py` 的 `BOUNDARY_SLOT_PATHS` | 只能通过 L2/ADR 治理变更 |
| 包根与源码根 | `.agents/substrate.json` 的 `layout` | 派生时声明 |

声明文件只能移动两级前缀，不能新增槽位、不能豁免文件。实测：`"exempt_files": [...]` → `unknown keys: exempt_files`；`package: "../src"` → `layout.package must be a single Python identifier`；缺文件、坏 JSON、`schema_version: 2`、布尔版本、缺键、类型错，全部非零退出，没有回退默认值。

判据一句话：**能让被约束者自己改通过条件的，一律不进声明文件。**

## 六、L2 上锁之后的日常变更

派生完成只是建立第一份锁。之后任何 L2 内容变更都必须三步，且不能自签：

1. `check_l2_policy.py --register`：只改锁，写入 pending 块记录意图摘要；
2. 修改 L2 内容与 bundle，不动锁；
3. `check_l2_policy.py --settle`：核对并消费 pending。

同一变更里同时出现 L2 内容与锁 → 退出码 72。未登记就改 → 71。登记的是已 sealed 摘要或 pending 未结算 → 73。缺 lock/bundle → 70/71。没有跳过开关，也不认环境变量。

## 七、为什么不做成 pip 包

D-101 把这件事拦住了，理由不是技术：只有一个消费者时接口无法被验证，提取独立包会制造跨仓库版本、授权与供应链负担。零依赖纯 stdlib 打包很便宜，便宜不是理由。

门槛是：第二个真实消费者端到端跑通 L0 状态机，并经独立 Review 确认它"消费同一合同而不是复制实现"。在那之前，派生用拷贝加生成器，不用安装包。

阶段 B（目录分离 `substrate/` 与 `project/`）同样被这个顺序约束：它要移动 L2 槽位路径，属 L2 治理变更，需要新 ADR 与三步上锁。收益是物理边界可见，成本是所有脚本的根定位方式要改。现在把常量收进一处，正是为了让那一步变便宜。
