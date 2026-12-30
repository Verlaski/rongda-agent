"""Prepare the Windows Kimi Work plugin for local, user-approved installation.

Kimi's Plugin Builder owns registration. Its personal catalog and the managed
package store are read-only here. A prepared source is not an active plugin.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

if __package__:
    from . import setup_probe
else:
    import setup_probe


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


def daemon_node():
    return Path.home() / ".kimi-work/bin/node.exe"


def _env():
    # Check one known Kimi-visible directory without inheriting shell-only tools.
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join((str(daemon_node().parent), os.defpath))
    for name in ("PYTHONPATH", "PYTHONHOME", "NODE_OPTIONS", "NODE_PATH",
                 "RONGDA_HOST", "RONGDA_TOKEN", "RONGDA_AGENT_HOME"):
        env.pop(name, None)
    return env


def _runnable(path):
    try:
        probe = subprocess.run([str(path), "--version"], env=_env(), stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               timeout=setup_probe.check_timeout())
        return probe.returncode == 0 and bool(re.fullmatch(rb"v\d+\.\d+\.\d+[-+.\w]*", probe.stdout.strip()))
    except (OSError, subprocess.SubprocessError):
        return False
    except setup_probe.ProbeError as exc:
        raise ValueError(str(exc)) from exc


def runtime_node_ok():
    target = daemon_node()
    return target.is_file() and _runnable(target)


def node_binary():
    """Prefer a native Node installation. A shell wrapper is not a Node binary."""
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    paths = [Path(os.environ[k]) / "nodejs/node.exe"
             for k in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)") if os.environ.get(k)]
    paths.extend((Path(os.environ.get("SystemDrive", "C:") + "/Program Files/nodejs/node.exe"),
                  local / "Programs/nodejs/node.exe"))
    found = shutil.which("node.exe")
    if found:
        paths.append(Path(found))
    seen = set()
    for item in paths:
        if (not item.is_absolute() or item.name.lower() != "node.exe" or item in seen
                or item == daemon_node() or item.parent == Path.cwd()):
            continue
        seen.add(item)
        if item.is_file() and _runnable(item):
            return str(item)
    return None


def node_plan():
    target = daemon_node()
    if runtime_node_ok():
        return dict(status="ready", path=str(target), provisioned=False)
    binary = node_binary()
    if not binary:
        return {"status": "missing"}
    return dict(status="replace" if target.exists() or target.is_symlink() else "copy",
                path=str(target), source=binary, provisioned=False)


def ensure_node_runtime(*, replace=False):
    """Only install into Kimi's user bin. Do not change User/System PATH."""
    info = node_plan()
    if info["status"] in ("ready", "missing"):
        return info
    target = daemon_node()
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("Kimi Work 的 node.exe 路径为链接或目录，请核对后再安装。")
    if info["status"] == "replace" and not replace:
        raise ValueError("已有的 Kimi Work node.exe 无法运行。核对后可用 --replace 备份替换。")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix="rongda-node-") as directory:
        tmp = Path(directory) / "node.exe"
        shutil.copyfile(info["source"], tmp)
        if not _runnable(tmp):
            raise ValueError("Node.js 副本验证未通过，原文件已保留。")
        if info["status"] == "replace":
            backup = Path(tempfile.mkdtemp(dir=target.parent, prefix="previous-")) / target.name
            shutil.copy2(target, backup)
            info["backup"] = str(backup)
            os.replace(tmp, target)
        else:
            tmp.rename(target)  # On Windows refuse to overwrite a concurrent install.
    return dict(info, status="ready", provisioned=True)


def _store():
    return _share() / "daimon/runtime/kimi-code/home/plugins"


def _entries():
    index = _store() / "installed.json"
    rows = json.loads(index.read_bytes())["plugins"] if index.is_file() else []
    if not isinstance(rows, list) or not all(isinstance(p, dict) for p in rows):
        raise ValueError("Kimi Work 插件安装记录格式无效。")
    return rows


