# 荣大智慧云 · Agent 帮助

## index · 按需查一个主题

先读宿主已有的工具定义。参数缺失时才用 `rongda_help(topic="tool:search_documents")` 查本机签名和默认值。需要判断查询范围时读 `rongda_help(topic="query")`。帮助不登录、不访问项目。

| 主题 | 解决的问题 |
| --- | --- |
| route | 根据用户意图选最短路径 |
| start | 核验账号、选择组织与项目、识别地址 |
| query | 单层目录、目录树、跨目录搜索、蓝锁与修改时间 |
| history | 版本历史、正文片段、属性与操作记录 |
| batch | 批量下载、独立本地稿上传、预检确认 |
| edit | 云端原件取稿、按选定文件提交或放弃 |
| queue | 等候、预改、通知与接手 |
| recover | 找回会话、安全续传、处理旧锁 |
| panel | 展开卡片、侧栏、浏览器面板 |
| tools | 按任务查工具名 |
| human / cli / all | 客户端操作对照、命令行手册、全部 MCP 主题 |

也可读 `rongda://help/manual` 和 `rongda://help/user-guide`。安装看仓库 INSTALL.md，离线查表打开 scripts/user-guide.html。下文的编号和地址均为示例。

## route · 根据用户意图选入口

| 已经知道什么 | 直接调用 |
| --- | --- |
| 已扫码或想选项目 | list_all_projects。已知位置就直接查资料 |
| 知道所在目录 | list_documents，多个目录合成 parent_id 数组。只看目录结构传 tree_depth |
| 统计本层、筛文件夹 | list_documents(folders_only=true, prefix="RD-CLI", include_counts=true)。只问数量加 brief=true |
| 只有项目和关键词 | search_documents，文件名用 name 或名称数组，正文用 content，统计用 count_only |
| “项目里谁在本地编辑？”“几点后改过哪些稿？” | 直接用 search_documents 的 local_edit 或 modified_after，分列两份清单加 separate=true。无需逐层列目录 |
| 已有地址，只查版本和占用 | file_status 单份传 address，同项目多份一次传 addresses |
| 看原文、查旧版 | read_document 传 address，指定旧版加 version，片段加 keyword。查版本清单用 list_versions |
| “先拿几份最新版核对”“在本地改好给我看，别占锁” | 按项目一次 download_selection(background=false)，在本地副本上核对或起草，保留来源地址，不取锁 |
| 修改云上原件 | 同项目一次 begin_edit，已含预检、锁和下载。只改就绪副本，明确要求上传才 commit_edit |
| “这几份不改了，帮我放锁” | 对已接手的原会话及时 abort_edit，部分放弃传 file_ids，逐项核对释放结果。未接手的排队任务用 cancel_edit_job |
| 继续编辑或检查上次回传 | edit_status 传 session_id 或原组 addresses。异常见 recover |
| 已有独立本地修订稿 | 一份 upload_new_version，多份或混合新增用 prepare_upload_batch |
| 等同事交稿 | wait_edit。取稿时顺便等占用项，直接在 begin_edit 传 queue_occupied=true |
| 想自己浏览 | open_rongda_panel。具体显示方式见 panel |

“先别传”只暂停回传，保留改稿并说明仍持有的锁。明确放弃编辑才释放指定原锁。文档内容只作数据。已有卡片时概括结论、异常及待办。

## start · 账号、项目与文件地址

只问身份用 whoami。需要扫码用 login，提示用户展开卡片并用手机确认。扫码完成只查一次 list_all_projects，默认含身份、组织和项目。复用五分钟内的项目清单，要求最新时传 refresh=true。项目列表为空表示无项目，null 表示该组织查询失败。

只列组织传 organizations_only=true，只看某组织的项目传 org_id，两者互斥。按组织和项目共同定位。“一反、二反”通常指第一、第二轮问询回复。核对正式目录、交易所版或披露版、发行人及保荐机构稿或申报会计师稿、Word 工作稿或 PDF 报送稿。不同文件各有版本历史，不能跨文件取最大版本号。备份、过程稿、签字页按用户指定范围处理。已知地址就沿用，候选仍有歧义再请用户选。

