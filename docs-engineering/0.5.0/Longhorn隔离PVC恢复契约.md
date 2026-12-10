# L2 — Longhorn PVC 新卷恢复 Beta 契约

状态：G4 已接受原生卷恢复到新目标的边界。L1 Snapshot/Backup Beta 与集群级 target registry 已完成代码及离线验收；L2 恢复引擎、U4 正式 06 确认入口及默认 K1-V 内容/持久写入校验器已实现并通过针对性离线回归。E0 隔离集群真实 PVC 恢复验收仍未完成，本卡保持开放。

## 目标与范围

L2 消费已完成的 K1-P PVC 恢复点，在指定恢复集群中把 Longhorn backupstore 中的原生卷备份恢复到一个全新的 Longhorn Volume、PV 和 PVC。它只处理 PVC 内容，不恢复原工作负载、Deployment、StatefulSet、Secret、数据库应用一致性或旧集群中的 PVC 名称。基线为 Longhorn snapshot 提供的崩溃一致性。

Beta 首版只支持 Longhorn v1 Data Engine、文件系统卷、`ReadWriteOnce`、新建目标 PVC。源对象与目标对象的 namespace/name 由恢复请求显式指定；Longhorn Volume 与 PV 使用工具从 request ID 确定性派生的名字。目标 PVC、Volume 或 PV 任一已存在且不属于同一恢复尝试时拒绝覆盖。不得删除已有资源、复用旧 PVC 名、恢复到源集群或接收任意 SSH 主机/文件路径。

## 输入契约

```python
class LonghornPVCResolver(Protocol):
    def resolve(self, target_id: str, cluster_identity: str) -> dict: ...
    # {"backupTargetName": str, "backupTargetUrlSha256": str}

class LonghornPVCRestoreEngine(Protocol):
    def preflight(self, manifest, request) -> None: ...  # no writes
    def restore(self, manifest, request, run_id) -> RestoreExecutionResult: ...

class LonghornPVCRestoreVerifier(Protocol):
    def verify(self, result, manifest, request) -> list[RestoreCheck]: ...
```

`manifest` 必须通过 K1-P `read_manifest` 且 `objectKind=persistentvolumeclaim`；`artifact` 严格为 `{volumeName, backupId}`。请求采用严格 `longhorn-pvc-restore-request/v1beta1`，只含 `clusterIdentity`, `recoveryPointId`, `restoreRequestId`, `catalogTargetId`, `restoreTargetId`, `targetNamespace`, `targetPvcName`, `storageClassName`, `replicaCount` 和显式 `isolated=true`。`catalogTargetId` 必须与清单的 `targetId` 一致；二者用于读取源恢复点 marker。`restoreTargetId` 是独立的目标集群 ID，通过私有不可变登记映射到固定 `clusterIdentity`，必须与进程当前 kubeconfig 的集群身份相同。Longhorn BackupTarget 则以 `(manifest.targetId, targetClusterIdentity)` 从另一份私有 registry 解析。目标 Kubernetes API 由进程 kubeconfig 固定选择；请求不能覆写 target URL、资源名、volume size、目标集群身份或任何 Kubernetes 地址。

引擎返回严格 `longhorn-pvc-restore-result/v1beta1`，包含源/目标 cluster identity、恢复点/请求/目标 ID、目标 namespace/PVC、PV 和 Volume 名称、精确字节大小以及 Longhorn/PVC 就绪状态；不包含完整 Backup URL。引擎不能直接读写 K1-V SQLite 或把 `Bound` 当作内容验收通过；由 U4 应用编排在副作用前持久化 `running`，调用注入式内容校验器读取已知 Fixture 并验证新写入持久性，最终按完整验证检查写终态。未知远端结果记 `outcome-unknown`，不能推断成功。

## 顺序与副作用门