def _market():
    path = _share() / "daimon/plugin-market/personal" / f"{PLUGIN}.json"
    record = json.loads(path.read_bytes()) if path.is_file() else {}
    if not isinstance(record, dict):
        raise ValueError("Kimi Work 个人插件源记录格式无效。")
    return record


def existing_root(shared, isolated):
    """Only choose between known roots; never launch a path supplied by a catalog."""
    try:
        entry = next((p for p in _entries() if p.get("id") == PLUGIN), None)
        managed = _store() / "managed" / PLUGIN
        candidates = [r for r in (isolated, shared) if _source(r).is_dir()]
        if entry:
            if Path(entry.get("root") or "") == managed and (managed / "scripts/start.cjs").is_file():
                start = (managed / "scripts/start.cjs").read_bytes()
                matched = [r for r in candidates if _same(_source(r), {"scripts/start.cjs": start})]
                if len(matched) == 1:
                    return matched[0]
        else:
            source = _market().get("sourcePath")
            if source:
                for root in candidates:
                    if _source(root) == Path(source):
                        return root
            if len(candidates) == 1:
                return candidates[0]
            # A stale beta market record on its own is not an installed core.
            if not candidates:
                return isolated if _core_ready(isolated) else shared
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        pass
    raise ValueError("无法唯一确定 Kimi Work 的核心，请按安装时的 --isolated 或 --target 指定目录。")


