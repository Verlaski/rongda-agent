"""Scoped, live lookup helpers. No persistent file rows or permission snapshots."""

from rdapi import check, rows, version

PROJECT_LIST = "/info/project/getProjectIdAndNameList"
FILE_GET = "/doc/project/get"
EMPTY = " 返回 -504 查询结果为空"


def directory_pages(api, parent):
    """Read direct children once. Never report a partial or shifting directory as complete."""
    page, seen, expected = 0, set(), None
    while True:
        try:
            batch, total = api.listing(parent, page, 300)
        except ValueError as exc:
            if str(exc).strip() != "/doc/project/query" + EMPTY:
                raise
            batch, total = [], None
        if total is not None:
            check(expected is None or expected == int(total), "目录在读取期间发生变化，请刷新")
            expected = int(total)
        for item in batch:
            key = int(item["id"])
            check(key > 0 and key not in seen, "分页出现重复项，请刷新目录")
            seen.add(key)
        yield batch
        if expected is not None:
            check(len(seen) <= expected, "目录条目数发生变化")
            if len(seen) == expected:
                return
            check(batch, "目录分页不完整")
        elif len(batch) < 300:
            return
        page += 1


def project_pages(post, *, verify=None):
    """The project catalogue and clients that verify writes use the same pager."""
    page, size = 0, 300
    found, total = {}, None
    while True:
        if verify:
            verify()
        try:
            data = post(PROJECT_LIST, pageNo=page, pageSize=size)
        except ValueError as exc:
            if str(exc).strip() != PROJECT_LIST + EMPTY:
                raise
            data = []
        if verify:
            verify()
        meta = data if isinstance(data, dict) else {}
        reported = meta.get("totalElements", meta.get("total"))
        if reported is not None:
            check(total in (None, int(reported)), "项目总数变化，请刷新")
            total = int(reported)
        batch = [] if total == 0 and meta.get("list", []) is None else rows(data)
        previous = len(found)
        for item in batch:
            found[str(item["id"])] = item
        check(not batch or len(found) > previous, "项目分页未完整返回")
        if total is not None:
            check(len(found) <= total, "项目分页总数不一致")
            if len(found) == total:
                break
        elif not meta.get("hasNext") and (len(batch) < size or meta.get("hasNext") is False):
            break
        check(len(found) > previous, "项目分页未完整返回")
        page += 1
    return list(found.values())


def _check_scope(api, row, parent, fid):
    check(isinstance(row, dict), "无法识别文件信息")
    for field, expected in (
        ("orgId", api.h["orgId"]),
        ("projectId", api.h["projectId"]),
        ("parentId", parent),
        ("id", fid),
        ("docType", 0),
    ):
        if row.get(field) is not None:
            check(str(row[field]) == str(expected), "文件或所在组织、项目、目录不匹配")
    check(row.get("delFlag") in (None, False, 0, "0"), "文件已删除")


def _identified(row):
    return (
        row.get("docId")
        and isinstance(row.get("docName"), str)
        and row["docName"]
        and row.get("docVersionNumber") not in (None, "")
        and all(row.get(k) is not None for k in ("projectId", "parentId", "id", "docType"))
    )


def _check_download(row):
    # Unspecified buttons require a directory lookup and rdapi's live permission
    # call. An explicit denial must never be retried through a different source.
    check(row.get("hasDownBtn") in (None, "", True, 1, "1"), "无下载权限")


def read_revision(api, parent, fid):
    """Reads need the storage reference and size omitted by the detail endpoint."""
    check(parent >= 0 and fid > 0, "目录或文件编号无效")
    row = api.file(parent, fid)
    _check_scope(api, row, parent, fid)
    check(_identified(row), "目录行缺少文件归属、名称或版本")
    _check_download(row)
    return row


def read_file(api, parent, fid, *, for_download=False):
    """Read by directory-row ID. Mutations always keep their separate live checks."""
    check(parent >= 0 and fid > 0, "目录或文件编号无效")
    row = api.post(FILE_GET, {"id": fid}) or {}
    _check_scope(api, row, parent, fid)
    if for_download:
        _check_download(row)
    if _identified(row) and (
        not for_download
        or (
            row.get("hasDownBtn") in (True, 1, "1")
            and row.get("rfsId")
            and row.get("docSize") not in (None, "")
        )
    ):
        return row
    # Some deployments omit button states or storage metadata on /get.
    # Never substitute an incomplete response for a live directory lookup.
    full = api.file(parent, fid)
    _check_scope(api, full, parent, fid)
    check(_identified(full), "目录行缺少文件归属、名称或版本")
    for key in ("docId", "docName", "docVersionNumber"):
        if row.get(key) not in (None, ""):
            check(str(row[key]) == str(full[key]), "文件实体、名称或版本已变化，请刷新")
    if for_download:
        _check_download(full)
    return full


def file_url(file_address=None, address=None):
    """Accept either spelling, including the compact and escaped forms of one address."""
    from control import parse_address

    if file_address is not None and address is not None and file_address != address:
        check(parse_address(file_address) == parse_address(address), "address 与 file_address 不一致")
    url = address if address is not None else file_address
    check(url, "请提供完整的 rongda:// 文件地址 address（也支持 file_address）")
    return url


def file_target(org, project, parent, fid, url=None, *, entry=False):
    """Normalize IDs or a file address before any network access. Zero is a real root."""
    from control import parse_address

    fields = ("org_id", "project_id", "parent_id", "entry_id" if entry else "file_id")
    ids = org, project, parent, fid
    if url is not None:
        target = parse_address(url)
        check(min(target[0], target[1], target[3]) > 0, "地址内组织、项目和文件编号必须为正")
        for name, supplied, decoded in zip(fields, ids, target):
            check(supplied is None or supplied == decoded, f"{name} 与 address 不一致，请核对文件地址")
        return target
    missing = [k for k, value in zip(fields, ids) if value is None and not (entry and k == "parent_id")]
    check(not missing, "请传 address 或补全 " + "、".join(missing) + "。使用目录行 id，不能用 docId")
    check(min(org, project, fid) > 0 and (entry or parent >= 0), "请传有效的组织、项目和目录行编号")
    return (*ids, None, None)


def batch_targets(addresses):
    """Decode exactly once so compact and escaped names identify the same target."""
    from control import parse_address

    parsed = [parse_address(url) for url in addresses]
    check(parsed and len({r[:2] for r in parsed}) == 1, "请传入同一组织、同一项目的文件地址")
    check(
        all(min(org, pid, fid) > 0 for org, pid, _, fid, _, _ in parsed), "组织、项目和文件编号必须为正"
    )
    check(len({r[3] for r in parsed}) == len(parsed), "不能重复指定同一文件")
    return parsed


def matches_target(api, row, target):
    org, pid, parent, fid, name, label = target
    _check_scope(api, row, parent, fid)
    check(_identified(row), "目录行缺少文件归属、名称或版本")
    return (
        (org, pid) == (int(api.h["orgId"]), int(api.h["projectId"]))
        and int(row["parentId"]) == parent
        and int(row["id"]) == fid
        and row["docName"] == name
        and version(row) == label
    )
