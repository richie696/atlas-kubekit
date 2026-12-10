# U5 — PostgreSQL 单库恢复入口 Draft

状态：U5 组件卡已完成。正式 06 PostgreSQL 恢复命令、目标级 K1-V 规则、预览/精确确认、隔离目标接线及成功/失败结果展示已交付；真实 E2E 和 E1 隔离源数据库恢复路径均通过。独立管理机断开源集群、可信定时恢复点及版本级组合演练仍由 E0/E2-T/E2-D 验收，不再作为 U5 卡的额外门槛。此实现只允许写入不可变登记的隔离目标，不批准未登记目标写入。

## 职责与既有契约

- **U2** 拥有恢复点发现、预览、加密制品安全取回与字节校验；U5 不自行读 S3 或重写恢复点选择规则。
- **D2** 拥有 PostgreSQL 解密、版本/归档检查、新建数据库、导入与读回；U5 不复制 SQL/`pg_restore` 逻辑，也不覆盖或删除已有目标库。
- **K1-V** 拥有恢复尝试结果；U5 展示 D2 返回的实际 outcome，不自行判定成功。
- **U5** 拥有 06 菜单/命令的用户交互、预览、二次确认和错误映射。业务结果为同步能力请求：用户确认后调用 D2，获取已持久化的 outcome。

接口沿用现有 D2 `PostgreSQLRestoreExecution.execute(...)` 和 U2 `fetch_recovery_point(...)`；本 Draft 不增加通用插件总线、事件或第二套恢复状态机。

## 建议用户流程

1. 用户从 06 选择源集群身份、`postgresql` 类型和恢复点 ID。U2 读取并展示来源对象、namespace、policy、数据时间、目标存储、恢复密钥版本引用、字节校验可用性。
2. 用户选择一个**预先登记且标记为隔离/新实例**的 PostgreSQL 恢复目标，并输入新数据库名。目标实例身份与访问凭据由安全配置引用解析；06 不要求粘贴密码、私钥、S3 key 或在命令参数中传秘密。
3. 06 显示不可变恢复摘要：源 cluster/object、恢复点 ID、`dataAt`、恢复目标 ID、目标主机名（可脱敏）和新库名。只有输入与该摘要绑定的确认文本后才继续。
4. U2 将恢复点取回到管理机私有新文件并重新校验 manifest、大小和 SHA-256；随后 D2 通过受限 resolver 获取目标数据库凭据与 manifest 指定的 age identity，校验后再创建数据库。
5. 06 根据 K1-V outcome 显示 `succeeded`、`failed` 或 `outcome-unknown`。未知结果不得提示重试覆盖，也不得自动删除可能已部分恢复的数据库；用户需先检查该目标库。

## Beta 请求契约

权威定义为 [`postgresql_restore_request.py`](../../scripts/operations/protection/postgresql_restore_request.py)，[固定请求样例](../../examples/postgresql-restore-request.json)由 `tests.test_postgresql_restore_request` 直接读取，拒绝断言也在该测试模块。`read_request()` 对未知字段采用拒绝策略，因此 host、password、artifact path、age identity path 等不会悄悄进入跨模块请求。消费方可在真实目标解析未接入前先依赖该 v1beta1 DTO 和样例。

