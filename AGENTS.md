# Rongda Agent 安装入口

用户发来本仓库链接并要求安装时，先读根目录 [INSTALL.md](./INSTALL.md)。[install-manifest.json](./install-manifest.json) 列出本版本的宿主键和安装模块。

- 用户只说「帮我安装」时，目标是正在与用户对话的助手。明确指定的目标优先。当前助手身份不清楚且检测到多个候选时，先问用户选哪一个。
- 已有完整仓库副本时直接在根目录运行安装器。未下载时使用同版本的通用 Release 包，勿把不同版本的脚本和附件混用。
- Kimi Work 首次安装建议用 `--host kimi-work --isolated --json`。退出码 2 时先读回执，`manual` 表示待登记或启用。按回执完成后用相同目录参数运行 `doctor`，再在 Kimi Work 内调用 `rongda_help` 验证。
- 用安装器的 JSON 回执区分本机自检、宿主注册和同一会话内的实际可用性。不要改其他助手、另写配置脚本、替用户登录或操作云端文件。
