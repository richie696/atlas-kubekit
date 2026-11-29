# K1-R 备份尝试记录 v1beta1

P2 写入每次执行的公开记录。U1 用它显示尝试历史，M1 用它识别已发布恢复点的尝试。三方使用同一份 [BackupRun 类型和 read_run 校验入口](../../scripts/operations/protection/backup_run.py)。JSON 字段固定，空值显式写 null。非法输入抛出 OperationError，错误键为 ops.protection.invalid。

同一源集群内的逻辑请求复用 requestId，每次尝试使用独立 runId。clusterIdentity 使用源集群身份。PVC 使用实际命名空间、名称和 UID。控制面与 PostgreSQL 使用策略登记的稳定对象 ID 和公开名称，namespace 填 null。数据库名称含特殊字符时用登记别名，真实连接参数留在引擎配置中。startedAt 和 endedAt 使用 UTC 时间，格式示意见[回执丢失与重试样例](../../examples/backup-run-retry.json)。

| status | endedAt | recoveryPointId | errorCode |
| --- | --- | --- | --- |
| running | null | null | null |
| publication-unknown | 本次尝试结束时刻 | null | publication-unconfirmed |
| failed | 本次尝试结束时刻 | null | 契约中列举的故障码 |
| published | 本次尝试结束时刻 | 已确认的恢复点标识 | null |

样例的第二次尝试确认了同一请求已产生的恢复点。展示历史时按集群和请求归组，保留两次尝试。计算备份新鲜度时需要取 K1-P 清单里的数据时间，重试结束时刻容易高估数据的新鲜程度。K1-R 只校验单条记录，远端唯一发布和请求参数冲突由 P2、S1 接线验证。

在仓库根目录运行下列消费样例，无需连接集群。

```sh
python3 -m unittest discover -s tests -p 'test_backup_run_contract.py'
```
