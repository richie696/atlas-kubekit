# K1-V 恢复演练结果 v1beta1

恢复用例 C2、L2、D2 为每次恢复尝试写入公开结果；U3～U5 显示执行状态，M1 查询对象最近一次演练和最近一次成功证据。契约不依赖具体引擎、监控后端或数据库。

接口为 [RestoreOutcome 类型、read_outcome 和 summarize_outcomes](../../scripts/operations/protection/restore_outcome.py)，字段以[成功后失败样例](../../examples/restore-outcomes.json)为准。targetId 是恢复目标的公开别名，不是凭据或连接串；evidenceId 只引用独立受控的校验报告，不内嵌业务数据、原始日志或异常文本。

| 字段 | 含义 |
| --- | --- |
| clusterIdentity、objectKind、objectId | 源对象身份，和 K1-P 恢复点清单一致；PVC 对象 ID 使用源 PVC UID。 |
| policyId、recoveryPointId | 产生本次演练的保护策略和已完成恢复点。 |
| restoreRequestId、restoreRunId | 逻辑演练请求与唯一执行尝试；重试保留请求 ID，生成新的 run ID。 |
| targetId | 已登记的隔离恢复目标别名。生产系统不得使用任意 URL 或口令作为目标 ID。 |
| status、errorCode | running、succeeded、failed、outcome-unknown；失败与未核实均不得作为成功。 |
| checks | 标准化检查 ID 和 passed、failed、not-run 状态；一个检查 ID 只出现一次。成功记录要求至少一项检查且全数通过。 |
| startedAt、endedAt | UTC 时间。运行中 endedAt 为 null，其余状态结束时间不得早于开始时间。 |

成功、随后失败的两条记录属于同一源对象。消费端调用 summarize_outcomes(records, clusterIdentity, objectKind, objectId)，得到 latestOutcome 和 lastSuccessfulOutcome 两个独立结果。较新的失败覆盖“最近一次状态”，但不覆盖最近成功记录；空结果返回两个 null。聚合按开始时间排序，时间相同时以 restoreRunId 稳定排序。消费者必须用完整源对象身份隔离同名对象。

## 结果持久化边界

`RestoreOutcomeStore` 是恢复用例面向结果历史的最小同步 Port，位于 K1-V 契约模块。`SQLiteRestoreOutcomeStore` 是管理机本地适配器；它只负责私有 SQLite 文件、结构校验、按 request/run ID 幂等写入和读取，不依赖 C2/L2/D2。各引擎不得直接操作该数据库。写入只允许首次创建或同一 run 从 `running` 转为一个终态；相同记录重放无副作用，已结束记录不能被改写。恢复用例应在返回调用方前持久化终态；若最终结果无法核实，写 `outcome-unknown`，不推断成功。

依赖方向：`C2/L2/D2 orchestration -> RestoreOutcomeStore Port -> SQLite adapter`；`U3/U4/U5/M1 -> list_for_object + summarize_outcomes`。SQLite 是当前独立管理机的 Beta 默认实现，存储文件权限为 0600，目录为当前用户私有目录。此实现不提供跨多管理机共享或高可用；如果管理端变为多副本，再以相同 Port 实现共享持久化适配器，不能让引擎绑定新的数据库 SDK。

恢复引擎按自身能力选取检查项：控制面通常检查目标 API 读回和写入；Longhorn 检查文件 SHA-256 和新写入；PostgreSQL 检查已知记录、约束和写入。公共契约仅验证检查记录结构，不替代各引擎对验证内容真实性的证明。failed 可保留已通过的部分检查，便于定位恢复到哪一步；未知执行结果使用 outcome-unknown，不能伪报为确定失败或成功。

## 消费验证

在仓库根目录运行：

```sh
python3 -m unittest discover -s tests -p 'test_restore_outcome_contract.py'
```

样例验证最新失败仍可与最近成功证据并列查询、跨集群同名对象隔离、空结果、运行中/未核实状态和无效输入。`tests.test_restore_history` 验证私有 SQLite 读写、跨集群隔离、同一记录重放、running 到终态迁移、终态冲突拒绝及符号链接路径拒绝。管理机 CLI 中的恢复用例接线和独立检出消费由 C2、L2、D2、U3～U5、M1 后续验收；当前 Beta 仅交付稳定契约与存储 Adapter，不声称真实引擎已写入该历史。
