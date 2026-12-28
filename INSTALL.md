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
| Antigravity | `antigravity` | 安装带图标的原生插件和侧栏，服务名 rongda_agent |
| Kimi Code | `kimi-code` | 注册用户级 MCP，有需要时再打开内置浏览器面板 |
| Kimi Work | `kimi-work` | 仅 Windows，需要 Node.js。生成个人插件源，在客户端完成登记与启用 |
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

未完成或需要选择时退出码为 2，标准输出仍有 JSON。安装与自检不需要荣大登录。不要请求账号、验证码、令牌，不调用云端业务工具。用户以后可以自己说「登录荣大」。

## 4. 复用、预演和升级

- 默认共享目录为 `~/.agents/skills/rongda-cli`。安装器只登记所选入口。各宿主分别启动 stdio 进程。再次安装同版会先验证，正常时不重装依赖。仅 CLI 选 `--cli-only`，之后在同一位置可补装 MCP。
- `plan --host HOST --json` 仅预演。指定目标目录用 `--target`。需要独立版本时选 `--isolated`。同版本文件缺失可用 `install --repair`。
- 旧版核心不自动升级，先说明受影响的共享入口。用户明确同意升级后加 `--upgrade`。与现有注册冲突时，不要擅自使用 `--replace`。默认不会降级。
- `doctor --host HOST --json` 检查安装和宿主配置，不登录。自检时 CLI 和 MCP 每步默认 30 秒，可用环境变量 `RONGDA_CHECK_TIMEOUT` 调大，0 表示不限时。
- Antigravity 安装前会备份旧的裸入口，仅迁移确认属于荣大的配置。插件包含原对话排队提醒，生效后新建的排队任务到位时可触发一次模型调用。需要撤回时可在解压目录运行 `python install.py --rollback-antigravity`。其他宿主保留原状。