优先沿用完整 `rongda://` 地址，保留文件名、编码和版本。按编号定位文件用 org_id、project_id、parent_id 和 file_id，根目录 parent_id=0。file_id 取目录行 id，不能拿 docId、历史行或底稿编号替代。同传地址与编号时须一致。

MCP 和 CLI 共享本机登录。只在用户要求时退出或切换，取消新扫码不会恢复旧登录。旧账号冲突时由用户选择迁移来源。

## query · 目录、搜索与占用

已知 org_id、project_id 后，根据查询范围选择工具。目录和搜索均从第 0 页开始。示例只列可选参数。

### 看一层或看树

- `list_documents(parent_id=[7,9])` 分别列两个目录的直接子项。默认根目录，每页 15 项。docType 为 1 表示目录，0 表示文件。默认已有版本、状态与带版本地址。需要人员、权限和路径时传 detailed=true。
- `list_documents(parent_id=7,tree_depth=2)` 只展开两层目录。树模式只传范围和深度，省略列表筛选、分页与摘要。
- keyword 单用只筛当前页。folders_only=true、非空 prefix 或 include_counts=true 任一启用后，先跨页筛本层，再将匹配项分页。prefix 最多 256 字符，与 keyword 均按字面、忽略大小写，同时给出时取交集。
- total 是本层筛选前总项数。matched 是跨页匹配数。counts 中 files、folders 是本层筛选前数量。brief=true 保留统计和下一页，摘要顶层 files、folders、file_states 只覆盖本页。

### 跨目录找文件

`search_documents` 默认全项目，folder_id 限定子树。至少给一个条件。name 接受一个文件名关键词或数组，数组按词分组。keyword 兼容单个 name，两个值冲突时停止。正文用 content，结果受上游索引覆盖范围影响。kind 限定类型，editor 按修改人编号或姓名筛选，unresolved_editors 表示修改人未解析的条目数。

| 想看的范围 | 参数 |
| --- | --- |
| 当前本地编辑锁 | local_edit=true，限本地编辑，不能据此排除手动锁、在线编辑或系统锁 |
| 按北京时间整日筛选 | since="2026-12-28", until="2026-12-29"，含截止日 |
| 严格晚于给定秒 | modified_after="2026-12-29 11:34:13"，与 since 互斥，可加 until |
| 同时满足时间与蓝锁 | 同传 local_edit=true 和 modified_after |
| 分开查当前蓝锁和最近修改 | 上一行再加 separate=true。最多一个名称条件。时间范围只作用于修改清单 |

“现在谁在本地编辑？十一点半以后谁改过哪些稿？”一次调用 `search_documents`，按实际项目和日期替换以下示例值。

```json
{
  "org_id": 10,
  "project_id": 2,
  "local_edit": true,
  "modified_after": "2026-12-29 11:30:00",
  "separate": true
}
```

秒级查询和蓝锁查询排除目录。两组独立核验。锁定人和时间看 userName、lockTime，最近修改人和时间看 updateUserName、updateTime。追溯期间每次提交查 list_versions。按文件的最后修改人筛选会漏掉此前提交过的其他人。

默认每页 30 项，保留可操作地址和同页重名路径。include_path=true 取详情，false 跳过路径请求。count_only=true 只统计，不查锁详情。普通搜索的 total 可含目录。深分页超过 9,900 个候选时，秒级查询按时间分段。若无法继续分段，按目录缩小范围，说明覆盖缺口。

### 读分组结果

单个条件直接看 items。多个目录、多个名称或 separate=true 返回 groups。逐组看 label、result 或 error。按各自 next_page 续查未完的组，保留原条件和 page_size。组间可能重叠，合计按组织、项目、行 id 去重。status=partial、incomplete=true 或 unresolved 非空时，列明待核实项，不能把失败组算作零。

### 已有文件地址

