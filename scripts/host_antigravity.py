"""Antigravity App extension for the standard panel. No Rongda service imports."""
import os

EXTENSION = "com.google.antigravity/ui"


def supports_sidebar(groups):
    for group in groups:
        ui = group.get(EXTENSION)
        entries = ui.get("entrypoints") if isinstance(ui, dict) else None
        if isinstance(entries, list) and "aux_pane" in entries:
            return True
    # The plugin-only environment is set by our installer. Some App versions
    # enumerate tools before sending their capability declaration.
    return os.environ.get("RONGDA_HOST") == "antigravity"


def entrypoint():
    return {EXTENSION: {"entrypoints": [{"type": "aux_pane", "title": "荣大智慧云"}]}}
