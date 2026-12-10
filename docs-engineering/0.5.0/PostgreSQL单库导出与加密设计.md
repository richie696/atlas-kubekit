# D1 PostgreSQL 单库导出与加密 v1beta1

## 职责与依赖

D1 的唯一职责是把指定 PostgreSQL 单库导出成加密、可发布的文件制品，并生成 K1-P `RecoveryPointManifest`。P2 定义的 `BackupEngine.execute(request, run_id)` 是既有稳定协作入口；D1 作为可选引擎实现接入，不改 P2 核心，也不依赖 S3。数据库访问和 age recipient 均通过最小 resolver 注入；具体凭据库、目标存储与调度由后续任务组装。

依赖方向：`P2 -> BackupEngine`；`PostgreSQLBackupEngine -> PostgreSQLCredentialResolver / AgeRecipientResolver / pg_dump / psql / age`。resolver 仅按版本引用解析；明文密码和恢复私钥不进入策略、BackupRequest、argv、环境变量、运行记录或日志。age recipient 是公开值，只允许由 `recoveryKeyRef` 解析；私钥留给 D2 的恢复侧。

PostgreSQL 导出使用 `pg_dump --format=custom --no-owner --no-privileges`，新实例由 D2 负责导入。D1 在开始和结束读取服务器版本、记录 `pg_dump` 与 age 工具版本。数据库连接参数由受校验的连接配置提供；密码只写入属主私有、生命周期受限的临时 `PGPASSFILE`，执行结束立即清除。`pg_dump` 和 `age` 的 stdout/stderr 不转发给操作员，避免错误上下文携带 SQL 或凭据。

## 输入、产物与失败语义

引擎配置绑定 `credentialRef`、`recoveryKeyRef`、连接主机/端口和私有 artifact 目录；`request.objectName` 是数据库名。消费方先用 `engine_version(database)` 读取实际 server、pg_dump、age 版本，并将结果写入不可变 P2 请求的 `engineVersion`；正式执行会再次核验，发生版本漂移即拒绝该请求。首版要求 PostgreSQL server 与 pg_dump 主版本相同；D2 也要求 pg_restore 和目标 server 与清单源主版本一致。未经真实矩阵验证不自动跨主版本恢复。`parametersSha256` 必须由调用方对数据库身份、连接配置、两条版本引用、custom 格式和固定导出选项计算，不能包含明文凭据。引用版本变化必须生成新的逻辑请求。

成功返回与 request/run 完全一致的 K1-P 清单，`artifact` 记录 `.age` 文件名、密文字节数、SHA-256、age 及 `recoveryKeyRef`。只有 `pg_dump` 成功、加密成功、密文头/文件属性/摘要校验完成后才返回制品；任何失败都移除本次明文与不完整密文，不让 P2 发布完成标记。加密制品存于私有 0700 run 目录、文件 0600。制品目录属于管理机本地暂存；S1 发布成功后如何按保留策略清理由后续接线任务负责。

错误只返回稳定、安全错误类别：数据库鉴权失败、源端不可达、工具缺失/执行失败、加密失败、私有文件违规。不得包含进程原始错误文本、SQL、密码、主机口令或连接串。

## 风险与验收矩阵

| 生产问题 | 验证 | 通过条件 |
| --- | --- | --- |
| 错密码或数据库不可达却出现“备份成功” | resolver 拒绝、pg_dump 非零、psql 失败 | 不返回 manifest，不产生可发布 artifact；仅有安全错误类别 |
| 凭据从参数或日志泄漏 | 假命令记录 argv、环境变量键及权限受控 PGPASSFILE 内容；扫描捕获输出和异常 | 密码只在 0600 临时文件中短暂存在；不在 argv/env/CLI/log/database 状态；操作结束文件消失 |
| 明文 dump 遗留在管理机 | pg_dump 成功后 age 失败、超时、中断 | 仅不完整 run 目录被清理；没有 `.dump` 明文残留或完成清单 |
| 加密文件被截断/损坏 | age 产生空文件、错误头或改写期间失败 | D1 在返回前验证 regular-file、权限、头、大小和 SHA-256；无效制品拒绝 |
| 工具版本不兼容导致无法恢复 | 命令版本输出组合 | 清单 `engineVersion`、`formatVersion` 和数据时刻完整记录；格式固定为 `pg-custom-age-v1` |
| 并发调用相互覆盖临时文件 | 两个不同 runId 并发在同一私有目录执行 | 每次 run 独立目录，不能覆盖彼此；同 request 的串行保证由 P2 锁负责 |

自动化组件测试使用假 `pg_dump`、`psql` 和 `age` 可执行文件，只验证 D1 边界，不能替代真实 PostgreSQL 兼容实例验收。D1 的现场通过条件仍是 E0 声明支持版本上导出已知记录，并由 D2 在隔离新实例核对约束与读写。

## 当前实现证据

`PostgreSQLBackupEngine.engine_version(database)` 可在组装 P2 请求前读取 PostgreSQL server、pg_dump 与 age 版本；`execute` 会复查版本并拒绝漂移。`python3 -m unittest tests.test_postgresql_backup` 覆盖成功清单、0600 凭据文件、清除继承的 PG 环境变量、明文/部分密文清理、版本冲突和 resolver 错误脱敏；还覆盖 D1 实际引擎经 P2 与 K1-P Adapter 发布、发现唯一恢复点，以及完成标记写入后模拟丢失回执并重试时不再执行第二次导出。

2026-12-01，运行 `python3 tests/e2e/postgresql_backup_restore_smoke.py --confirm atlas-postgresql-e2e`：隔离 Docker 网络内的 PostgreSQL 16.15 源实例，通过 TLS `verify-full`、pg_dump 16.15 和 age 1.3.2 完成真实数据导出与加密；本次恢复点为 `rp-47c1dee121a84a37b733af51324aab83`，制品 SHA-256 为 `4569b9a768447cc40e95843de5fddb7f0e3805bb92f489457475785b05b5f023`，并由目标侧校验。源端仅使用 `atlas` 测试角色，无附加角色或扩展；目标恢复由 `atlas` 执行。此证据满足本机兼容实例的 D1 引擎验证；没有验证 06 操作入口、VM116 远端 S3 拉取或源集群离线恢复。

2026-12-04 通过 `tests/e2e/run_postgresql_s3_backup_smoke.sh --protection-runtime-cli` 验证真实 D1/P2/VM117 RustFS/06 路径：隔离 PostgreSQL 16.15 使用 TLS `verify-full` 导出并 age 加密，P2 发布至 RustFS；随后用正式 06 保存 v1beta2 策略并完成手工备份。恢复点 `rp-c4ddf88996db4a578c720bf6bf547847`，SHA-256 `6cc63d19aa755dbfc4175dbae71010cc21e144ae96b6f4901cd8dfaeacb0cf78`；错误恢复密钥在目标建库前拒绝，既有目标保护和 K1-V 历史读回通过。S3 时钟预检先因服务端落后拒绝写入；依 G5 授权校正 VM117 时间后复跑成功。临时容器、网络和 runner image 已清理。该证据未模拟源集群断连，也未证明 VM117 持续 NTP 同步。
