# L1 — Longhorn 原生卷备份 Beta 设计 Draft

状态：G4 设计方向已接受。P2→K1-P 原生完成标记发布、Longhorn Snapshot/Backup CR Beta 插件、集群隔离的 BackupTarget 注册、06 手工与 P3 scheduler runtime、L2 新 Volume/PV/PVC 恢复引擎及正式 U4/K1-V 执行接线均已实现并通过定向离线验收。源端 L1/B2 实机验收已通过，结果见下文。早期候选恢复集群的准备记录：C2 `.39` 集群曾通过 TLS/客户端认证且三节点 Ready（v1.36.6），但尚未安装 Longhorn，也没有 StorageClass 或预配置 BackupTarget；工作节点的 500 GiB 数据盘挂载在 `/os_data`，控制面磁盘用于 `/var/lib/etcd`，而当前 `03-install-addons.sh` 只接受所有 Longhorn 节点共用一个数据路径。安装脚本当前用所有可调度 Kubernetes 节点数校验副本数，没有统计实际 Longhorn 存储节点；因此把 cp1 排除后还必须按具备已验证数据盘的节点数约束副本数。逐节点路径与存储资格契约仍待确认，再执行真实 PVC 备份与跨集群发现/恢复。

## 职责与边界

L1 是 `persistentvolumeclaim` 备份引擎插件，消费 P2 的 `BackupEngine.execute(request, run_id)` 契约；负责核对源 PVC 身份、创建 Longhorn Snapshot 与 Backup CR、等待远端备份终态，并返回能被 K1-P 清单引用的 Longhorn 原生制品。它不持有 S3 凭据、不直接写 K1-P 完成清单、不删除远端备份，也不承担恢复操作。

数据归属按现有边界划分：Longhorn 管理卷快照、远端块与原生备份生命周期；K1-P 管理可发现的恢复点完成标记；P2 管理执行尝试及重放；L2 在新 PVC 上消费已完成的 Longhorn 备份。目标凭据通过 Longhorn `longhorn-system` 命名空间中的 BackupTarget 凭据 Secret 提供，不进入策略、请求、K1-R、K1-P 或日志。

## Longhorn 操作流程

1. 读取策略指定的 PVC，要求命名空间和名称匹配，PVC UID 与 `BackupRequest.objectId` 一致，绑定 PV 的 CSI driver 为 `driver.longhorn.io`，并取得 PV 的 Longhorn volume handle。对象不匹配时，在创建资源前拒绝。
2. 校验备份目标已配置且 Longhorn 报告可用。通过 `06` 的 `longhorn-target` profile 登记当前集群中已有的 BackupTarget：Kubernetes context 提供稳定 cluster identity，受保护注册表以 `(targetId, clusterIdentity)` 保存不可变资源名及 BackupTarget URL 的 SHA-256 摘要。原始 URL、查询参数与 Secret 均不落盘；运行时重新读取目标并校验摘要，目标被替换或改指向时在 Snapshot/Backup 写入前拒绝。L1 不通过改全局 BackupTarget 来临时切换目的地。
3. 按 `(clusterIdentity, requestId)` 派生确定性、符合 DNS label 限制的快照和备份资源名，并将受限的公开身份写为管理标签。重放同一请求时先读已有资源，核对完整身份后续等其终态，不重复创建另一份备份；同名且身份不符视为冲突。
4. 创建 `longhorn.io/v1beta2 Snapshot`，等待 Longhorn 观测到快照；再创建 `longhorn.io/v1beta2 Backup`，其 `snapshotName` 指向该快照，`backupMode` 使用 `incremental`。
5. 轮询 Backup CR。只有 `status.state == Completed`、备份库同步时间 `status.lastSyncedAt` 已写入，且 `status.url`、`status.volumeName`、`status.volumeSize`、`status.snapshotCreatedAt` 均通过校验后，才生成 K1-P 原生制品引用。Longhorn 1.13 的 URL 使用 `?backup=<id>&volume=<volume>`；解析器只接受唯一且恰好包含这两个参数的 URL，并核对 volume 与 Longhorn Volume handle，绝不把 URL/查询值以外的信息落入 K1-P。`Error`、超时或状态未知不能登记为已发布；超时保留资源供同一请求续作，不能盲目删除可能已完成的远端数据。
6. P2 与 K1-P 发布器在 L1 返回后写入完成标记。发布器失败时，下一次同请求从 Longhorn 资源/状态恢复并复用同一备份，不创建另一个 Longhorn Backup。

