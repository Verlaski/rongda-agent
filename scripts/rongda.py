"""Windows and macOS Rongda CLI. All business calls return one UTF-8 JSON object."""
import argparse
import importlib.util
import json
import platform_store as store
from pathlib import Path
import sys
from doc_contract import workflow, OPERATION_LOG_LIMIT
import doc_cli

sys.dont_write_bytecode = True
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")


def doctor():
    packages = ["httpx","qrcode","PIL","docx","openpyxl","pypdf","qcloud_cos","crcmod"]
    if sys.platform=="win32":
        packages.extend(["win32cred","win32crypt","win32com","win32event"])
    elif sys.platform=="darwin":
        packages.append("keyring")
    missing = [m for m in packages if not importlib.util.find_spec(m)]
    supported=sys.platform in ("darwin","win32")
    curl = store.curl().is_file() if supported else False
    ok = supported and sys.version_info >= (3,11) and not missing and curl
    return dict(ready=ok,python=sys.version.split()[0],platform=sys.platform,
                missing=missing,system_curl=curl)


def number(value):
    n=int(value)
    if n<0:
        raise argparse.ArgumentTypeError("编号或页码不能为负数")
    return n


INTRO = """荣大智慧云 · rongda-cli 1.5.25
让 Agent 直接接入荣大智慧云，自动下载项目文档、为云端已有文件上传新版本。新版本替换当前版，保留历史记录。明确要求上传时自动检查，通过即提交，遇锁定或版本变化则停止。"""

GUIDE = """登录后可以直接这样说：

| 功能 | 示例 |
| --- | --- |
| 智能排队 | 等同事改完，你先在副本上改，拿到新稿再迁移，先不传。 |
| 蓝锁编辑 | 把云端这两份文档的标题修正后传回，保留历史版本。 |
| 查看所属组织 | 我有哪些组织？ |
| 查询项目和目录 | 列出某个组织的项目，打开指定项目的根目录。 |
| 项目搜索 | 查询整个项目中名称或正文包含关键词的文档。 |
| 批量上传 | 把这几份文件一起预检，通过后并行上传。 |
| 新增资料 | 首次上传整个文件夹，遇到同名冲突则停止。 |
| 文档动态 | 查询文件属性、操作日志、备注、提醒和回收站。 |
| 批量下载 | 先查齐这几份文档的地址，再按项目各用一次 download-many 下载，随后核对原件。 |
| 下载文件夹 | 下载整个文件夹及所有子目录，保留原目录结构。 |
| 下载文件 | 把这份底稿的最新版和 V2 下载到指定文件夹。 |
| 阅读与查版本 | 看最近三版是谁改的，读取 V2 的正文。 |
| 上传新版本 | 用本地修订稿更新这份云端文件，先给我核对。 |
| 文件锁 | 查谁在编辑，或帮我锁定文件、解除本人的手动锁。 |
| 账号管理 | 查看当前身份、切换账号或退出登录。 |"""


def welcome():
    print(INTRO, flush=True)
    try:
        import accounts
        api=accounts.current()
        if api is None:
            status="未登录。现在可以直接回复“登录荣大”，我会用默认浏览器打开本机扫码登录页。"
        else:
            try:
                user=accounts.profile(api)
                status="已登录 · "+user['name']+"（"+(user['account'] or user['crm_id'])+"）"
            finally:
                api.client.close()
    except ModuleNotFoundError:
        status="尚未检测到完整依赖，请先运行 doctor 检查。"
    except Exception as exc:
        if type(exc).__name__=='MigrationConflict':
            status=str(exc)
        elif str(exc).startswith('/sys/v350/userInfo 返回 -462 '):
            status="登录已失效。请回复“登录荣大”重新扫码。"
        else:
            status="暂时无法核验，请检查网络或系统凭据后再查当前身份。"
    print("\n**登录状态**　"+status+"\n\n"+GUIDE)



