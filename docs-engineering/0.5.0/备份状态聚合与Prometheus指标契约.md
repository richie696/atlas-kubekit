# M1 — 备份状态聚合与 Prometheus 指标 Beta

M1 需要把 K1-R 备份尝试、K1-P 已完成恢复点和 K1-V 恢复演练结果按策略汇总，使运维人员可以区分最近执行、最后成功、恢复点数据年龄及最近演练结果。未上报的已配置策略也必须可见；记录以集群身份和源对象完整身份关联，不能把不同集群里的同名对象合并。

## Beta 接口

`scripts/operations/protection/backup_metrics.py` 提供只读 Port 与聚合/输出能力：

- `RecoveryPointReader.list_for_policy(policy)` 是供应方实现的远端读取 Port。它只返回已校验恢复点，不接收或返回凭据材料。
- `collect_protection_status(policy_store, run_history, recovery_point_reader, restore_outcome_store, now=None)` 从策略仓库、运行历史和演练历史读取本地记录，按策略调用远端恢复点 Port，再委托聚合器；各持久化适配器与 S3 认证实现保持可替换。
- `summarize_protection_status(policies, runs, recovery_points, restore_outcomes, now=None)`：严格校验四类公开记录，按 `clusterIdentity + policyId + objectKind + objectId + namespace + objectName` 连接；返回每条策略的最新尝试、最新匹配成功的恢复点、数据年龄、最近演练结果。已发布尝试只有在匹配到相同源身份、`requestId`、`runId`、`recoveryPointId` 和策略目标的清单时，才算成功恢复点。策略无任何报告时也保留输出行。
- `render_prometheus_metrics(summaries)`：渲染 Prometheus 文本格式；状态标签仅使用契约允许的枚举，不输出 `errorCode`、凭据引用、原始异常文本或制品地址。标签内容按 exposition 格式转义。另输出配置周期秒数，供策略过期规则使用。
- `atlas_kubekit_backup_last_attempt_error` 对最新尝试输出 K1-R 固定错误类别的一位标记；类别来自 K1-R 的失败枚举及 `publication-unconfirmed`，另含 `none`。每条策略固定输出每个类别的 0/1 值，成功或无尝试时各错误类别均为 0。标签值将类别格式化为下划线形式；任何原始异常、自由文本、凭据或错误消息都不会成为标签。
- `scripts/operations/adapters/prometheus_wsgi.py` 提供独立 WSGI transport adapter：只响应无 query 的 `GET /metrics`，指标 exposition 由调用方注入；未知路径、方法和 query 分别返回 404/405/400，provider 异常或非法输出返回空 body 的 503，不把请求路径、异常内容或秘密写入响应。适配器不构造 store、不读取策略、不创建 S3 客户端，也不决定 HTTP server 生命周期。已接受的部署边界为仅监听监控私网地址并强制 Bearer Token；服务 token 由 systemd credential 提供，监控中心抓取配置从 Kubernetes Secret 引用，不写入 Prometheus values 或日志。未选公网入口或 HTTP TLS。

K1-P 插件 [`S3RecoveryPointReader`](../../scripts/operations/protection/s3_metrics_reader.py) 实现 `RecoveryPointReader`，通过注入的 `store_for_policy` 工厂取得该策略配置目标的 `ObjectStore`，校验 `targetId` 后调用 K1-P 恢复点目录读取。一个 S3 目标含有多个策略时，按 `clusterIdentity + policyId` 限定返回行，避免同一恢复点在逐策略收集时重复；同一策略下对象身份错配会保留给 M1 聚合器明确拒绝。凭据解析仍留在组合层注入的 store 工厂中，不进入此适配器或 M1 输出。

当前指标：

