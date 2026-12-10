# C1 控制面备份引擎适配

## 边界

C1 将已有的 kubeadm 控制面配置与 etcd 快照加密备份实现，适配为 P2 `BackupEngine.execute(request, run_id)` 端口。适配器只产出并校验私有 age 文件制品及 K1-P `RecoveryPointManifest`，不负责 S3 上传、06 菜单接线、调度或隔离恢复。

实现位于 [`control_plane_backup.py`](../../scripts/operations/protection/control_plane_backup.py)。年龄加密公钥通过 `AgeRecipientResolver` 按版本化 `recoveryKeyRef` 解析；适配器不接收私钥。请求必须匹配当前主机上的 Kubernetes 集群身份、控制面角色、etcd 版本、固定格式版本和参数摘要。控制面归档 `atlas-control-plane-age-v2` 同时记录源 Kubernetes 版本，供 C2 在目标写入前核对 kubeadm 兼容性。旧版 `backup.json` 的文件名、字节数、SHA-256、范围、运行 ID、集群身份和源主机指纹均在转换成新清单前验证。

`parameters_sha256(recovery_key_ref)` 将格式、覆盖范围和恢复公钥引用绑定到逻辑请求；公钥引用属于公开版本标识，不含密钥材料。P1 v1beta2 以独立 `recoveryKeyRef` 表示恢复密钥版本，P4 Composer 将引用解析为公开 age recipient 后注入 C1；`credentialRef` 仍只代表 S3 目标访问凭据，二者不可互相推断。备份运行时只接收 recipient，不接收解密私钥。

## 定向验证

在仓库根目录运行：

```sh
python3 -m unittest tests.test_control_plane_backup tests.test_backup_execution tests.test_operations.BackupCreationTests
```

覆盖 K1-P 清单适配、合法产物哈希、请求和集群身份拒绝、etcd 版本漂移拒绝、公钥解析失败脱敏、符号链接产物拒绝、与 P2 协调器组合发布以及旧引擎原子加密发布回归。`ControlPlaneBackupEngine.execute` 现在独立校验完整 `BackupRequest`；未知字段在密钥解析、主机事实读取和快照创建前拒绝，避免插件被绕过 P2 直接调用时忽略不受支持的输入。本地命令桩验证 18 项通过；`tests.test_e2e_wrapper_cleanup` 另有 9 项验证 C1/S3/PostgreSQL E2E 包装器的失败码保留与临时目录清理；组合定向命令 `python3 -m unittest tests.test_control_plane_backup tests.test_backup_execution tests.test_operations.BackupCreationTests tests.test_e2e_wrapper_cleanup` 共 27 项通过。2026-12-02 本轮修正后，C1 与旧备份实现定向测试 12 项通过；C1/P2/包装器组合回归 29 项通过；`py_compile`、shell `bash -n`、i18n 校验和 `git diff --check` 通过。

