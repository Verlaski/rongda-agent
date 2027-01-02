"""Antigravity App extension for the standard panel. No Rongda service imports."""

import os

EXTENSION = "com.google.antigravity/ui"
PANEL_ENTRIES = ("aux_pane", "global")


def supports_sidebar(groups):
    for group in groups:
        ui = group.get(EXTENSION)
        entries = ui.get("entrypoints") if isinstance(ui, dict) else None
        if isinstance(entries, list) and any(kind in entries for kind in PANEL_ENTRIES):
            return True
    # The plugin-only environment is set by our installer. Some App versions
    # enumerate tools before sending their capability declaration.
    return os.environ.get("RONGDA_HOST") == "antigravity"


def entrypoint():
    # Antigravity chooses the surface. Both launch the same panel with {}.
    return {EXTENSION: {"entrypoints": [
        {"type": kind, "title": "荣大智慧云"} for kind in PANEL_ENTRIES
    ]}}


def queue_options(app):
    """Never infer the origin from window focus, project, process or the last active chat."""
    if os.environ.get("RONGDA_HOST") != "antigravity" or os.environ.get("RONGDA_QUEUE_WAKE") != "1":
        return {}
    from queue_wake import conversation

    try:
        meta = app.get_context().request_context.meta
        data = meta.model_dump(by_alias=True, exclude_none=True) if meta else {}
    except (LookupError, ValueError, AttributeError):
        data = {}
    ns = data.get("com.google.antigravity")
    ids = {
        conversation(value)
        for value in (
            data.get("conversationId"),
            data.get("conversation_id"),
            data.get("com.google.antigravity/conversationId"),
            ns.get("conversationId") if isinstance(ns, dict) else None,
        )
        if value
    }
    return {"wake_origin": ids.pop() if len(ids) == 1 else ""}