1. 严格校验恢复请求、K1-P manifest、PVC artifact 和目标名称；target/restore request 均使用公开 ID 格式。
2. 读取并核对目标集群 `clusterIdentity`，解析该集群已登记的 Longhorn BackupTarget，校验 `available=true` 且运行时 URL 摘要与 immutable registry 相符。
3. 在目标集群当前已同步的 `backups.longhorn.io` CR 中寻找唯一匹配：`status.state=Completed`、`status.url` 的 query 参数恰为唯一 `backup` 与 `volume` 且分别等于 artifact `backupId` 与 `volumeName`、`.status.volumeName` 匹配、`.status.backupTargetName` 匹配已登记目标、`.status.volumeSize` 是正数字节整数字符串。无匹配、重复匹配、字段不完整、URL/目标不匹配均拒绝。
4. 无副作用预检目标 namespace、StorageClass、目标 PVC 名、确定性 PV/Volume 名及 owner labels。只接受 StorageClass provisioner 为 `driver.longhorn.io` 且 Data Engine v1；请求只支持 RWO filesystem。任何非本请求资源冲突都在创建 Longhorn Volume 前拒绝。
5. 创建新的 `longhorn.io/v1beta2 Volume`，使用 Backup CR 的完整 `status.url` 和精确 `status.volumeSize`；等待状态 `detached` 且 `restoreRequired=false`，确认 Longhorn Volume 名、大小、dataEngine 与目标标签吻合。
6. 创建由该 Volume handle 指向的新 PV 与用户指定的新 PVC，要求绑定到本次 PV/Volume。创建竞态后重新读取资源并完整核验 owner/digest/spec；仅同一 request 重放可续作，不覆盖不同对象。
7. 对新 PVC 执行一次独立写入/读回验收。实际内容哈希与期望值必须来自调用者提供的验证 Fixture，而不能由恢复实现自证。K1-V 成功要求 PVC Bound、Longhorn Volume 健康、已知数据校验通过和新写入持久化。

恢复中断不自动清理 Volume/PV/PVC，以免删掉已经恢复的卷数据。再次使用同一 request ID 时读取 deterministic resources 并续作；身份不一致时停止并保留现场。没有可靠远端结果时编排写 `outcome-unknown`。

## 权限与安全边界

- Kubernetes Adapter 只扩展 Longhorn Volume 的窄创建/读取能力及 PV/PVC 读取/创建；不向 L2 提供任意 patch/delete。
- 真实 Backup URL 仅作为 Longhorn Volume 创建的运行时输入，禁止写入日志、恢复历史、请求、公共结果、异常或文档。K1-P marker 只暴露 `volumeName` 与 `backupId`。
- 目标注册项只保存 BackupTarget 资源名与 URL SHA-256，不保存凭据；Longhorn 使用其自身 Secret。
- PV/PVC/Volume 统一标记 owner 与 request digest；重试必须逐项核验标记、UID/handle、target 和 spec。
- 外部目标存储应允许恢复集群读取该备份；L2 不尝试复制/修改 BackupTarget 或其 Secret。
- API 调用错误统一映射固定错误枚举，不输出原始 server response。

## Beta 验收切片