def parser():
    root=argparse.ArgumentParser(description=GUIDE,formatter_class=argparse.RawDescriptionHelpFormatter)
    cmds=root.add_subparsers(dest="cmd",required=True)
    if Path(__file__).with_name("updater.py").is_file():
        update=cmds.add_parser("update",help="从 GitHub 正式版更新当前安装")
        update.add_argument("--check",action="store_true",help="仅检查，不安装")
    cmds.add_parser("doctor").add_argument("--online",nargs=2,type=number,metavar=("ORG","PROJECT"),help="只读验证指定项目的查询接口")
    for name in ("login","orgs","logout","switch_account","help","start"):
        cmds.add_parser(name)
    cmds.add_parser("manual", help="离线帮助，传 index 查看主题").add_argument("topic",nargs="?",default="index")
    cmds.add_parser("status-many",help="同项目一次查询多份文件的版本和占用人").add_argument("addresses",nargs="+")
    edit=cmds.add_parser("edit",help="云端原稿蓝锁编辑，详见 manual edit",description=workflow(cli=True))
    verbs=edit.add_subparsers(dest="verb",required=True)
    wait=verbs.add_parser("wait",help="逐份排队，整组接手，详见 manual queue")
    wait.add_argument("files",nargs="+")
    wait.add_argument("--mode",choices=["notify","reserve","edit"],default="edit",help="只提醒、本人占位、Agent 编辑")
    wait.add_argument("--timeout",type=int,default=10800,help="等待秒数，0 无限")
    wait.add_argument("--hold-seconds",type=int,default=600,help="保留秒数，到期尝试释放未接手的锁")
    wait.add_argument("--draft-only",action="store_true",help="仅改稿，禁止会话上传")
    verbs.add_parser("draft",help="下载独立预改稿，仅编写 draft_path").add_argument("job_id")
    adjust=verbs.add_parser("adjust",help="调整等待中的模式或总时长")
    adjust.add_argument("job_id")
    adjust.add_argument("--mode",choices=["notify","reserve","edit"])
    adjust.add_argument("--timeout",type=int)
    adjust.add_argument("--hold-seconds",type=int)
    adjust.add_argument("--draft-only",action=argparse.BooleanOptionalAction,default=None)
    verbs.add_parser("jobs",help="查当前登录排队任务").add_argument("job_id",nargs="?",default="")
    verbs.add_parser("claim",help="接手 held 并停止计时").add_argument("job_id")
    verbs.add_parser("cancel",help="取消未接手的排队任务").add_argument("job_id")
    begin=verbs.add_parser("begin",help="锁定并下载同项目文件")
    begin.add_argument("files",nargs="+")
    commit=verbs.add_parser("commit",help="回传会话中指定文件或全部待提交稿件")
    for command in (begin,wait):
        command.add_argument("--all-or-nothing",action="store_true",help="整套取齐才开始")
    begin.add_argument("--queue-occupied",action="store_true",help="用户明确要求时为占用项排队")
    begin.add_argument("--timeout",type=int,default=10800,help="排队等待秒数，0 无限")
    begin.add_argument("--hold-seconds",type=int,default=600,help="排队取锁后接手保留秒数")
    for command in (begin,commit):
        doc_cli.receipt_flags(command)
    commit.add_argument("session_id")
    commit.add_argument("--remark",default="",help=f"统一说明建议 8～12 字，最多 {OPERATION_LOG_LIMIT} 字")
    commit.add_argument("--remarks",help="逐项说明 JSON 对象或 @文件，键为文件行 ID")
    abort=verbs.add_parser("abort",help="保留本地稿并尝试释放本人本次蓝锁")
    abort.add_argument("session_id")
    abort.add_argument("--external-only",action="store_true",help="已在外部处理整个会话，仅核实后结束本地记录，不解锁、不上传")
    for command in (commit,abort):
        command.add_argument("--file-ids",nargs="+",type=number,action="extend",
                             help="仅处理列出的文件行 id，其他文件继续持锁。省略则处理全部待办")
    status_cmd=verbs.add_parser("status",help="按编号或原组地址找回编辑会话")
    status_cmd.add_argument("session_id",nargs="?",default="")
    status_cmd.add_argument("--addresses",nargs="+",help="一组或多组完整会话地址，与编号二选一")
    who=cmds.add_parser("whoami")
    who.add_argument("--migrate-from",choices=["cli","mcp"],help="仅当旧登录冲突且用户明确选定来源后使用")
    who.add_argument("--refresh",action="store_true",help="跳过项目缓存并列出全部项目")
    who.add_argument("--projects",action="store_true",help="按组织列出全部可见项目")
    cmds.add_parser("projects").add_argument("org",type=number)
    tree=cmds.add_parser("download-folder",help="递归下载目录，保留子目录结构")
    tree.add_argument("org",type=number)
    tree.add_argument("project",type=number)
    tree.add_argument("folder",type=number,help="文件夹行 id，0 表示整个项目")
    tree.add_argument("--dest",default="",help="保存到本机绝对目录，默认系统下载目录下的荣大智慧云")
    ls=cmds.add_parser("list",description="列当前目录一层。指定文件夹筛选、前缀或统计后，跨页筛选再分页。")
    ls.add_argument("org",type=number)
    ls.add_argument("project",type=number)
    ls.add_argument("--parent",type=number,default=0)
    ls.add_argument("--detailed",action="store_true",help="显示完整路径和详细字段")
    ls.add_argument("--keyword",default="",help="名称包含此字串，忽略大小写。单独使用仅筛当前页")
    ls.add_argument("--folders-only",action="store_true",help="只列文件夹")
    ls.add_argument("--prefix",default="",help="名称以此字串开头，最多 256 字符，忽略大小写，不用通配符")
    ls.add_argument("--include-counts",action="store_true",help="返回全目录筛选前总项数、文件夹数、文件数和筛选后匹配数")
    for name in ("status","versions","download","read","lock","unlock","prepare"):
        t=cmds.add_parser(name)
        t.add_argument("address")
        if name=="versions":
            t.add_argument("--page",type=number,default=1)
            t.add_argument("--size",type=number,default=20)
            t.add_argument("--brief", action="store_true",help="只看总数与本页版本范围")
        if name=="read":
            t.add_argument("--version")
            t.add_argument("--keyword",default="",help="检索本版正文，返回上下文和命中位置")
        if name=="download":
            group=t.add_mutually_exclusive_group()
            group.add_argument("--version")
            group.add_argument("--recent",type=number,help="最近 N 版，含最新版本")
            group.add_argument("--versions",nargs="+",help="指定多个版本号")
            t.add_argument("--dest",default="")
        if name=="read":
            t.add_argument("--offset",type=number,default=0)
            t.add_argument("--limit",type=number,default=4000)
        if name=="prepare":
            t.add_argument("local_file")
            t.add_argument("--submit",action="store_true",help="检查通过即上传新版本")
            t.add_argument("--remark",default="",help=f"操作日志建议 8～12 字，最多 {OPERATION_LOG_LIMIT} 字，不加工具前缀")
    ls.add_argument("--page",type=number,default=0)
    ls.add_argument("--size",type=number,default=15)
    ls.add_argument("--brief", action="store_true",help="只看摘要，含本页锁定统计，配合 --include-counts 看全目录分类数")
    choice=cmds.add_parser("decide")
    choice.add_argument("request_id")
    choice.add_argument("decision",choices=["confirm","cancel"])
    choice.add_argument("reply")
    doc_cli.register(cmds)
    return root