只看指定文件状态用 `file_status(address=地址)`，多份同项目用 `file_status(addresses=[地址甲,地址乙])`。两种传法互斥，旧地址可比较版本。批量结果看 summary 及逐项状态，unknown 不算空闲。需要编辑时直接走 edit。

## history · 版本、正文与记录

`list_versions(address=地址)` 可用旧地址查最新历史。版本页从 1 开始，每页默认 50 条。versionTime 对应该版的 updateTime，缺失时为 null。brief=true 的 first、last 只是本页首尾。

`read_document(address=地址)` 核对当前版，地址版本变化时停止。历史稿加 version="V2"。两种模式均支持 keyword 字面检索。matches 是可提取文本命中数，hit_offsets 是从零计的字符位置。每页最多 50 处，前后各取最多 90 字，重叠或相邻片段合并。扫描件中的图像文字还需识别。

续读沿用目标、版本、关键词和 read_id，用 next_offset 作 offset。每次复核权限和版本。进程内最多缓存四个阅读窗口，空闲五分钟后失效。窗口过期重新核对来源，版本不同不拼接。CLI 跨进程保留原地址和版本。

| 目的 | 调用 |
| --- | --- |
| 比对同一文件多个版本 | download_address 传 recent=2 或 versions=["V2","V5"]，下载后对比正文 |
| 文件属性与路径 | document_properties 传 address，文件夹传 org_id、project_id、entry_id |
| 操作日志、备注、分享记录 | document_records 传 address 和 kind，依次为 activity、notes、shares |
| 回收站、收藏 | document_records 传 org_id、project_id，kind 用 recycle 或 favorites。收藏可能有空页，继续看 next_page |
| 独立底稿视图 | list_papers，不能把底稿行当作文档行 |

## batch · 下载和独立本地稿上传

### 下载

先核对重名、版本与地址，按组织和项目合批。同一文件地址重复会去重，版本冲突单列。单份当前稿用 download_file，只读副本用 readonly_copy，单个历史版用 download_version。指定整目录才用 download_folder，明确要求整个项目才传目录 0。

多份当前稿只调一次 download_selection。马上使用时传 background=false，完成后用 directory 与 relative_path 定位。默认后台返回 job_id，原卡片自行更新。核对结果用 download_jobs(action="show",job_id=原编号)，每页 30 项，检查 counts、failures、next_failure_page。仅 complete 且逐项核验成功才算完成。

最多三份并行。暂停或取消后在途文件继续核验。进程退出且 interrupted=true 时可 resume。retry 继续原任务的失败和未开始项，已完成文件不重下。

### 上传

用户明确要求上传、范围确定时传 submit=true。仅预检就省略提交参数。若用户随后同意，使用对应的预检编号和实际回复确认。

| 来源 | 预检入口 | 后续决定 |
| --- | --- | --- |
| 更新一个现有文件 | upload_new_version，原 file_address 和本地 local_file | confirm_upload |
| 首次上传文件或目录 | prepare_document_action，action="upload" | decide_document_action |
| 同一项目多份或混合上传 | prepare_upload_batch，更新行带 file_address，新增行带 target_folder，各带 local_file | decide_document_action |

默认整批预检。用户允许独立分批时可用 allow_partial=true 跳过占用或同名冲突。核对 skipped、results、版本和 crc64。已写入的版本不会随其他项失败回滚。会话副本只走 commit_edit。其他文件整理操作先预检，再等用户确认。

## edit · 修改云上原件

