"""Shared document services for CLI and MCP."""

from contextlib import closing, contextmanager
from functools import partial
import hashlib
from pathlib import Path
import platform_store as store
import secrets
import tempfile
import auth, catalog, locator, read_session
import text_reader
from text_reader import extract as extract  # Compatibility for local version tools.
from rdapi import API, pick, summary, check, permission, version as label
from control import address, context, states, resolve, live, lock, parse_address
from ui_protocol import panel

DIRECTORY_PREFIX_LIMIT = 256


def list_organizations(*, panel=panel):
    """检查当前登录并列出组织。"""
    a = API()
    try:
        return panel(
            "orgs",
            items=[
                pick(o, "id", "orgName", "orgNameNote")
                for o in a.post("/global/org/v420/getOrgInfosByCrmId")
            ],
        )
    finally:
        a.client.close()


def list_projects(org_id, *, panel=panel):
    """列出指定组织的全部项目。跨组织查询请用 list_all_projects。"""
    epoch = auth.generation()
    items = catalog.projects(org_id, epoch)
    result = panel("projects", org_id=org_id, items=items)
    catalog.check(epoch)
    return result


def _directory_slice(api, epoch, parent, page, size, keyword, folders_only, prefix, include_counts):
    """Keep the original one-page lookup cheap. Advanced filters paginate after matching."""
    needle = keyword.casefold()
    if not (folders_only or prefix or include_counts):
        items, total = api.listing(parent, page, size)
        shown = [r for r in items if needle in r["docName"].casefold()]
        more = (page + 1) * size < int(total) if total is not None else len(items) == size
        return shown, items, more, dict(total=total)

    start, stop = page * size, (page + 1) * size
    folded = prefix.casefold()
    total = folders = files = matched = 0
    shown = []
    label_rows = []
    for batch in locator.directory_pages(api, parent):
        catalog.check(epoch)
        if not label_rows:
            label_rows = batch[:1]
        total += len(batch)
        for row in batch:
            folder = row["docType"] == 1
            folders += folder
            files += row["docType"] == 0
            if folders_only and not folder:
                continue
            name = row["docName"].casefold()
            if not name.startswith(folded) or needle not in name:
                continue
            if start <= matched < stop:
                shown.append(row)
            matched += 1
    meta = dict(total=total, matched=matched, folders_only=folders_only,
                prefix=prefix, include_counts=include_counts)
    if include_counts:
        meta["counts"] = dict(total=total, folders=folders, files=files, matched=matched)
    return shown, shown or label_rows, matched > stop, meta


def list_documents(
    org_id, project_id, parent_id=0, page=0, page_size=15, keyword="", detailed=False, *,
    folders_only=False, prefix="", include_counts=False, panel=panel, compact_addresses=False
):
    """普通查询先分页再筛关键词。启用文件夹、前缀或统计选项时先筛整个当前目录再分页。"""
    check(page >= 0 and 1 <= page_size <= 300, "分页参数错误")
    check(len(prefix) <= DIRECTORY_PREFIX_LIMIT, f"名称前缀最多 {DIRECTORY_PREFIX_LIMIT} 字符")
    epoch = auth.generation()
    a = API(org_id, project_id)
    try:
        shown, label_rows, more, meta = _directory_slice(
            a, epoch, parent_id, page, page_size, keyword, folders_only, prefix, include_counts
        )
        ids = [r["id"] for r in shown if r["docType"] == 0]
        st = states(a, ids) if ids else {}
        data = []
        for r in shown:
            row = (
                summary(r)
                if detailed
                else pick(r, "id", "docName", "docType", "docVersionNumber", "docSize", "updateTime")
            )
            if r["docType"] == 0:
                row.update(st[r["id"]] if detailed else pick(st[r["id"]], "state"))
                row["address"] = address(a, r, compact=compact_addresses or not detailed)
            data.append(row)
        ctx = (
            context(a, parent_id)
            if detailed
            else dict(
                org_id=org_id, project_id=project_id, folders=[], **catalog.labels(a, epoch, label_rows)
            )
        )
        result = panel(
            "files",
            **ctx,
            parent_id=parent_id,
            **meta,
            page=page,
            page_size=page_size,
            detailed=detailed,
            keyword=keyword,
            next_page=page + 1 if more else None,
            items=data,
        )
        catalog.check(epoch)
        return result
    finally:
        a.client.close()


_download_target = partial(locator.read_file, for_download=True)