消费者编排位于 [`postgresql_restore_workflow.py`](../../scripts/operations/protection/postgresql_restore_workflow.py)。它拥有一个 U2 已校验制品 fetch Port 和 D2/K1-V execution Port；校验摘要绑定的确认文本后才取回制品，验证来源集群、恢复点与类型，再把明确的 request/target/database 传给 D2。它要求 outcome 回读的源对象、恢复点、restoreRequestId 和 targetId 与请求一致，避免把错配结果呈现为成功。真实 U2 fetch adapter 位于 [`postgresql_restore_fetcher.py`](../../scripts/operations/protection/postgresql_restore_fetcher.py)，仅通过已登记的 S3 target profile 取回被选中的 PostgreSQL 恢复点，并在私有临时目录中核对 manifest/点身份；目标档案及 D2 runtime 接线位于 [`postgresql_restore_target.py`](../../scripts/operations/protection/postgresql_restore_target.py) 与 [`postgresql_restore_runtime.py`](../../scripts/operations/protection/postgresql_restore_runtime.py)。本机 U5 runtime factory 位于 [`restore_runtime_factory.py`](../../scripts/operations/protection/restore_runtime_factory.py)，将 U2 fetcher、数据库 credential resolver、age identity resolver、隔离目标注册表、D2 runtime 与 K1-V SQLite adapter 接到同一 workflow，但要求调用方注入经评审的业务 verifier。06 `--protection-profile-save` 可登记 PostgreSQL 隔离目标与 age 私钥文件引用：目标只能由 `--profile-isolated` 显式确认，age 私钥留在外部 owner-only 文件，注册表只保存受保护路径和锁定后的公钥。数据库凭据仍使用独立的 PostgreSQL `secret://` resolver。

```json
{
  "schemaVersion": "postgresql-restore-request/v1beta1",
  "clusterIdentity": "cluster-lab-0001",
  "recoveryPointId": "rp-example-0001",
  "restoreRequestId": "restore-<unique-id>",
  "restoreTargetId": "pg-isolated-dr",
  "targetDatabase": "inventory_restore_20261204"
}
```

此 DTO 不携带 manifest 内容、临时 artifact path、数据库主机/端口、目标凭据、S3 凭据、age 私钥或自由格式错误文本。U5 的应用边界消费 `PostgreSQLRestoreRequest`，由运行时适配器通过 U2 取得已校验的 manifest/artifact，并调用 D2；D2 将受限 outcome 写入 K1-V。输入的 `clusterIdentity` 与 `recoveryPointId` 必须同时匹配 U2 选中的清单，`restoreTargetId` 必须解析到登记的隔离目标及其专属验证规则。

## 关键拒绝语义

| 风险 | Beta/组件断言 | 实际验收 |
| --- | --- | --- |
| 恢复点 ID 与集群不匹配 | 调用 U2/D2 前拒绝，不触发目标副作用 | VM116 断开源集群后仍只能用选定恢复点恢复 |
| 误写业务/源数据库 | 未登记的 target、未标记隔离的 target 或目标身份变化时拒绝 | 在专用隔离 PostgreSQL 实例恢复，源/生产实例保持不可达 |
| 人工确认与实际目标不一致 | 目标或数据库名改变后旧确认不再有效 | 界面显示摘要与执行结果中的目标一致 |
| 归档、密钥、数据库主版本错误 | 调用顺序在 D2 断言：拒绝后无成功 outcome，已有库不变 | 复用 D2 已知数据/约束/写入证据 |
| 导入后响应丢失 | 展示 `outcome-unknown`，不误报失败/成功，不自动 DROP/重跑 | 检查 K1-V 历史与实际目标库后再作人工判断 |
| 敏感信息泄露 | 扫描参数、stdout/stderr、报告和历史，不出现密码、私钥或令牌 | 真实入口仅存公开引用，临时文件权限和清理符合 D2 边界 |

## 目标级 K1-V 验证规则（已确定）

用户决定：每个隔离 PostgreSQL 恢复目标必须单独登记其业务预期，至少覆盖已知记录、约束和持久写入。K1-V 只有这三类检查全通过才允许成功；未登记规则、规则不匹配、查询失败或写入读回失败均不得成功。规则契约由 [`postgresql_restore_verification.py`](../../scripts/operations/protection/postgresql_restore_verification.py) 定义，消费样例为 [`postgresql-restore-verification.json`](../../examples/postgresql-restore-verification.json)。

规则按 `restoreTargetId` 独立登记到 owner-only 私有文件，内容不可变，不接受任意 SQL：