实现入口为 `LonghornPVCBackupEngine`，只依赖 `LonghornApi` 与 `LonghornTargetResolver` 两个消费方契约。受限 Kubernetes Adapter 通过 allowlist 操作 PVC/PV/Longhorn Volume、BackupTarget、Snapshot 和 Backup；只有 PVC UID、PV claimRef、CSI driver/handle、Volume target 与目标注册解析全部匹配后才创建 CR。Deterministic names + request digest label 支持超时后安全续作；冲突、目标不可用、Snapshot 未就绪、Backup 错误/超时和不完整状态均 fail closed。

Beta 验收矩阵：

| 风险 | 自动断言 | 证据范围 |
| --- | --- | --- |
| 同名 PVC 被删除重建 | UID/claimRef 不匹配，不创建 Snapshot/Backup | 离线契约测试 |
| PV 不是 Longhorn 或 handle 不安全 | 拒绝，不触达 Longhorn 写接口 | 离线契约测试 |
| 错误集群/目标或 Volume 绑定了另一 BackupTarget | 目标 Resolver 与 Volume/BackupTarget 不一致时拒绝 | 离线契约测试 |
| 进程重试重复创建 | 同一请求复用确定性 CR；已存在的不同 digest 拒绝 | 离线契约测试 |
| Snapshot 或 Backup 未完成/失败 | 未 ready 或 Error/超时不返回恢复点，已有 CR 保留 | 离线契约测试 |
| Longhorn 状态缺字段或远端信息不一致 | URL/volumeName/volumeSize/timestamp/target 不完整或不符时不生成恢复点 | 离线契约测试 |
| 控制面数据盘被误作副本盘，或副本数超过可用存储节点数 | 仅对显式登记且挂载路径验证通过的节点允许存储调度；在部署 Helm/创建资源前按 Longhorn 存储节点数拒绝过量副本 | 待逐节点存储资格契约实现后补离线与安装器计划测试；真实路径需在 E0 集群验收 |
| 真正的 Longhorn/对象存储协议错误 | 在 E0 有效 Longhorn 集群上执行真实 PVC 备份并从另一集群发现 | 尚未验收；C2 API 已认证可用，但无 Longhorn/StorageClass/BackupTarget；数据盘路径尚未适配当前节点拓扑 |

