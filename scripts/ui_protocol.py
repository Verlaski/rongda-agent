"""Rongda view contract. No MCP, browser, host configuration, or network imports."""

from dataclasses import dataclass
from typing import Literal

StartView = Literal["organizations", "projects", "files", "versions", "login"]
Display = Literal["auto", "native", "browser", "system"]


def panel(kind, **data):
    """Convert a business result to the shared view without a second API call."""
    target = data.get("target")
    if target and (kind in ("proposal", "result") or "parent_id" not in data):
        data.update(parent_id=target["parentId"], file_id=target["id"])
    if kind == "lock" and data.get("source"):
        row = data["source"]
        data.update(parent_id=row["parentId"], file_id=row["id"], state=data["after"])
    return dict(view=kind, environment="生产环境", logged_in=True, **data)


def download_view(task):
    """One view for the whole job. Only display names and full local paths, never transfer URLs."""
    from urllib.parse import unquote, urlsplit

    def row(item):
        source = urlsplit(item.get("address", ""))
        relative = item.get("relative_path")
        name = (
            unquote(source.path.rsplit("/", 1)[-1]) or (relative or "").replace("\\", "/").rsplit("/", 1)[-1]
        )
        version = item.get("version") or source.query.partition("version=")[-1]
        return {
            "seq": item["seq"],
            "name": name,
            "version": version,
            "state": item.get("state", "complete"),
            "file": item.get("file"),
            "relative_path": relative,
            "bytes": item.get("bytes"),
            "error": item.get("error"),
        }

    counts = task["counts"]
    items = [row(r) for r in task["items"]]
    return panel(
        "downloads",
        job_id=task["job_id"],
        status=task["status"],
        counts=counts,
        duplicates=task.get("duplicates",0),
        total=sum(counts.values()),
        completed=counts.get("complete", 0),
        failed=counts.get("failed", 0),
        bytes=task.get("completed_bytes", sum(r["bytes"] or 0 for r in items if r["state"] == "complete")),
        directory=task["directory"],
        interrupted=bool(task.get("interrupted")),
        page=task.get("page", 1),
        next_page=task.get("next_page"),
        items=items,
        failures=[row(dict(r, state="failed")) for r in task.get("failures", [])],
        next_failure_page=task.get("next_failure_page"),
    )


@dataclass(frozen=True)
class PanelTarget:
    """A direct navigation request. Resolve only the requested view, never a write."""

    view: StartView
    org_id: int | None = None
    project_id: int | None = None
    parent_id: int = 0
    file_id: int | None = None

    def route(self, *, overview=False):
        if self.view in ("organizations", "login"):
            if self.org_id or self.project_id or self.parent_id or self.file_id:
                raise ValueError("组织列表或登录不需要项目和文件编号。")
            if self.view == "login":
                return "login", ()
            return ("list_all_projects" if overview else "list_organizations"), ()
        if not self.org_id:
            raise ValueError("请指定 org_id。")
        if self.view == "projects":
            if self.project_id or self.parent_id or self.file_id:
                raise ValueError("项目列表仅需 org_id。")
            return "list_projects", (self.org_id,)
        if not self.project_id:
            raise ValueError("请指定 project_id。")
        folder = (self.org_id, self.project_id, self.parent_id)
        if self.view == "files" and not self.file_id:
            return "list_documents", folder
        if self.view == "versions" and self.file_id:
            return "list_versions", (*folder, self.file_id)
        raise ValueError("版本历史须传文件行 file_id，浏览目录时不要传 file_id。")


@dataclass(frozen=True)
class Surface:
    """Features negotiated on one connection. Never set a process-wide current host."""

    native: bool = False
    sidebar: bool = False

    def use_native(self, display: Display):
        return display == "native" or (display == "auto" and self.native)

    def present(self, data):
        return dict(data, display="native", placement="aux_pane" if self.sidebar else "inline")
