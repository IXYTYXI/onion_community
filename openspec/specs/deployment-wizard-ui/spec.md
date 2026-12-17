# Deployment Wizard UI Specification

## Purpose
定义社区前端一键部署向导（`Deploy.vue`）的分步交互、内存态密钥保护、错误反馈可见性以及网关异常响应兜底规则，避免用户点击操作后无反馈或敏感输入泄露。

## Requirements

### Requirement: Five-Stage Guided Deployment Flow
部署向导 MUST 按“选择应用 → 连接代码来源（公网 Git 仓库或本地压缩包） → 填写运行密钥（按需） → 确认项目名称 → 最终核对提交”五步顺序推进，禁止跳步或篡改已锁定的预检身份。

#### Scenario: 无待填密钥时自动跳过密钥步骤
- **WHEN** Git 仓库或上传压缩包预检成功，且返回的 `items` 中不存在需要用户手动补充的 `missing` 非托管密钥
- **THEN** 向导 SHALL 自动跳过步骤 3（运行密钥配置）直接进入项目名称确认步骤，并自动带入 `awesome.yaml` 中的 `app.subdomain`

#### Scenario: 粘贴内网 GitLab 地址时前端即时提示切换压缩包模式
- **WHEN** 用户在 Git 仓库输入框中填写 `gitlab.yc345.tv` 地址且后端 `options.gitHosts` 未包含该主机
- **THEN** 向导表单校验 SHALL 当场给出无法直连内网 GitLab 的原因提示，并引导用户切换上方「上传压缩包」标签页，禁止放行进入下一步

#### Scenario: 密钥草稿仅驻留当前组件内存
- **WHEN** 用户在向导步骤或失败任务补填面板中输入密钥草稿，随后切换任务、更换账号、刷新或离开页面
- **THEN** 前端 MUST 立即清空内存中的明文草稿，且 MUST NOT 将任何密钥值写入 `localStorage`、`sessionStorage`、URL 参数或控制台日志

### Requirement: Inline Action-Adjacent Error Visibility
向导表单中的状态提示与后端返回的错误反馈 MUST 紧邻当前操作按钮上方展示，不得被下方的历史部署活动列表挤出可视区域。

#### Scenario: 预检或提交失败时就近高亮告警
- **WHEN** 仓库检查、压缩包上传、域名校验或最终部署提交返回错误（或网络中断）
- **THEN** 向导 SHALL 在表单底部操作按钮正上方渲染具备 `role="alert"` 的高对比度错误提示框及告警图标，保留用户已填写的表单上下文以便重试

#### Scenario: 网关返回非 JSON 响应时安全兜底
- **WHEN** 反向代理或上游异常返回 HTML（如 502 / 504 / 413）而非标准 JSON 信封响应
- **THEN** 前端请求客户端（`auth.js`）SHALL 捕获 JSON 解析异常并转换为可读的中文错误消息，MUST NOT 向页面抛出未捕获的原生 `SyntaxError`