| 指标 | 语义 |
| --- | --- |
| `atlas_kubekit_backup_policy_expected` | 策略启用/预期状态；0 表示显式禁用，1 表示应有保护活动。 |
| `atlas_kubekit_backup_policy_period_seconds` | 配置的预期备份周期秒数，用于判断最后成功点是否超期；周期不复制到标签。 |
| `atlas_kubekit_backup_last_attempt_timestamp_seconds` | 最新尝试开始时间及受限状态；`status="none"` 且值为 0 表示没有尝试记录。 |
| `atlas_kubekit_backup_last_attempt_error` | 最新尝试的固定错误分类 one-hot 指标；标签只使用 K1-R 失败枚举、`publication_unconfirmed` 和 `none`，每类输出 0 或 1。 |
| `atlas_kubekit_backup_last_success_timestamp_seconds` | 最近一个有匹配已发布记录和清单的成功恢复点完成时间；0 表示无可验证成功点。 |
| `atlas_kubekit_backup_recovery_point_available` | 是否存在与成功尝试绑定的有效公开清单。 |
| `atlas_kubekit_backup_recovery_point_data_age_seconds` | 最新成功点的 `dataAt` 到当前观测时刻的秒数；没有成功点时不输出此样本。 |
| `atlas_kubekit_backup_last_restore_timestamp_seconds` | 最近一次恢复演练的开始时间和受限状态；没有演练时 `status="none"`、值为 0。 |

## 验证与边界

定向回归：本轮 WSGI adapter 新增 Bearer 缺失/错误拒绝、正确令牌才进入 provider、systemd credential 文件权限及失效时 fail closed；指标聚合、低基数标签、跨集群身份和 promtool 验收规则沿用前述覆盖，当前定向组由文末记录给出。

本 Beta 已提供策略/SQLite 历史读取端口、注入式远端恢复点读取 Port、强制 Bearer 的 WSGI `/metrics` adapter，以及可运行的私网 IPv4 WSGI server 和 06 CLI/systemd 用户服务安装入口。用户已确认 exporter 仅通过监控私网访问并使用 Bearer Token，不配置公网入口或 HTTP TLS。服务只接受 RFC1918 IPv4 监听地址，令牌首次生成后以用户私有文件保存，unit 通过 `LoadCredential` 注入，不进入 unit、命令行或日志；卸载只移除本服务，不删除 bearer 凭据文件。生产 S3 凭据仍只从登记 Profile 读取。

VM116 主机 exporter 已安装并实测本机认证抓取。当前仓库新增变更计划能力 `monitoring-protection-metrics`，在指定 Prometheus 的 `scrapeConfigSelector` 和 namespace selector 可验证时，创建受管 Bearer Secret 与静态目标 `ScrapeConfig`；目标限制为 RFC1918 IPv4 的 `:9811/metrics`。密钥文件只在 apply 时以 no-follow、owner-only 权限读取；变更计划只保存文件路径与资源身份，不含 token 值。Secret 元数据检查只读取 UID、resourceVersion、owner/component 标签和指定 key 是否存在，不回读 Secret 内容。资源由 `atlas-kubekit.io/managed-by=monitoring` 与 component 标签明确归属，冲突、外部资源、未选中的 ScrapeConfig 或不支持的 selector 拒绝写入。执行后只报告资源已写入，抓取仍标记 unverified。

Prometheus Operator 官方 ScrapeConfig 说明要求 Prometheus/PrometheusAgent 通过 `scrapeConfigSelector` 选择该 CR；ScrapeConfig 的 API 版本为 `monitoring.coreos.com/v1alpha1`，授权字段通过同命名空间 Secret 的 key selector 引用。当前固定验收 Chart `kube-prometheus-stack 92.22.0` 对应 Operator `v0.94.2`。实现要求 `scrapeConfigNamespaceSelector` 为 `null`/未设置（仅选择 Prometheus 同命名空间）；空对象 `{}` 会选择所有命名空间，因此 fail closed。实现不猜测 Chart release 标签或强行修改 Prometheus。若集群未安装 CRD、Prometheus selector 为 null、selector 使用当前适配器不支持的表达式、或目标 namespace selector 不支持，计划在写入前失败关闭。

