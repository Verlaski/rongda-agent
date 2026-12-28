# Rongda Agent 更新说明

## v1.5.21 · 编辑回传支持批末补传

- 编辑预传时，不超过 10 MiB 的修订稿改用单次 PUT，大文件继续分片。每次重试都会新建连接并申请临时授权。
- 临时断链时退避重试，首轮仍失败的文件留到批末补传一轮。每轮每份默认最多尝试 5 次，可用 RONGDA_COS_ATTEMPTS_PER_PASS 调整为 1～20 次。成功的文件不重传。
- 预传失败回执包含具体请求阶段和脱敏原因。仅在原授权、原会话、原稿及锁状态仍有效时可以继续。文件登记、解锁或版本写入结果不明确时停止，交人工核实。

## v1.5.20 · 批量查状态和找回编辑会话

- 同一项目的多份文稿用 `file_status_batch` 或 `status-many` 一次核对当前版本和锁定人。支持卡片的助手可在一张卡片中查看结果，状态未知会单列。
- 修改原件时直接批量取稿。预检按组查询，正式取锁和提交前仍逐份复核。文件被占用时可直接看到占用人（如服务端提供），未加锁的文件也会标明。
- 用 `edit_status(addresses=[…])` 或 `edit status --addresses 地址1 地址2` 核对原会话。已核实的整组副本不会重新下载。普通上传会拦截编辑会话目录内的文件。
- 多文件操作默认精简成功回执，异常逐项保留。需要全部字段时传 `brief=false` 或 `--full`。
- 新上传的操作日志限 14 字，建议 8～12 字。超长时请精简后重试。历史日志保持原文。

## v1.5.19 · 多文件回传支持断线恢复

### 持锁回传大文件

多份修订稿会逐份预传到临时存储。遇到临时断链，助手会分别等待 1 秒和 2 秒，各换一次连接重试。全部修订稿预传完成后，才开始登记文件、解锁和提交新版。普通批量上传和批量下载的并发设置保持原样。

### 断线后从原会话继续

保留原稿和编辑锁，告诉助手「查一下刚才的编辑会话，确认可以续传再继续」。卡片会显示已预传份数和可否续传。已预传的文件会跳过，中断的那一份从头上传。

助手通过 `edit_status` 核对账号、版本、编辑锁和本地副本。仅在 `stage=preupload_cos` 且 `safe_to_retry=true` 时使用原会话编号继续。已进入文件登记、解锁或正式提交阶段的任务，需先逐项核对，禁止重复提交。旧版本中断的会话不能直接套用新规则。

### Antigravity 排队到位提醒

更新并重新加载 Antigravity 插件后，新建的排队任务在取得编辑锁或检测到空闲时，可向发起任务的原对话提醒一次，可能消耗一次模型调用。桌面通知与原对话提醒分别记录状态。仅提醒模式不会自动锁定文件，助手仍按原授权处理。

### 下载安装

