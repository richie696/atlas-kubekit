# C2 隔离控制面恢复 Draft

状态：C2/U3 组件验收通过。真实定时生成的控制面恢复点已通过正式 06 在新 PVE 的 VM147/148 隔离目标启动，快照 ConfigMap 的 UID 与值摘要一致，目标 API 新建及回读验证通过，敏感恢复暂存已清理，源 API 已恢复。首版范围为单控制面、stacked etcd、独立 API VIP。完整结果见文末实机验收，版本级 E2 三类备份共用断源窗口另行验收。

地址规划后续更正（2026-12-06）：用户缩小 DHCP 池后，当前仓库 `tests/e2e/proxmox_c2_lab.py` 将 VM142–146 规划为 `.50–.54`、VM147/148 规划为 `.56/.57`、恢复 VIP 规划为 `.58`。这些是脚本计划值；本机到 PVE/LAN 管理端点当前不可达，故尚未实机核验地址变更已应用。此前 `.40/.41/.43` 的准备记录保留为历史状态，不作为当前地址证明。实际恢复使用的环境及结果见[最终测试报告](../../tests/reports/0.5.0/最终测试报告.md#物理宿主机断电恢复增量)。

## 验收目标

从 S3 取回 C1 生成的加密控制面恢复点，在源集群不可达的前提下恢复到空白隔离目标。目标 Kubernetes API 必须读回恢复快照中的已知对象，并成功写入后读回一个新的测试对象。每次尝试都写入 K1-V；目标冲突、凭据错误、版本不兼容、校验失败或执行结果不确定均不得报告为成功。

本任务只证明 kubeadm 控制面和 etcd 状态可恢复。它不恢复 worker 主机身份、工作负载进程、PV 内容或数据库内容；这些分别由 L2、D2 等能力负责。恢复出的 Kubernetes 对象可能包含 Secret，C1 密文、临时解密内容和目标磁盘需按敏感数据保护。

## 已接受的首版支持拓扑

首版建议只支持本轮 E0 实际源拓扑：**单控制面、stacked etcd、独立 HAProxy/Keepalived API VIP**。目标采用一台新控制面 VM 和一组新的目标 API VIP；目标 LB 先只承载 API 6443，不启动 worker。源 CP 使用 `.23`、源 VIP `.30`；已规划的恢复目标 CP 为 `.27`、目标 VIP `.31`。worker 是否需要启动不应成为 C2 API 恢复验收的前置条件。

选择单控制面是为了先闭环同一 kubeadm/etcd 版本下的控制面恢复路径；首版不宣称恢复 HA 控制面成员、重建多个 etcd peer 或自动恢复业务工作负载。若产品要求首版必须是 HA 恢复，应先修改范围并重做节点/etcd 成员恢复设计，不能把单节点验证外推为 HA。

## 恢复流程边界

1. 在恢复前检查目标主机身份、角色、空闲磁盘、Kubernetes/kubeadm/etcd 版本、目标 VIP 与源拓扑清单。恢复目标使用独立 `restoreTargetId` 解析受信任的 `ControlPlaneTarget`；它不复用策略的备份 `targetId`。禁止从用户输入接受任意 SSH 目标或在源地址上执行恢复。
2. 确认源 CP、源 VIP 与其 API 不可达；核对 source isolation report 的 clusterIdentity/VIP 与已验证归档拓扑一致，并在执行引擎前拒绝目标 CP 地址或目标 VIP 与源节点/VIP 的字面地址重叠。恢复管理机仍可访问独立 S3 和目标网络。仅在目标为本次专属恢复环境时，才允许创建该流程管理的临时文件或对象。
3. 按 `recoveryPointId` 取回并验证 K1-P 清单、文件大小与 SHA-256；解析清单中的 `recoveryKeyRef`，在私有临时目录解密。校验 C1 envelope/归档、manifest、配置清单、源 clusterIdentity、etcd 版本和快照状态后，才允许触碰目标服务。
4. 在目标的独立数据目录恢复 etcd snapshot。恢复操作使用固定的恢复成员名和目标 peer/client 地址，并应用 revision bump 与 mark-compacted，避免旧 watch revision 重用。所有路径只能落到已登记的目标目录；拒绝 symlink、非空目标、源节点地址和受保护系统目录。
5. 保留源集群 CA、ServiceAccount 签名和对象身份材料；按目标控制面地址重新生成或校验 API/etcd serving 与 peer 证书，更新 kubeadm/static-pod 配置和 kubeconfig endpoint 至目标 VIP。必须分别验证证书链、SAN 与密钥匹配；不能只把旧源地址替换为目标地址而跳过证书检查。
6. 以可恢复的阶段状态启动目标 etcd 和 kube-apiserver，不对源集群执行 `kubeadm reset`、etcd member 操作、写入或配置修改。校验本地 etcd health、恢复 clusterIdentity、API `/readyz`，并执行 Kubernetes 对象读回、隔离写入和读回。失败时保留有界、脱敏的阶段状态；遇到无法判定的远端结果记为 `outcome-unknown`，要求人工核对目标后再操作。

归档内 `var/lib/k8s-deploy/cluster.conf` 只按脚本生成的数据格式解析，不执行 `source`/`eval`。解析器要求唯一的 `NODES` 与关键 scalar、节点名/IP 一一对应、恰好一个 `cp1` 控制面、有效且不冲突的 API VIP、IPv4 Pod/Service CIDR 且两网段不重叠；未知 shell 语法、重复键、缺字段和多控制面拓扑均在源隔离及目标解析之前失败关闭。校验结果以不可变 `ControlPlaneRestoreTopology` 随 `VerifiedControlPlaneArtifact` 暴露给 Engine，避免下游重新解释未验证的 shell 文件。该校验只确认源恢复配置自洽，不替代目标主机/VIP/证书 SAN 预检。

编排层还核对源隔离报告的身份/VIP与上述拓扑，并拒绝目标登记的主机 IP 或 VIP 与源任一节点 IP、源 VIP 相同的情况。恢复执行注入目标只读 Probe；缺少 Probe 时在 Engine 前失败关闭。Probe 从固定 SSH 目标读取实际 hostname 和接口 IPv4，将 hostname、目标 VIP 解析出的全部 A 记录与已验签归档中的源节点名/IP/VIP 比较，任何重叠均在 Engine 前拒绝；未知/空解析仍失败关闭。独立 06 只读预检报告也输出目标接口地址和 VIP 解析地址，便于人工核对。`SSHControlPlaneRestoreEngine` 在数据 staging 后、每个远端恢复阶段前再次检查目标状态，并仅执行冻结恢复计划中的路径和参数；代码及 Linux 容器替身测试已接线，但真实空白目标上的 etcd/kubeadm 行为仍需实机验收。

### 官方恢复流程约束

实现按 [Kubernetes etcd 运维与恢复指南](https://kubernetes.io/docs/tasks/administer-cluster/configure-upgrade-etcd/)和 [etcd v3.6 灾难恢复指南](https://etcd.io/docs/v3.6/op-guide/recovery/)执行：恢复前不得有 kube-apiserver 使用该 etcd；使用与快照兼容的 `etcdutl snapshot restore` 将单成员恢复为新的逻辑 etcd 集群，并使用 revision bump 与 `--mark-compacted`；将静态 Pod 的 etcd 数据挂载路径与 kubeadm 持久配置保持一致，再启动目标 API。所有相关目录必须是本 Profile 固定路径，不可修改源端。备份中的 CA/SA 身份材料与为目标 VIP 生成的 serving 证书需分别校验，不能把“etcd 快照恢复成功”当作 kubeadm 控制面恢复成功。

## 适配器与交互契约

恢复编排消费以下窄接口。首版目标 Profile 固定为 `control-plane-restore-target/v1`，通过 `06-maintain-cluster.sh --protection-profile-save --profile-kind control-plane-restore-target` 登记：

| 字段 | 约束 |
| --- | --- |
| `restoreTargetId` | 独立于备份 `targetId` 的不可变 ID；相同 ID 只能幂等保存同一配置 |
| `host`, `sshUser`, `sshPort` | 登记的控制面地址与 SSH 连接身份；恢复请求不能覆写 |
| `hostKeyFingerprint` | 经目标控制台核验的 `SHA256:` ED25519/SSH 主机密钥指纹；Profile 校验编码及长度，SSH Adapter 仍须在连接时强制 pin |
| `sshIdentityFile` | 外置私钥文件路径；文件必须为当前管理用户所有、普通文件、权限不宽于 `0600`；私钥内容不复制进 Profile |
| `apiVIP` | 目标 API VIP；只允许 IPv4 或 DNS 主机名，恢复执行参数不能覆写 |
| `dataDirectory` | 工具按目标 ID 固定为 `/var/lib/atlas-kubekit/control-plane-restore/<restoreTargetId>`；不接受任意远端路径 |
| `isolated` | 必须显式确认 `true`，否则拒绝登记 |

Profile 保存于 `--profile-dir/restore-targets/`，文件权限为 `0600`。Profile 内容变更必须新建 target ID。Profile schema、CLI 参数和验证均由 `tests.test_control_plane_restore_target` 与 `tests.test_protection_profile_command` 覆盖。

执行契约为：先读取已登记目标、写 K1-V `running`，再调用无副作用的 `engine.preflight(manifest, target)`；预检须确认源端隔离、目标主机指纹、空目标、拓扑和版本兼容。预检未通过则只落失败/未知结果且不得调用 `restore()`；只有通过后才调用远端恢复引擎。K1-V 成功仍要求完整 API 读回与隔离写入证据。

用户请求契约为 `control-plane-restore-request/v1beta1`：只包含源 `clusterIdentity`、`recoveryPointId`、`restoreRequestId` 和目标 `restoreTargetId`；请求 ID 必须以 `restore-` 开始，不接受 SSH 主机、源/目标路径、S3 凭据或恢复密钥。U3 的 Workflow 先要求精确确认 `RESTORE <clusterIdentity> <recoveryPointId> TO <restoreTargetId>`，再通过注册的 S3 目标仅取回被选中的控制面制品，核验 K1-P 身份后调用执行 Port，并核验 K1-V 回执身份与请求完全一致。Fetcher 私有临时目录在返回或抛错时均清理。示例见 [`control-plane-restore-request.json`](../../examples/control-plane-restore-request.json)。

```python
class ControlPlaneRestoreTargetResolver(Protocol):
    def resolve(self, restore_target_id: str) -> ControlPlaneTarget: ...

class ControlPlaneRestoreEngine(Protocol):
    def preflight(self, manifest: RecoveryPointManifest,
                  verified_artifact: VerifiedControlPlaneArtifact,
                  target: ControlPlaneTarget,
                  plan: ControlPlaneRestorePlan) -> None: ...
    def restore(self, manifest: RecoveryPointManifest,
                verified_artifact: VerifiedControlPlaneArtifact,
                target: ControlPlaneTarget,
                plan: ControlPlaneRestorePlan) -> ControlPlaneRestoreEngineResult: ...

class ControlPlaneRestoreVerifier(Protocol):
    def verify(self, result: RestoreExecutionResult,
               manifest: RecoveryPointManifest,
               target: ControlPlaneTarget) -> list[RestoreCheck]: ...
```

`restoreTargetId` 仅选择控制面恢复目的地；备份策略的 `targetId` 仍只用于选择已发布恢复点的存储位置。两者必须分别在 06 预览中显示并在执行前核验，避免把“从哪里取回”误作“恢复到哪里”。`ControlPlaneTarget` 只含公开目标别名和受保护配置的引用；SSH 私钥、age identity、CA 私钥、S3 密钥和原始异常不得进入策略、K1-V 或 CLI 输出。编排层使用现有 `RestoreOutcomeStore` Port 写入 running/terminal 状态；引擎不得直接操作 SQLite。

当前 `recovery.restore()` 能把加密归档安全解密到新的私有目录，并用匹配版本的 `etcdutl` 还原 snapshot；`recovery_rehearsal.run()` 只在 loopback 启动临时 etcd 并验证 kube-system 中的源 clusterIdentity，然后停止。它们没有在目标 VM 上重建 kubeadm 静态 Pod、改造目标证书/VIP或启动 Kubernetes API，因此不满足 C2。

### 远端引擎实现约束（实现前必过的技术门）

真实 C2 引擎不能把源控制面目录原样复制后直接启动。源节点 IP 与目标节点 IP 不同，API server 和 etcd 证书 SAN、etcd peer URL 及 kubeadm 本地配置都可能绑定源节点。Engine `preflight` 必须先从已验证归档确认所需 CA/签名材料、kubeadm 配置和制品版本完整；信息不全或 CA 由外部系统管理但没有受支持的签发适配器时，必须在任何目标写操作前拒绝。目标侧证书生成必须使用显式目标 IP、已登记 API VIP 和经检查的 kubeadm 配置；不能用 `kubeadm certs renew` 代替重签，因为官方文档说明该命令沿用现有证书属性（包括 SAN），而 `kubeadm certs generate-csr --config` 支持按配置生成所需 CSR。参考 [kubeadm 证书管理](https://kubernetes.io/docs/tasks/administer-cluster/kubeadm/kubeadm-certs/)。

etcd 必须从快照创建新的单成员逻辑集群：使用固定目标 hostname、目标 peer URL、唯一且可安全重试的 cluster token 和新的 data directory，显式重写成员关系；不得让恢复成员尝试加入源集群。按项目当前恢复引擎保持 revision bump 与 `--mark-compacted`，并在启动前核对 snapshot status/etcdutl 版本。当前源端与归档兼容性门槛固定在 etcd 3.6，因此参考 [etcd 3.6 灾难恢复文档](https://etcd.io/docs/v3.6/op-guide/recovery/)。目标证书、静态 Pod manifests、kubeadm 配置、etcd 数据目录和 API VIP 后端必须作为同一可审计阶段协调；阶段结果不确定时只能记录 `outcome-unknown` 并保留目标供检查，不能自动重置或清理。

此处是 Engine 的代码前置约束，不表示证书重建、单成员恢复或目标 API 启动已实现；各环节必须先有组件测试，再由 E0 驱动在专用空白 VM 上验证。

## 失败保护和测试切片

| 场景 | 必须成立的结果 |
| --- | --- |
| 源 API/VIP 仍可达或目标身份不匹配 | 在解密之外的目标副作用前拒绝；源端无写入 |
| 目标控制面目录非空、已有 etcd 成员或目标 API 已存在 | 拒绝覆盖，不执行 reset，不删除目标数据 |
| 清单/哈希/age/etcd 版本、CA/私钥错配或证书 SAN 不匹配 | 不启动控制面；错误只映射到固定枚举 |
| etcd 恢复成功、API 启动失败 | 记录 failed 或 outcome-unknown，保留目标证据供人工审查，不伪报成功 |
| API ready 但对象读写断言失败 | K1-V failed，并保留失败检查；不执行自动清理已有目标 |
| 完整成功 | K1-V 记录 API ready、恢复对象读回、新对象写入/读回三项通过 |

先用命令替身覆盖路径限制、目标拒绝、版本/证书验证、阶段重试和 K1-V；再由固定 E0 驱动在 VM123 上运行真实恢复。真实验收必须先从 VM116 断开源地址 `.22–.25` 和 VIP `.30`，目标只访问 VM117 S3 与目标 `.26–.29`/VIP `.31`，确认 API 对象读写后再结束。不得把 loopback etcd rehearsal 当作 Kubernetes API 恢复证据。

## 已关闭的 G3 设计决策

用户已接受首版单控制面 + stacked etcd + 独立 API VIP；恢复目标暂不启动 workers；使用独立受保护 `restoreTargetId`/`ControlPlaneTarget` 映射，并确认目标主机分配 VM122 LB `.26`、VM123 CP `.27`、VM124/125 workers `.28/.29`、目标 VIP `.31`。这些决定关闭设计评审，不代表目标网络已可达或恢复实现已验收。

## 当前验收状态

2026-12-04 已实现 `ControlPlaneRestoreTargetStore`、06 Profile 保存入口和 `ControlPlaneRestoreExecution` 编排。`python3 -m unittest tests.test_control_plane_restore_target tests.test_control_plane_restore_execution tests.test_protection_profile_command` 共 18 项通过；覆盖不可变/私有目标配置、host fingerprint 编码与 IPv4 检查、owner-only 私钥文件引用、拒绝任意字段、CLI 登记、预检失败或目标 Profile 不存在时不调用恢复引擎并记录 K1-V 失败、不完整 API 验证不报成功及远端结果未知状态。该测试使用替身，不证明主机指纹在线 pin、源端隔离、目标目录安全检查、etcd/kubeadm 恢复或 API 实际读写。

尚未实现实际 SSH 恢复/验证引擎、06 执行入口或真实目标恢复。C1 源控制面 VM119 的 ED25519 指纹已通过 PVE SSH 与 QEMU Guest Agent 在 VM 内核验，且 C1 实机备份冒烟已通过；该证据只覆盖源端备份生成。

### 恢复请求、制品取回与解密验证 Beta

新增 [`control_plane_restore_request.py`](../../scripts/operations/protection/control_plane_restore_request.py)、[`control_plane_restore_fetcher.py`](../../scripts/operations/protection/control_plane_restore_fetcher.py)、[`control_plane_restore_workflow.py`](../../scripts/operations/protection/control_plane_restore_workflow.py) 和 [`control_plane_restore_artifact.py`](../../scripts/operations/protection/control_plane_restore_artifact.py)。请求仅允许指定源 `clusterIdentity`、精确 `recoveryPointId`、`restoreRequestId` 和登记的 `restoreTargetId`；执行前必须逐字确认 `RESTORE <cluster> <point> TO <target>`。Fetcher 只通过已登记 S3 Profile 取回被选中的控制面恢复点，验证 K1-P 标记和对象身份，并在 owner-only 临时目录保存密文。

执行编排要求注入制品验证器；未提供验证器即失败关闭，不解析目标、不调用引擎。验证器核对 age 密文大小与 SHA256、版本化 `recoveryKeyRef`、私钥文件所有权/权限、解密输出上限及受限 tar 结构，再核对内部 `runId`、`clusterIdentity`、控制面 scope、固定格式版本、工具/etcd 版本、Kubernetes 源版本与文件覆盖声明。解密后的归档只在 owner-only 临时目录生命周期内交给引擎，结束后清除。K1-P 标记不含 C1 内部 `sourceFingerprint`，因此当前只检查其 64 位十六进制格式；该字段不是独立签名凭据，不能当成来源认证。C1 新产物现将源 `kubelet --version` 写入加密内部 manifest；C2 只读目标探测要求安装 kubeadm，并可强制与归档源 Kubernetes 版本完全相同。

`tests.test_control_plane_restore_request`、`tests.test_control_plane_restore_fetcher`、`tests.test_control_plane_restore_workflow`、`tests.test_control_plane_restore_artifact`、`tests.test_control_plane_restore_execution` 共 17 项通过，覆盖请求精确性、确认绑定、只取所选对象、拒绝格式/身份不匹配、密钥引用和解密生命周期、归档完整性及“制品验证先于目标解析/写操作”。目前仍为替身驱动的接口级验证；没有覆盖生产 S3 凭据、真实 age 可执行文件、远端固定 SSH 脚本、etcd snapshot restore/kubeadm 恢复，也没有真实 K1-V 成功证据。

2026-12-05 C2 兼容性增量：C1 控制面归档要求记录源 Kubernetes 版本；C2 只读目标事实 schema v2 会返回 kubeadm 版本，未安装、格式异常或与源版本不一致时拒绝预检。此项先建立恢复兼容性硬门槛，不进行远端修改；通过 C2 预检定向测试验收后，后续引擎必须把归档版本传给 `inspect_target(expected_kubernetes_version=...)`，禁止只用独立的只读目标预检结果替代该逐点版本比较。

由于该归档内部清单新增必需版本字段，控制面格式版本已从 `atlas-control-plane-age-v1` 升至 `atlas-control-plane-age-v2`，旧 v1 点保持可读/可列出，但新 C2 恢复验证器不会误当成 v2 接受。2026-12-05 对 C1/C2、目标预检、Provider、K1-P/S3 相关组共 71 项通过；`compileall` 与 `git diff --check` 通过。真实 C1 新格式制品需重跑脚本产生，真实目标预检与恢复仍未做。

### 2026-12-05 远端恢复引擎与正式 06 执行入口增量

新增 `SSHControlPlaneRestoreEngine` 和 `--control-plane-restore`：从已登记源/目标与 S3/age 引用组合正式恢复流程。入口先显示恢复点、源端、目标端和精确确认文本；确认匹配后才构造并运行 U2/C2 Workflow。执行引擎在只读 `preflight` 和恢复写入前分别重新探测源端隔离、目标 SSH 指纹、接口地址、空白状态、API VIP、Ubuntu/kubeadm 版本与 containerd；归档逐文件哈希校验后才向目标固定暂存目录传输。

远端阶段固定执行快照状态检查、按归档 digest 拉取 etcd 工具镜像、单成员快照恢复、从源制品复制 CA/ServiceAccount 签名根、按目标地址生成 kubeadm 配置和证书、生成 stacked-etcd/static-Pod、启动 kubelet，并使用 CA 校验目标 API `/readyz`。所有目标路径由注册 target ID 派生；引擎不接收任意 SSH 命令或远端路径，不执行 `kubeadm reset` 或失败清理。SSH 结果无法确认时，执行层写入 K1-V `outcome-unknown`。

只有 K1-V 的 API 读/写核心断言都通过后，引擎才会清除目标暂存目录内的明文 `payload.tar`、快照、CA/ServiceAccount 私钥副本和 kubeadm 配置，并在结果中增加可选 `sensitive-stage-cleanup` 证据。API 验证未通过时保留现场；清理 SSH 结果不明时 K1-V 记录 `outcome-unknown`。

本次定向命令 `python3 -m unittest tests.test_control_plane_restore_engine tests.test_control_plane_restore_command tests.test_control_plane_restore_execution tests.test_restore_outcome_contract tests.test_restore_history tests.test_control_plane_restore_materials tests.test_control_plane_restore_transport tests.test_control_plane_restore_probe tests.test_control_plane_restore_workflow tests.test_control_plane_restore_preflight_command` 共 67 项通过；新增远端脚本生成语法检查、`compileall` 和 `git diff --check` 通过。该组以受控替身验证执行顺序、严格确认、失败关闭、清理保护和未知结果映射，不是 Linux 主机运行证据。正式 06 命令和 runtime factory 已接线，但 VM123 `.27` 当前已经初始化并在运行 Kubernetes，必须先由 E0 准备新的干净隔离恢复目标；在此之前不连接其进行写入，也不把 C2/E2-C 标记为真实验收通过。

2026-12-05 C2 Engine/06 接线后的当前树全量门禁：`python3 scripts/validate.py` 退出码 0，1171 项通过、1 项因 macOS 不支持 Linux abstract Unix socket 而跳过（299.602 秒）；源码 AST、Shell 语法、locale、版本元数据和全量回归通过，`git diff --check`、`python3 scripts/update-version.py --check` 通过。全量日志中的“参数无效”“已取消”和 CLI usage 属于负向用例预期输出。该结果是本机离线回归；未在 Linux 空白控制面执行 SSH 恢复，VM123 仍是已初始化集群，C2、E2-C、E0 真实恢复验收保持开放。

新增 [`control_plane_restore_engine_smoke.py`](../../tests/e2e/control_plane_restore_engine_smoke.py)，使用本地 `python:3.12-slim` 镜像、`--network none` 和 `--rm` 容器，以 root 执行实际生成的远端 Linux Engine 与 finalizer 脚本。通过 `ctr`/`kubeadm`/`curl` 等固定命令替身，远端脚本顺序、写入路径、etcd 目录布局、API ready 分支及 K1-V 之后敏感暂存清理均在容器内执行并通过。此结果高于仅做 Python 语法检查，但不是 Kubernetes/etcd 真实执行，也没有真实 SSH、S3/age、源 fencing 或目标集群证据；源和目标的现有实机状态没有改动。随后完整门禁 `python3 scripts/validate.py` 退出码 0，1171 项通过、1 项 macOS 平台能力跳过（308.844 秒）；`git diff --check`、版本元数据检查通过。

### 2026-12-04 G3 接受后的目标可达状态

用户接受 G3 后，仅启动 VM122 LB 与 VM123 单 CP（workers VM124/125 保持关机）。通过已严格验证的 PVE 会话和 QEMU Guest Agent 读取到 `.26` SSH 指纹 `SHA256:seQxb8uQ2R8lMBlzkprujUdvfb6w5llAhdLeKiXBOIs`、`.27` SSH 指纹 `SHA256:77DZkj/5dGcRGfz3mrtmlu12SgutChybUMvywcI4Uqw`；本机 helper 在 host key 指纹匹配后，分别以只读 SSH 核验主机名 `lb1`/`cp1` 与用户 `ubuntu`。`.31:6443` 当前 connection refused，表明目标 LB/VIP 仍未通过仓库脚本配置。尚未在目标 VM 执行手工安装或恢复，也未触及源集群。该记录更新上方历史网络快照；下一步由正式脚本准备节点，再实现并验收固定的 SSH preflight/restore adapter、U2 artifact fetch 和 06 用户入口。

新增运行时共用 Adapter [`pinned_ssh.py`](../../scripts/operations/adapters/pinned_ssh.py)：对登记 Profile 的 IPv4/DNS 地址运行 ed25519-only `ssh-keyscan`，本地计算 SHA-256 并在完全匹配后才创建 owner-only 临时 `known_hosts`；连接强制禁用用户/全局 SSH 配置、host-key 更新和 DNS 信任，并只运行固定远端命令 `sudo -n bash -s`。Profile 私钥引用、脚本/超时长度、stderr 脱敏与临时 pin 清理由 Adapter 管理。`tests.test_pinned_ssh` 5 项覆盖匹配/不匹配、坏扫描结果、身份与脚本校验、错误脱敏和 pin 清理。2026-12-04 通过该新 Adapter 严格 pin VM123 指纹后实际只读执行 `hostname/id/admin.conf`，结果为 `cp1`、`root`、目标无 `admin.conf`；此只证明安全 SSH 通道可用，不是 C2 拓扑预检或恢复引擎验收。后续 C2 preflight/restore 会复用此 adapter，不能直接使用通用 SSH 信任库。

### 只读目标预检 Beta

新增 [`control_plane_restore_probe.py`](../../scripts/operations/protection/control_plane_restore_probe.py) 作为独立只读组件，复用 `PinnedSSH`，仅通过已登记 `ControlPlaneTarget` 收集主机名、IPv4 地址、Ubuntu 24.04、架构、Kubernetes 既有状态、固定恢复目录状态、kubelet 状态及 containerd 可用性；调用方另行通过 HTTPS `/readyz` 核对目标 API VIP 未响应 Kubernetes API；恢复编排从经验证的源拓扑传递 API 端口，独立只读预检默认 6443。containerd 缺失、既有状态现在同时检查 admin kubeconfig、PKI 目录、API Server/controller-manager/scheduler/etcd static Pod manifest、etcd member 数据、kubelet 配置及 kubelet 客户端身份文件；残留其中任一项（包括悬空符号链接）即不能视为空目标。恢复目录及其任一祖先只要是符号链接即拒绝；已存在目录还必须由 root 持有且 group/other 无权限，才可判定为空。API 检查执行 TLS `/readyz` 请求：任何 HTTP 响应（包括 503）均视为存在活动 API endpoint；连接拒绝、连接复位或 TLS EOF 才判定当前没有 TLS API 响应，超时和其他未知 TLS/protocol 状态一律失败关闭。该规则避开 TCP-mode HAProxy 在无健康后端时仍接收前端 TCP 连接造成的误判。报告只列出通过的固定检查 ID，不输出远端原始错误。

正式 06 新增只读命令 `--control-plane-restore-preflight --control-plane-restore-target-id <registered-id>`，从默认 `--profile-dir` 解析 immutable target profile，再通过 Probe 输出 `scope=read-only-target-host-and-api-vip`、`restorePermitted=false` 和已验证字段。交互菜单也提供相同命令。该入口不会读取备份制品、解密、写 K1-V 或执行恢复；API VIP 未知时命令失败并映射固定错误，不显示 SSH 原始错误。

风险测试矩阵：

| 风险 | 断言 | 测试层 |
| --- | --- | --- |
| 目标已有集群或恢复数据 | 拒绝继续检查为可用，不进行远端写入 | 单元测试 |
| 注册 IP 与目标主机地址不符、VIP 已配置/正在提供 API | 失败关闭 | 单元测试 |
| OS、架构或 kubelet 状态不符合首版约束 | 失败关闭 | 单元测试 |
| 远端响应缺字段、类型错或 schema 不匹配 | 不解析为通过 | 单元测试 |
| 远端命令意外产生副作用 | 固定脚本不含创建/重置命令 | 契约测试 |

2026-12-05 加强空目标残留检查后，`tests.test_control_plane_restore_probe` 6 项与 `tests.test_control_plane_restore_preflight_command` 3 项通过，测试确认所有控制面 static Pod/PKI/etcd/kubelet 身份路径均进入远端只读 probe。这个 Probe 只验证已登记目标主机的基本状态，不验证源集群隔离、源拓扑/etcd 版本兼容、证书 SAN、LB/Keepalived VIP 所有权，也不构成 `ControlPlaneRestoreEngine.preflight` 的最终实现；在这些检查全部接入前，不得将此报告用于授权 `restore()`。

2026-12-04 首次真实运行该 Probe 时，VM123 `.27` 的严格 host-key Pin、Ubuntu 24.04/x86_64、目标 IP、空的 Kubernetes/etcd 状态、固定恢复目录不存在、kubelet inactive 均满足；从管理机访问目标 VIP `.31:6443` 本轮为 timeout（目标 TCP/22 可达），Probe 按未知状态失败关闭。该结果没有进行任何恢复写入，也没有把 API VIP 当成已安全空闲；尚需由正式 LB 部署脚本配置并确认 `.31` 的单一所有权与后端健康，再重新运行预检。

2026-12-05 空目标预检加固：恢复目录及其祖先存在符号链接、已存在目录非 root 所有或 group/other 可访问时均判为 unsafe；控制面残留探测识别悬空符号链接；缺少 containerd 时拒绝报告目标可用。C2 probe/preflight/execution 定向组共 14 项通过。当前完整门禁 `python3 scripts/validate.py` 为 1046 项通过、1 项 macOS 平台能力跳过（259.659 秒），覆盖源码 AST、Shell、locale、版本元数据及 unittest。该改动仍仅覆盖只读目标预检，不代表 C2 恢复引擎、06 恢复入口或真实 API 读写验收。

2026-12-05 恢复执行后的回归：`python3 -m unittest tests.test_postgresql_restore_verification tests.test_control_plane_restore_target tests.test_control_plane_restore_probe tests.test_control_plane_restore_execution tests.test_control_plane_restore_workflow tests.test_control_plane_restore_artifact tests.test_control_plane_restore_fetcher` 共 32 项通过。实际 SSH 恢复引擎、C2 06 执行入口和真实隔离目标恢复仍未实现。此前源控制面登记/隔离证据待决；现已按用户确认冻结为“登记 `clusterIdentity → sourceTarget` 并自动只读探测”，详见下一节。

2026-12-05 当前网络只读复核：目标 VIP `10.20.1.31:6443` 已建立 TCP 连接，HTTPS `/readyz` 返回 HTTP 200；因此它正在提供可用 Kubernetes API，不能作为空白恢复目标。VM123 `.27` 的当前 ED25519 SSH 指纹与仓库历史控制台核验值不匹配，严格 pin wrapper 在建立 SSH 会话前拒绝连接；没有信任网络扫描得到的新密钥。随后通过本机已记录信任的 Proxmox SSH 通道调用 QEMU Guest Agent，只读取得 VMID 123 的公钥指纹 `SHA256:c53QdHAEX2NWfe3qipSL4f404926qNhvQuxhuoHBVNg`，据此重新 pin 后只读连接成功：主机 `cp1`、kubelet active、kubeadm v1.36.6、`/etc/kubernetes/admin.conf` 存在且 API 返回节点 `cp1`。这进一步证明目标已初始化且不适合作为空白恢复目标；未在目标执行任何写命令。`.42:6443` 监控 API 本轮超时。此证据更新早先 `.31` connection refused 的网络快照；C2 实机恢复继续等待经脚本准备并核验的空白隔离目标及引擎实现。

### 2026-12-05 源控制面登记与自动隔离门禁 Beta

按已确认方案新增 `ControlPlaneSourceTargetStore`，每个源 `clusterIdentity` 只允许一个不可变 source target，登记源控制面 SSH 地址、用户/端口、控制台核验的 ED25519 SHA256 指纹、owner-only 私钥引用及源 API VIP。v1 仅支持当前恢复方案要求的单控制面源；多控制面拓扑在增加逐节点登记与全节点 fencing 之前会被视为不支持，不能把检查一个 CP 当成全拓扑隔离。

`--control-plane-source-isolation-preflight` 使用固定只读 SSH 脚本，要求 SSH 主机 pin 匹配、源控制面 kubelet inactive、源主机 loopback 与登记节点 IP 的 6443 均明确 connection refused，并要求从管理机解析出的每个 API VIP IPv4 地址 6443 都明确 connection refused。超时、无路由、目标未知、VIP 仍监听、恢复点集群身份与登记不匹配或缺少登记均失败关闭。`ControlPlaneRestoreExecution` 在验证制品后、解析恢复目标之前要求注入该 gate；gate 缺失/失败时记录 K1-V failed，且不解析恢复目标、不调用目标引擎。该门禁仅包含只读连接与状态查询。

`python3 -m unittest tests.test_control_plane_source_target tests.test_control_plane_source_probe tests.test_control_plane_source_preflight_command tests.test_control_plane_restore_execution tests.test_pinned_ssh tests.test_protection_profile_command tests.test_control_plane_restore_preflight_command tests.test_control_plane_restore_probe tests.test_control_plane_restore_workflow tests.test_control_plane_restore_artifact tests.test_control_plane_restore_fetcher` 共 58 项通过，验证登记不可变、目标指纹、源/恢复点身份匹配、未知网络状态拒绝及门禁先于目标解析/写操作。**尚未**在 VM119/`.30` 源端和 VM122–123 目标上完成实际登记与源隔离预检；C2 远端恢复引擎、正式恢复命令和真实 API 读写恢复仍未实现，C2 继续开放。

### 2026-12-05 已验证归档的 SSH staging Adapter

新增 `ControlPlaneRestoreArtifactStager`，只接受已登记 `restoreTargetId` 对应的固定恢复目录，拒绝非隔离或自定义路径；本地输入必须是 owner-only 私有归档。归档经现有 `PinnedSSH` 的 ED25519 SHA256 host pin 后以流方式作为 stdin 传输，不放入 argv 或内存。远端 receiver 使用目录 FD、`O_NOFOLLOW` 和排他创建固定 `incoming/payload.tar`，检查 root ownership/私有目录、目标目录空状态、大小及 SHA-256；任何 SSH 断连或非零退出均记录为结果未知，避免假设 staging 未发生。

`python3 -m unittest tests.test_pinned_ssh tests.test_control_plane_restore_transport tests.test_control_plane_restore_execution tests.test_control_plane_restore_artifact tests.test_control_plane_restore_workflow` 共 25 项通过；覆盖流式字节、无 argv 内容、host pin、来源权限、路径约束、哈希/大小、超时/非零结果未知以及既有恢复编排安全门。新增可重跑的 `tests/e2e/control_plane_restore_receiver_smoke.py`，在 `python:3.12-slim --network none --rm` 容器中实测：错误 SHA-256 被拒后，本次新建的目标目录已回滚；同一目标 ID 随后重试正确摘要可成功，制品为 root 所有且权限 `0600`。临时容器由 `--rm` 删除。`compileall` 与 `git diff --check` 通过。该 adapter 目前尚未接入 C2 恢复引擎；Docker 验证只执行目标接收代码，不代表经 SSH 向真实目标传输或运行 etcd/kubeadm。VM123 已初始化，且目标 VIP `.31` 正在提供 API，不能作为空白目标；因此本轮没有远端写入。

### 2026-12-05 C2 恢复归档材料门禁

解密及逐文件摘要验证通过后，C2 归档验证器现在还要求首版 kubeadm stacked-etcd 重建所需的源 `cluster.conf`、四份静态 Pod manifest、Kubernetes CA、front-proxy CA、etcd CA 证书/私钥及 ServiceAccount 签名密钥均存在且非空。它使用 OpenSSL 检查三组 CA 证书与私钥公钥匹配、证书声明 CA 且当前有效，并检查 ServiceAccount 公私钥匹配；openssl 缺失、解析失败或不匹配一律失败关闭。外部 CA 模式或不完整旧归档会在 source isolation probe、目标 Profile 解析和远端写入前被拒绝；结果记为 K1-V `integrity-failed`。同日后续增量已加入源 `cluster.conf` 纯数据解析：拒绝 shell 语法，只接受登记节点及地址、单 `cp1`、独立 VIP 和不重叠 IPv4 Pod/Service CIDR；该规则由 C2 定向测试覆盖。仍未验证生成的目标 SAN、etcd snapshot restore/kubeadm phase 实际命令或 API 读写。C2 恢复引擎和正式恢复入口仍未实现。

2026-12-05 C2 目标解析地址冲突门禁：恢复执行现要求注入只读目标 Probe；探测实际主机网卡 IPv4、解析目标 VIP 的全部 A 记录，并与已验签源节点地址/VIP 比较，冲突会在 Engine 前拒绝，未注入 Probe 或解析失败也失败关闭。目标只读预检 JSON 暴露两组观察地址。C2 Probe/Execution/Preflight CLI 聚焦组 25 项通过。该变更不等于生产 Engine 或正式 06 恢复入口；C2 实际隔离集群恢复与 API 读写证据仍缺。

2026-12-05 目标解析地址门禁后的完整回归：C2 Probe/Execution/Preflight CLI 聚焦组 38 项通过；`python3 scripts/validate.py` 退出码 0，1128 项通过、1 项因 macOS 不支持 Linux abstract Unix socket 跳过（273.353 秒）。源码 AST、Shell、locale、版本元数据检查通过。结果仅证明本地代码门禁；生产恢复 Engine、06 恢复入口、空白隔离目标上的真实 etcd/kubeadm 和 API 读写恢复尚未完成。

2026-12-05 C2 节点身份误判修正：恢复目标与源节点可使用相同的 Kubernetes 主机名（例如还原 `cp1`），hostname 相等本身不再作为物理主机冲突依据。目标 Probe 仍比较登记源拓扑节点/VIP 与目标实测接口地址、解析后的目标 VIP；当实测目标 hostname 与源节点名相同，再比较经过 PinnedSSH 校验的源/目标 SSH ED25519 SHA256 指纹，只有指纹也相同才拒绝。源/目标地址重叠、VIP 重叠或源/目标是同一台 SSH 主机仍在 Engine 前失败关闭。C2 源/目标隔离、恢复编排、Probe、预检命令聚焦测试覆盖该边界。此项消除真实恢复节点沿用 `cp1` 名称时的错误拒绝，不代表 Engine、06 执行入口或实机恢复已完成。

2026-12-05 源 hostname 地址碰撞检查后的回归：Probe/Execution/Preflight CLI 聚焦组 25 项通过；`python3 scripts/validate.py` 退出码 0，1128 项通过、1 项因 macOS 不支持 Linux abstract Unix socket 跳过（273.497 秒），源码、Shell、locale、版本元数据检查通过。C2 生产 Engine、正式 06 恢复入口和隔离目标 API 读写恢复仍未完成。

### 2026-12-05 恢复计划 Beta 切片

新增纯函数 `build_control_plane_restore_plan`，将已验签的恢复点、解密并通过材料校验的归档和不可变目标 Profile 组合成单一冻结计划。计划绑定目标 `cp1` 地址、API VIP endpoint、源 Kubernetes/etcd 版本、固定目标数据与快照路径、镜像 digest、唯一 etcd 集群 token、revision bump/compaction 参数，以及含目标证书 SAN 和源网络 CIDR 的 kubeadm v1beta4 文档。解析器只接受安装器写入的 `K8S_IMAGE_REPOSITORY` 数据值，不执行归档 shell 配置；不支持的多控制面、镜像格式或源/目标地址冲突均失败关闭。

`python3 -m unittest tests.test_control_plane_restore_plan tests.test_control_plane_restore_execution tests.test_control_plane_restore_workflow tests.test_control_plane_restore_preflight_command tests.test_control_plane_restore_artifact`：33 项通过。计划现在由 `ControlPlaneRestoreExecution` 在全部隔离/目标只读门禁后生成，并作为同一对象传给 Engine 的 `preflight` 与 `restore`；kubeadm 文档序列化为不可变 JSON 文本，避免冻结数据类内部仍可被修改。测试覆盖计划内容及确定性 token、目标和源地址冲突、路径/隔离状态、归档版本不匹配、非法 Kubernetes 版本、镜像 repository/tag/digest 注入和同一计划贯穿预检/执行。当前仍没有生产远端 Engine 消费该计划，未安装或生成目标证书，未启动 etcd/kubeadm，也没有 C2 06 执行入口；因此不能据此宣称 C2 恢复实现或实机验收完成。下一代码切片须实现固定阶段的远端 Engine，并为每个阶段提供 fail-closed 幂等/unknown 结果测试，再连接 06 编排。

### C2 API 验证器风险到测试矩阵

| 风险 | 断言 | 验证层 |
|---|---|---|
| kubeconfig 仍指向源 API 或任意第三端 | 只允许 HTTPS 且 host/port 精确等于已登记目标 VIP 与 Engine 返回 endpoint；拒绝后不写入 | 单元/Adapter |
| API 未就绪或 namespace 身份不匹配 | 对目标 API 的读取失败、空 UID 或 UID 不等于恢复点 `clusterIdentity` 时，不报告任何 K1-V 通过项 | Adapter/契约 |
| 重复执行覆盖或冒认既有 marker | 新建唯一不可变 ConfigMap；仅当既有对象的 namespace、不可变标志、标签与全部 data 完全相同才幂等通过，否则失败且不更新/删除 | Adapter/幂等 |
| API 写成功但回读失败，或 SSH 结果不确定 | 不生成 `target-api-write` 证据；执行编排记录失败/未知，不伪报 succeeded | Adapter/编排 |

本切片只实现恢复后 API 读写验证 Port，不替代远端恢复 Engine 或真实隔离环境验收。

### 2026-12-05 恢复材料安全提取 Beta

新增 `ControlPlaneRestoreMaterializer`，作为 C2 远端 Engine 的独立材料准备 Adapter。它只接受已登记隔离目标、已完成 SHA-256 校验的 `incoming/payload.tar`、本地归档验证器产出的文件摘要和恢复点集群身份；在远端再次核验归档整体摘要、嵌入 manifest 身份、受限文件清单及每个 CA/ServiceAccount/cluster.conf/etcd snapshot 的大小和 SHA-256。提取内容仅写入目标私有目录 `incoming/materials/rootfs`，模式为目录 `0700`、文件 `0600`；快照采用分块读写，不整份装入内存。

第一次写入用同目录临时目录完成，`fsync` 后原子改名。完全一致的重复请求通过 marker 与逐文件摘要检查幂等通过；目录、marker、父目录或内容有漂移、符号链接、哈希不符时拒绝，不覆盖目标状态，也不清理已有现场。该 Adapter 不写 `/etc/kubernetes`，不改变 kubelet，不执行 etcd/kubeadm；还未由 C2 Engine 或正式 06 恢复入口调用。

`python3 -m unittest tests.test_control_plane_restore_materials tests.test_control_plane_restore_transport tests.test_control_plane_restore_execution tests.test_control_plane_restore_verification` 共 26 项通过。测试通过本机临时目录执行 Adapter 实际生成的 bash/Python 远端脚本，覆盖大快照流式提取、精确重试、已改文件和额外文件拒绝、整档摘要错误、目标/暂存路径不匹配及缺失恢复材料。它证明固定脚本和文件状态逻辑，不证明 SSH 远程执行、Linux root 环境或 etcd/kubeadm 恢复。当前 `.31` 仍提供 API，VM123 已初始化，故没有向现存集群写入。

新增额外文件拒绝分支后的完整 `python3 scripts/validate.py` 于 2026-12-05 退出码 0，1161 项通过、1 项因 macOS 不支持 Linux abstract Unix socket 而跳过（320.445 秒）；AST、Shell、locale、版本元数据与全量回归门禁通过。`git diff --check` 和两个新增 Python 文件的 `py_compile` 也通过。该离线结果不改变远端恢复与 06 接线仍未完成的状态。

### API 验证器 Beta 实现

新增 `ControlPlaneRestoreEngineResult(restoreTargetId, apiEndpoint)` 作为 Engine 与验证器共用的最小完成结果；恢复编排会拒绝缺失或目标 ID 不匹配的结果。`ControlPlaneRestoreAPIVerifier` 通过已登记 `ControlPlaneTarget` 和 `PinnedSSH` 执行固定只读/单对象写入脚本：检查实际 kubeconfig endpoint 精确为目标 HTTPS VIP、读取 `kube-system` namespace UID 并与恢复点 `clusterIdentity` 比较；随后创建以恢复请求摘要命名的 `immutable` ConfigMap，并读取回核对 namespace、标签、数据和 immutable 标志。它只调用 create，不用 apply/replace；同一恢复请求重试时，只有已有对象逐字段完全一致才作为幂等通过，冲突对象保留且拒绝。所有 SSH、kubectl 失败及不匹配均不返回 K1-V 成功检查。

`tests.test_control_plane_restore_verification tests.test_control_plane_restore_execution tests.test_control_plane_restore_workflow` 共 20 项通过。验证器测试执行实际生成的远端 Python 脚本并通过隔离的 kubectl 替身模拟 API 读、创建、回读、相同请求重试、被修改对象拒绝、错误 endpoint 和 namespace UID 错配；这验证 Adapter 命令和状态逻辑，不代表真实 Kubernetes API 集成。验证器尚未连接生产 C2 Engine/06 命令，隔离目标 API 实机恢复与读写仍需 E0。

该实现后的 `python3 scripts/validate.py` 退出码 0，1155 项通过、1 项因 macOS 不支持 Linux abstract Unix socket 而跳过（307.696 秒）；源码 AST、Shell 语法、locale、版本元数据和全量回归均通过。只读 `.31:6443/readyz` 仍为 HTTP 200 `ok`，所以没有在该集群上调用验证器，也没有目标写入。

### 2026-12-05 API VIP 预检与全量回归

修正空白恢复目标探测：不再用 TCP connect 判断 API VIP 是否服务 Kubernetes，因为项目 HAProxy 配置为 TCP mode，单纯监听端口不能证明后端 API 可用。现在对已解析的全部 VIP IPv4 地址，在登记的 API 端口执行 HTTPS `GET /readyz`；收到任何 HTTP 响应（包括 503）都视作目标仍有 API 服务并拒绝恢复，连接明确拒绝/重置可判定为无 HTTPS API responder，其余超时或 TLS/协议状态不明均失败关闭。API 端口来自验签源拓扑并贯穿报告及探测，不再硬编码 6443。依据 [Kubernetes API readiness endpoint](https://kubernetes.io/docs/reference/using-api/health-checks/) 与项目 HAProxy TCP 配置作此判定。

`python3 -m unittest tests.test_control_plane_restore_probe tests.test_control_plane_restore_execution tests.test_control_plane_restore_preflight_command`：29 项通过。之后完整 `python3 scripts/validate.py` 退出码 0，1151 项通过、1 项因 macOS 不支持 Linux abstract Unix socket 而跳过（307.063 秒）；源码 AST、Shell 语法、locale、版本元数据和全量回归均通过。该证据只证明当前工作树离线门禁。只读检查 `.31:6443/readyz` 返回 HTTP 200 `ok`，因此当前 VIP 正在提供 Kubernetes API，必须拒绝作为空白恢复目标；没有执行远端写入。C2 实际恢复引擎、正式 06 执行入口及空白隔离目标上的 etcd/kubeadm/API 读写仍未完成。

### 2026-12-05 目标 Profile 交互入口与当前 VM123 预检

修复 06 Profile 交互菜单缺少 `control-plane-restore-target` 的问题。现在用户可在菜单登记目标 ID、控制面 SSH 地址/用户/端口、控制台核验的 ED25519 SHA256 指纹、owner-only 私钥路径和目标 API VIP，并必须明确确认该主机是隔离恢复实例；用户拒绝确认或 SSH 端口无效时不提交 Profile。存储、字段校验和不可变规则仍由已有 `ControlPlaneRestoreTargetStore` 拥有，没有新增跨模块依赖。`python3 -m unittest tests.test_protection_profile_command tests.test_control_plane_restore_preflight_command tests.test_control_plane_restore_target`：24 项通过，覆盖交互成功、拒绝未隔离目标、非法端口和现有 CLI/Profile 校验。

随后通过正式 06 CLI 在用户主目录下建立临时 Profile 并运行只读目标预检。严格 pin `10.20.1.27` 的已登记 VM123 指纹后，SSH 只读事实确认主机为 `cp1`、kubelet 为 active，且 `/etc/kubernetes/admin.conf`、PKI、kube-apiserver manifest 与 `/var/lib/etcd/member` 均已存在；06 因目标已有控制面状态而失败关闭。临时 Profile 在命令结束后清理，没有修改 VM123、恢复目录或 Kubernetes 资源。该实测确认拒绝的是已初始化目标；它也进一步确认 VM123 不能作为 C2 空白恢复目标。此前缺少的 Engine 与 06 执行入口已在后续增量实现；尚未完成的是源隔离实测、空白目标的 etcd/kubeadm/API 读写验收。

### 2026-12-05 Engine/06 接线后 C2 定向回归

重新运行 C2 相关完整定向组：`tests.test_control_plane_restore_engine`、`tests.test_control_plane_restore_command`、`tests.test_control_plane_restore_workflow`、`tests.test_control_plane_restore_execution`、`tests.test_control_plane_restore_preflight_command`、`tests.test_control_plane_restore_target`、`tests.test_control_plane_restore_materials`、`tests.test_control_plane_restore_transport`、`tests.test_control_plane_restore_verification`、`tests.test_control_plane_source_probe`，共 53 项通过。覆盖正式 06 请求/确认分发、源隔离与目标预检门禁、恢复计划冻结、目标暂存和材料摘要、远端引擎阶段及未知结果处理、K1-V API 回验和仅在验证成功后清理敏感暂存目录。

这组测试全部为本机组件或生成脚本替身验证，不证明真实 Linux SSH 远端 etcd/kubeadm 执行。当前 `.27/.31` 已初始化且提供 API；批准的 `.34–.39` 目标地址在最近实测中不可达，因此没有写入现有集群或执行恢复。下一步需先通过受控实验脚本准备新的隔离目标，再通过仓库 01 节点准备及 `setup-k8s-node.sh` 节点软件配置阶段完成空白 CP 前置条件；不得运行会初始化 Kubernetes 的 02 集群部署步骤。

随后执行当前工作树完整 `python3 scripts/validate.py`：退出码 0，1174 项通过、1 项因 macOS 不支持 Linux abstract Unix socket 而跳过（301.939 秒）；源码 AST、Shell、locale、版本元数据和回归检查均通过。`git diff --check`、`python3 scripts/update-version.py --check` 与 `python3 scripts/lib/i18n.py --validate` 通过。此全量离线门禁不替代空白目标 Linux 恢复及真实 Kubernetes API 读写验收。

### 2026-12-05 VM147/148 空白恢复目标准备与真实预检

用户授权后，`tests/e2e/proxmox_c2_lab.py --profile restore-target --apply` 通过已 pin 的 PVE 管理链路创建 VM147 `10.20.1.40`（CP，4 vCPU/4 GiB，额外 100 GiB 数据盘）和 VM148 `10.20.1.41`（LB，2 vCPU/2 GiB），目标 API VIP `.43`，`.42` 保留未使用。`tests/e2e/proxmox_guest_prepare.py --profile restore-target` 分别运行仓库 `01-prepare-node.sh` 完成阶段一准备；`tests/e2e/proxmox_c2_restore_target_lb.py` 随后通过 QGA 传送并执行官方 `setup-k8s-node.sh --k8s-only --yes` 与 `setup-lb.sh`。CP 仅完成节点前置配置，不曾运行 `02-deploy-cluster.sh`、`kubeadm init` 或创建 Kubernetes 对象。驱动验证固定 VMID/所有权标记/网桥/IP 及 CP 初始空白状态；重复运行后成功，成功时删除该驱动创建的 `/tmp/atlas-kubekit-050-c2-restore-lb` 暂存目录。

VM 内通过 QGA 执行 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` 得到 `SHA256:wb7VsnHp8H7nuJxd5ZDTTEN4j/rdgDsCX3tWmzRCg0o`，与网络扫描结果逐字匹配。正式 `06-maintain-cluster.sh --protection-profile-save --profile-kind control-plane-restore-target` 登记 `c2-restore-147`；Profile 只引用本机 owner-only 私钥文件，不复制密钥内容。正式 `--control-plane-restore-preflight` 返回 `restorePermitted=false`（命令为只读），检查通过项包括 `registered-host-key`、Ubuntu 24.04、kubeadm v1.36.6、无现存控制面状态、空恢复目录、kubelet inactive、containerd present 和 `api-vip-not-serving-kubernetes-api`。CP `/dev/sdb` 为 XFS 并挂载 `/var/lib/etcd`；LB `.41` 持有 VIP `.43/32`，HAProxy/Keepalived active，6443 listener 与配置校验通过。

源端 VM119 的 ED25519 指纹经 QGA 和网络扫描复核一致。正式 06 登记 `e0-source-vm119` 并执行 `--control-plane-source-isolation-preflight`，命令按预期失败关闭；独立只读观察显示 kubelet active、API manifest 存在、源 VIP `.30:6443` 可连接。没有停止或修改源集群，也没有对 VM147 写入恢复材料。真实 etcd/kubeadm 恢复、目标 `/readyz`、快照对象读回及新对象写入/回读仍未完成；还需安排源端隔离窗口，并解决源/S3 时钟和 P4/S3/age Profile 前置。

此外，`python3 tests/e2e/control_plane_restore_engine_smoke.py --confirm atlas-control-plane-restore-engine` 通过：正式生成的远端 Engine/finalizer 脚本在 `python:3.12-slim --network none` Linux root 容器中执行成功，验证快照/证书/manifest 阶段编排、API ready 与 K1-V 后敏感暂存清理。该环境使用系统命令替身，不是真实 etcd/Kubernetes 集群恢复。

### 2026-12-05 C2 远端阶段失败保留回归

扩展同一隔离 Linux root E2E，在 `ctr snapshot restore` 与 `kubeadm init phase certs all` 两个阶段注入命令失败。两种失败均保持结构化 `engine-state.json` 指向正在执行的阶段，确认没有输出 ready 成功结果，也没有运行成功专用的敏感 staging 清理；失败时的归档及证书材料保留在隔离容器内，容器退出后由 `--rm` 清除。另对部分写入目标立即重试，确认旧 checkpoint 不被覆盖，且重试在调用 `ctr`/`kubeadm` 前拒绝。对应引擎定向单测 6 项通过，`py_compile` 与该 E2E 均通过。该测试证明可观测的阶段检查点和失败后安全拒绝，不证明可在部分修改过的目标上原地续跑；目标发生部分写入后应重建为登记的空白隔离主机再重试。命令替身仍不运行真实 etcd/kubeadm，真实源隔离与恢复/API 读写验收未关闭。

此实机增量后的 `python3 scripts/validate.py` 完整门禁退出码 0：1198 项通过，1 项因 macOS 不支持 Linux abstract Unix socket 跳过（278.200 秒）；源码 AST、Shell、locale、版本元数据及回归检查通过。另有 `git diff --check`、`python3 scripts/update-version.py --check` 和 `python3 scripts/lib/i18n.py --validate` 通过。该结果只证明当前代码树离线回归，不替代源端隔离或实际恢复验收。


### 2026-12-09 源控制面隔离状态判定

沿用已接受的 G3 和只读源端探测 Adapter，内部读取 systemd 的精确 `ActiveState`。只有已加载且 `inactive` 的 kubelet 单元能作为停止证据。VM119 实测不存在的 unit 也会返回 `ActiveState=inactive`，所以同时核对 `LoadState=loaded`。`activating`、`deactivating`、`failed` 和未知状态均拒绝。源端本地 API 和登记 VIP 仍必须都明确拒绝连接。定向验收执行实际远端探测脚本，覆盖上述状态及在线拒绝，C2 探测/预检/执行/引擎组合共 30 项通过。VM119 在线时正式 06 仍按预期拒绝，本轮没有执行 C2 恢复。

### 2026-12-10 定时控制面恢复点与隔离门禁

新 PVE 的 VM119 使用正式 06 登记单独的控制面策略，以候选工作树的调度进程实测 60 秒触发。到期时间为 `2026-12-09T16:45:05.441982Z`，制品数据时间为 `2026-12-09T16:45:09.037881Z`。运行 `run-7bb79ff5be6e475c8acefc860b339b8f` 在独立 RustFS 测试桶发布 `point-a7e9772d4f687f1edd18a233c5b6969b`。独立恢复入口取回制品，SHA-256、age 解密、归档清单、证书材料及源拓扑校验均通过，etcd revision 为 `1352873`。制品保留用于恢复演练。

目标 VM147 `10.20.1.40` 与 VM148 LB 的 VIP `10.20.1.43` 通过正式 06 空白目标只读检查。源 VM119 和 VIP `10.20.1.30` 在线时，正式 06 源隔离预检拒绝，携带正确确认串的实际恢复入口也以 `failed` 结束。当前 K1-V 将这项门禁失败归入 `target-unavailable`，具体原因可从源隔离预检识别。源与目标保持当前部署状态，C2 实际恢复和 API 读写验收仍待完成。


### 2026-12-10 正式 06 控制面断源恢复通过

首轮关闭源 HAProxy 时，Keepalived 的 tracking 使 VIP 退出，短暂拒绝连接随后变为超时。正式恢复在复核隔离时停止，未写目标。将演练改为在 VM118 保持 HAProxy 与 Keepalived 运行，并临时对源 VIP 的 6443/TCP 返回 RST，同时在 VM119 停止 kubelet 和 API 容器。演练以 systemd 临时计时器兜底恢复源 kubelet 和移除防火墙规则，结束时验证源 `/readyz`。脚本仍要求源端明确拒绝连接。

正式恢复进一步发现生成的 kubeadm 配置将两份 JSON 文档的分隔线拼接在上一行末尾，导致 kubeadm 解析失败。将每份文档以单独的 `---` 行起始，并把 kubeadm 配置校验移至 etcd 数据写入前。真实 v1.36.6 校验输出 `ok`，24 项定向单测及隔离 Linux Engine 冒烟通过。仅将前一轮已确认的实验目标失败暂存移出受管目录，再通过正式目标预检，校验拒绝部分写入目标的机制保持不变。

最终隔离起点 `2026-12-09T16:59:01Z`。正式 06 使用计划恢复点 `point-a7e9772d4f687f1edd18a233c5b6969b`，在独立 VIP `10.20.1.43:6443` 成功启动 etcd 3.6.8 和 Kubernetes 1.36.6。K1-V `restore-run-e9c7a629b91a4f0781a19e080bbc3d0c` 于 `16:59:32.315860Z` 写入 `succeeded`，API read/write 与敏感暂存清理均通过。另从目标 kube-system 读回快照的标记 ConfigMap，核对 UID `33ce1fc1-659b-4fe8-b263-c9fd4c5d263c` 和数据 SHA-256 `fc73b8e1bc0f18f06646a78c350fd46a187801851a61f01050dbdc90f00467a9` 一致。源 API 于 `16:59:42Z` 恢复 ready。演练从本机运行 06，尚未在 VM116 对同一候选同时完成三类断源恢复。