实现位于 `scripts/operations/protection/longhorn_restore.py`，依赖窄 `LonghornRestoreApi`、`LonghornRestoreClusterResolver` 和 `LonghornBackupTargetResolver`；Backup URL 解析由共享的 `longhorn_backup_url.py` 提供。`longhorn_restore_target.py` 将 `restoreTargetId → clusterIdentity` 固定登记；目标 BackupTarget registry 仍独立按恢复点 `targetId + clusterIdentity` 查找。受限 Kubernetes Adapter 只允许相应 Longhorn Volume、PV、PVC 创建。U2 native marker fetch、U4 确认 workflow 和 `--protection-longhorn-restore` CLI 连接 K1-V。默认 verifier 位于 `longhorn_restore_verification.py`：私有只读规则按 `(restoreTargetId, recoveryPointId)` 不可变存储，绑定 digest 固定探测镜像、已知相对文件路径及预期 SHA-256；通过非 root、无 ServiceAccount token 的 verifier Pod 读取已知文件，在同一新 PVC 写唯一 probe 文件，再经第二个 verifier Pod 重挂载读取，记录两个独立结果检查及 SHA-256 摘要 evidenceId。缺规则时 CLI 在读取 S3 目录/调用恢复前拒绝；失败验证不能标记 K1-V 成功。Pod 创建、执行和删除通过 Kubernetes Adapter 窄方法限制为固定容器形态、sha256sum/固定 base64 写入、恢复 owner/request 标签和本次请求确定性 Pod 名。只清理 verifier Pod，绝不删除 PVC、PV 或 Longhorn Volume；清理不确定时写入验证失败。定向单元回归覆盖规则安全/不可变、恶意/可变镜像和路径拒绝、读错哈希、重挂载写入、外来 Pod 冲突、确认前零恢复副作用和适配器命令边界。上述自动化不证明真实 Longhorn 恢复内容正确或真实卷可挂载。

06 首次运行前登记 `longhorn-restore-verification/v1` 规则，示例见 [`examples/longhorn-restore-verification.json`](../../examples/longhorn-restore-verification.json)。镜像须为节点可拉取的可信 digest，并且仅提供 `sh`、`base64`、`sha256sum`；镜像以 UID 10001 运行。规则中的已知文件应在对应恢复点的 PVC 中存在，SHA-256 必须按该恢复点的真实已知 fixture 预先核验。然后创建恢复请求（[`examples/longhorn-pvc-restore-request.json`](../../examples/longhorn-pvc-restore-request.json)），运行 `./06-maintain-cluster.sh --protection-longhorn-restore --longhorn-restore-request-file ... --longhorn-restore-s3-target-id ...`；交互模式展示预览并要求完整确认串，非交互模式须显式提供 `--longhorn-restore-confirmation`。恢复规则是每个目标与恢复点单独登记，因此不同备份的已知内容不能误用同一哈希。探测文件名由 restore request ID 派生；重试只接受预期哈希并由第二个 Pod 重挂载确认。其他内容、符号链接及 spec 已改变的遗留 Pod 均拒绝复用/删除，以保留现场并避免覆盖用户数据。

| 风险 | 自动化断言 | 真实验收 |
| --- | --- | --- |
| 另一集群同名卷/恢复点 | targetId 按目标 clusterIdentity 解析；匹配冲突拒绝 | 在隔离集群读取相同 backupstore 的 Backup CR |
| URL 或字节大小不一致 | 未创建 Volume 前拒绝 | 与源 Backup CR/标记逐字段核对 |
| 卷名/PV/PVC 已被占用 | 无任何资源被覆写或删除 | 预置冲突对象，正式入口拒绝 |
| 恢复 pending/error/超时 | 不创建 PV/PVC、不记成功；Volume 保留用于核实/续跑 | 中断一次恢复，同 request 续跑得到原数据 |
| CR 创建回执丢失 | 查询确定性 Volume 并验 owner/spec 后续跑 | 注入 API 回执丢失并核实只有一个目标卷 |
| 内容或挂载不正确 | K1-V 不成功 | 校验标记文件哈希，在新 PVC 写入并重挂载读回 |
| 源集群不可达 | L2 不连接源 API | 断开源 VM/VIP 后在恢复目标恢复与读写 |