新增能力的定向测试覆盖 RFC1918/公网目标、Prometheus 选择器边界、Secret 归属拒绝、Bearer Secret + ScrapeConfig 资源发布及私有 token 文件权限；`tests.test_protection_metrics_scrape` 和 Kubernetes Secret 元数据读取测试属于本地/替身证据。仍需在真实监控集群执行该变更计划，确认 Operator 版本/CRD、实际 ScrapeConfig 被选中、目标 `UP` 且返回 M1 样本，再验证备份规则 firing/resolved 和真实通知。因此 M1 主任务仍不能勾选完成。

操作流程（仅当管理端具备该监控集群 kubeconfig，且可安全读取 exporter token 文件时执行）：

```bash
bash 06-maintain-cluster.sh --change-plan --operation monitoring-protection-metrics \
  --kubeconfig /absolute/path/monitoring.kubeconfig \
  --monitoring-namespace monitoring \
  --monitoring-prometheus-name <Prometheus资源名> \
  --monitoring-protection-target <Exporter私网IPv4> \
  --monitoring-protection-token-file /absolute/path/0600-token-file

bash 06-maintain-cluster.sh --change-apply --plan-file /absolute/path/to/plan.json \
  --confirm <计划ID>
```

先检查计划的 namespace、Prometheus、目标地址和资源预览，再确认 apply。token 文件必须为当前用户所有、普通文件、单链接且权限无 group/other 位；计划文件中不含 token。该入口不会开放主机防火墙端口；Prometheus 到 exporter 的私网路由/防火墙必须预先可达。

### 2026-12-05 本地指标 Provider 运行时组合

新增 `metrics_runtime_factory.py` 的 `create_local_protection_metrics_app(...)`，用现有 PolicyStore、RunHistory、SQLiteRestoreOutcomeStore、ProtectedReferenceStore、S3RecoveryPointReader、M1 聚合器和只读 WSGI Adapter 装配本机 `/metrics` 应用。S3 target 与 `credentialRef` 只来自本机已登记策略/Profile；具体凭据只在 `ProtectedReferenceStore.create()`/S3 Adapter 内解析，不传入聚合器、Prometheus 标签、HTTP body 或异常文本。无策略时可返回有效空 exposition，且不会创建 S3 客户端；存在策略时每次抓取按其固定 target 读取已发布恢复点。该路径不创建/修改策略、历史或 S3 内容。

`python3 -m unittest tests.test_metrics_runtime_factory tests.test_backup_metrics_s3 tests.test_backup_metrics_wsgi tests.test_backup_metrics tests.test_backup_protection_rules` 当前共 40 项通过；新增覆盖本机 Store 组合边界、target/credentialRef 选择、无策略时不建立远端客户端和不泄漏引用，以及 Bearer 缺失/错误拒绝、正确令牌才进入 provider、systemd credential 文件权限和缺失/失效时 fail closed。Python compileall 与 `git diff --check` 通过。

### 2026-12-05 私网 exporter server 与 systemd 接线

新增 `private_wsgi_server.py`、`metrics_service.py` 与 `metrics_systemd.py`，并通过 06 CLI 的 `--protection-metrics-service-install/status/remove` 管理 host exporter。安装时 QA 必须提供监控网 RFC1918 IPv4 地址；端口默认 9811。服务令牌生成到 `~/.local/state/atlas-kubekit/monitoring/prometheus-bearer-token`（目录 0700、文件 0600、校验 owner/链接数/格式），systemd 通过 `LoadCredential` 注入；重新安装复用有效令牌，移除服务不会删除令牌。server 拒绝 loopback、公网、IPv6、无效端口，并关闭 WSGI 请求日志。该 token 文件路径可供后续 Secret 注册脚本读取，安装命令不会输出令牌本身。

定向验证：`python3 -m unittest tests.test_private_wsgi_server tests.test_metrics_systemd tests.test_backup_metrics_wsgi tests.test_metrics_runtime_factory tests.test_backup_protection_rules` 共 24 项通过。覆盖私网地址 allowlist、公网绑定 fail closed、server 关闭、token 私有模式和复用、非法旧凭据/符号链接拒绝、systemd unit 不含凭据值、foreign unit 保护及服务移除保留凭据。2026-12-05 通过严格 pin 的 `tests/e2e/run_metrics_service_live.sh` 在 VM116 完成正式 06 install 路径：systemd enabled/active，10 秒 `NRestarts=0`；无 bearer 请求 401，带私有 bearer 请求 200 且返回 M1 exposition，令牌未输出。监控 Secret/ScrapeConfig、跨集群 scrape/alert 仍待监控集群恢复后验收。

