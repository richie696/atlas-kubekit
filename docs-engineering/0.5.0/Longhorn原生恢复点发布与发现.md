# B2 — Longhorn 原生恢复点发布与发现 Beta

状态：Longhorn PVC 备份引擎、P2 执行接线与 K1-P 原生完成标记发布已实现，并有离线契约/故障测试。源集群原生备份和集群外独立 S3 目录发现已实测通过。同步备份到另一 Longhorn 集群并恢复 PVC 由 L2/U4 验收。

## 职责边界

B2 负责把一次已完成的 Longhorn 原生 PVC 备份登记为可发现恢复点。Longhorn 管理 Snapshot、Backup CR 和 backupstore 中的块数据；Atlas 只把 `{volumeName, backupId}` 写入 K1-P 完成清单，不复制块数据、不直接删除 Longhorn backupstore 内容。P2 管理执行尝试、超时重试和 publication-unknown；K1-P 管理集群隔离目录与幂等完成标记；L2 消费原生引用恢复到新 PVC。

目标凭据仍由 Longhorn `BackupTarget` 和 `longhorn-system` Secret 使用。Atlas target registry 按 `(targetId, clusterIdentity)` 保存 BackupTarget 名称及其 URL 摘要；策略、运行记录、恢复点清单和日志不包含原始 URL、查询参数或 Secret 值。Longhorn backupstore 与 Atlas K1-P catalog 是不同资源/键空间，不能套用 Atlas 文件型 retention 清理器删除 Longhorn 数据。

## Beta 消费契约

提供方为 `LonghornPVCBackupEngine.execute(request, run_id)`；由 `ReferenceBackupEngineProvider` 为 `persistentvolumeclaim` 装配。成功返回符合 K1-P `recovery-point/v1beta1` 的 manifest 与非秘密元数据；manifest 的原生 artifact 固定为：

```json
{"volumeName":"lh-volume-01","backupId":"backup-a1"}
```

P2 `BackupExecution` 随后调用 `publish_native_recovery_point`，只向 Atlas catalog 条件写入完成标记。重复请求读取并比较已有 marker：相同请求作为 replay 返回；同一身份冲突拒绝覆盖。跨集群发现必须显式指定 `clusterIdentity`，目录只读符合身份与目标的 marker。

## 执行与安全门控

1. 校验请求版本、PVC 类型、参数摘要及 Kubernetes context 的 cluster identity。
2. 读取 PVC/PV/Longhorn Volume，核对 PVC UID、Bound 状态、PV claimRef、CSI driver 和 volume handle，避免同名 PVC 删除重建后误备份新卷。
3. 通过集群级 target registry 解析已登记 BackupTarget；核对 Longhorn Volume 实际绑定的 target、target 可用状态及当前 URL 摘要。目标不匹配、不可用或 URL 漂移时，在创建 Snapshot/Backup 前失败。
4. 按完整请求身份派生确定的 Snapshot/Backup 名及 SHA-256 标签。只复用标签完全相同的既有资源；资源碰撞/请求摘要不符时拒绝接管。
5. 创建并等待 Longhorn Snapshot `readyToUse`，确认 Snapshot creationTime；之后创建 Backup CR，等待 `Completed` 且 `lastSyncedAt` 证实已同步备份库元数据。`Error`、`Unknown`、超时或 API 状态不完整均不返回恢复点；超时保留 CR 供同请求续作，不盲目删除可能已完成的远端数据。
6. 校验 Backup 的 volume/target/snapshot 身份、正数 volumeSize、官方 Backup URL 中唯一的 backupId/volume 参数及完成时间。两处快照时间均须有效，采用较早值作为数据时间，备份完成时间须不早于两处记录。通过后才构造 K1-P manifest。
7. 由 P2 发布 K1-P marker。marker 回执不确定时，后续相同 requestId 读取并核实远端 marker，不重复创建 Longhorn 备份。

## 风险与验证范围

| 风险 | 自动验证 | 当前证据 |
| --- | --- | --- |
| PVC 删除重建、错误 PV/CSI handle、错误 Kubernetes context | 任一身份不符时不创建 Longhorn 资源 | `tests.test_longhorn_backup` |
| BackupTarget 缺失/不可用、cluster target 绑定不符、URL 摘要漂移 | Snapshot/Backup 写入前拒绝 | `tests.test_longhorn_backup`, `tests.test_longhorn_target_registry` |
| 并发创建或重试 | 确定资源名和 digest 核验；同 request 复用 | `tests.test_longhorn_backup` |
| Snapshot 未就绪、Backup Error/超时 | 不返回 manifest；保留已创建 CR | `tests.test_longhorn_backup` |
| Completed 状态字段缺失、URL 中 volume 错误或重复参数 | 不发布 K1-P marker | `tests.test_longhorn_backup`, `tests.test_s3_recovery_points` |
| catalog marker 发布回执丢失/请求冲突 | 同请求 replay，异请求不覆盖 | `tests.test_s3_recovery_points`, `tests.test_backup_execution` |
| 两集群同名 PVC/策略 | 目录发现与恢复点身份按 clusterIdentity 隔离 | K1-P 契约测试；真实跨集群发现仍待 E0 |
| Longhorn 实际存储/对象存储协议错误 | 在真实集群完成标记卷 PVC 备份，另一集群发现并验证原生引用 | 尚未完成；见 E0/L1/L2 |

## 定向验证与剩余验收

合并前应运行：

```bash
python3 -m unittest \
  tests.test_longhorn_backup \
  tests.test_s3_recovery_points \
  tests.test_backup_execution \
  tests.test_recovery_point_contract
```

当前测试使用 API/存储替身验证身份、资源生命周期、状态边界与 marker 幂等性。它们不证明 Longhorn Operator 实际接受 CR、不证明 backupstore 中存在可恢复数据，也不证明另一集群能发现该备份。

2026-12-06 当前工作树复跑上述定向组：54 项通过；`git diff --check` 通过。该组覆盖引擎、S3 marker 发布/发现、P2 执行和恢复点 schema；证据仍为自动化替身测试，B2 的真实 Longhorn 集群验收保持开放。

E0 实机验收还需：在存储节点路径契约确认并安全安装 Longhorn 后，创建含已知标记文件的 PVC；经正式 06/P2 执行备份；核对 Longhorn Backup CR 为 `Completed`、K1-P marker 与 Longhorn backup ID 一致；在独立集群登记同一 backupstore 的 BackupTarget，通过 06 按 cluster/object 列出该恢复点并交给 L2 恢复，再验证标记文件哈希和新写入。这段记录是实机复验前的环境状态。B2 实际目录结果如下，独立 Longhorn 集群同步 Backup CR 和恢复验收仍归 L2/U4。

详细 Longhorn CR、状态字段和 Backup URL 约束见 [L1 工程设计](Longhorn原生卷备份设计.md)；跨集群恢复消费见 [L2 工程设计](Longhorn隔离PVC恢复契约.md)。Longhorn PVC 的版本级恢复结果见[最终测试报告](../../tests/reports/0.5.0/最终测试报告.md#组合断源恢复)。

### 2026-12-09 正式 06 实机复验

[Longhorn 实机记录](Longhorn原生卷备份设计.md#2026-12-09-实机-longhorn-备份与目录发布)关联了原生 Backup CR、RustFS backupstore 对象、P2 运行历史和独立目录桶中的同一恢复点。集群外 06 使用源集群身份和指定 PVC 命名空间查到唯一恢复点；错误集群身份出现空结果，原请求重放未增加目录记录。目录显示 `native-reference-unverified`，实际恢复能力由 L2 的独立集群挂载读写证明。