面向真实 kubeadm 控制面新增一次性实机驱动：`tests/e2e/run_control_plane_backup_smoke.sh`。驱动只在固定源 CP 上运行，通过严格 SSH 已知主机密钥和 sudo 无交互校验主机身份；使用新建的临时 age identity 执行 C1 真实快照、加密、解密和归档校验，退出时删除全部临时产物。现已强化异常收尾：只删除符合固定前缀格式的随机临时目录，并在无法确认删除时返回失败，避免残留产物被误报为验收通过。运行命令及边界见 [E2E 指南](../../tests/e2e/README.md#控制面备份引擎实机检查c1)。

### 2026-12-05 当前候选树实机复验

通过已核验的 VM119 ED25519 指纹与仓库严格 pin 包装器运行：`ATLAS_E0_CP_HOSTKEY_SHA256=... ATLAS_E0_SSH_CONFIG=... bash tests/e2e/run_control_plane_backup_smoke.sh`。真实 etcd 3.6.8 revision `1116663`、Kubernetes `v1.36.6`；临时 age 身份加密制品 12,997,928 bytes，SHA-256 `dc07876dcb1a64164a0879ec1f9898fa60c014476ace4826511c6070901d9129`；引擎返回 `result=passed` 且 `privateTemporaryArtifactsRemoved=true`。此检查只生成并验证一次性本地临时制品，不访问或写入 S3，不停止源 API，也不证明 P4/Profile/U1 的正式运行时或 C2 隔离恢复。

同日随后使用正式 `tests/e2e/run_control_plane_s3_backup_smoke.sh --protection-runtime-cli` 重试 C1→P4/U1；控制面与 RustFS 均使用已核验主机指纹。组合脚本返回 `stage=s3-clock-preflight`、`error=s3-clock-skew`，按设计在 S3 签名写入、etcd 快照与策略执行前退出，退出码 1。没有创建 S3 测试对象或控制面备份，临时暂存目录由脚本收尾。不得绕过 900 秒时间偏差门禁；需先修复并验证 VM119 与 RustFS 的可信时钟，再重跑。

## 已完成的实机验收与剩余接线

- 2026-12-03 在 PVE VM119 `cp1` 通过仓库脚本 `bash tests/e2e/run_control_plane_backup_smoke.sh` 完成真实控制面备份冒烟。VM119 ED25519 指纹 `SHA256:oW/EFUfPKFKsmzXE6IzjGqJnSVQPN8xrh6kt+HQohoo` 先经已严格验证的 Proxmox SSH 会话调用 QEMU Guest Agent，在 VM 内运行 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` 得到，再与网络公钥扫描逐字符比对；随后脚本使用临时 known_hosts、`StrictHostKeyChecking=yes` 和 `sudo -n`。真实 etcd 3.6.8 快照经临时 age identity 加密、解密并检查清单、cluster identity、源指纹、revision、文件摘要及覆盖范围；revision `576925`，加密制品 `12,997,928` bytes，SHA-256 `5cb7c3b9e0c5aa13c838dba1561f00ac920b116f3dd4a01862dddd02e38e80b2`。runner 返回 `result=passed` 与 `privateTemporaryArtifactsRemoved=true`。cp1、w1、w2 验收后均为 Ready，API `/readyz=ok`。因 VM 原本没有匹配工具缓存，脚本从节点已缓存且 digest 匹配的 etcd 3.6.8 镜像提取工具，按设计保存在 `/var/lib/atlas-kubekit/etcd-tools`；远端临时 E2E 目录计数为 0。
- 该实机证明 C1 引擎可在真实 kubeadm 控制面生成、加密、解密和验证制品，不代表备份已发布到 S3，也不证明该恢复点能在目标集群恢复。首次实机暴露的 etcd 工具准备顺序问题已修复并由本轮真实冒烟关闭。
- C1 引擎已接入 P2 Composer 和正式 06 `--protection-backup-run` 路径；VM119 上的 C1 快照、age 加解密与 B1 的 P2/RustFS 发布曾通过真实脚本验收。C1 的引擎与旧 06 本地路径已按本卡验收条件完成；剩余组合验收由 P4/U1 和 C2/E2-C 负责：在 VM116 以已登记 v1beta2 策略和正式 Profile 完成当前候选的 C1→P4/U1 执行，隔离恢复由 C2/E2-C 验收。2026-12-05 的当前候选组合尝试在任何策略执行、快照或 S3 签名写入前因 VM119 与 S3 时钟相差约 68 分钟而被 `s3-clock-preflight` 拒绝，临时文件已清理；这是安全预检通过、端到端执行尚未完成，不得记为备份成功。VM116 正式 Profile/KEK 目录当前不存在，需由正式配置入口创建并随后验收，不能把隔离临时 Profile 测试当作升级兼容或真实策略执行证据。
- S3 远端发布和控制面隔离恢复属于 B1/S1/C2/E2-C，不能由此处的单元测试代替。

### P4/U1 正式 06 实机路径

`tests/e2e/run_control_plane_s3_backup_smoke.sh --protection-runtime-cli` 在 B1 的真实 C1/P2/RustFS 冒烟外，额外使用 `ProtectedReferenceStore`、`PolicyStore` 与正式 `06-maintain-cluster.sh --protection-backup-run` 执行隔离 v1beta2 控制面策略。它检查 CLI 返回、SQLite history、K1-P 目录、制品解密与源 Kubernetes/etcd 版本，并要求 policy/history/输出不含 S3 密钥；独立随机策略、请求、S3 marker/payload 和临时密钥在退出时清理。默认 B1 冒烟保持原有范围。

2026-12-05 在上述实机模式中发现 RustFS S3 `Date` 与 VM119 CP 时间相差超过 SigV4 的 900 秒容限。首次尝试在签名请求处返回 S3 错误；脚本已增加未签名 `/health/ready` Date 预检，超差时以固定 `s3-clock-skew` 在 S3 列举/写入、etcd 快照或策略执行前退出。更新后的真实复验明确返回 `stage=s3-clock-preflight`、`error=s3-clock-skew`，未创建 S3 测试对象；本地与远端 E2E 临时目录均确认清理。只读时间读数：本机 UTC `2026-12-04T19:59:52Z`、RustFS 健康响应 `19:59:47Z`、VM119 CP `18:51:13Z`，源 CP 落后约 68 分钟。未调整 VM119 时钟、NTP 或 S3；G5 对 VM117 的授权不延伸到 VM119。故 C1→P4/U1→RustFS 的实机成功仍待 VM119 时间恢复后重跑，不能据此关闭 P4 或 U1 的剩余验收。

2026-12-05 UTC 再通过仓库只读脚本 `tests/e2e/s3_clock_drift_live.sh` 复核，脚本现从 VM117 RustFS 与 VM119 CP 的 pinned SSH 会话读取 guest UTC，并与 RustFS readiness HTTP `Date` 交叉比较。输出：本机 `10:20:09Z`、RustFS guest/HTTP `10:20:03Z`（一致）、VM119 `09:11:29Z`；VM119 比 RustFS 慢 `4114` 秒，超过 `900` 秒门槛。脚本退出 0 表示诊断读取完成，不代表时间保护通过；S3 与集群均未修改。

2026-12-05 11:09 UTC 再次只读复测，RustFS guest 与 HTTP `Date` 为 `11:09:03Z`，与本机相差 `-7` 秒；VM119 为 `10:00:29Z`，仍比 RustFS 落后 `4114` 秒。P4/U1 的 900 秒签名时钟门禁仍应拒绝执行；没有创建对象、备份或修改远端状态。

### 2026-12-04 当前工作树 C1 实机复验

使用仓库脚本 `tests/e2e/run_control_plane_backup_smoke.sh` 对 VM119 `cp1` 再次执行真实 etcd 快照、age 加解密和覆盖校验。SSH 使用 `~/.ssh/config` 提供认证配置、经控制台核实的 ED25519 指纹 `SHA256:oW/EFUfPKFKsmzXE6IzjGqJnSVQPN8xrh6kt+HQohoo`，以及临时严格 host pin。etcd 3.6.8 revision `667120`，加密制品 `12,997,928` bytes，SHA-256 `fbcddb036634e0cc2707898d7b0686787924d822d745a28d6880b30ee284b6e6`；runner 返回 `result=passed`、`privateTemporaryArtifactsRemoved=true`。首次调用未设置 `ATLAS_E0_SSH_CONFIG`，脚本在认证前安全退出；设置为本机 `~/.ssh/config` 后复验通过。此结果只更新 C1 引擎实机回归，不证明旧式 06 手工 CLI 路径已在 VM 上执行，也不关闭 P4 运行时装配或 C2 隔离恢复。

### 2026-12-04 旧式 06 控制面备份入口实机验收

新增 `tests/e2e/run_control_plane_backup_cli_smoke.sh`，在同一已 pin 的 VM119 上把当前工作树的 06 入口、操作模块和语言目录传入唯一临时目录；实际执行 `06-maintain-cluster.sh --backup-create --scope control-plane`，生成本地临时 age 身份和 recipient，随后调用 `--backup-verify` 解密验证。creation report 的 `backup-created` 为 PASS、`planExecution=completed`；verify report 的 `backup-integrity` 为 PASS；两次因设计上的部分覆盖 warning 返回 attention，而 runner 以结构化报告确认成功。真实产物 `12,997,928` bytes，SHA-256 `0ba82b650b13eb345ea5653ea3408fde90da4da06fba504e02a5129a5c5eeb08`，cluster identity `ee12aa48-1019-46e0-9572-b1a9c4af927e`，退出报告确认临时密钥、备份及远端代码目录均已清理。首次两次驱动失败分别为未传入 locales 的 E2E 打包缺陷和将 attention 返回码 2 误判为失败；驱动修正后实机通过。该证据关闭“旧 06 本地加密备份/校验入口仍可用”的狭义验收项，但不代表其已接入 P2、P4 或 S3 发布。

本次传输期间 tar 对源文件时间戳发出未来时间警告。只读检查 VM119 显示 `NTPSynchronized=no`、`systemd-timesyncd=active`，`ntp.ubuntu.com` 解析到 IPv6 但 packet count 为 0，且 VM119 无全局 IPv6 路由。对解析到的 IPv4 `185.125.190.58` 进行 UDP/123 查询超时。PVE `.10` 的 chrony 也未同步、上游 reach 为 0，且没有 UDP/123 listener，不能视为已验证的内网 NTP 服务。最新读数 cp1 UTC `2026-12-03T05:51:48Z`、本机 UTC `2026-12-03T17:21:40Z`，相差约 11 小时 30 分。此次内容完整性和旧 CLI 功能验收有效，但 cp1 的备份时间、调度触发和时间窗指标不可信；未改动 NTP 或系统时钟，必须先修复实验环境时间同步再做 P3/E2 时间相关验收。

### 2026-12-04 当前树 C1 实机复验

通过已 console/QEMU Guest Agent 核验的 VM119 指纹和仓库 SSH host-pin wrapper，再次运行 `bash tests/e2e/run_control_plane_backup_smoke.sh`：真实 etcd 3.6.8 revision `850577`，加密制品 `12,997,928` bytes，SHA-256 `6ae5fccd5e12d2d2b0938b09d6c024fe89c2b74fbe205e021b05e5876c1bb27d`；runner 返回 `result=passed`、`privateTemporaryArtifactsRemoved=true`。随后运行正式旧 06 入口 `bash tests/e2e/run_control_plane_backup_cli_smoke.sh`，创建报告和解密校验均通过；制品 `12,997,928` bytes，SHA-256 `a3479437e8ecf771bc9b3d1eaac3f6f99bc984b0da1fc44ef45c0c0f6f4d8d182e`，cluster identity `ee12aa48-1019-46e0-9572-b1a9c4af927e`，runId `20261204T114347Z-6bc0561b3f8b`，临时产物清理确认成功。两次传输均出现 VM119 系统时钟落后于本机的 tar 时间戳警告；制品内容和摘要校验不受此影响，但时间戳及恢复时间窗不作为可信证据。C1 引擎与旧 CLI 实机路径再次通过，不表示 P4 新运行时已接入，也不证明 S3 发布或隔离目标恢复。

### 2026-12-05 最新候选树 C1 实机复验

通过仓库 `tests/e2e/run_control_plane_backup_smoke.sh`，以 VM119 `cp1` 已核验 ED25519 指纹和临时严格 SSH pin，再次运行当前候选树的 C1 控制面快照、age 加密/解密及归档覆盖校验。VM119 实测 etcd `3.6.8` revision `1168817`、Kubernetes `v1.36.6`；产物 `12,997,928` bytes，SHA-256 `be8ac2c90a89bc7ba64c3b137399e7bebf4db4d4dc6f62c8b06ea13698efe108`，结果 `passed`，临时产物清理确认为 `true`。测试未写 S3、未停止源 API，也未改 VM119 的系统配置。该证据只验证 C1 最新树的真实制品链路；S3 正式运行时仍因 VM119 与 RustFS 时钟偏差门禁未通过，C2 真实恢复也尚未执行。

### 2026-12-05 最新候选树正式 06 本地备份入口复验

通过 `tests/e2e/run_control_plane_backup_cli_smoke.sh` 在已 pin 的 VM119 上运行当前工作树 `06-maintain-cluster.sh --backup-create --scope control-plane` 和 `--backup-verify`。备份制品 `12,997,928` bytes，SHA-256 `f262b4e8b2311e8eaa802ef4ca8bc08f764f7eaa4e43d21dc7807a4191bd87b6`，cluster identity `ee12aa48-1019-46e0-9572-b1a9c4af927e`，runId `20261205T130220Z-4411a2468c95`，解密完整性 `passed`、结果 `passed`，所有临时产物清理通过。该结果与最新候选树 C1 Engine 实机加解密复验共同满足 C1 的本地制品与旧 06 路径验收条件。VM119→RustFS 的正式 P4/U1 策略执行仍因时间差超过 900 秒而被安全拒绝，该缺口由 P4/U1 与 E0 跟踪，不扩大 C1 卡片范围。
