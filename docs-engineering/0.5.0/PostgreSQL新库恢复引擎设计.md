# D2 PostgreSQL 新库恢复 v1beta1

## 职责与安全边界

D2 消费 S2 已取回的 K1-P 加密制品，在已登记的隔离目标 PostgreSQL 实例创建一个全新的数据库并执行 `pg_restore`。目标连接凭据与 age 解密身份通过独立 resolver 注入，不写入清单、策略、命令参数或日志。D2 不执行清理已有库、不覆盖库名冲突，也不声称通用数据断言已通过；业务数据、约束和持久写验证由 E2-D 的已知样本验收。

目标实例和目标库名由调用方显式选择。D2 先校验清单/密文字节数/SHA-256/age 头和私钥文件权限，再在私有临时目录解密，并用 `pg_restore --list` 验证归档可读。之后才用 `createdb` 创建目标库；它不使用 `--if-not-exists`，故并发同名创建不会覆盖。创建后导入失败会安全报错并保留部分目标库供人工检查，不自动执行 DROP。

首个支持矩阵仅允许源 server、pg_dump、age/pg_restore 可读的 0.5.0 档案版本组合；恢复时要求 pg_restore 与目标 PostgreSQL 主版本匹配清单声明的源主版本。未验证的跨主版本升级保持拒绝。

## 风险与验收矩阵

| 生产问题 | 验证 | 通过条件 |
| --- | --- | --- |
| 错恢复私钥导致误建空库 | age 解密失败 | 创建目标库之前返回 `credential-rejected`，无目标库/成功 outcome |
| 制品损坏却开始导入 | 摘要/头校验失败、pg_restore list 失败 | 目标未创建；错误为完整性或制品失败 |
| 误把恢复写到已有生产库 | 目标库同名、并发 createdb 冲突 | 不执行 DROP/覆盖；返回 target-conflict，原库不变 |
| 目标版本不兼容 | 源、restore 客户端和目标 server 主版本不一致 | 创建库前拒绝，返回 version-incompatible |
| 目标鉴权失败 | 目标 resolver 或 PGPASSFILE 错误 | 不输出原始数据库错误，不产生成功结果 |
| 导入中断被报告成功 | pg_restore 返回非零 | 不产生成功结果；保留部分目标库并明确失败，不自动清理有数据的库 |
| 私钥/密码泄露 | 假命令扫描 argv、env、输出及临时文件 | 私钥仅由受限文件供 age 读取；数据库密码仅在私有 PGPASSFILE，完成后删除 |

组件测试以隔离命令桩证明调用次序、私有文件和拒绝行为；不证明数据库引擎真实兼容。完成 D2 前还须执行真实兼容实例的已知行数/约束/一次持久写入，并保存 K1-V 结果。

当前引擎入口为 `PostgreSQLRestoreEngine.restore(manifest, encryptedArtifact, targetDatabase)`；D2 编排入口 `PostgreSQLRestoreExecution.execute(...)` 在调用引擎前写入 `running`，再调用注入的验证器，并将成功、确定失败或 `outcome-unknown` 通过 K1-V Port 保存。只有 PostgreSQL 已知记录、约束保留和持久写入三项检查均通过才记录成功；缺项或失败都记录 `verification-failed`，并保留可解析的部分检查证据。引擎在导入后无法读回目标时抛出专用的结果未确认错误，编排层写入 `outcome-unknown`，不伪报确定失败或成功。`python3 -m unittest tests.test_postgresql_restore_execution tests.test_restore_outcome_contract tests.test_restore_history tests.test_postgresql_restore` 覆盖编排状态、结果持久化和引擎拒绝路径。

2026-12-01，`python3 tests/e2e/postgresql_backup_restore_smoke.py --confirm atlas-postgresql-e2e` 在全新 PostgreSQL 16.15 目标实例上经 D2 编排层真实解密并恢复；注入的 E2E 验证器核对 2 条已知记录/数量合计 7、主键/唯一/check 三种约束，插入新记录后仍可读，并确认重复唯一键被拒绝。另用不匹配的有效 age 身份验证恢复在建库前安全拒绝，尝试覆盖已存在目标库时被拒绝且原数据保留；三次尝试的成功、错误密钥失败及目标冲突结果均从 SQLite 历史读回。最新恢复点 `rp-73b10e2fda304d06ac69061124e4f352`，制品 SHA-256 `a402a17a0fdf9c7edbd5357b7d93fb80aef0fecf9bfa07a3c4c974cc42661359`。源和目标均使用独立随机口令及 TLS `verify-full`；演练用 age 身份仅存于临时私有目录。该证据验证本机同主版本 D2 引擎及 K1-V D2 结果持久化路径；不等于 06 用户流程或 VM116 断源恢复验收。生产验证器、管理机 S3/06 连接仍由 E1/E2、U5 和 E0 验收，不在本次本机冒烟范围内。

2026-12-02 在当前工作树重跑同一命令成功，确认本次变更后的行为仍满足上述验收。恢复点 `rp-3f265bce640f4359922240e550554168`，制品 SHA-256 `2f6b386b8e9a98a0f829320ecb8a1755832ceba8d9c655fda341636cf62f8f85`；源 server/pg_dump 16.15，age 1.3.2，目标 PostgreSQL 16.15 Debian。脚本确认容器、临时网络和 runner image 使用本轮专属名称并完成清理。该次复验不扩大到 VM116/06/S3 的管理机断源链路。

2026-12-04 通过 `tests/e2e/run_postgresql_s3_backup_smoke.sh --protection-runtime-cli` 复验真实 D2 与正式 06 P4/U1 组合：成功恢复到新库，并核对已知记录、三类约束和恢复后持久写入；错误密钥在建库前拒绝，已有目标保持不变，K1-V 成功/失败/冲突 outcome 均持久化。D1/S3 制品 SHA-256 `6cc63d19aa755dbfc4175dbae71010cc21e144ae96b6f4901cd8dfaeacb0cf78`。运行后清理本轮隔离容器、网络和 runner image。此证据不替代 VM116 无源端连接下取回，或独立目标集群/实例的 E2-D 演练。

2026-12-04 在收紧 K1-V 检查集后运行 `python3 tests/e2e/postgresql_backup_restore_smoke.py --confirm atlas-postgresql-e2e --local-rustfs` 通过，恢复点 `rp-2d1faceebc1843518e156aeaba6fa58b`，制品 SHA-256 `d751ffee7dfd3204ebedc0b58a79d0e945c347e4b2f1d71379a6c7e51448289f`。真实 verifier 的已知行、3 类约束和持久写入完整通过；成功、错误密钥及目标冲突 outcome 均持久化。该结果验证新的完整检查集判定能承载真实 D2 证据。远端 RustFS 重测在 S3 桶访问阶段遇到 403；VM117 时钟较本机落后约 35 小时且未同步，时间差可能导致 SigV4 拒绝，须恢复 NTP 后再做远端验证。
