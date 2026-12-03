# K1-V 恢复演练结果 v1beta1

恢复用例 C2、L2、D2 为每次恢复尝试写入公开结果；U3～U5 显示执行状态，M1 查询对象最近一次演练和最近一次成功证据。契约不依赖具体引擎、监控后端或数据库。

接口为 [RestoreOutcome 类型、read_outcome 和 summarize_outcomes](../../scripts/operations/protection/restore_outcome.py)，字段以[成功后失败样例](../../examples/restore-outcomes.json)为准。targetId 是恢复目标的公开别名，不是凭据或连接串；evidenceId 只引用独立受控的校验报告，不内嵌业务数据、原始日志或异常文本。

| 字段 | 含义 |
| --- | --- |
| clusterIdentity、objectKind、objectId | 查询与聚合使用的规范源身份键，和 K1-P 恢复点清单一致；PVC 对象 ID 使用源 PVC UID。namespace、objectName 是身份描述字段，不替代此键。读取端和聚合端拒绝格式非法的身份键。 |
| policyId、recoveryPointId | 产生本次演练的保护策略和已完成恢复点。 |
| restoreRequestId、restoreRunId | 逻辑演练请求与唯一执行尝试；重试保留请求 ID，生成新的 run ID。 |
| targetId | 已登记的隔离恢复目标别名。生产系统不得使用任意 URL 或口令作为目标 ID。 |
| status、errorCode | running、succeeded、failed、outcome-unknown；失败与未核实均不得作为成功。 |
| checks | 标准化检查 ID 和 passed、failed、not-run 状态；一个检查 ID 只出现一次。成功记录要求至少一项检查且全数通过。 |
| startedAt、endedAt | UTC 时间。运行中 endedAt 为 null，其余状态结束时间不得早于开始时间。 |

成功、随后失败的两条记录属于同一源对象。消费端调用 summarize_outcomes(records, clusterIdentity, objectKind, objectId)，得到 latestOutcome 和 lastSuccessfulOutcome 两个独立结果。较新的失败覆盖“最近一次状态”，但不覆盖最近成功记录；空结果返回两个 null。聚合按开始时间排序，时间相同时以 restoreRunId 稳定排序。消费者以规范身份键隔离对象；同集群中同名但位于不同命名空间的 PVC 由 UID 分开。

## 结果持久化边界

`RestoreOutcomeStore` 是恢复用例面向结果历史的最小同步 Port，位于 K1-V 契约模块。`SQLiteRestoreOutcomeStore` 是管理机本地适配器；它只负责私有 SQLite 文件、结构校验、按 request/run ID 幂等写入和读取，不依赖 C2/L2/D2。各引擎不得直接操作该数据库。读取时适配器会把索引列中的集群/对象身份与权威 JSON 记录交叉校验；发现不一致即拒绝返回，避免损坏记录被归属到错误集群或对象。写入只允许首次创建或同一 run 从 `running` 转为一个终态；相同记录重放无副作用，已结束记录不能被改写。恢复用例应在返回调用方前持久化终态；若最终结果无法核实，写 `outcome-unknown`，不推断成功。

依赖方向：`C2/L2/D2 orchestration -> RestoreOutcomeStore Port -> SQLite adapter`；`U3/U4/U5/M1 -> list_for_object + summarize_outcomes`。SQLite 是当前独立管理机的 Beta 默认实现，存储文件权限为 0600，目录为当前用户私有目录。此实现不提供跨多管理机共享或高可用；如果管理端变为多副本，再以相同 Port 实现共享持久化适配器，不能让引擎绑定新的数据库 SDK。

恢复引擎按自身能力选取检查项：控制面通常检查目标 API 读回和写入；Longhorn 检查文件 SHA-256 和新写入；PostgreSQL 检查已知记录、约束和写入。公共契约仅验证检查记录结构，不替代各引擎对验证内容真实性的证明。failed 可保留已通过的部分检查，便于定位恢复到哪一步；未知执行结果使用 outcome-unknown，不能伪报为确定失败或成功。

## 消费验证

在仓库根目录运行：

```sh
python3 -m unittest discover -s tests -p 'test_restore_outcome_contract.py'
```

2026-12-02 消费方干净检出验证：在共享提交 `ed0ed82` 的 detached worktree 中执行上述命令，4 项通过；验证无需 C2/L2/D2 真实实现即可消费 Beta 样例。

2026-12-03 将提交 `ed0ed82` 推送为共享分支 `dev/0.5.0-k1-v`，并创建 Draft PR [#1](https://github.com/richie696/atlas-kubekit/pull/1)。在该提交的干净 detached worktree 重跑合同与历史测试，8 项通过；`examples/restore-outcomes.json` 的 2 条消费样例均通过 `read_outcome`。首次远端矩阵发现测试 fixture 缺少 K8s 镜像仓库值及 macOS 专用 `/private/tmp` 假设，已在 `459f9bd` 修正。PR CI run `47140515743` 在 Ubuntu 24.04/macOS 15 Intel、Python 3.9/3.12 四个 job 全通过，各运行 666 项；macOS 两项各跳过 1 项仅适用于 Linux 的测试。当前工作树又增加了 SQLite 索引身份一致性校验，K1-V/历史/D2 定向回归 20 项通过，尚未纳入共享提交和远端矩阵。C2/L2、06 用户流程 U3～U5 和 M1 的真实消费/接线验收仍未完成。

样例验证最新失败仍可与最近成功证据并列查询、跨集群同名对象隔离、同集群跨命名空间同名 PVC 隔离、空结果、运行中/未核实状态和无效输入。规范身份键校验与 SQLite 查询入口共用相同规则：集群身份须符合 UID 格式，对象类型须在枚举内，PVC 的对象 ID 须符合 UID 格式。`tests.test_restore_history` 验证私有 SQLite 读写、身份隔离、同一记录重放、running 到终态迁移、运行态记录不可改写、终态字段不可变、终态冲突拒绝、索引身份损坏拒绝及符号链接路径拒绝；合同、历史和 D2 协调器定向回归 `python3 -m unittest tests.test_restore_history tests.test_restore_outcome_contract tests.test_postgresql_restore_execution` 共 20 项通过。`PostgreSQLRestoreExecution` 已作为 D2 编排层消费此 Port；本地真实 PostgreSQL E2E 通过该编排记录成功恢复、错误密钥和已有目标冲突三种结果。C2、L2、06 用户流程 U3～U5、M1 尚未接线或验收；不能据此推断这些消费者已完成。
