"""Dependency-free command choices for CLI discovery."""

OPERATION_LOG_LIMIT = 14
ROUTES = {
    "file_status": "status-many", "begin_edit": "edit begin",
    "edit_status": "edit status", "commit_edit": "edit commit",
    "download_selection": "download-many", "prepare_upload_batch": "upload-many",
}


def workflow(*, cli=False):
    """One intent policy, rendered with each host's command names."""
    busy=("用户明确要求排队时同一次加 --queue-occupied。" if cli else
          "用户明确要求排队时同一次传 queue_occupied=true。")
    subset="--file-ids" if cli else "file_ids"
    return (
        "多份先查齐带版本地址，按项目去重。只查状态用 {status_route}，下载一次 {download_selection}。"
        "明确编辑原件直接一次 {begin_edit}，已含查锁和取稿。只改就绪项。{busy}"
        "原会话用 {edit_status} 找回，回传只用 {commit_edit}。部分确认传 {subset}，其余继续持锁。"
        "独立本地稿用 {prepare_upload_batch}。明确要求回传才提交。"
        f"版本备注建议 8～12 字，最多 {OPERATION_LOG_LIMIT} 字。"
    ).format_map(dict(ROUTES if cli else {name:name for name in ROUTES},busy=busy,subset=subset,
                      status_route=ROUTES["file_status"] if cli else "file_status(addresses=[…])"))

TYPES = {"word": [0], "excel": [2], "ppt": [9], "pdf": [1], "txt": [3], "image": [4, 5]}
ACTIONS = (
    "mkdir",
    "mkdirs",
    "rename",
    "copy",
    "move",
    "trash",
    "restore",
    "upload",
    "revert",
    "favorite",
    "unfavorite",
    "watch",
    "unwatch",
    "note",
    "remove-note",
)


def scope_matches(row, org_id):
    """Project-scoped responses omit orgId in listings and return null on detail."""
    actual = row.get("orgId")
    return actual is None or str(actual) == str(org_id)