def _host_event():
    """Only emit a timestamp and a fixed category from this plugin's daemon log."""
    try:
        with (_store().parent / "logs/kimi-code.log").open("rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - 1024 * 1024))
            lines = stream.read().decode("utf8", "replace").splitlines()
        for line in reversed(lines):
            if not re.search(r"\bserver=plugin-rongda-agent-preview:rongda(?:\s|$)", line):
                continue
            if "mcp server connected" in line or "mcp server ready" in line:
                return None
            if "mcp server unavailable" not in line:
                continue
            stamp = re.search(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", line)
            if not stamp:
                continue
            when = datetime.fromisoformat(stamp[0])
            age = (datetime.now(timezone.utc) - when).total_seconds()
            node = daemon_node()
            changed = max(node.stat().st_ctime, node.stat().st_mtime) if node.is_file() else 0
            reason = "spawn node.exe ENOENT" if "spawn node.exe ENOENT" in line else "mcp server unavailable"
            return dict(time=stamp[0], reason=reason, recent=0 <= age <= 900 and when.timestamp() >= changed)
    except (OSError, ValueError, OverflowError):
        pass
    return None


def _valid_entry(manifest):
    servers = manifest.get("mcpServers")
    if not isinstance(servers, dict) or set(servers) != {"rongda"}:
        return False
    return servers["rongda"] == dict(command="node.exe", args=["./scripts/start.cjs"], cwd="./", executor="local")


def inspect(root: Path):
    root = root.expanduser().resolve()
    folder = _source(root)
    if sys.platform != "win32":
        return {"status": "unavailable", "reason": "当前 Kimi Work 插件仅支持 Windows。"}
    result = dict(status="absent", source=str(folder), installed=False, session="unverified")
    steps = []
    try:
        entries = _entries()
        legacy = sorted({p["id"] for p in entries if p.get("enabled") is True
                         and isinstance(p.get("id"), str) and p["id"] != PLUGIN
                         and re.fullmatch(r"rongda(?:[-_.][\w.-]+)?", p["id"], re.I)
                         and (p["id"] == "rongda-agent" or p.get("source") == "local-path")})
        if legacy:
            result["legacy_plugins"] = legacy
            steps.append("仍启用的旧插件 " + "、".join(legacy) +
                         " 可能在插件页不可见且重复加载工具。请通过 Kimi Work 插件管理停用或卸载。")
        entry = next((p for p in entries if p.get("id") == PLUGIN), None)
        record = _market()
        if record.get("sourcePath"):
            result["market_source"] = str(record["sourcePath"])
        managed = _store() / "managed" / PLUGIN
        if entry:
            result.update(enabled=entry.get("enabled") is True, managed_root=entry.get("root"))
        if not folder.exists():
            if entry:
                steps.append("当前目录没有对应插件源，请核对 --isolated 或 --target。")
            return result
        if not _core_ready(root):
            result.update(status="unavailable", reason="请先安装或修复荣大 MCP 核心。")
            return result
        manifest = json.loads((folder / "kimi.plugin.json").read_bytes())
        if (manifest.get("name") != PLUGIN or manifest.get("version") != _version(root)
                or not all((folder / f).is_file() for f in FILES) or not _valid_entry(manifest)):
            result.update(status="conflict", reason="插件源不完整、版本不同或 MCP 启动配置异常。")
            return result
        result.update(status="manual", plugin_version=manifest["version"])
        if (entry and Path(entry.get("root") or "") == managed and
                _same(managed, {f: (folder / f).read_bytes() for f in FILES})):
            result["installed"] = True
            if not result["enabled"]:
                steps.append("在 Kimi Work 的插件页启用「荣大智慧云（体验版）」。")
            elif runtime_node_ok():
                result["status"] = "current"
            else:
                result["status"] = "runtime_missing"
                steps.append("Kimi Work 的独立目录缺少可用的 node.exe，请安装 Node.js 并重跑安装器。")
        else:
            pending = (Path(record.get("sourcePath") or "") == folder and
                       record.get("pluginVersion") == manifest["version"])
            if not pending:
                steps.append(f"请 Kimi Work 的 Plugin Builder 校验并将本地目录「{folder}」登记到个人插件，Windows 优先用 register_personal.py。")
            action = "更新" if entry else "＋ 安装"
            steps.append(f"在「插件 → 个人」选择「荣大智慧云（体验版）」并点「{action}」。")
        if not detect():
            steps.append("未检测到 Kimi Work，请先安装或打开客户端。")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        result.update(status="conflict", reason="无法核对本地插件源或客户端安装记录。")
    finally:
        if steps:
            result["next_step"] = "".join(steps)
    return result


def verify_launcher(root, item, templates):
    """Distinguish matching files, a local launch and tools in a live user session."""
    event = _host_event()
    if event:
        item["last_host_failure"] = event
    if item["status"] not in ("current", "unchanged", "runtime_missing"):
        return False
    managed = _store() / "managed" / PLUGIN
    report = dict(ok=False, mode="local_stdio", tools=0)
    try:
        expected = _templates(root, {k: templates[k].encode("utf8") for k in FILES}, _version(root))
        launch = {k: v for k, v in expected.items() if k.endswith((".py", ".cjs"))}
        if item["status"] == "runtime_missing" or not daemon_node().is_file():
            report["error"] = "Kimi Work 的 ~/.kimi-work/bin/node.exe 不可用。"
        elif not _same(managed, launch) or not _valid_entry(json.loads((managed/"kimi.plugin.json").read_bytes())):
            report["error"] = "受管启动器与安装包不匹配，请使用对应版本的安装器核对插件。"
        else:
            # A bare executable on Windows could resolve via the parent's PATH.
            report = setup_probe.probe_kimi([str(daemon_node()), "./scripts/start.cjs"], _env(), managed)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
        report["error"] = "无法核对 Kimi Work 启动器。"
    item["launcher_probe"] = report
    if not report["ok"] and item["status"] != "runtime_missing":
        item["next_step"] = item.get("next_step", "") + report["error"]
    if event and event["recent"]:
        item["next_step"] = item.get("next_step", "") + "宿主最近报告启动失败，请重载后在新会话验证 rongda_help。"
    if not report["ok"] or item.get("legacy_plugins") or (event and event["recent"]):
        item["status"] = "attention"
        return False
    return True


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
