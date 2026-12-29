"""Dependency-free command choices for CLI discovery."""

OPERATION_LOG_LIMIT = 14
ROUTES = {
    "file_status_batch": "status-many", "begin_edit": "edit begin",
    "edit_status": "edit status", "commit_edit": "edit commit",
    "download_selection": "download-many", "prepare_upload_batch": "upload-many",
}


def workflow(*, cli=False):
    """One intent policy, rendered with each host's command names."""
    busy=("用户明确要求排队时同一次加 --queue-occupied。" if cli else
          "用户明确要求排队时同一次传 queue_occupied=true。")
    subset="--file-ids" if cli else "file_ids"
    return (
        "仅核对多份文件的版本和占用时用 {file_status_batch}。明确编辑云端原件时查齐带版本地址，"
        "同项目直接一次 {begin_edit}，已含锁、版本预检和取稿，勿先查状态、加锁或下载。"
        "先改已就绪的文件，跳过项不重复取稿。旧会话冲突只核对原会话，不排队。{busy}"
        "找回原会话用 {edit_status}，可传地址。会话副本只用 {commit_edit}，"
        "用户明确要求回传才提交。仅确认部分时用 {subset} 指定文件行编号，其余留在原会话继续改。另有本地稿用 {prepare_upload_batch}。"
        "只取多份当前稿按项目去重合批用 {download_selection}。"
        f"版本备注建议 8～12 字，最多 {OPERATION_LOG_LIMIT} 字。"
    ).format_map(dict(ROUTES if cli else {name:name for name in ROUTES},busy=busy,subset=subset))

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
