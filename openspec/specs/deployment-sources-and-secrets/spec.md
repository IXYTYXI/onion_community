# Deployment Sources And Secrets Specification

## Purpose
定义一键部署支持的两类代码来源（白名单 Git 仓库与受限本地压缩包上传）以及信封加密密钥预填、平台托管主密钥（`MASTER_KEY`）与任务原子入队的端到端契约，确保任一来源或密钥配置改动不会影响其他部署组合。

## Requirements

### Requirement: Dual Source Acquisition Matrix
部署服务 MUST 同时支持白名单公网 Git 仓库（默认 `github.com` / `gitlab.com`，可通过环境变量显式扩展）与本地代码压缩包上传（`archive://<subdomain>`），两类来源在清单校验、域名绑定、幂等入队与密钥预填上 MUST 保持正交兼容。

#### Scenario: Git 仓库预检与版本锁定
- **WHEN** 用户提交白名单主机上的 Git 仓库地址进行预检
- **THEN** 系统 SHALL 通过受控 Git 传输读取 `main` 分支根目录的 `awesome.yaml`，返回提交 SHA、`app.subdomain` 及去重后的 `secretRefs` 元数据，并在最终提交时重新核对 `main` 分支未发生变更（否则返回 `PREFLIGHT_STALE`）

#### Scenario: 拦截未开放直连的内网 GitLab 地址并引导压缩包上传
- **WHEN** 当前环境未将 `gitlab.yc345.tv` 列入允许的 Git 主机白名单，而用户提交 `https://gitlab.yc345.tv/...` 仓库地址
- **THEN** 系统 SHALL 立即拒绝该地址而不发起超时网络连接，并返回明确提示告知部署服务器无法直连内网 GitLab、引导切换至「上传压缩包」部署

#### Scenario: 本地压缩包安全归一化与防穿越校验
- **WHEN** 用户上传不超过上限（默认 10 MiB，解压后不超过 64 MiB 且文件数不超过 20,000）的 `.zip` 或 `.tar.gz` 压缩包
- **THEN** 系统 SHALL 自动剥离单一外层目录，剔除 `.git`、`__MACOSX`、`.DS_Store` 等噪声文件，拒绝任何包含绝对路径、`..` 越界、符号链接或真实 `.env` 密钥文件的压缩包，并以确定性归一化 `.tar.gz` 的 SHA-256 作为固定版本标识

#### Scenario: 应用来源身份隔离
- **WHEN** 用户选择“更新已有应用”，但所选应用最初由 Git 仓库创建却上传压缩包（或反之），或 `awesome.yaml` 的 `app.subdomain` 与应用绑定域名不一致
- **THEN** 系统 SHALL 拒绝请求并返回 `APP_IDENTITY_CONFLICT`

### Requirement: Atomic Preflight Secret Admission
在启用信封加密密钥库（`secret_backend="encrypted"`）的环境下，首次提交声明了 `secretRefs` 的任务（无论来自 Git 仓库还是本地压缩包）MUST 在持有 `worker.lock` 的单一 SQLite 事务内完成应用注册、缺失密钥写入、托管主密钥生成与任务入队。

#### Scenario: 缺失运行密钥与托管主密钥原子提交
- **WHEN** 清单同时声明普通运行密钥与绑定到 `MASTER_KEY` 环境变量的托管主密钥，且用户提交缺失的运行密钥值
- **THEN** 系统 SHALL 在同一 SQLite 事务中校验输入单行非空约束、自动生成高熵 `platform_managed_master` 主密钥、加密持久化缺失的 `runtime_secret` 并创建排队任务；任一步骤失败 MUST 整体回滚，不残留空应用或半成品密钥

#### Scenario: 保护已有密钥不被向导覆盖且永不回显明文
- **WHEN** 已有应用重新部署且部分 `secretRefs` 处于 `configured` 状态
- **THEN** 预检与密钥描述接口 MUST 只返回密钥名称、服务用途与状态（绝不包含明文或摘要），且向导提交若携带已配置密钥的值 SHALL 返回 `SECRET_ALREADY_CONFIGURED`

#### Scenario: 无密钥应用免锁快速入队
- **WHEN** Git 仓库或本地压缩包的 `awesome.yaml` 未声明任何 `secretRefs`
- **THEN** 系统 SHALL 在校验执行器心跳就绪与域名可用后直接入队部署任务，且不得要求客户端提交空密钥字段