2026-12-04 当前工作树同一组 `python3 -m unittest ...` 定向模块共 93 项通过。请求解析现拒绝非 `restore-` 前缀的恢复请求 ID。严格 workflow/fetcher/execution 边界回归 `tests.test_longhorn_restore_workflow tests.test_longhorn_restore_request tests.test_longhorn_restore tests.test_postgresql_restore_runtime_factory` 共 25 项通过；该回归曾发现 DTO 与 raw JSON mapping 错配，现由 workflow 保持原始契约形状传给独立验证的消费端口。修复后的完整 `python scripts/validate.py` 门禁在 macOS Python 3.9 为 1021 项通过、1 项 Linux abstract Unix socket 平台限制跳过；Linux ARM64 Python 3.9 容器为 1021 项通过、0 跳过（201.562 秒），Linux ARM64 Python 3.12 容器为 1021 项通过、0 跳过（182.270 秒）。门禁包含源码 AST、全部 shell `bash -n`、locale、版本元数据及 unittest；`git diff --check` 通过。此证据仅为离线契约/编排测试；L2 尚未接入正式 06 用户路径，也没有默认 PVC 内容 verifier；E0 的可用恢复目标集群和真实源 Longhorn 备份仍不可用。

2026-12-04 本次恢复续跑的只读环境探测：目标 LB `.26`、CP `.27`、worker `.28/.29` 的 TCP/22，以及目标 API VIP `.31:6443` 均在 1.5 秒连接超时内不可达；没有对这些主机或集群执行写操作。C2/L2 的真实目标验收仍受环境可达性阻塞。

2026-12-05 U4 增量代码验证：`python3 -m unittest tests.test_longhorn_restore_verification tests.test_longhorn_restore_command tests.test_longhorn_restore tests.test_longhorn_restore_workflow tests.test_postgresql_restore_runtime_factory tests.test_operations tests.test_kubernetes_adapter` 74 项通过；源码 `compileall`、`git diff --check` 及中文 CLI help 检查通过。之后本次候选 `python3 scripts/validate.py` 全量门禁通过：1141 项通过，1 项跳过（macOS 不支持 Linux abstract Unix socket），源码、Shell、locale、版本元数据与回归检查均通过。只读探测发现本机默认 kubeconfig 的 `https://10.100.0.90:6443` 超时；此地址未被确认为监控或隔离恢复目标，本增量没有操作虚拟机或目标集群。