Longhorn 1.13.0 文档定义 Snapshot 和 Backup CR 操作，以及 Backup 状态的 `InProgress`、`Completed`、`Error`、`Unknown`。备份对象位于集群外 backupstore；目标需预先配置并可用。[创建备份](https://longhorn.io/docs/1.13.0/snapshots-and-backups/backup-and-restore/create-a-backup/)、[设置 Backup Target](https://longhorn.io/docs/1.13.0/snapshots-and-backups/backup-and-restore/set-backup-target/)

## 逐节点存储资格契约（待用户确认）

当前实现的顺序为：`check_longhorn_nodes` 对所有 Kubernetes 节点安装 Longhorn 主机依赖；`node_count` 统计全部 Ready/可调度节点；QA 只输入一个共享数据路径；Helm 安装时先写 `defaultSettings.defaultDataPath` 和副本数；最后才由 `configure_longhorn_storage_path` SSH 检查并改 LonghornNode。因而当前“节点数”不等于具备专用盘的存储节点数，共享路径也不能表达不同节点的挂载点，且默认盘选择约束尚未在 Helm 初装前建立。这是 L1 尚未真实安装验收的直接原因。

建议把安装 QA 输入收敛为显式 `nodeName → dedicatedMountPath` 清单：默认无合格存储节点；控制面节点不因可调度或 Ready 自动纳入，只有显式登记独立数据盘后才可使用。安装器逐节点只读验证节点存在且 Ready、路径位于专用 ext4/XFS 挂载点、挂载点与目标路径一致、目录可安全初始化；任一节点不通过则在 Helm/Longhorn 写入前停止。副本默认 `min(3, verifiedStorageNodeCount)`，最大值不超过验证通过的节点数。

实现候选沿用当前 Longhorn node disk 配置责任，不新增跨模块模式：Helm 初次安装前启用 `createDefaultDiskLabeledNodes`，仅对清单中的 Kubernetes Node 写 `node.longhorn.io/create-default-disk=config` 与逐节点 `node.longhorn.io/default-disks-config` 注解；chart default disk selector 设为受限模式。未登记节点（包括后续加入的节点）不会自动获得 Longhorn 存储盘。安装后核对 LonghornNode 的实际磁盘路径/Ready 状态与清单逐项一致，并核对清单外节点没有可调度默认盘。重复执行只接受完全相同的清单；有 PVC/Volume/Replica/Engine 后改变资格或路径时 fail closed，转为单独迁移流程。

该候选匹配 Longhorn 1.13 的 `Create Default Disk on Labeled Nodes` 及 node label/annotation 机制；正式落地前仍需用户确认节点选择规则。验证需覆盖逐节点计划、挂载/文件系统拒绝、控制面默认排除、未来节点默认不建盘、副本数边界、重复执行、已有存储后的变更拒绝及 Helm 初装 values/Node 标记渲染。参考 [Longhorn 自定义默认设置](https://longhorn.io/docs/1.13.0/advanced-resources/deploy/customizing-default-settings/)、[Longhorn 设置参考](https://longhorn.io/docs/1.13.0/references/settings/)、[节点默认磁盘配置](https://longhorn.io/docs/1.13.0/nodes-and-volumes/nodes/default-disk-and-node-config/)。

## 一致性与安全约束

- 基线语义是 Longhorn 快照提供的崩溃一致性。它不自动冻结数据库、文件系统应用或队列；需要应用一致性时，必须由显式的应用级静默/钩子能力提供并验收。L1 不把“备份完成”表述为应用一致。
- 只有 PVC UID、PV handle、集群身份和策略身份全匹配后才能创建快照。删除重建同名 PVC 后，旧策略不能静默备份新卷。
- 远端备份必须由 Longhorn 完成状态证明。源快照存在、Backup CR 创建成功、进度到 100% 或 HTTP 命令成功都不是充分完成证据。
- CR 的错误消息不得写入 K1-R `errorCode`、标签、公开清单或命令输出；内部只映射到固定错误枚举。
- Longhorn 文档指出备份生命周期由 Longhorn 管理，禁止直接在对象存储端套用独立生命周期删除。L1 不实现对象存储侧清理。[Backup Target 生命周期说明](https://longhorn.io/docs/1.13.0/snapshots-and-backups/backup-and-restore/set-backup-target/)

## K1-P 原生完成标记接线（已实现；Longhorn 引擎及目标注册 Beta 已实现）

K1-P `LonghornBackup` 为 `{volumeName, backupId}`，清单另有 `targetId`。`publish_native_recovery_point` 已实现原生制品 JSON 完成标记的条件发布：不上传 Longhorn 块数据；按 `(clusterIdentity, requestId)` 重放并比较请求/制品身份；拒绝目标或来源对象身份错配。L1 Beta Engine 已从 `Completed` Backup CR 生成该引用并通过离线契约测试。目标注册、Kubernetes API、06 手工命令与 P3 scheduler runtime 已接线；只有在真实 Longhorn 源/目标集群执行后，才能证明安装环境中的 PVC 备份/恢复路径有效。

这里必须区分两类远端资源：Longhorn BackupTarget 所指的 backupstore 保存块数据，生命周期只由 Longhorn 管理；K1-P catalog 保存 Atlas 的完成清单，负责 06 的发现、幂等和跨集群身份校验。两者可以共用一套 S3 服务，但不能假设使用同一 bucket/prefix、同一权限或同一凭据；catalog 的键空间必须与 Longhorn backupstore 保留目录隔离。原生完成标记不能被文件型 S3 retention 清理器删除。

### targetId 与运行时配置（注册表、CLI/runtime 和恢复侧接线已实现）

当前 P1 `backup-policy/v1beta1` 旧策略只有一个 `targetId` 和 `credentialRef`；P4 新策略使用 `backup-policy/v1beta2`，仍保留 `credentialRef` 表示管理机端目标凭据，并新增独立的源配置与恢复密钥版本引用。后者是管理机端的目标凭据引用。L1 运行时通过源集群 Longhorn BackupTarget 注册表解析集群本地资源名及其已配置的 backupstore，P2/K1-P 则使用 Atlas catalog 发布器。不能把 Longhorn Secret 名、S3 凭据或 BackupTarget URL 拼入策略或公开清单，也不能把管理机的 `credentialRef` 当成 Longhorn ServiceAccount 已可读取的 Secret。

保留策略中的单一逻辑 `targetId`，通过私有、不可变注册表按 `(targetId, clusterIdentity)` 解析 PVC 专用后端绑定，不把集群内 CR/Secret 名添加到 `BackupPolicy`。`06 --protection-profile-save --profile-kind longhorn-target` 只登记当前 `--kubeconfig` 所指集群中已存在且 `available=true` 的 BackupTarget；它保存资源名与 URL 摘要，不保存 URL 或 Secret。Manual CLI 与 P3 scheduler systemd service 共用 runtime factory，并透传 kubeconfig、可选 control target、SSH identity 和 SSH config，以保证管理机运行的备份请求能够访问源集群 API。恢复集群的 BackupTarget 登记由 L2 处理。两侧 Longhorn BackupTarget 可有不同 Kubernetes 资源名，但必须经实际配置核验指向同一 backupstore；Longhorn Secret 留在各自 `longhorn-system` 中并由 Longhorn 使用。`credentialRef` 只用于 Atlas catalog/ObjectStore 访问，不能代替 Longhorn BackupTarget 或其 Secret。非 PVC 引擎只消费目标注册表的 catalog binding，不要求配置 Longhorn 项。

与 G1 runtime-composition 契约组合：`TargetObjectStoreFactory` 解析 catalog ObjectStore；PVC 引擎的窄 `LonghornTargetResolver` 按同一 `targetId` 和源 `clusterIdentity` 解析源集群 BackupTarget；L2 在恢复目标集群上下文中解析对应 BackupTarget。K1-P publisher 复用 catalog ObjectStore，仅发布完成清单，不上传或删除 Longhorn 数据块。禁止把原始 URL、Secret 值或任意集群资源名作为策略输入。

Longhorn 官方文档确认 BackupTarget 是访问 backupstore 的 endpoint，且 1.8 起支持多个 backupstore；Backup CR 是集群内与 backupstore 同步的资源。跨集群恢复时要从目标集群可见的 Backup CR 读取完整 `.status.url` 和精确字节 `.status.volumeSize`，在新的 Longhorn Volume 上等 `restoreRequired == false` 后再创建 PV/PVC。URL/大小不当前保存在 K1-P 原生制品的最小 `{volumeName, backupId}` 中，L2 必须通过选定 targetId 下可见的 Backup CR 复核它们，缺失或不匹配时拒绝恢复。[Longhorn 多 BackupTarget 配置](https://longhorn.io/docs/1.13.0/snapshots-and-backups/backup-and-restore/set-backup-target/)、[通过 CR 恢复](https://longhorn.io/docs/1.13.0/snapshots-and-backups/backup-and-restore/restore-from-a-backup/)

L2 将新集群 Longhorn 同步到的 Backup CR 与该标记/策略核对，读取 `.status.url` 和精确 `.status.volumeSize`，在全新的 Longhorn Volume 上恢复，待 `restoreRequired == false` 后再创建 PV/PVC。禁止使用旧 PVC 名称或覆盖已有目标。Longhorn 的 CR 恢复流程要求使用精确字节大小，恢复后手工绑定新 PV/PVC。[从备份恢复](https://longhorn.io/docs/1.13.0/snapshots-and-backups/backup-and-restore/restore-from-a-backup/)

## 已实现的可替换边界

- **提供方**：L1 Longhorn Engine Plugin，依赖消费者已有的 P2 `BackupEngine` 接口。
- **Longhorn API 适配**：只封装读 PVC/PV、读取 BackupTarget 健康状态、创建/读取 Snapshot 与 Backup、等待状态。可由现有 `Kubernetes` 适配器扩展 Longhorn 资源 allowlist；不让 P2 调用 kubectl 或 Longhorn SDK。
- **发布适配**：K1-P 提供文件制品与原生制品两个发布入口，均实现同一个 P2 `RecoveryPointPublisher` Port。
- **版本化目标注册表**：按逻辑 `targetId` 与集群上下文返回最小绑定；管理机侧提供 catalog `ObjectStore`，源/恢复集群侧分别解析自己的 Longhorn BackupTarget。L1 不读取或传递 Secret 值；Longhorn 自己读取其命名空间内配置的凭据 Secret，K1-P ObjectStore 由管理机凭据 Provider 构造。
- **恢复提供方**：L2 单独拥有恢复到新 Volume/PVC 的逻辑，不能让 L1 插件承接恢复职责。

P2 的 `S3RecoveryPointAdapter` 已按经过校验的 Longhorn `backupId` 分发到 K1-P `publish_native_recovery_point`。该入口只条件写入 JSON 完成标记，不上传或删除 Longhorn 数据块；校验目标、源对象与运行尝试身份，并支持回执丢失后的同请求重放。L1 Beta Engine 会核验 Longhorn Backup CR 完成状态；私有目标注册、06 profile/手工备份、P3 scheduler runtime，以及 L2 恢复目标登记、U2 marker fetch、正式 06 恢复入口、默认 PVC 内容校验器和 K1-V 执行接线均已实现。剩余验收是在实际配置 Longhorn 的 E0 源/恢复集群执行备份、跨集群发现与恢复、标记文件摘要比对及新 PVC 写入；当前 C2 API 可达，但数据路径拓扑和 BackupTarget 尚未准备，不能用 PVC 冒烟或离线测试替代备份/恢复证据。

### 当前离线验证（2026-12-05）

L1/L2/目标注册/CLI/runtime/Adapter 当前联合定向回归 93 项通过。覆盖目标 URL 摘要不泄漏、同一 targetId 跨 clusterIdentity 独立登记、绑定不可变、目标 URL 漂移在任何 Longhorn CR 写入前拒绝、官方 `?backup=…&volume=…` URL 严格解析，以及 CLI/runtime 参数接线、缺失验证规则在目录取回或恢复写入前拒绝、受管内容校验 Pod 的安全复用/清理。该结果不替代 E0 集群上的真实 PVC→Longhorn backupstore→另一集群发现/恢复验证。

## 验收矩阵

| 风险 | 自动化/契约断言 | 真实验收 |
| --- | --- | --- |
| PVC 同名重建导致备份错卷 | UID/PV handle 不匹配时，零 Longhorn 写入 | 在源集群写标记文件，记录实际 PVC UID 与 volume handle |
| 长时间或失败备份被登记成功 | pending、Error、Unknown、超时都不发布 K1-P 完成标记 | 真实 Backup CR 状态完成后才出现恢复点；注入远端拒绝时确认无完成标记 |
| 重试重复创建卷备份 | 重启/丢回执后依据确定性名称读取并续作 | 同一 P2 requestId 重试只保留一个有效 Longhorn Backup 和一个 K1-P 完成标记 |
| Longhorn 与 catalog 凭据/目标混用 | Longhorn Secret 只供 Longhorn；catalog 凭据只供管理机 ObjectStore Provider；targetId 映射不符时零写入 | 分别注入错误 Longhorn BackupTarget 和 catalog 凭据，确认无错误完成标记、无跨目标写入且输出无秘密 |
| 崩溃一致性被误称应用一致 | 文档、CLI 与清单明确一致性级别 | 标记文件 fsync 后进行备份；应用一致性场景单独实现钩子和测试 |
| 原生恢复点无效 | K1-P 完成标记只引用 Completed Backup | 隔离 Longhorn 目标创建新卷/PVC，读回标记哈希并写入新文件 |

## 已关闭的 G4 评审问题

用户已接受：L1 使用现有 P2 `BackupEngine` 边界；K1-P 只写 S3 JSON 完成标记且 Longhorn 独占块数据生命周期；PVC 备份承诺为崩溃一致性；目标按 `targetId + clusterIdentity` 注册并隔离 Longhorn BackupTarget 凭据与 catalog S3 凭据；恢复侧重新读取本地 Backup CR 并核对 URL 与精确卷大小。以下实现边界现已落地；本卡尚缺真实 E0 集群证据：

- 使用已配置 Longhorn BackupTarget 的源集群和专用测试 PVC，执行成功及远端失败/恢复重试验收；
- 在独立恢复集群发现 K1-P marker 与 Longhorn Backup CR，验证 URL、volumeSize 和源身份后恢复新 Volume/PV/PVC；
- 挂载新 PVC，核对已知标记文件 SHA-256，并执行跨 Pod/重挂载持久写入验证。

### 2026-12-09 实机 Longhorn 备份与目录发布

VM119 上的 Longhorn 1.13.0 用专属 BackupTarget、StorageClass、1 GiB 测试 PVC 验收。RustFS 1.0.7 使用两个本轮创建的独立桶，分别存放 Longhorn backupstore 和 Atlas 完成清单。标记文件写入并同步后，经正式 06 策略运行入口完成原生备份。在集群外通过 06 列到恢复点 `point-40f65b1c23085fe53cf463f1a4216661`，对应运行 `run-2140fcb896a1493c9108b8618adf8ff1`、PVC UID `17a1c4b1-4054-4110-a15a-0e02de294384`。两次提交同一 requestId，仅发布一个恢复点。错误集群身份返回空目录。

实机发现并修复三处兼容问题。Kubernetes 拒绝 64 字符的十六进制 SHA-256 标签，备份、恢复卷和校验 Pod 统一改用可还原完整摘要的 52 字符 Base32 编码。Longhorn 引擎报告 Completed 后，还要等控制器从 backupstore 同步完整状态再发布标记。Snapshot CR 和远端备份元数据的快照时间实测相差 8 秒，在核对请求标签、卷、目标和快照身份后，以较早时间作为数据时间；如果备份完成早于任一快照时间，则拒绝登记。在修复前见到的索引拒绝和完整性失败均未发布完成标记。另有定向测试覆盖远端 Backup Error 后保留快照且拒绝发布。

L1/B2 的写卷、原生备份、幂等目录和失败不发布的验证已收口。L2/U4 仍需在独立集群同步原生 Backup CR、按 06 恢复新 PVC 并验证两次挂载读写。

最终驱动 `tests/e2e/longhorn_backup_live.py` 退出 0。原生 Backup ID `atlas-backup-bc5bd28e0ad9302ac41310afcd5e466496d02507`，备份库检查到 12 个 S3 对象，源标记文件 SHA-256 为 `1e6748bba63ff82709f1885f533c7b1744766af5156535099af9c7ac05c1e926`。两次早期验收的清理曾在卷仍存在时等待 Snapshot finalizer 超时，驱动改为由控制器先删除备份，再在测试 PVC 删除后清理快照。最终验证通过，临时桶及对应 Kubernetes 资源已清理。定向组合回归 76 项通过。