用户已选择监控集群私网 + Bearer Token。当前 host HTTP/systemd 服务已实现；Bearer 抓取 Secret/ScrapeConfig 未接入监控中心，实际抓取、告警与故障/恢复通知必须另行验收。当前 provider 每次 scrape 都读远端目录，远端 S3 错误将使该次 `/metrics` 返回空 503。Prometheus Operator 的 ScrapeConfig 可用于外部静态目标，但需先核对集群内 Operator/CRD 版本、Prometheus 选择器和 target 网络路径，再进入部署接线。

### 2026-12-06 Bearer ScrapeConfig 的 06 CLI 集成验收

新增并实跑 `tests/e2e/monitoring_operator.py --protection-metrics`。第一次使用缺少 `scrapeConfigSelector` 的测试 Chart 时，正式 06 计划按预期 fail closed，未写入资源；随后将 E2E 调整为使用 `monitoring_topology.center_values("zh_CN")` 的生产 selector 配置，而不是放宽产品校验。最终在临时 Kind v1.36.1、kube-prometheus-stack 92.22.0 / Operator v0.94.2 中，由正式 06 CLI 创建 Bearer Secret 与 ScrapeConfig。验证计划/命令输出不包含 token，资源 owner/component 元数据正确，CLI 返回 `PASS` 与 `UNVERIFIED`（尚未采集前的预期状态）；之后 Prometheus 实际认证抓取成功，target `atlas-kubekit-protection-metrics` 为 `up`，样本 `atlas_kubekit_protection_metrics_e2e=1`。相关定向测试 19 项通过，E2E 清理后无 Kind 集群和测试容器。

范围限制：这个 E2E 的 exporter 与 Prometheus 在同一临时 Kind 集群，能证明正式 06 发布、Secret 引用和 Bearer 抓取链路，但不证明 VM116 → 独立监控集群的跨主机网络、实际主机 exporter 的 target UP、备份指标告警 firing/resolved 或真实通知。M1/M2 的生产监控集群验收仍开放。

### 2026-12-05 ScrapeConfig API 校正与候选门禁

对照 Prometheus Operator API reference 后，修正资源 apiVersion 为 `monitoring.coreos.com/v1alpha1`。将 namespace selector 的 `{}` 明确视为跨 namespace 全选并拒绝，只接受 null/未设置的同命名空间行为；更新 M1 页面描述。同步 Chart 固定版本源确认 `kube-prometheus-stack 92.22.0` 对应 Operator `v0.94.2`。M1 与 topology 定向回归 63 项通过；wrapper 清理修复相关组 49 项通过。

本轮首轮全量发现两项 `test_e2e_wrapper_cleanup` 失败：macOS Bash 在 `set -u` 下展开空数组报 `unbound variable`。将可选运行参数改为固定标志的受限字符串分支后，原两项及清理边界均通过。修复后 `python3 scripts/validate.py` 全量 1108 项通过、1 项因 macOS 不支持 Linux abstract Unix socket 跳过；Shell 语法、locale、版本元数据及 `git diff --check` 通过。只读 TCP 探测显示 `10.20.1.42:22` 和 `:6443` 均超时，当前无法完成 Secret/ScrapeConfig 实际发布、Prometheus target UP、M1 指标样本与 firing/resolved 通知验收；M1 继续保持开放。

### 2026-12-06 隔离 Kubernetes Operator 集成复验

