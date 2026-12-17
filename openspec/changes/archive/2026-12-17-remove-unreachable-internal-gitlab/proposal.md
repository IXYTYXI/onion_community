# Proposal: Remove Unreachable Internal GitLab Default Host

## Why
生产承载机（`118.196.114.85`）位于公网云环境，无法访问仅开放给企业内网/飞连的 `gitlab.yc345.tv`，且引擎在飞书身份模式下默认关闭新建应用的仓库凭据挂载。若默认白名单与前端向导继续声称支持 `gitlab.yc345.tv`，用户粘贴内网 GitLab 地址后将等待连接超时并触发通用 `GIT_FAILED` 错误。

## What Changes
- **后端默认白名单收紧**：将 `Settings.deploy_git_hosts_extra` 与 `Settings.deploy_git_no_proxy_hosts` 的默认值改为空列表 `[]`（仍保留环境变量显式配置能力供未来内网环境使用）。
- **内网 GitLab 专属友好拦截**：当前后端检测到用户提交 `gitlab.yc345.tv` 地址且该主机未在当前环境白名单中时，立即返回明确中文指引，引导切换至「上传压缩包」部署。
- **前端向导文案与即时校验对齐**：移除 `Deploy.vue`、`useDeployment.js` 与 `assistant-guide.txt` 中默认支持内网 GitLab 的文案与占位符，统一引导内网或非公开项目使用「上传压缩包（≤ 10 MB）」。

## Scope & Non-Goals
- **不影响现有部署能力**：公网 GitHub（`github.com`）仓库拉取、本地 `.zip`/`.tar.gz` 压缩包上传、信封加密密钥预填与双用户共享状态锁均保持不变。
- **保留运维扩展接口**：不删除 `deploy/deployment/git-askpass.sh` 或引擎的 `git_no_proxy_hosts` 机制，允许未来部署在企业内网的实例通过 `OWS_COMMUNITY_DEPLOY_GIT_HOSTS_EXTRA` 显式开启。