- [通用安装包](https://github.com/Verlaski/rongda-agent/releases/download/v1.5.19/rongda-agent-1.5.19.zip) 适用于 Codex、Antigravity 等助手，包含 MCP 和 CLI。
- [CLI 轻量包](https://github.com/Verlaski/rongda-agent/releases/download/v1.5.19/rongda-cli-lite-1.5.19.zip) 适用于只使用命令行的场景。

升级前先处理未完成的编辑与排队任务。升级后重新加载荣大连接器。需要排队到位提醒的 Antigravity 用户请一并更新插件。

[安装指南](https://github.com/Verlaski/rongda-agent/blob/v1.5.19/INSTALL.md) · [操作指南](https://github.com/Verlaski/rongda-agent/blob/v1.5.19/docs/USER_GUIDE.md) · [完整变更](https://github.com/Verlaski/rongda-agent/compare/v1.5.18...v1.5.19)

## v1.5.18 · 多份文件，一张下载卡

### 查齐文件再一起下载

需要下载多份当前稿时，助手会优先查齐文件、核对重名项和版本，再按项目合批。同一项目中分散在不同文件夹里的文档可以一起下载，每批最多同时传输 3 份。

### 一张卡片看整批进度

支持 MCP Apps 的助手每次批量下载只显示一张下载卡。收起时能看到已核验的份数，展开后可以查看文件名、版本、大小、保存位置和失败原因。超过 30 份可在原卡片翻页，也可以只看失败项。

![批量下载示例，5 份文件中 3 份已核验，另 2 份正在下载](./docs/images/batch-download.png)

*图为 v1.5.18 的离线演示，使用模拟文件。*

后台下载时，原卡片会自动更新。关闭卡片后下载继续。需要核对进度时，可以让助手查询原任务，无需重新下载。目录浏览和搜索仍会显示各自的查询结果。

### 选择下载方式

- 选取多份当前稿时，MCP 优先使用 `download_selection`，命令行使用 `download-many`。
- 需要马上核查本地文件时，MCP 传 `background=false` 等待整批完成。后台任务可用 `download_jobs` 查询。
- 同一份文件的多个历史版本仍用版本下载。整个文件夹仍可按原层级下载。

### 下载与升级

- [通用安装包](https://github.com/Verlaski/rongda-agent/releases/download/v1.5.18/rongda-agent-1.5.18.zip)　适合使用 MCP、交互卡片或多款助手的用户。
- [CLI 轻量包](https://github.com/Verlaski/rongda-agent/releases/download/v1.5.18/rongda-cli-lite-1.5.18.zip)　适合只用命令行的用户。

首次使用时，可把下面这句话发给本机助手。

```text
帮我安装这个工具 https://github.com/Verlaski/rongda-agent
```

已安装完整版时，可以直接说「把荣大 Agent 更新到最新正式版」。升级前先处理正在进行的编辑和排队任务，升级后重新加载荣大连接器。

[安装指南](https://github.com/Verlaski/rongda-agent/blob/v1.5.18/INSTALL.md) · [用户指南](https://github.com/Verlaski/rongda-agent/blob/v1.5.18/docs/USER_GUIDE.md) · [完整变更](https://github.com/Verlaski/rongda-agent/compare/v1.5.17...v1.5.18)

## v1.5.17 · 卡片独立收起，文件地址直接查询

### 在对话中只展开你要看的内容

新出现的荣大卡片默认收起，只显示一行摘要。需要查看目录、版本历史或上传结果时，点击「展开」。每张卡片单独记住你的选择，连续查询同一个文件也不会互相影响。展开已有结果无需重新执行文件操作。

下图中，第一张卡片保持展开，第二张由用户收起，第三张刚刚生成。三张卡片使用相同的查询条件，截图取自本版界面的模拟数据测试。

![三张查询卡片分别保持展开、手动收起和默认收起](./docs/images/card-states.png)

Antigravity 常驻侧栏和独立浏览器面板保持展开。对话内扫码登录时，请先展开登录卡片，再用荣大智慧云 App 扫码。升级前生成的旧卡片如果缺少独立编号，重新加载后可能回到默认收起状态。

### 刷新时能看出请求进度

按钮按下时会变色并轻微下沉。刷新项目、目录、排队进度或登录二维码时，按钮会显示「刷新中…」，完成前不会重复发起同一请求。启用系统的减少动态效果选项后，仍保留颜色和文字反馈。

### 直接用文件地址查版本、读正文和下载

从荣大复制完整的 `rongda://` 文件地址发给助手，就能查询版本历史、锁定状态、文件位置和操作日志，也能读取正文、查看备注或下载原件。

- **核对最新进展**　手里的链接指向旧版本，也能查询当前状态和版本历史。
- **读取指定版本**　读取或下载当前稿时会核对链接中的版本。如果文件已更新，可以明确指定要看哪一版，避免把两版材料混在一起。
- **跨目录搜索**　按文件名和正文搜索的参数已分开说明。误用目录筛选参数时，助手会收到对应提示。

已有的数字编号调用方式继续可用。单文件只读工具可直接传 `address`。命令行的 `stat`、`locate`、`activity`、`notes` 和 `shares` 也支持文件地址。上传、加锁和批量编辑沿用原有流程。

### 下载与升级

- [通用安装包](https://github.com/Verlaski/rongda-agent/releases/download/v1.5.17/rongda-agent-1.5.17.zip)　包含 MCP、交互卡片、命令行和可选的助手组件。
- [CLI 轻量包](https://github.com/Verlaski/rongda-agent/releases/download/v1.5.17/rongda-cli-lite-1.5.17.zip)　适合只用命令行的用户。

首次使用时，可把「帮我安装这个工具 https://github.com/Verlaski/rongda-agent 」发给本机助手。已安装完整版时，可以直接说「把荣大 Agent 更新到最新正式版」。升级前请先处理正在进行的编辑和排队任务，升级后重新加载荣大连接器。

[安装指南](https://github.com/Verlaski/rongda-agent/blob/v1.5.17/INSTALL.md) · [用户指南](https://github.com/Verlaski/rongda-agent/blob/v1.5.17/docs/USER_GUIDE.md) · [完整变更](https://github.com/Verlaski/rongda-agent/compare/v1.5.16...v1.5.17)
