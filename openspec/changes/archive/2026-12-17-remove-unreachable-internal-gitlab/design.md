# Design: Remove Unreachable Internal GitLab Default Host

## Context & Constraints
- 生产环境 API（`ows-community`）与 Worker（`awesome`）部署在公网云主机，共享 `2770`/`0660` `state_dir`，无法路由至公司内网 `gitlab.yc345.tv`。
- 本次改动不触碰 `state_dir`、SQLite schema、`worker.lock` 或归档解压逻辑，因此在单用户 `0700` 与生产双用户 `2770` 模式下行为完全一致。

## Implementation Details
1. **配置层（`app/core/config.py`）**：
   - `deploy_git_hosts_extra: list[str] = []`
   - `deploy_git_no_proxy_hosts: list[str] = []`
   - 保持字段名与类型不变，若某台内网部署机器通过环境变量显式配置 `OWS_COMMUNITY_DEPLOY_GIT_HOSTS_EXTRA='["gitlab.yc345.tv"]'`，原有合并逻辑仍无缝生效。
2. **服务层（`app/deployment/service.py`）**：
   - 新增辅助校验 `_validate_git_repository(url)` 包裹 `validate_repository(url, self.engine)`：若解析出主机名为 `gitlab.yc345.tv` 且不在 `self.engine.git_hosts` 中，立即抛出 `DeployError("INVALID_REPOSITORY", "部署服务器位于公网，无法直连内网 GitLab（gitlab.yc345.tv），请切换「上传压缩包」部署，或使用公网 GitHub 仓库。", "repository")`。
   - 在 `preflight` 与 `submit` 中统一调用该辅助方法，保证直接调 API 也能拿到清晰报错。
3. **前端层（`frontend/src/composables/useDeployment.js` & `frontend/src/pages/Deploy.vue`）**：
   - `options` 初始默认 `gitHosts` 改为 `["github.com", "gitlab.com"]`。
   - `repositoryError(value, allowedHosts)` 在 `allowedHosts` 不含 `gitlab.yc345.tv` 且用户输入主机为 `gitlab.yc345.tv` 时，优先返回专属引导文案：“部署服务器位于公网，无法直连内网 GitLab（gitlab.yc345.tv），请切换上方「上传压缩包」部署。”
   - 更新 `Deploy.vue` 的步骤说明、输入框标签、placeholder 与帮助文案，明确“内网 GitLab 或私有项目请切换上方「上传压缩包」部署”，并同步更新 `app/data/assistant-guide.txt`。
