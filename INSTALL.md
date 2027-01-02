# 把荣大安装到当前助手

收到「帮我安装 https://github.com/Verlaski/rongda-agent」时，先确定用户指的是哪个助手。用户点名的目标优先，否则就接入正在处理请求的助手。普通用户无需了解 MCP、Skill 或插件之间的区别。

## 1. 获取安装器

已经有本仓库的完整本地副本，直接进入仓库根目录。只有链接时可从[正式版发布页](https://github.com/Verlaski/rongda-agent/releases/latest)下载通用包 `rongda-agent-版本号.zip` 并解压，或克隆本仓库。两种方式都从根目录运行 `install.py`。使用同一版本的整套文件。不要从网页复制零散代码，不要用本地已安装的技能目录当安装源。

如果助手运行在云端沙箱、容器或远程机器上，先说明安装发生在哪台设备。需要给本机桌面助手安装时，必须具备那台电脑的文件和命令执行权限。没有权限时给出对应的本机安装命令。

## 2. 选择目标

用 Windows 或 macOS，Python 3.11 及以上，推荐 3.12。系统需有 curl。安装器优先复用兼容的运行环境。首次安装依赖时，有 uv 就用 uv，否则用 Python 自带的 pip。

| 当前助手 | 传给 --host 的值 | 接入方式 |
| --- | --- | --- |
| Codex | `codex` | 使用本机 Codex CLI 注册用户级 MCP |
| Antigravity | `antigravity` | 安装原生插件，重新加载 `rongda_agent` 后可从左上角全页入口或对话右侧栏打开 |
| Kimi Code | `kimi-code` | 注册用户级 MCP，有需要时再打开内置浏览器面板 |
| Kimi Work | `kimi-work` | 仅 Windows，需要 Node.js。首次接入建议使用独立核心，按下方 Kimi Work 步骤启用个人插件 |
| Cursor | `cursor` | 合并用户级 MCP 配置 |
| 其他支持标准 MCP 的应用 | `generic` | 返回 stdio 配置，或用 `--config` 指定明确的 JSON 文件 |
| 仅使用命令行 | `cli` | 不注册宿主，不要求 MCP 依赖 |

已明确目标时直接传宿主键，不要根据电脑上还有什么软件猜测目标。身份未知时先运行 `python -B -X utf8 install.py detect --json`。只有一个合适的候选可以选它。没有候选或有多个且无法判断时，向用户询问，不默认全选。不要因一次安装改动其他助手。仅在用户明确要求多宿主时用逗号分隔。

## 3. 安装和验证

将下方 HOST 换成上表对应的值。正常安装只用一条命令。安装完成已含 CLI doctor、真实 MCP 初始化、工具发现、本地帮助和卡片资源读取。不要另写探测脚本。

```sh
python -B -X utf8 install.py install --host HOST --json
```

Windows 也可用 `py -3 -B -X utf8 install.py install --host HOST --json` 或 `.\install.ps1 install --host HOST`。macOS 可用 `python3` 或 `sh install.sh install --host HOST`。当前版本的清单可通过 `install.py manifest --json` 获取。

| 回执 | 如何处理 |
| --- | --- |
| `verified` | 报告已接入的目标、核心版本、复用情况和工具数。只在实际宿主已加载并能直接调用 `rongda_help(topic="route")` 时报告会话可用，否则说明需重新加载对应连接。 |
| `manual` | 回读 `hosts` 中的 `next_step` 或配置片段。明确说明还需用户或宿主执行哪一步。 |
| `needs_selection` | 只询问目标助手。 |
| `blocked`、`partial`、`attention`、`error` | 说明哪些已完成、哪些未完成及原因。保留其他配置，勿盲目覆盖。 |

待办、选择或出错时退出码都是 2。即使退出码非零，也要读取标准输出的 JSON 并按 `status` 处理。安装与自检不需要荣大登录。不要请求账号、验证码、令牌，不调用云端业务工具。

### Windows 上的 Kimi Work

**升级已有插件**时，先用新版安装器执行 `python -B -X utf8 install.py detect --host kimi-work --json` 确认原目录。沿用原安装位置。用户已同意升级核心并替换旧插件源时，独立安装可执行 `python -B -X utf8 install.py install --host kimi-work --isolated --upgrade --replace --json`，自定义目录将 `--isolated` 改成原 `--target`。安装器保留被替换的插件源，回执中的 `backup` 指向备份。请接着完成下方第 2 至 4 步。

1. 从 GitHub 仓库或通用 ZIP 解压目录执行 `python -B -X utf8 install.py install --host kimi-work --isolated --json`。独立核心放在 `%LOCALAPPDATA%\Rongda\hosts\kimi-work`。安装器查找并验证原生 Node.js，按需将副本放入 `~/.kimi-work/bin/node.exe`，已有可用副本直接复用。不会修改用户或系统 PATH。已损坏的副本需明确指定 `--replace` 才会备份并替换。
2. 首次返回 **`manual` 和退出码 2** 是正常待办。读取 `hosts["kimi-work"].next_step`。若需登记，请让 Plugin Builder 校验并登记回执中的 `source`，Windows 优先使用其 `register_personal.py`，Git Bash 的 `register_personal.sh` 可能把可运行的 `.cmd` 误判为不可执行。由用户在「插件 → 个人」安装、更新或启用「荣大智慧云（体验版）」。
3. 启用后执行 `python -B -X utf8 install.py doctor --host kimi-work --isolated --json`。自定义位置沿用原 `--target`。单独指定此宿主并省略目录时，安装器优先匹配已启用插件对应的共享或独立核心。核对回执的 `root`、`source`、`market_source` 和 `managed_root`，分别对应核心、生成的插件源、个人市场来源和宿主管理的副本。
4. `probe` 检查核心，`launcher_probe` 在精简 PATH 下实测受管的 Node → Python → MCP 启动链和实时面板工具。两项通过后重载插件，必要时新开会话，调用 `rongda_help(topic="route")` 确认当前会话可用。

**出现 `attention` 时**，先看宿主回执。若 `last_host_failure` 为 `spawn node.exe ENOENT`，核对时间和 Node 副本。仅最近 15 分钟内且在副本创建或修改后、尚无后续成功记录的失败会影响本次判定。不要把清单中的 `node.exe` 改成绝对路径，宿主可能直接忽略该 MCP。若 `legacy_plugins` 列出旧版，请按插件 ID 在 Kimi Work 插件管理中停用或卸载。界面不可见时请让宿主按安装记录处理，不直接删除目录或改写 `installed.json`。排障时只分享错误类别和时间。

## 4. 复用、预演和升级

- 默认共享目录为 `~/.agents/skills/rongda-cli`。安装器只登记所选入口。各宿主分别启动 stdio 进程。再次安装同版会先验证，正常时不重装依赖。仅 CLI 选 `--cli-only`，之后在同一位置可补装 MCP。
- `plan --host HOST --json` 仅预演。指定目标目录用 `--target`。需要独立版本时选 `--isolated`。同版本文件缺失可用 `install --repair`。
- 旧版核心不自动升级，先说明受影响的共享入口。用户明确同意升级后加 `--upgrade`。与现有注册冲突时，不要擅自使用 `--replace`。默认不会降级。
- `doctor --host HOST --json` 检查安装和宿主配置，不登录。自检时 CLI 和 MCP 每步默认 30 秒，可用环境变量 `RONGDA_CHECK_TIMEOUT` 调大，0 表示不限时。
- Antigravity 安装前会备份旧的裸入口，仅迁移确认属于荣大的配置。插件包含原对话排队提醒，生效后新建的排队任务到位时可触发一次模型调用。需要撤回时可在解压目录运行 `python install.py --rollback-antigravity`。其他宿主保留原状。
