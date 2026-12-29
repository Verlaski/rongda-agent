"""Argparse surface for the native document services."""

from doc_contract import ACTIONS, TYPES, OPERATION_LOG_LIMIT


def receipt_flags(cmd):
    flags=cmd.add_mutually_exclusive_group()
    flags.add_argument("--brief",action="store_true",default=None,help="精简成功回执，多份默认开启")
    flags.add_argument("--full",action="store_false",dest="brief",default=None,help="保留完整成功回执")

RECORDS = ("activity", "notes", "shares", "recycle", "favorites")
FILE_QUERIES = ("stat", "locate", "activity", "notes", "shares")


def _org_or_address(value):
    return value if value.startswith("rongda://") else int(value)


def scope(cmd):
    cmd.add_argument("org", type=int, help="组织 ID")
    cmd.add_argument("project", type=int, help="项目 ID")


def paging(cmd, first):
    cmd.add_argument("--page", type=int, default=first, help=f"起始页 {first}")
    cmd.add_argument("--size", type=int, default=30, help="每页 1–100 条")


def register(commands):
    for op in ("search", "tree", "stat", "locate", "paper", *RECORDS, *ACTIONS):
        cmd = commands.add_parser(
            op,
            description="首次上传用 --submit 直接提交，否则仅预检。" if op == "upload" else "只生成预检，等待用户另行确认。"
            if op in ACTIONS
            else "只读查询。",
        )
        if op in FILE_QUERIES:
            cmd.add_argument("org", type=_org_or_address, metavar="ORG或地址",
                             help="完整 rongda:// 文件地址，或依次传组织、项目和目录行三个编号")
            cmd.add_argument("project", nargs="?", type=int, help="项目 ID")
            cmd.add_argument("entry", nargs="?", type=int, help="目录行 ID")
        else:
            scope(cmd)
        if op == "upload":
            cmd.add_argument("--submit",action="store_true",help="自动预检通过即上传")
            cmd.add_argument("--remark",default="",help=f"操作日志建议 8～12 字，最多 {OPERATION_LOG_LIMIT} 字，目录上传共用")
        if op == "search":
            cmd.add_argument("name", nargs="?", default="", help="文件名关键词")
            for flag, desc in [
                ("content", "正文关键词"),
                ("since", "开始日期 YYYY-MM-DD"),
                ("until", "截止日期 YYYY-MM-DD"),
                ("editor", "修改人姓名片段或编号"),
            ]:
                cmd.add_argument("--" + flag, default="", help=desc)
            cmd.add_argument("--kind", choices=TYPES, default="")
            cmd.add_argument("--count", action="store_true")
            cmd.add_argument("--brief-path", action="store_true", help="保留父目录编号，跳过查询完整路径")
            paging(cmd, 0)
        if op in ("tree", "search", "paper", "upload", "mkdir", "mkdirs"):
            cmd.add_argument(
                "--parent", type=int, default=0, help="目录行 ID，默认根目录"
            )
        if op == "tree":
            cmd.add_argument("--depth", type=int, default=1)
        if op == "paper":
            paging(cmd, 0)
        if op in RECORDS:
            paging(cmd, 1)
        if op == "recycle":
            cmd.add_argument("--keyword", default="")
        if op not in FILE_QUERIES and op not in (
            "tree",
            "search",
            "paper",
            "favorites",
            "recycle",
            "upload",
            "mkdir",
            "mkdirs",
        ):
            cmd.add_argument(
                "entry", type=int, help="还原时传回收记录 ID，其他操作传目录行 ID"
            )
        if op in ("copy", "move"):
            cmd.add_argument("dest_folder", type=int)
        if op in (
            "upload",
            "mkdir",
            "mkdirs",
            "rename",
            "note",
            "remove-note",
            "revert",
        ):
            cmd.add_argument(
                "value", help="本地绝对路径、新名称、备注文字、备注 ID 或历史版本 V1"
            )
    batch = commands.add_parser("upload-many",help="同项目多文件统一预检，通过后用 --submit 并行上传")
    scope(batch)
    receipt_flags(batch)
    batch.add_argument("--submit",action="store_true",help="整批检查通过即上传")
    batch.add_argument("--allow-partial",action="store_true",help="用户允许分批时跳过占用和同名冲突")
    batch.add_argument("manifest",help="JSON 数组或 @本机清单路径，每项 local_file 加 target_folder 或 file_address")
    cmd = commands.add_parser("readonly")
    cmd.add_argument("address")
    cmd.add_argument("--version", default="")
    cmd = commands.add_parser("decide-action")
    cmd.add_argument("request_id")
    cmd.add_argument("decision", choices=["confirm", "cancel"])
    cmd.add_argument("reply", help="本次预检后用户回复原文")
    for op in ("download-many", "lock-many", "unlock-many"):
        download = op == "download-many"
        help_text = "下载多份当前稿的首选。先查齐完整地址并去重，跨目录同项目一次下载，勿逐个调用。" if download else None
        cmd = commands.add_parser(op, description=help_text, **({"help": help_text} if download else {}))
        cmd.add_argument(
            "addresses", nargs="+", help="同一项目下带版本的完整 rongda:// 文件地址，每份文件只传一次"
        )
        if download:
            receipt_flags(cmd)
            cmd.add_argument("--background", action="store_true", help="转入后台并返回 job_id。需立即使用文件时省略。")
            cmd.add_argument("--dest", default="")
    cmd = commands.add_parser("jobs")
    cmd.add_argument(
        "action", choices=["list", "show", "pause", "resume", "retry", "cancel"]
    )
    cmd.add_argument("job_id", nargs="?", default="")
    cmd.add_argument("--page", type=int, default=1)