@contextmanager
def _opened(target, *, lookup=locator.read_file, strict=False):
    """One authenticated lookup and one client per read-only operation."""
    org, project, parent, fid, name, expected = target
    epoch = auth.generation()
    a = API(org, project)
    try:
        row = lookup(a, parent, fid)
        check(name is None or row["docName"] == name, "文件已改名，请刷新目录")
        if strict:
            check(label(row) == expected, "地址版本已变更，当前为 " + label(row) + "，请刷新目录")
        catalog.check(epoch)
        yield a, row, epoch
        catalog.check(epoch)
    finally:
        a.client.close()


def _history_page(a, row, page, size):
    return a.post(
        "/doc/project/v355/getDocVersionList",
        pick(row, "docId", "docName", "parentId"),
        sourceName="项目文档",
        paperFlag=False,
        pageNo=page,
        pageSize=size,
    )


def _versions(target, page, page_size, panel):
    check(page >= 1 and 1 <= page_size <= 100, "分页参数错误")
    with _opened(target) as (a, r, _):
        data = _history_page(a, r, page, page_size)
        # Match the project client's per-version date, never the current file timestamp.
        items = [dict(summary(x), versionTime=x.get("updateTime") or None) for x in data["list"]]
        return panel(
            "versions",
            **context(a, r["parentId"], project_name=r.get("projectName")),
            parent_id=r["parentId"],
            file_id=r["id"],
            source=summary(r),
            address=address(a, r),
            state=live(a, r),
            page=page,
            page_size=page_size,
            total=data["total"],
            pages=data["pages"],
            items=items,
        )


def list_versions(org_id=None, project_id=None, parent_id=None, file_id=None, page=1, page_size=50, *, address=None, panel=panel):
    """查询文件版本历史，页码从 1 开始。file_id 使用列表 id。"""
    target = locator.file_target(org_id, project_id, parent_id, file_id, address)
    return _versions(target, page, page_size, panel)


def list_versions_address(file_address, page=1, page_size=50, *, panel=panel):
    """CLI 可直接传入地址，仅定位一次，允许查询旧地址的最新历史。"""
    return list_versions(address=file_address, page=page, page_size=page_size, panel=panel)


def file_status(file_address, *, panel=panel):
    """按 rongda:// 地址查询实时锁类型、占用者和当前版本。"""
    with _opened(parse_address(file_address)) as (a, r, _):
        source = summary(r)
        source.pop("lockState", None)
        return panel(
            "status",
            **context(a, r["parentId"], project_name=r.get("projectName")),
            source=source,
            address=address(a, r),
            parent_id=r["parentId"],
            file_id=r["id"],
            state=live(a, r),
        )


def download_file(org_id=None, project_id=None, parent_id=None, file_id=None, destination="", expected_version="", *, address=None):
    """直接下载，无需询问。默认保存到下载目录下的荣大智慧云。指定目录不覆盖已有文件。"""
    target = locator.file_target(org_id, project_id, parent_id, file_id, address)
    if address is not None and expected_version:
        check(expected_version == target[5], "expected_version 与 address 的版本不一致")
    with _opened(target, lookup=_download_target, strict=address is not None) as (a, r, _):
        check(not expected_version or expected_version == label(r), "版本已变化，请刷新")
        return save_current(a, r, destination)


def save_current(a, r, destination, *, panel=panel):
    org_id, project_id = int(a.h["orgId"]), int(a.h["projectId"])
    parent_id, file_id = r["parentId"], r["id"]
    if not destination:
        root = store.downloads()
        if (root / r["docName"]).exists():
            root = root / (
                f"{org_id}-{project_id}-{file_id}-V{r['docVersionNumber']}-" + secrets.token_hex(3)
            )
        destination = str(root)
    return panel(
        "download",
        org_id=org_id,
        project_id=project_id,
        parent_id=parent_id,
        file_id=file_id,
        address=address(a, r),
        downloaded_version=label(r),
        observed_head=label(r),
        **a.download(r, destination),
    )


def download_address(file_address, destination="", recent=0, versions=None):
    """默认下载地址指定的当前版本。多版下载按实时历史记录取回，另建目录，文件名带版本号。"""
    if recent or versions is not None:
        from control import download_history

        return download_history(file_address, destination, recent, versions)
    return download_file(address=file_address, destination=destination)


def lock_file(file_address, *, panel=panel):
    """按用户明确指令手动锁定，不打开 Office。"""
    return panel("lock", **lock(*resolve(file_address), True))


def unlock_file(file_address, *, panel=panel):
    """仅解开本人设置的手动锁，不中断编辑占用。"""
    return panel("lock", **lock(*resolve(file_address), False))


def _version_name(version):
    number = int(str(version).upper().removeprefix("V"))
    check(number > 0, "版本号应为正整数")
    return f"V{number}"