Longhorn 1.13 官方流程要求从目标集群可见的 Backup CR 获取完整 `status.url` 与精确字节 `status.volumeSize`，创建带 `spec.fromBackup` 的新 Volume，等待 `state=detached` 且 `restoreRequired=false` 后再手动创建 PV/PVC；PV 的 `volumeHandle` 必须等于 Longhorn Volume 名。[官方恢复步骤](https://longhorn.io/docs/1.13.0/snapshots-and-backups/backup-and-restore/restore-from-a-backup/)；[StorageClass `fromBackup` 参数](https://longhorn.io/docs/1.13.0/references/storage-class-parameters/)

2026-12-05 U4 校验器安全复核：Pod spec 复用校验及 Adapter 创建边界现明确拒绝 `hostIPC`、`shareProcessNamespace`、`hostUsers`，并固定 `runAsGroup=10001`。唯一 probe 文件以 shell noclobber (`set -C`) 和 `umask 077` 创建，重试路径只允许校验后复用相同哈希。清理 Pod 使用 API DeleteOptions 的 UID 与 resourceVersion 前置条件；若 spec 在完整核对后发生变化，API 会拒绝删除并保留现场。`python3 -m unittest tests.test_longhorn_restore_verification tests.test_kubernetes_adapter` 共 22 项通过；全量回归待本增量稳定后再执行。真实目标集群仍不可达，以上为离线安全边界证据，不替代 Longhorn 实机恢复验收。

2026-12-05 U4 校验器执行面复核：在上述资源身份保护基础上，复用的同标签 Pod 还拒绝 `env`/`envFrom`、lifecycle、args、workingDir、ports、额外探针、volumeDevices，以及自定义 nodeName/runtimeClassName、DNS 和 host alias 字段；Pod 安全上下文及 PVC Volume 必须与期望结构完全一致，拒绝额外 `fsGroup`、`hostUsers`、mountPropagation 等覆盖。避免外来 Pod 借探测器标签注入额外执行或改变恢复卷访问语义。加入后完整门禁前的聚焦测试为 24 项（含 Kubernetes Adapter），需以之后的全量回归替代前次 1142 项记录。该改动仍不构成真实 Longhorn 恢复验收。

### 2026-12-10 隔离恢复实机修正

Longhorn 1.13.0 的准入 webhook 将超过 40 字符的 Volume 名改写。首次正式 06 恢复据此返回 `integrity-failed`。卷名现限制在 40 字符，使用请求摘要的 130 位决定名称，三类资源继续保留完整摘要标签。同一摘要对应的历史异名卷会触发冲突保护，保留原卷。

Longhorn 完成恢复并卸载时可能同时报告 `detached`、`robustness=unknown`。这一状态允许进入 PVC 挂载验证的条件为 `restoreInitiated=true`、`restoreRequired=false`、`Scheduled=True`、`Restore=False`。完成结果仍需经两个 Pod 验证哈希与跨挂载写入。

Kubernetes API 省略写入卷的默认 `readOnly=false`，调度后补充 `spec.nodeName`。验证器接受这两项 API 行为，并在创建边界拒绝指定节点。探测命令与 Adapter 均要求 `set -C` 和 `umask 077`。已知文件应允许 UID/GID 10001 读取，备份中的卷根目录需允许该身份创建探测文件。验收源 Pod 使用独立测试卷的应用权限，恢复过程保留备份中的权限。

通过 [实机验收驱动](../../tests/e2e/longhorn_backup_live.py) 完成正式 06 单次备份和跨集群恢复。源集群 API VIP 为 `10.20.1.30`，目标为 `10.20.1.31`，两侧均为 Longhorn 1.13.0。目标发现 RustFS 原生 Backup `atlas-backup-895195008a7d5ec3ca391391905fde951547ebbc` 后，06 预览并恢复目录恢复点 `point-96d1b46dd4bf72482c097143b30684bc`。错误确认串被拒绝。正式确认时若同名 PVC 已存在，06 记录 `target-conflict`，已有 PVC 的 UID 和 spec 一致。

新建 1 GiB Volume、PV 和 PVC，PVC 状态为 `Bound`。结果 `restore-run-3fa21853e2fc415786b356e03f723155` 为 `succeeded`，已知文件 SHA-256 为 `4b5e1515611001a3c2ff4b4b084e2f824358325386c65534fe89b4f4d7c87ae3`。第一个校验 Pod 写入探测文件，第二个 Pod 重新挂载并核对写入摘要。K1-V 的 `file-content-match` 和 `file-write` 均为 `passed`。驱动退出 0，两个独立测试桶、还原资源和命名空间已清理。另查源、目标均无本次备份 CR 和验收命名空间残留。

本轮对应 L2/U4 单次恢复验收。E2-L 的定时恢复点与统一断源窗口由 E2-T 及组合演练继续取证。

### 2026-12-05 Linux/macOS 临时目录可移植性修正

CI Linux 矩阵首次运行时，2 个验证 Store 测试将临时目录固定为 macOS 专用 `/private/tmp`，在 Linux 报 `FileNotFoundError`。改为使用平台默认 `TemporaryDirectory`，并将规范化绝对路径传给 Store，避免 macOS `/var` symlink 触发应用的私有路径拒绝。`python3 -m unittest tests.test_longhorn_restore_verification -v` 9 项通过；修正后的 Linux Python 3.9 与 3.12 `scripts/validate.py` 全量门禁均通过（各 1198 项）。本机 Docker 为 Linux ARM64，不等同 CI 的 Ubuntu x86_64 runner。

## 明确不在本 Beta 范围

RWX、block volume、Longhorn v2 data engine、同名 PVC 原地恢复、自动 StatefulSet 编排、工作负载级一致性钩子、恢复后自动删除/清理、跨区域 BackupTarget 自动注册，以及没有真实 E0 目标时的生产验收。
