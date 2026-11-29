# K1-P 恢复点发布与发现 v1beta1

S1 负责发布，B1、B2、B3 提供制品，S2 和 U2 读取已完成的恢复点。公共接口沿用 K1-R 的 Python 类型与 JSON 校验方式。提供方和消费方共用 [read_manifest 与 compare_request](../../scripts/operations/protection/recovery_point.py)、[三类清单样例](../../examples/recovery-point-manifests.json) 和 [K1-R 尝试记录](K1-R.md)。

## 发布与读取

每个存储目标由独立配置的根位置及公开别名 `targetId` 标识。文件制品写入该根下的 `<clusterIdentity>/<policyId>/<recoveryPointId>/<runId>/<fileName>`。发布者为每次尝试分配独立写入位置，在核实制品后以集群和逻辑请求为键，条件创建 `requests/<clusterIdentity>/<requestId>.json`。该对象存放完整清单，也充当完成标记。S2 只从完成标记发现恢复点。校验失败需报告清单无效。未发布的制品不能进入可选列表。不同目标之间的请求绑定由运行器先持久化，单端点内的条件写入由 S1 负责。

| 源对象 | 制品和取回语义 |
| --- | --- |
| kubeadm 控制面、PostgreSQL 单库 | 记录文件名、正整数密文字节数、SHA-256、age 加密方式及恢复密钥引用。S2 在受控位置校验取回的密文，再交给引擎解密。 |
| Longhorn PVC | 保存目标别名、源卷名称与原生备份 ID。B2 经 Longhorn 确认远端备份完成；恢复、读取及清理由原生接口解释引用。 |
| 0.4.0 外部登记 | 继续通过原有受管 ConfigMap 读取入口展示来源对象和密文校验结果，恢复能力显示未验证。该登记无法作为 v1beta1 完成标记被选取。 |

`dataAt` 是引擎报告的数据时刻，`completedAt` 是确认制品完成的时刻。二者使用 UTC。`engineVersion` 和 `formatVersion` 描述创建制品的引擎版本及格式。清单只存公开标识，连接参数和凭据由环境配置解析。结构校验只证明字段有效，取回字节、解密及实际恢复分别由对应任务验证。

## 发布重放

发起方按引擎固定影响备份结果的公开参数及其默认值，使用仓库的 `models.fingerprint` 得到 `parametersSha256`，在第一次写入前保存该请求绑定。密钥使用版本化引用。凭据值、执行尝试 ID 和运行时间不参与摘要。控制面、单库和卷的具体参数由各引擎定义。

S1 遇到已存在的完成标记时调用 `compare_request`。同一集群和请求的目标、策略、源对象及参数相同，返回 `replay`，复用原清单的恢复点和实际发布者。上述参数改变，返回 `request-conflict`，保留原结果。其他集群或其他请求返回 `different-request`。回执丢失后查询仍失败，使用 K1-R 的待核实状态。

## 消费验证

在仓库根目录执行：

```sh
python3 -m unittest discover -s tests -p 'test_recovery_point_contract.py'
```

样例覆盖三类制品、跨集群同名对象、重放、参数冲突、旧登记读取及无效输入。真实端点的并发条件写入、上传中断、回执丢失和实际取回分别由 S1、S2 验收。
