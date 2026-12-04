# Deployment Runtime Isolation Specification

## Purpose
定义宿主机社区控制面与托管用户容器池之间的 CPU、内存、磁盘与网络隔离边界，以及双槽位零停机蓝绿发布检查要求。

## Requirements

### Requirement: Two-Tier CPU Reservation And Burst Scheduling
部署引擎 MUST 将准入记账预留额度（Request）与容器突发上限（Limit）解耦，并根据运行期真实 cgroup 指标动态调节空闲与繁忙应用的记账占用，防止虚标配额耗尽平台池。

#### Scenario: 基于预留系数准入并保留突发上限
- **WHEN** 新任务在资源池准入（`reserve`）阶段申请构建与启动，服务声明 `resources.cpu`
- **THEN** 账本 SHALL 按 `max(min_service_cpu_reserve, cpu * cpu_reserve_ratio)`（且不超过单服务声明值与全局池上限）扣减预留额度，同时容器启动仍保留声明的 `--cpus` 突发上限与对应 `--cpu-shares` 权重

#### Scenario: 基于 60 秒 cgroup 采样的双窗口自适应调优
- **WHEN** Worker 定期采集活跃容器的 `cpu.stat`（`usage_usec`、`nr_throttled`）与 `memory.current`
- **THEN** 连续空闲且零节流的服务 SHALL 平滑下调记账预留至保底值（`0.05` 核），而持续高负载或出现 CPU 节流的服务 SHALL 在全局剩余额度内自动上调记账保障

### Requirement: Blue-Green Zero-Downtime Release Gate
社区平台自身发布 MUST 通过双槽位蓝绿切换（`activate.sh`）执行，在切流前完成前后端静态产物完整性与双身份预检。

#### Scenario: 切流前双用户预检与回滚保护
- **WHEN** 发布脚本将新版本解压至候选目录准备切换 Nginx 上游端口
- **THEN** 脚本 SHALL 依次以 `ows-community` 身份通过 `scripts.check_server`（含前端构建产物完整性与 Redis/SQLite 连通性）并以 `awesome` 身份通过 `scripts.check_server --executor`，待候选槽位 `/health/ready` 就绪后方可切换流量并重启 `ows-deployment.service`；任一步骤失败 MUST 自动回滚并保持现网槽位不中断