def run(args):
    c=args.cmd
    if c=="status-many":
        import service
        return service.file_status_batch(args.addresses)
    if c=="manual":
        import guide
        return dict(topic=args.topic,help=guide.page(args.topic))
    import auth, service, review, accounts, outlines
    if c=="edit":
        import edits
        import edit_queue
        if args.verb=="wait":
            return edit_queue.start(args.files,args.mode,args.timeout,args.hold_seconds,args.draft_only,all_or_nothing=args.all_or_nothing)
        if args.verb=="draft":
            return edit_queue.preview(args.job_id)
        if args.verb=="adjust":
            return edit_queue.adjust(args.job_id,args.mode,args.timeout,args.draft_only,args.hold_seconds)
        if args.verb in ("jobs","claim","cancel"):
            return getattr(edit_queue,args.verb)(args.job_id)
        if args.verb=="begin":
            if args.timeout<0 or args.hold_seconds<=0:
                raise ValueError("等待时间须非负，接手保留时间须为正")
            return edits.begin(args.files,all_or_nothing=args.all_or_nothing,queue_occupied=args.queue_occupied,
                               queue_options=dict(timeout=args.timeout,hold_seconds=args.hold_seconds))
        if args.verb=="status":
            return edits.status(args.session_id,addresses=args.addresses)
        if args.verb=="abort":
            return edits.finish(args.session_id,abort=True,file_ids=args.file_ids,external_only=args.external_only)
        raw=args.remarks
        if raw and raw.startswith("@"):
            raw=Path(raw[1:]).read_text(encoding="utf-8-sig")
        return edits.finish(args.session_id,remark=args.remark,remarks=json.loads(raw) if raw else None,
                            file_ids=args.file_ids)
    if c=="update":
        import updater
        return updater.update(apply=not args.check)
    if c=="whoami":
        if args.migrate_from:
            auth.migrate(args.migrate_from)
        if args.projects or args.refresh:
            import catalog
            return catalog.overview(refresh=args.refresh)
        return accounts.whoami()
    if c=="logout":
        return accounts.logout()
    if c in ("login","switch_account"):
        if c=="switch_account":
            accounts.switch_account()
        else:
            import catalog
            state=catalog.overview()
            if state["logged_in"]:return state
        import scan
        return scan.launch()
    if c=="orgs":
        return service.list_organizations()
    if c=="projects":
        return service.list_projects(args.org)
    if c=="download-folder":
        from folder_download import download_folder
        return download_folder(args.org,args.project,args.folder,args.dest)
    if c=="list":
        result=service.list_documents(
            args.org,args.project,args.parent,args.page,args.size,args.keyword,args.detailed,
            folders_only=args.folders_only,prefix=args.prefix,include_counts=args.include_counts,
        )
        return outlines.summarize(result) if args.brief else result
    if c=="decide":
        return review.finish(args.request_id,args.reply,args.decision)
    if not hasattr(args,"address"):
        import doc_cli
        return doc_cli.run(args)
    addr=args.address
    if c=="readonly":
        return service.readonly_copy(addr,args.version)
    if c=="prepare":
        return review.prepare(addr,args.local_file,args.remark,submit=args.submit)
    if c=="versions":
        result=service.list_versions_address(addr,args.page,args.size)
        return outlines.summarize(result) if args.brief else result
    if c=="download":
        if args.version:
            return service.download_version(addr,args.version,args.dest)
        if args.recent is not None and args.recent<1:
            raise ValueError("最近版本数量须为正数")
        return service.download_address(addr,args.dest,args.recent or 0,args.versions)
    if c=="read":
        return service.read_address(addr,args.version,args.offset,args.limit,args.keyword)
    return {"status":service.file_status,"lock":service.lock_file,"unlock":service.unlock_file}[c](addr)