def _history(a, row, wanted):
    page = 1
    while True:
        data = _history_page(a, row, page, 100)
        for item in data["list"]:
            if label(item) == wanted:
                check(item.get("docRfs") and item["docId"] == row["docId"], "历史记录与文档不匹配")
                return item
        check(page < int(data["pages"]), "版本不存在")
        check(data["list"], "历史分页不完整")
        page += 1


def download_version(file_address, version, destination="", *, panel=panel):
    """按文件地址及历史版本号（如 V1）下载指定版本。文件名带版本号，无需用户确认。"""
    wanted = _version_name(version)
    with _opened(parse_address(file_address), lookup=_download_target) as (a, r, _):
        h = _history(a, r, wanted)
        if not destination:
            destination = str(store.downloads() / "历史版本" / secrets.token_hex(4))
        out = a.download(r, destination, h)
        return panel(
            "download",
            org_id=int(a.h["orgId"]),
            project_id=int(a.h["projectId"]),
            file_id=r["id"],
            parent_id=r["parentId"],
            address=address(a, r),
            downloaded_version=wanted,
            observed_head=label(r),
            **out,
        )


def _credential(data):
    # Environment logins can change without a generation rotation.
    token = str(data.get("token") or "")
    return str(data.get("crmId") or 0), hashlib.sha256(token.encode()).digest()


def _binding(a, epoch, target, row, history, wanted, keyword):
    source = history or row
    owner = epoch, _credential(a.h), str(a.h["userId"])
    revision = (
        row["docId"],
        row["docName"],
        label(source),
        source.get("docSize"),
        source.get("docRfs" if history else "rfsId"),
    )
    return read_session.Binding(owner, target[:4] + (wanted, keyword), revision)


def _read(target, wanted, offset, limit, read_id, keyword, *, cli=False):
    check(offset >= 0 and 1 <= limit <= 50000, "offset 应从 0 开始，limit 应在 1 到 50000 之间")
    if keyword:
        import excerpts

        excerpts.validate(keyword, offset, limit)
    org, project, parent, fid = target[:4]
    with _opened(target, lookup=locator.read_revision, strict=target[5] is not None and not wanted) as (a, row, epoch):
        history = _history(a, row, wanted) if wanted else None
        binding = _binding(a, epoch, target, row, history, wanted, keyword)
        key, window = ("", None) if cli else read_session.cache.find(binding, read_id, offset, limit)
        # A complete read of the same revision can also answer a new keyword.
        full = read_session.cache.full_text(binding) if keyword and not cli else None
        if full is not None:
            page = excerpts.find((full,), keyword, offset, limit)
            window = read_session.Window(0, "", False)
        elif keyword or not window or not window.covers(offset, limit):
            # Only the original file is staged. Close all handles and remove it
            # before checking the current head again and publishing any text.
            with tempfile.TemporaryDirectory(prefix="rongda_read_") as tmp:
                meta = a.download(row, tmp, history) if history else a.download(row, tmp)
                path = Path(meta["file"])
                if keyword:
                    with closing(text_reader.blocks(path)) as blocks:
                        page = excerpts.find(blocks, keyword, offset, limit)
                    # Bind subsequent excerpts to this version without caching full text.
                    window = read_session.Window(0, "", False)
                else:
                    count = limit if cli else min(read_session.WINDOW_CHARS, max(65536, 20 * limit))
                    window = text_reader.window(path, offset, count)
            row = locator.read_revision(a, parent, fid)
            history = _history(a, row, wanted) if wanted else None
            check(
                binding == _binding(a, epoch, target, row, history, wanted, keyword),
                "读取期间文件或版本已变化，请重新读取",
            )
        # Never authorize a cache hit from old metadata or a previous permission decision.
        permission(a, row, "history_file_download" if wanted else "file_download")
        check(_credential(auth.load()) == binding.owner[1], "登录状态已变化，请重新读取")
        catalog.check(epoch)
        if not keyword:
            text, following = window.page(offset, limit)
            page = dict(text=text, next_offset=following)
        following = page["next_offset"]
        result = panel(
            "read",
            org_id=org,
            project_id=project,
            parent_id=parent,
            file_id=fid,
            address=address(a, row),
            downloaded_version=label(history or row),
            observed_head=label(row),
            source=summary(history or row),
            limit=limit,
            historical_version=wanted,
            **page,
        )
        if cli:
            if following is not None:
                reuse = (
                    "沿用原地址"
                    + (" 和 --keyword" if keyword else "")
                    + (f" 和 --version {wanted}" if wanted else "")
                )
                result["continuation"] = reuse + f"，传入 --offset {following}"
            return result
        if offset and not key and not wanted:
            result["notice"] = "未关联之前的阅读记录。这是当前版本的独立片段，请核对版本后再拼接。"
        result["read_id"] = read_session.cache.save(binding, key, window)
        if following is not None:
            result["continuation"] = "沿用相同读取参数及 read_id，将 offset 设为 next_offset"
        return result


