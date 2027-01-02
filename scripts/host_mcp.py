"""Native MCP Apps transport. Resolve presentation per request, never per account."""
from contextlib import closing
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import sqlite3
from typing import Annotated
from uuid import uuid4

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field, StrictBool

import outlines
from platform_store import state_dir
from ui_protocol import Surface

URI = "ui://rongda/documents-v28.html"
PANE_URI = "ui://rongda/panel-v26.html"
MIME = "text/html;profile=mcp-app"
OPEN_PANEL = "open_rongda_panel"


def card_meta(uri):
    return {"ui": {"resourceUri": uri}, "openai/outputTemplate": uri,
            "openai/widgetAccessible": True}


UI = card_meta(URI)


@lru_cache(maxsize=2)
def html(*, pane=False):
    template = Path(__file__).with_name("panel.html").read_text(encoding="utf8")
    if pane:
        if template.count("<html ") != 1:
            raise ValueError("面板模板缺少唯一的 html 根节点。")
        template = template.replace("<html ", '<html data-rongda-pane="aux_pane" ', 1)
    return template


def register_views(app):
    for uri, name, render in ((URI, "荣大智慧云 · 项目文档", lambda: html()),
                              (PANE_URI, "荣大智慧云 · 项目面板", lambda: html(pane=True))):
        app.resource(uri, name=name, mime_type=MIME, meta={"ui": {"prefersBorder": uri == URI}})(render)
    app.tool(
        meta={"ui": {"visibility": ["app"]}},
        annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )(rongda_card_state)


def rongda_card_state(
    card_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$", description="本次内联卡片的随机编号。")],
    expanded: Annotated[StrictBool | None, Field(description="展开或收起。省略则只读取。")] = None,
) -> dict[str, bool]:
    """仅供内联卡片保存显示状态，不查询或修改荣大数据。"""
    # A fresh card never writes. Keep only opaque IDs of explicitly expanded
    # cards, across sandbox rebuilds, windows and stdio server restarts.
    path = state_dir() / "expanded-cards.sqlite3"
    if expanded is not True and not path.is_file():
        return {"expanded": False}
    if expanded is True:
        path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS expanded (id TEXT PRIMARY KEY) WITHOUT ROWID")
        if expanded is None:
            expanded = db.execute("SELECT 1 FROM expanded WHERE id=?", (card_id,)).fetchone() is not None
        elif expanded:
            db.execute("INSERT OR IGNORE INTO expanded VALUES (?)", (card_id,))
        else:
            db.execute("DELETE FROM expanded WHERE id=?", (card_id,))
    return {"expanded": expanded}


def model_visible(tool):
    """App callbacks stay callable without appearing in model instructions."""
    return (tool.meta or {}).get("ui", {}).get("visibility") != ["app"]


def present(result, brief, project=outlines.summarize):
    """The model receives the brief result. Native cards retain the original data."""
    if not brief:
        return result
    summary = project(result)
    if summary is result:
        return result
    text = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
    return CallToolResult(content=[TextContent(type="text", text=text)],
                          structuredContent=summary, _meta={"rongda_view": result})


def view_data(result):
    """Unwrap a completed call for a local presenter without replaying it."""
    if isinstance(result, CallToolResult):
        if result.isError:
            return None
        return (result.meta or {}).get("rongda_view") or result.structuredContent
    if isinstance(result, tuple):
        return result[1]
    return result if isinstance(result, dict) else None


class RongdaServer(FastMCP):
    def __init__(self, *args, adapters=(), argument_hints=None, strict_arguments=(), app_aliases=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.adapters = tuple(adapters)
        self.argument_hints = argument_hints or {}
        self.strict_arguments = frozenset(strict_arguments)
        self.app_aliases = frozenset(app_aliases)

    async def call_tool(self, name, arguments):
        # FastMCP otherwise discards unknown arguments, potentially broadening a query.
        if name in self.strict_arguments:
            allowed=self._tool_manager.get_tool(name).parameters["properties"]
            if set(arguments or {})-allowed.keys():
                hint = "部分处理请使用 file_ids。" if name in {"commit_edit", "abort_edit"} else ""
                raise ToolError("存在未识别参数，未执行。请核对工具签名。" + hint)
        for field, hint in self.argument_hints.get(name, {}).items():
            if field in (arguments or {}):
                raise ToolError(hint)
        result = await super().call_tool(name, arguments)
        tool = self._tool_manager.get_tool(name)
        if not tool or not (tool.meta or {}).get("ui", {}).get("resourceUri") or not self.surface().native:
            return result
        data = view_data(result)
        if not isinstance(data, dict) or data.get("placement") == "aux_pane" or data.get("view") == "browser":
            return result
        # An invocation, not a file, tool name or content hash, identifies the
        # original inline result. Only the UI receives this additional metadata.
        if isinstance(result, tuple):
            result = CallToolResult(content=result[0], structuredContent=result[1])
        if isinstance(result, CallToolResult):
            meta = {**(result.meta or {}), "rongda_card_id": uuid4().hex}
            return result.model_copy(update={"meta": meta})
        return result

    def _sidebar(self, groups):
        return next((a for a in self.adapters if a.supports_sidebar(groups)), None)

    def extensions(self):
        try:
            init = self.get_context().session.client_params
        except (LookupError, ValueError):
            return ()
        caps = init.capabilities.model_dump(by_alias=True, exclude_none=True) if init else {}
        return tuple(caps[k] for k in ("extensions", "experimental") if isinstance(caps.get(k), dict))

    def surface(self):
        groups = self.extensions()
        sidebar = self._sidebar(groups) is not None
        for group in groups:
            ui = group.get("io.modelcontextprotocol/ui")
            types = ui.get("mimeTypes") if isinstance(ui, dict) else None
            if isinstance(types, list) and MIME in types:
                return Surface(native=True, sidebar=sidebar)
        return Surface(native=sidebar, sidebar=sidebar)

    async def list_resources(self):
        resources = await super().list_resources()
        if self.surface().sidebar:
            return resources
        return [r for r in resources if str(r.uri) != PANE_URI]

    async def list_tools(self):
        tools = await super().list_tools()
        if not self.surface().native:
            tools = [t for t in tools if t.name not in self.app_aliases and model_visible(t)]
        sidebar = self._sidebar(self.extensions())
        for tool in tools:
            # Older card callbacks remain callable without advertising a second model route.
            if tool.name in self.app_aliases:
                meta = tool.meta or {}
                tool.meta = {**meta, "ui": {**meta.get("ui", {}), "visibility": ["app"]}}
            if sidebar and tool.name == OPEN_PANEL:
                tool.meta = {**card_meta(PANE_URI), **sidebar.entrypoint()}
                tool.meta["ui"]["visibility"] = ["model", "app"]
            # Compact the wire schema, leaving FastMCP's validation models untouched.
            for attr in ("inputSchema", "outputSchema"):
                schema = getattr(tool, attr, None)
                if not schema:
                    continue
                schema = deepcopy(schema)
                if schema.get("title") in (tool.name + "Arguments", tool.name + "DictOutput"):
                    schema.pop("title")
                for obj in [schema, *schema.get("$defs", {}).values()]:
                    for name, field in obj.get("properties", {}).items():
                        if field.get("title") == name.replace("_", " ").title():
                            field.pop("title")
                setattr(tool, attr, schema)
        return tools