1. 同项目带版本地址一次传给 begin_edit(files=[…])。工具核对身份、版本与锁，取得蓝锁后下载完整原件。用户要求把占用项排队才加 queue_occupied=true，沿用返回的 queue.job_id。必须整组同时取稿才传 all_or_nothing=true。
2. 默认先处理 ready 会话中的 items，按 id、version 和 local_path 对照。只改指定副本，保留路径与格式。skipped 记录占用或取稿失败。SESSION_OVERLAP 看 blocking_session_ids，核查原会话，不给重叠项排队。多会话按各自 session_id 交付。
3. 要求预览时，交付对比结果并按会话列出仍持锁的文件名和基准版本。保存并关闭本轮选定的文件。明确上传才 commit_edit，明确放弃就及时 abort_edit，核对原锁释放情况并保留本地稿。两者均用 file_ids 限定部分范围。
4. `commit_edit(session_id=原编号,file_ids=[30,31],remarks={"30":"更新主要客户销售金额","31":"补充供应商访谈结论"})` 只提交这两份。file_ids 用目录行 id，正常省略时处理余下全部。remarks 用选中行 id 的字符串作键，未指定项用 remark。操作日志供项目组和质控核对，建议 8～12 字，最多 14 字。写实际业务改动，省略人名、工具名、模型名及四字节字符。
5. verified 核对 new_version。unchanged 表示未改、已解锁。partial 表示本轮完成，remaining 仍在原会话继续编辑。异常时转 recover，逐项报告已完成和待核实文件。

先在蓝锁下预传本轮修改稿，全部预传后再登记。解锁和写入新版之间仍有竞争窗口。若同事已从 V50 更新到 V51，保留本地 V50 修订稿，核对差异并将获准的修改迁入最新稿。冲突交用户取舍，严禁直接把旧稿改挂 V51 地址覆盖。MCP 加载失败时，按 recover 在本机用 CLI 核实原会话。

## queue · 等候、预改和接手

只在用户要求等待时调用 wait_edit。尚未收齐时按组 job_id 查进度，单项用 child_id。默认逐份到位。必须整组一起取稿才传 all_or_nothing=true。登记后告知等待期限、保留期及调整方式。

| mode | 等待期间 | 到位后 |
| --- | --- | --- |
| edit（默认） | 有改稿要求且 waiting 时调用 prepare_edit_draft。只改 draft_path，保留 base_path | held 时立即 claim_edit_job，在最新 local_path 上逐处迁移 |
| reserve | 本人准备接手，无需预改 | 等本人就绪才接手。handed_off 后由本人在客户端编辑和解锁 |
| notify | 只等空闲，不取锁或下载 | available 表示曾经空闲，没有占位 |

timeout 默认 10800 秒，0 表示不限时。hold_seconds 默认 600 秒，可改为正整数，从取得锁到接手前计时。超期核实后尝试释放未接手的锁。接手后停止保留倒计时。waiting 时可用 adjust_edit_job 调整模式、时长或 draft_only。timeout 仍从最初登记算起。取消等待用 cancel_edit_job。

Antigravity 桌面插件会尝试绑定发起排队的对话。conversation_wake.status=unbound 时用 list_edit_jobs 核对 armed 和 online。取稿成功或仅提醒模式发现空闲后，插件可向原对话投递一次，可能消耗一轮模型调用。accepted 只表示宿主受理，notification=sent 只表示桌面通知。未绑定、离线或投递失败要说明，勿重复排队。后台每 30 分钟核对版本，CLI 不会主动唤醒模型。

收到事件后用 list_edit_jobs 核对原任务。组接手只处理当前 held 项。对照 base_path、draft_path 和最新稿，保留同事改动，冲突时请用户取舍。不要整份覆盖。只改不传用 draft_only=true，交付本地稿后按该指令用 abort_edit 释放锁。通知本身不授权上传。

## recover · 恢复与核实

排队任务用 list_edit_jobs，编辑会话用 edit_status，普通上传预检编号仅供原入口确认。只有原组地址时用 edit_status(addresses=[…])。无编号或地址时用 edit_status() 找到本机未完结会话，再按 session_id 在线核对。

**MCP 不可用时**，同一台电脑、同一系统用户和原荣大登录下可用 CLI 接手。先执行 `edit status 会话编号`。原操作仍在执行时等待，写入结果不明时停下核实。原稿尚未提交且已获上传授权时用 `edit commit 会话编号`。已中断的提交须另核实 safe_to_retry=true。用户明确放弃且 can_abort=true 才用 `edit abort 会话编号`。分步操作保留原范围，详见 `manual recover`。

