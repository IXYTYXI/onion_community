# Deployment Shared State Specification

## Purpose
定义社区控制面进程（API）与部署执行器进程（Worker）以及宿主机运维 CLI 之间共享 `state_dir`、SQLite 数据库、归档存储与 `worker.lock` 文件锁的安全权限契约，确保单用户私有部署与线上双用户属组隔离部署互不冲突、不发生权限退化。

## Requirements

### Requirement: State Directory Permission Modes
系统 MUST 同时支持单用户私有状态目录模式与显式双用户共享属组状态目录模式，并拒绝任何包含 `other` 访问位或符号链接的不安全路径。

#### Scenario: 单用户私有模式校验
- **WHEN** 未配置 `shared_group_gid` 且 `state_dir` 并非加密模式下的共享属组目录
- **THEN** 系统 SHALL 要求 `state_dir` 为真实目录、属主为当前进程 UID 且权限严格为 `0700`，内部锁文件与数据库权限为 `0600`

#### Scenario: 生产双用户共享属组模式校验
- **WHEN** 配置了 `DEPLOY_DATABASE_GID`（或在 `secret_backend="encrypted"` 下 `state_dir` 权限为 `2770` / `0770`）且当前进程属于该共享属组
- **THEN** `SecretStore`、`DeploymentSecrets`、`Worker`、`IdentityStore` 与运维 CLI SHALL 允许跨 UID 访问该状态目录，并拒绝任何带 `other` 权限位（`mode & 0o007 != 0`）或符号链接的目录

### Requirement: Cross-Process Worker Lock Consistency
所有需要获取 `worker.lock` 的组件（包括部署预检密钥提交、任务补充密钥保存、密钥轮换 `VaultService.rotate`、Worker 轮询与 `vault-check`/`secret-set` CLI）MUST 遵循一致的锁文件权限模型，不得单方面将共享锁降级为私有 `0600`。

#### Scenario: Worker 启动与执行期自愈遗留锁权限
- **WHEN** Worker 在共享属组模式下启动（`ensure_lock_permissions`）或执行单轮任务（`run_once`），发现由自身 UID 持有的 `worker.lock` 仍为历史 `0600` 权限
- **THEN** Worker SHALL 在校验常规文件身份与硬链接数为 `1` 后，将其属组修正为共享属组并将权限设为 `0660`

#### Scenario: API 提交含密钥任务时跨 UID 获取共享锁
- **WHEN** Web API（`ows-community`）在提交声明了 `secretRefs` 的 Git 仓库或压缩包任务时请求 `_worker_lock()`
- **THEN** 系统 SHALL 以 `0660` 兼容校验打开并非阻塞加锁 `worker.lock`；若 Worker 正在持有排他锁，系统 SHALL 返回 `SECRET_CONFIGURATION_BUSY` 而非权限错误

#### Scenario: 运维 CLI 巡检不破坏共享锁与数据库权限
- **WHEN** 运维人员在 `2770` 共享状态目录上执行 `awesome-deploy vault-check`、`secret-set` 或 `user-list` / `user-set`
- **THEN** CLI SHALL 通过状态目录安全检查并保持 `worker.lock` 与 `platform.sqlite3` 的 `0660` 属组读写权限不变，MUST NOT 将其重置为 `0600`

### Requirement: Shared Archive Storage Permissions
本地压缩包上传归档目录 `state_dir/archives` MUST 继承父级 `state_dir` 的共享策略，使 API 写入的归档包可被不同 UID 的 Worker 安全读取与清理。

#### Scenario: 共享状态目录下写入归档包
- **WHEN** `state_dir` 含有属组访问位（如 `2770` 或 `0770`）且 API 保存归一化后的 `.tar.gz` 归档
- **THEN** 系统 SHALL 将 `archives/` 目录设为 `2770`（或 `0770`）并将归档文件设为 `0660`，使 Worker 在 `prepare` 阶段可直接校验 SHA-256 并解压源码