Docker Desktop Kubernetes context 当前指向停止的本地 API（`127.0.0.1:6443` connection refused），默认 context 指向不可达的实验环境，均未用于写入。本轮使用临时目录中的 Kind `v0.33.0`，运行 `python3 tests/e2e/monitoring_operator.py --kind /private/tmp/atlas-kubekit-tools/kind --confirm atlas-monitor-e2e`。脚本创建随机命名的 Kind `v1.36.1` 单节点集群，以固定 kube-prometheus-stack `92.22.0` / Operator `v0.94.2` 实际安装 CRD/Operator/Prometheus，并经 Kubernetes API 和 Prometheus HTTP API 验收：06 规则发布、错误确认拒绝、同名冲突失败/恢复/续作、资源删除所有权与 UID/resourceVersion 并发围栏、幂等重放、Operator 规则选择、缺失证书遥测告警及同名未选规则检测/恢复均通过；完整 63-risk 规则盘点 API 已实际返回。进程输出 `Temporary kind cluster cleanup verified`；事后 `kind get clusters` 无集群，`atlas-operator-*` 容器为 0。Docker 共享 `kind` 网络仍存在且无容器端点，本轮未删除该共享网络。

该 E2E 证明当前候选能够在实际 Kubernetes API + 固定版本 Prometheus Operator/Prometheus 上运行这些路径，不是生产监控集群验收；没有验证 host exporter 的 Bearer Secret/ScrapeConfig 发布、跨主机 target `UP`、备份指标规则 firing/resolved 或真实通知。M1 仍保持开放。

同日以 `--longhorn-collection` 重跑同一隔离集成驱动。Operator 实际选择了受管 ServiceMonitor，Prometheus 的 target `longhorn-backend` 为 `up`，抓取到受控磁盘使用率样本并触发中文容量告警。脚本明确报告 NetworkPolicy enforcement 未验证；测试使用临时 Python metrics Pod，不代表 Longhorn manager 或真实 PVC。Kind 集群再次清理并核对不存在；默认共享 `kind` 网络保留且 endpoint 数为 0。该结果增强了 ServiceMonitor→Operator→Prometheus→规则的真实 API 覆盖，但仍不关闭 L1/M1 实机 PVC、host exporter Bearer/ScrapeConfig、跨主机采集或真实通知验收。

### 2026-12-06 监控集群启动冲突复验

用户授权再次通过仓库 `proxmox_monitoring_lab.py --start` 启动 VM133–140。只读检查显示 133–140 均停止，C2 VM142–148 均运行并持有监控 inventory 的全部 `.34–.41` 地址及 `.43` VIP。正式启动脚本在 `qm start` 前拒绝执行，八台监控 VM 保持停止；未绕过保护或变更地址。该证据再次确认需先安排无冲突的独立地址，并核对 DHCP/非 PVE 地址占用，之后才能继续真实 CRD、跨主机 scrape 与告警验收。

### 2026-12-10 独立监控中心生产部署路径实测

新 PVE 上由仓库脚本正常关停已验收的 VM147/148，保留恢复实例。随后通过仓库监控启动脚本启动 VM133–140，核对固定节点地址、API VIP `10.20.1.42` 和入口 VIP `10.20.1.43`。六个 Kubernetes 节点均 Ready。首次 06 计划发现旧 Prometheus 的 ScrapeConfig namespace selector 为 `{}`，安全拒绝写入。通过正式 03 菜单 19 以原有 kube-prometheus-stack 93.6.1 升至 Helm revision 3，验证同命名空间 Atlas 选择器和六条备份规则；06 重新生成计划并发布受管 Bearer Secret 和 ScrapeConfig。

Prometheus 首次采集实际策略时得到 HTTP 503。实际 VM116 traceback 指向 S3 Reader 对正式 06 已保存的 v1beta2 策略使用了只接受 v1beta1 的校验器，指标聚合和输出也有同样的限制。三个读取点统一使用现有双版本策略校验器，新增持久化 v1beta2 → 认证抓取回归，验证指标中没有引用值；定向组 24 项通过。VM116 以修正代码重载 exporter 后，认证抓取 HTTP 200，独立监控中心显示目标 `10.20.1.20:9811` UP，真实 PostgreSQL 策略返回最近成功时间和最新尝试状态。告警和通知见 [M2](备份告警规则设计.md)。