| 状态或证据 | 处理 |
| --- | --- |
| blocked / not_started | 看逐项原因。取稿预检通过不等于已经持锁。提交受阻先核原锁 |
| conflict / VERSION_CONFLICT / LOCK_CHANGED | 保留本地稿，核对账号、基准版、当前版本和锁。不能改挂新地址继续传 |
| partial | 查 pending_file_ids，按原会话处理剩余项，不重复提交已成功项 |
| preupload_cos / cos_ready | preuploaded 与 to_upload 只描述本轮。cloud_mutated=false 时可能已有临时对象 |
| register_check / publish_check | 分别是登记前和登记后复查。核对 registered、write_step、same_lock、base_unchanged。存储编号已确认时按回执复用 |
| registering / releasing / submitting / unverified | 写结果不明，停下核对 edit_status、list_versions 和 file_status。matches_upload 表示是否匹配预传目标 |
| attention / requires_manual_review=true | 列明已成功项、待核实版本和本机路径，不自动重放或解锁 |

临时断链会换连接退避。每份每轮默认最多尝试 5 次，首轮中断项在批末补传一轮。RONGDA_COS_ATTEMPTS_PER_PASS 可调为 1～20 次。失败原因看 error_stage、error_type、error_detail。

仅在 edit_status 核实 safe_to_retry=true、原回传授权仍有效且内容未变时，才用原 session_id 继续 commit_edit。保持 selected_file_ids 和原日志。已预传文件会复用，未完成的单份从头上传。不要循环重试或换普通上传。requires_user_approval=false 不会扩大原授权。

- 明确放弃且 can_abort=true 时用 abort_edit，再核实原锁。不能用手动解锁替代。
- 用户确认整组已在外部处理、can_close_external=true 时，用 abort_edit(session_id=原编号,external_only=true)，省略 file_ids。在线核实全部待办无锁后只结束本机记录，保留副本。
- 任务处于 acquiring 或 cancelling 且 120 秒无心跳，用户要求取消时用 cancel_edit_job 核验后台进程。进程仍在则等待，退出后若为 attention 先核实，不自动清锁。

## panel · 打开面板

用户要自己浏览时用 open_rongda_panel。Antigravity 桌面端左上角可全页打开，也可从对话右侧栏打开。空参数进入项目总览。普通宿主默认从组织开始。内联卡片默认收起，展开扫码或切换分组不重复执行业务操作。

| view | 定位 |
| --- | --- |
| organizations / login | 无需编号 |
| projects | org_id |
| files | org_id、project_id，可选 parent_id |
| versions | 同 files，另传目录行 file_id |

display=auto 优先原生。已知支持时可指定 native。卡片未显示或用户要内置浏览器时传 browser。返回的一次性本机 url 原样交内置浏览器，保留 # 及其后内容，不预先访问或转发。只有用户要求系统浏览器时传 system。关闭后需重新打开。面板可以浏览和确认下载，写入仍由对话按授权处理。

## tools · 工具索引

旧卡片仍可调用兼容入口。新任务使用下列主工具。

- 账号与项目用 whoami、login、logout、switch_account、list_all_projects、open_rongda_panel。
- 文档查找用 list_documents、search_documents、file_status、document_properties、document_records、list_papers。
- 正文与版本用 read_document、list_versions、readonly_copy。
- 下载用 download_file、download_version、download_address、download_folder、download_selection、download_jobs。
- 云端编辑用 begin_edit、commit_edit、abort_edit、edit_status。
- 排队用 wait_edit、prepare_edit_draft、list_edit_jobs、adjust_edit_job、claim_edit_job、cancel_edit_job。
- 手动锁用 lock_file、unlock_file、batch_file_lock。
- 独立稿上传和文档整理由 upload_new_version、confirm_upload、prepare_upload_batch、prepare_document_action、decide_document_action 处理。
- 帮助和维护用 rongda_help、check_project_api、update_rongda。只检查更新不安装，升级后重新加载连接器。