def main():
    if len(sys.argv)==1 or sys.argv[1] in ("help","start","guide","如何使用","怎么用","怎么使用","有哪些功能","帮助"):
        welcome()
        return 0
    if sys.argv[1]=="switch-account":sys.argv[1]="switch_account"
    args=parser().parse_args()
    try:
        if args.cmd=="doctor":
            data=doctor()
            if args.online and data["ready"]:
                import documents
                data["online"]=documents.diagnose(*args.online)
        else:
            data=run(args)
            brief=getattr(args,'brief',False)
            if brief is None:
                brief=len(data.get("items") or data.get("results") or [])>1
            if brief and args.cmd in ('edit','download-many','upload-many'):
                import outlines
                data=outlines.receipt(data)
        print(json.dumps(data,ensure_ascii=False,separators=(",",":")))
        return 1 if data.get("status")=="failed" or (args.cmd=="edit" and data.get("status") in ("blocked","attention")) else 0
    except Exception as exc:
        if isinstance(exc,ModuleNotFoundError):
            message="缺少模块 "+str(exc.name)+"，请运行 doctor 并按 SKILL.md 检查依赖"
        elif isinstance(exc,(ValueError,RuntimeError)):
            message=str(exc)[:300]
        else:
            message="本机执行或网络连接失败，请检查环境和登录状态"
        err={"error":type(exc).__name__,"message":message}
        if args.cmd in ("logout","switch_account"):
            err["notice"]="请用 whoami 核实登录状态，不要假定原会话已退出。"
        if args.cmd in ("lock","unlock","decide","decide-action"):
            err["notice"]="不得自动重试。先核对线上状态和历史版本。"
        print(json.dumps(err,ensure_ascii=False))
        return 1


if __name__=="__main__":
    raise SystemExit(main())