def run(a):
    import documents as docs, doc_actions as changes, doc_jobs as jobs
    from rdapi import check

    op = a.cmd
    if op == "jobs":
        return jobs.manage(a.action, a.job_id, a.page)
    if op == "download-many":
        return jobs.start(a.addresses, a.dest, a.background)
    if op in ("lock-many", "unlock-many"):
        return docs.locks(a.addresses, op == "lock-many")
    if op == "decide-action":
        return changes.decide(a.request_id, a.decision, a.reply, channel="cli")
    org, pid = a.org, a.project
    if op in FILE_QUERIES:
        url = None
        if isinstance(org, str):
            check(pid is None and a.entry is None, "传文件地址时无需再传其他编号")
            url, org = org, None
        else:
            check(pid and a.entry, "请传完整文件地址或组织、项目、目录行三个编号")
        if op in ("stat", "locate"):
            return docs.details(org, pid, a.entry, address=url)
        return docs.records(org, pid, op, a.entry, a.page, a.size, address=url)
    if op == "search":
        check(any((a.name.strip(),a.content.strip(),a.kind,a.since,a.until,a.editor.strip())),
              "至少指定一个检索条件。文件名放在项目编号后，正文用 --content，也可用 --kind、--editor、--since、--until。")
        return docs.search(
            org,
            pid,
            a.name,
            a.content,
            a.kind,
            a.parent,
            a.since,
            a.until,
            a.editor,
            a.page,
            a.size,
            a.count,
            include_path=not a.brief_path,
        )
    if op == "tree":
        return docs.tree(org, pid, a.parent, a.depth)
    if op == "paper":
        return docs.papers(org, pid, a.parent, a.page, a.size)
    if op in RECORDS:
        return docs.records(
            org,
            pid,
            op,
            getattr(a, "entry", 0),
            a.page,
            a.size,
            getattr(a, "keyword", ""),
        )
    if op == "upload-many":
        import json
        from pathlib import Path
        nonce=changes.reserve("cli")
        value=a.manifest
        if value.startswith("@"):
            value=Path(value[1:]).read_text(encoding="utf-8-sig")
        return changes.prepare(org,pid,op,value=json.loads(value),channel="cli",submit=a.submit,
                               reservation=nonce,allow_partial=getattr(a,"allow_partial",False))
    check(op in changes.ACTIONS, "未知命令")
    return changes.prepare(
        org,
        pid,
        op,
        getattr(a, "entry", 0),
        getattr(a, "dest_folder", getattr(a, "parent", 0)),
        getattr(a, "value", ""),
        channel="cli",submit=getattr(a,"submit",False),remark=getattr(a,"remark",""),
    )
