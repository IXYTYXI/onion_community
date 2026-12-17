# Tasks

- [x] 1. 更新 `app/core/config.py` 默认 `deploy_git_hosts_extra` 与 `deploy_git_no_proxy_hosts` 为空列表，并在 `app/deployment/service.py` 增加 `gitlab.yc345.tv` 未启用时的专属友好报错
- [x] 2. 更新 `frontend/src/composables/useDeployment.js`、`frontend/src/pages/Deploy.vue` 与 `app/data/assistant-guide.txt` 的默认白名单、专属拦截提示及页面引导文案
- [x] 3. 更新 `frontend/tests/deployment.test.js` 与 `tests/test_deployment.py`，覆盖默认拦截内网 GitLab 友好提示、显式配置扩展主机兼容，以及 Git / `.zip` 压缩包 / `secretRefs` 跨链路回归测试，并完成前端构建校验
