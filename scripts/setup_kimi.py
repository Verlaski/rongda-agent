"""Prepare the Windows Kimi Work plugin for local, user-approved installation.

Kimi's Plugin Builder owns registration. Its personal catalog and the managed
package store are read-only here. A prepared source is not an active plugin.
"""
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile


PLUGIN = "rongda-agent-preview"
FILES = (
    "kimi.plugin.json", "locales/en-US.json", "skills/rongda-work/SKILL.md",
    "scripts/start.cjs", "scripts/adapter.py", "scripts/launch.py",
    "scripts/legacy_panel.py", "scripts/preview.py",
    "automations/rongda-read/automation.json", "automations/rongda-read/assets/query.py",
    "widgets/rongda-browser/widget.json", "widgets/rongda-browser/workspace/index.html",
)


def _share():
    roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
    return Path(os.environ.get("KIMI_SHARE_DIR") or roaming / "kimi-desktop/daimon-share")


def detect():
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    return sys.platform == "win32" and (
        (_share() / "daimon").is_dir() or
        (local / "Programs/kimi-desktop/Kimi.exe").is_file()
    )


def _source(root):
    return root / "integrations/kimi-work" / PLUGIN


def _core_ready(root):
    return all((root / f).is_file() for f in (".venv/Scripts/python.exe", "scripts/server.py"))


def _version(root):
    updater = root / "scripts/updater.py"
    if updater.is_file():
        match = re.search(r"""^VERSION\s*=\s*["'](\d+\.\d+\.\d+)["']""", updater.read_text("utf8"), re.M)
        if match:
            return match[1]
    raise ValueError("无法确定荣大核心版本，请先安装完整 MCP 核心。")


def _render(root, source):
    return _templates(root, {f: (source / f).read_bytes() for f in FILES}, _version(root))


def needs_replace(root, templates, version):
    # Compare to the requested version before touching the shared runtime.
    folder = _source(root)
    return folder.exists() and not _same(folder, _templates(
        root, {name: templates[name].encode("utf8") for name in FILES}, version))


def _templates(root, payload, version):
    manifest = json.loads(payload["kimi.plugin.json"])
    if manifest.get("name") != PLUGIN:
        raise ValueError("Kimi Work 插件标识不符。")
    manifest["version"] = version
    payload["kimi.plugin.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()

    # Node starts MCP, whereas the widget automation can invoke Python directly.
    # Pin all launch paths in the local copy, never in the distribution template.
    if root != (Path.home() / ".agents/skills/rongda-cli").resolve():
        for name in ("scripts/start.cjs", "scripts/launch.py", "automations/rongda-read/assets/query.py"):
            text = payload[name].decode("utf8").replace("\r\n", "\n")
            if name.endswith(".cjs"):
                old = "process.env.RONGDA_AGENT_HOME || path.join(home, '.agents', 'skills', 'rongda-cli')"
                new = json.dumps(str(root), ensure_ascii=False)
            else:
                old = ('Path(os.environ.get("RONGDA_AGENT_HOME") or\n'
                       '                Path.home() / ".agents" / "skills" / "rongda-cli").expanduser()')
                new = f"Path({str(root)!r})"
            if text.count(old) != 1:
                raise ValueError(f"Kimi Work 启动器已变化，无法指定核心位置。请核对 {name}")
            payload[name] = text.replace(old, new).encode()
    return payload


def _same(folder, payload):
    return all((folder / f).is_file() and (folder / f).read_bytes() == data
               for f, data in payload.items())


def inspect(root: Path):
    root = root.expanduser().resolve()
    folder = _source(root)
    daimon = _share() / "daimon"
    store = daimon / "runtime/kimi-code/home/plugins"
    if sys.platform != "win32":
        return {"status": "unavailable", "reason": "当前 Kimi Work 插件仅支持 Windows。"}
    if not folder.exists():
        return {"status": "absent"}
    if not _core_ready(root):
        return {"status": "unavailable", "reason": "请先安装或修复荣大 MCP 核心。"}
    result = {"status": "manual", "source": str(folder), "installed": False}
    try:
        manifest = json.loads((folder / "kimi.plugin.json").read_bytes())
        if (manifest.get("name") != PLUGIN or manifest.get("version") != _version(root)
                or not all((folder / f).is_file() for f in FILES)):
            return dict(result, status="conflict", reason="本地插件源不完整或版本不同。")
        installed = store / "installed.json"
        entries = json.loads(installed.read_bytes())["plugins"] if installed.is_file() else []
        entry = next((p for p in entries if p.get("id") == PLUGIN), None)
        managed = store / "managed" / PLUGIN
        if (entry and Path(entry.get("root") or "") == managed and
                _same(managed, {f: (folder / f).read_bytes() for f in FILES})):
            result["installed"] = True
            if entry.get("enabled") is not True:
                result["next_step"] = "在 Kimi Work 的插件页启用「荣大智慧云（体验版）」。"
            elif shutil.which("node.exe"):
                result["status"] = "current"
        else:
            market = daimon / "plugin-market/personal" / f"{PLUGIN}.json"
            record = json.loads(market.read_bytes()) if market.is_file() else {}
            pending = (Path(record.get("sourcePath") or "") == folder and
                       record.get("pluginVersion") == manifest["version"])
            action = "更新" if entry else "＋ 安装"
            result["next_step"] = ("" if pending else
                f"请 Kimi Work 的 Plugin Builder 校验并将本地目录「{folder}」登记到个人插件。") + (
                f"在「插件 → 个人」选择「荣大智慧云（体验版）」并点「{action}」。")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return dict(result, status="conflict", reason="无法核对本地插件源或客户端安装记录。")
    if not shutil.which("node.exe"):
        result["next_step"] = "请安装 Node.js，确保 PATH 可找到 node.exe。" + result.get("next_step", "")
    if not detect():
        result["next_step"] = "未检测到 Kimi Work，请先安装或打开客户端。" + result.get("next_step", "")
    return result


def register(root: Path, source: Path, replace=False):
    """Keep a durable source even when the release archive and its staging area go away."""
    if sys.platform != "win32":
        raise ValueError("当前 Kimi Work 插件仅支持 Windows。")
    root = root.expanduser().resolve()
    if not _core_ready(root):
        raise ValueError("Kimi Work 需要完整的荣大 MCP 核心。")
    folder = _source(root)
    payload = _render(root, source)
    backup = None
    if not _same(folder, payload):
        if folder.exists() and (not replace or not folder.is_dir() or folder.is_symlink()):
            raise ValueError("本地 Kimi Work 插件源与此包不同，请先核对再明确指定 --replace。")
        folder.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
            stage = Path(tmp) / PLUGIN
            for name, data in payload.items():
                file = stage / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(data)
            if folder.exists():
                backup = Path(tempfile.mkdtemp(dir=folder.parent, prefix="previous-")) / PLUGIN
                folder.rename(backup)
            try:
                stage.rename(folder)
            except OSError:
                if backup:
                    backup.rename(folder)
                raise
    result = inspect(root)
    if result["status"] == "current":
        result["status"] = "unchanged"
    elif result["status"] == "conflict":
        result.update(status="manual", next_step="请在 Kimi Work 中检查个人插件来源、版本和启用状态。")
    if backup:
        result["backup"] = str(backup)
    return result
