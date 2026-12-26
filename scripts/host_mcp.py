"""Native MCP Apps transport. Resolve presentation per request, never per account."""
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent

import outlines
from ui_protocol import Surface

URI = "ui://rongda/documents-v20.html"
PANE_URI = "ui://rongda/panel-v20.html"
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
                              (PANE_URI, "荣大智慧云 · 侧栏", lambda: html(pane=True))):
        app.resource(uri, name=name, mime_type=MIME, meta={"ui": {"prefersBorder": uri == URI}})(render)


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
    def __init__(self, *args, adapters=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.adapters = tuple(adapters)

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
        sidebar = self._sidebar(self.extensions())
        for tool in tools:
            if sidebar and tool.name == OPEN_PANEL:
                tool.meta = {**card_meta(PANE_URI), **sidebar.entrypoint()}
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