- `knownRows` 使用受限 schema/table/列标识符、匹配字段和值，以及期望字段和值；值仅允许字符串、整数、布尔和 null。匹配到的记录必须恰好一条。
- `constraints` 精确登记 schema、表和约束名，验收 PostgreSQL 主键、唯一、检查或外键约束仍存在。
- `writeProbe` 指定已预先创建的隔离验证表、唯一键列、值列和固定前缀。执行时生成随机键，使用独立 psql 进程提交写入，再由另一个连接读回；记录保留在专用 probe 表中作为持久证据，不自动删除。
- 注册规则文件必须是当前用户所有、权限仅本人可读写的常规文件；profile 注册表自身不可变且拒绝符号链接。恢复目标没有验证规则时，在创建 D2 引擎前失败。
- psql 使用临时 owner-only `.pgpass`、TLS `verify-full`、SQL stdin；密码、预期业务值及 SQL 不进入进程参数或 K1-V。K1-V 只保存三项检查 ID、通过状态和不含业务值的摘要证据 ID。

使用正式 06 注册规则：

```sh
chmod 600 postgresql-restore-verification.json
bash 06-maintain-cluster.sh --protection-profile-save \\
  --profile-kind postgresql-restore-verification \\
  --profile-target-id pg-dr-isolated \\
  --profile-verification-file ./postgresql-restore-verification.json
```

规则模板见 `examples/postgresql-restore-verification.json`。恢复目标登记与规则登记分两步进行，target ID 必须一致；修改规则时应使用新 target ID 并重新登记目标，避免已批准验收语义被静默改变。

被恢复的隔离数据库需预建以下专用表（该建表语句应纳入源库备份），验证器只允许向这个固定关系追加记录：

```sql
CREATE SCHEMA atlas_kubekit;
CREATE TABLE atlas_kubekit.restore_verification_probe (
  probe_id text PRIMARY KEY,
  probe_value text NOT NULL
);
```

2026-12-04 本机隔离真实 E2E 已消费该新验证器：PostgreSQL 16.15 + disposable RustFS，D1 age 加密制品恢复到空白目标库；target profile 的已知行、三项约束和专用 probe 写入后跨连接读回全通过。错误 age identity 在目标建库前拒绝，现有数据库冲突保护原数据，K1-V 成功/失败/冲突结果持久化；恢复点 `rp-46bf3cebdf374e09bd0868bb765dab8f`，制品 SHA-256 `8386e13b4114699f0d39597eb9f5f76d89a896de7cc4b06886ae3e14ef6a068b`。本轮临时 PostgreSQL 容器、网络和 runner image 已由脚本清理。该 E2E 验证 D2 与目标级 K1-V 规则能力，不代表 U5 的正式 06 恢复 CLI/交互已完成。

## 已交付边界与未决项

1. `restoreTargetId` 使用独立 PostgreSQL 恢复目标注册表，不复用 manifest 的 S3 `targetId`；每个不可变档案固定 host、port、TLS CA、versioned credentialRef 和隔离属性。仅明确登记为隔离实例的目标可解析；任意 host 输入和未登记目标在 D2 前拒绝。
2. PostgreSQL 登录凭据与 age 私钥解析保持分离。前者复用 P4 的 PostgreSQL `secret://` resolver；后者按版本引用解析到管理机外部 owner-only 私钥文件，并在注册与每次 resolve 时核对公钥身份。
3. U5 Beta 的消费样例使用 fake U2/D2/K1-V ports 覆盖成功、确认不匹配、来源错配和 outcome identity 错配；真实 fetch/runtime adapter 复用 U2/D2 既有组合能力，不重复跑完整 D1/D2 引擎矩阵。
4. 正式 06 入口 `--protection-postgresql-restore` 已接通恢复请求、恢复点预览、目标与规则前置核验、精确二次确认、D2 执行和 K1-V 结果输出。恢复点通过登记的 S3 target 读取，制品仅保存在私有临时文件中；不允许任意主机或数据库目标。