def read_document(org_id=None, project_id=None, parent_id=None, file_id=None, offset=0, limit=8000, read_id="", keyword="", *, address=None, version=None):
    """显式版本号读取历史，省略时严格核对当前版。续读沿用原版本和 read_id。"""
    target = locator.file_target(org_id, project_id, parent_id, file_id, address)
    return _read(target, "" if version is None else _version_name(version), offset, limit, read_id, keyword)


def read_version(file_address, version, offset=0, limit=8000, read_id="", keyword=""):
    """按版本号查看历史正文，续读携带 read_id 和 next_offset。"""
    return _read(parse_address(file_address), _version_name(version), offset, limit, read_id, keyword)


def read_address(file_address, version="", offset=0, limit=8000, keyword=""):
    """单次 CLI 进程用原地址或指定历史版固定版本，不依赖进程内状态。"""
    wanted = _version_name(version) if version else ""
    return _read(parse_address(file_address), wanted, offset, limit, "", keyword, cli=True)


def read_text(meta, offset, limit, *, panel=panel):
    """Compatibility helper for a caller-managed local download."""
    check(offset >= 0 and 1 <= limit <= 50000, "分页参数错误")
    text, following = text_reader.window(Path(meta["file"]), offset, limit).page(offset, limit)
    fields = ("org_id", "project_id", "parent_id", "file_id", "address", "source")
    return panel(
        "read",
        **{k: meta[k] for k in fields},
        downloaded_version=meta.get("downloaded_version"),
        observed_head=meta.get("observed_head"),
        text=text,
        next_offset=following,
    )


def readonly_copy(file_address, historical_version=""):
    """有下载权限时生成本地原格式只读副本，不启动 Office，不占用编辑锁。"""
    dest = store.downloads() / "只读副本" / secrets.token_hex(8)
    result = (
        download_version(file_address, historical_version, str(dest))
        if historical_version
        else download_address(file_address, str(dest))
    )
    Path(result["file"]).chmod(0o400)
    return dict(result, read_only=True)


def file_status_batch(addresses, *, panel=panel):
    """实时核对同项目文件。源地址中的版本仅用于比对。"""
    from collections import Counter
    from concurrent.futures import ThreadPoolExecutor
    import documents
    from upload_core import PhaseLookups, FileIdentity

    check(isinstance(addresses,list) and addresses, "请传入同项目文件地址列表")
    requested = {}
    for url in addresses:
        requested.setdefault(parse_address(url),url)
    org, pid = next(iter(requested))[:2]
    check(all(t[:2]==(org,pid) for t in requested),"不同项目请分批查状态")
    targets = {}
    for _,_,parent,fid,_,_ in requested:
        targets.setdefault(parent,set()).add(fid)
    with documents.project(org,pid) as api, ThreadPoolExecutor(4) as pool:
        lookup = PhaseLookups(api,targets)
        ids = list(dict.fromkeys(t[3] for t in requested))
        locks = {}
        for offset in range(0,len(ids),100):
            documents.verify(api)
            locks.update(states(api,ids[offset:offset+100]))

        def inspect(target):
            _,_,parent,fid,name,expected = target
            item = dict(id=fid,parent=parent,name=name,address=requested[target])
            try:
                row = lookup.file(parent,fid)
                identity = FileIdentity(pid,parent,fid,row.get("docId"),name,expected,org=org)
                check(identity.same_file(row) and row.get("docName")==name,
                      "文件已改名、移动或不属于该项目，请重新定位")
                current = label(row)
                item.update(version=current,version_changed=expected!=current)
                st = lookup.once(("lock",fid),lambda:live(api,row,locks.get(fid)))
                state = st["state"]
                item.update(state=state,status="available" if state=="未锁定" else
                            "unknown" if state=="状态未知" else "occupied",
                            **pick(st,"userName","lockTime","lockType","auditStatus"))
            except Exception as exc:
                item.update(status="unknown",state="状态未知",
                            message=str(exc)[:150] if isinstance(exc,ValueError) else type(exc).__name__)
            return item

        items = list(pool.map(inspect,requested))
        documents.verify(api)
    counts = Counter(row["status"] for row in items)
    return panel("status_batch",org_id=org,project_id=pid,items=items,
                 status="partial" if counts["unknown"] else "complete",
                 summary=dict(total=len(items),available=counts["available"],occupied=counts["occupied"],
                              unknown=counts["unknown"],duplicates=len(addresses)-len(items)))