恢复目标、age 私钥、目标验证规则登记及 U5 CLI 的定向回归已通过。真实集成仍需 E1/E2-D 的源端断开及独立管理机验收。

历史记录（正式 U5 CLI 接线之前）：当时 macOS 门禁为 957 项通过、1 项平台限制跳过，相关定向组 54 项在 macOS/Linux Python 3.9/3.12 通过。该中间结果已由文末 2026-12-04 正式 CLI E2E 与 1046 项跨平台门禁取代。

历史门禁记录（U5 CLI 接线前）：此前全量 `python3 scripts/validate.py`：macOS 874 项通过、1 项跳过；Linux `python:3.9-slim` 和 `python:3.12-slim` 各 874 项通过、0 项跳过。随后当前树完整 macOS 门禁为 877 项通过、1 项跳过（233.631 秒）；本轮新增 S3 时钟分类边界用例在 Linux Python 3.9/3.12 各 3 项通过，完整 Linux 门禁未在新增用例后重跑。U5 请求/编排与 D2 outcome 的 18 项定向回归包含在完整门禁中。门禁通过不代表 U5 CLI、目标注册表或真实目标恢复已交付。

同一 U5/D2 定向命令在 `python:3.9-slim` 和 `python:3.12-slim`、Docker `--network none` 下各运行 18 项全部通过。该证据覆盖接口/编排 Python 兼容性，不覆盖 06 接线和真实恢复目标。

历史状态说明：在上述早期记录时，U5 尚未接入 CLI。当前状态以本文最前面的状态和文末“正式 06 U5 隔离恢复与跨平台验收”为准。目标实例创建/安装、S3 接入和隔离网络恢复仍归 E0/E1/E2，不由 U5 菜单隐式创建基础设施。


### 2026-12-04 正式 06 U5 隔离恢复与跨平台验收

正式命令 `python3 tests/e2e/postgresql_backup_restore_smoke.py --confirm atlas-postgresql-e2e --local-rustfs --protection-runtime-cli` 以退出码 0 完成 PostgreSQL 16.15、RustFS 临时对象存储与正式 06 路径的真实组合验收。流程从 profile 注册隔离恢复目标及目标级 known-row/constraint/write-probe 规则开始，预览并核对精确确认文本，取回已发布的 age 制品，恢复到新的隔离数据库。known row、3 项约束及固定 probe 写入后的新连接读回通过；错误恢复密钥在建库前拒绝，目标库重名时不覆盖原数据，K1-V 成功和失败 outcome 持久化。恢复点 `rp-c93e6859ef194fee8bde1248c63fd036`，制品 SHA-256 `b68a478e5964e53df00a1ef06fd83f364b569d5285fe386eebe7a6717efa2566`。

首次正式入口 E2E 安全失败并定位到文件身份不匹配：取件器临时名 `recovery.age` 与已验证 manifest 的 `artifact.fileName` 不同，D2 按设计拒绝恢复。修复后，取件器仅使用已校验 manifest 中受 `public_id` 限制的文件名；D2 basename 校验未放宽。重跑完整 E2E 通过，临时 PostgreSQL 容器、网络和 runner image 由脚本清理。

同一工作树 `python3 scripts/validate.py`：macOS Python 3.9.6 为 1046 项通过、1 项 Linux abstract Unix socket 平台限制跳过（289.336 秒）；Linux ARM64 Python 3.9/3.12 各 1046 项通过、0 跳过（257.902/236.344 秒）。

截至 2026-12-04 的记录曾将独立管理机断源演练列为 U5 未决项；随后任务边界复核确认它属于 E0/E2-D 组合验收，而非 U5 组件卡条件。2026-12-05 的 E1 实机记录进一步验证了源 PostgreSQL 停机且不可达时的正式 06 U5 恢复路径。U5 组件验收通过。独立管理机上的组合断源恢复结果见[最终测试报告](../../tests/reports/0.5.0/最终测试报告.md#组合断源恢复)。
