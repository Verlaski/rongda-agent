"""Install the optional Antigravity plugin alongside a shared Rongda Agent core."""
import argparse
import codecs
from contextlib import ExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
BACKUP = "mcp_config.pre-rongda-plugin.bak"
FILES = ("assets/logo.png", "mcp_config.json", "plugin.json")
WAKE_FILES = ("hooks.json", "sidecars/queue/sidecar.json")


def wake_files(stage, python, adapter):
    import shlex
    args = [str(python.absolute()), "-B", "-X", "utf8", str(adapter.absolute()), "bind"]
    if os.name == "nt":
        if any(c in p for p in args for c in ('"', '%', '\r', '\n')):
            raise ValueError("插件路径无法安全传给 Windows 命令解释器。")
        command = " ".join('"'+p+'"' if i in (0,4) else p for i,p in enumerate(args))
    else:
        command = shlex.join(args)
    hooks = {"rongda-queue": {"PostToolUse": [{
        "matcher": "^(call_mcp_tool|mcp_rongda_agent_wait_edit|mcp_rongda_wait_edit|mcp__rongda_agent__wait_edit|mcp_rongda_agent_begin_edit|mcp_rongda_begin_edit|mcp__rongda_agent__begin_edit)$",
        "hooks": [{"type":"command","command":command}],
    }]}}
    sidecar = {"display_name":"荣大排队接手","description":"仅在新任务到位时向发起排队的对话提醒一次。",
               "command":args[0],"args":args[1:-1]+["serve"],"restart_policy":"on-failure"}
    for filename, data in zip(WAKE_FILES,(hooks,sidecar)):
        file=stage/filename
        file.parent.mkdir(exist_ok=True,parents=True)
        file.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n",encoding="utf8")


def render(stage: Path, root: Path, python: Path | None = None):
    """Host config points at the core. No business code or credentials are copied."""
    scripts = root / "scripts" if (root / "scripts/server.py").is_file() else root
    server = scripts / "server.py"
    python = python or root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not server.is_file() or not python.is_file():
        raise ValueError("缺少荣大 MCP 的 server.py 或 Python 环境，请先安装完整版。")
    if not (scripts / "host_antigravity.py").is_file():
        raise ValueError("目标核心缺少 Antigravity 侧栏适配器，请指定本版完整版所在目录。")
    version = re.search(r'^VERSION\s*=\s*"(\d+\.\d+\.\d+)"', (scripts / "updater.py").read_text("utf8"), re.M)
    if not version:
        raise ValueError("无法确定荣大核心版本。")
    manifest = json.loads((HERE / "plugin.json.in").read_text("utf8"))
    manifest["version"] = version[1]
    service = {
        "command": str(python.absolute()),  # Preserve venv launcher, even on POSIX.
        "args": ["-B", "-X", "utf8", str(server.absolute())],
        "env": {"RONGDA_HOST": "antigravity"},
    }
    if (scripts / "queue_wake.py").is_file():
        service["env"]["RONGDA_QUEUE_WAKE"] = "1"
        wake_files(stage, python, scripts / "queue_wake.py")
    (stage / "assets").mkdir(parents=True)
    shutil.copyfile(HERE / manifest["logo"], stage / manifest["logo"])
    for filename, data in (("plugin.json", manifest), ("mcp_config.json", {"mcpServers": {"agent": service}})):
        (stage / filename).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    return manifest["version"], server.absolute()


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("MCP 配置含重复键，无法确定要迁移的条目。")
    return obj


def _config(raw):
    obj = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(obj, dict) or not isinstance(obj.get("mcpServers", {}), dict):
        raise ValueError("mcpServers 必须为 JSON 对象。")
    return obj


def _entries(text, start):
    """Locate members in valid JSON without rewriting unrelated hosts or escapes."""
    decode = json.JSONDecoder().raw_decode
    skip = lambda pos: json.decoder.WHITESPACE.match(text, pos).end()
    pos = skip(start + 1)
    while text[pos] != "}":
        key, colon = decode(text, pos)
        value = skip(skip(colon) + 1)
        end = decode(text, value)[1]
        yield key, pos, value, end
        pos = skip(end)
        if text[pos] == ",":
            pos = skip(pos + 1)


def _server_bounds(text):
    return next(value for key, _, value, _ in _entries(text, text.index("{")) if key == "mcpServers")


def _checked(text, raw, desired):
    encoded = text.encode("utf-8-sig" if raw.startswith(codecs.BOM_UTF8) else "utf8")
    if _config(encoded) != desired:
        raise ValueError("其他配置发生变化，已停止操作。")
    return encoded


def migrate(raw: bytes, server: Path) -> bytes:
    obj = _config(raw)
    servers = obj.get("mcpServers", {})
    if "rongda_agent" in servers:
        raise ValueError("已有名为 rongda_agent 的服务，与插件重名。")
    if "rongda" not in servers:
        return raw
    old = servers.pop("rongda")
    args = old.get("args") if isinstance(old, dict) else None
    known = {server, Path.home() / ".agents/skills/rongda-cli/scripts/server.py"}
    if not isinstance(args, list) or not args or not isinstance(args[-1], str) or Path(args[-1]) not in known:
        raise ValueError("裸 rongda 指向其他程序，未迁移。请核对现有配置。")
    text = raw.decode("utf-8-sig")
    rows = list(_entries(text, _server_bounds(text)))
    index = next(i for i, row in enumerate(rows) if row[0] == "rongda")
    _, left, _, right = rows[index]
    if index:
        left = rows[index - 1][3]  # Remove the preceding comma.
    elif len(rows) > 1:
        right = rows[1][1]  # Remove the following comma.
    return _checked(text[:left] + text[right:], raw, obj)


def restore(raw: bytes, saved: bytes) -> bytes:
    old = _config(saved).get("mcpServers", {}).get("rongda")
    if not isinstance(old, dict) or not old.get("args"):
        raise ValueError("无法识别原荣大配置备份。")
    if raw == migrate(saved, Path(old["args"][-1])):
        return saved  # Byte-exact when nobody edited the file after installation.
    current = _config(raw)
    servers = current.get("mcpServers", {})
    if "rongda" in servers:
        if servers["rongda"] == old:
            return raw
        raise ValueError("已有新的裸 rongda 配置，未撤回插件。")
    # Reinsert just the old server, preserving changes to HAB and other settings.
    text = raw.decode("utf-8-sig")
    if "mcpServers" in current:
        pos = _server_bounds(text) + 1
        member = '"rongda": ' + json.dumps(old, ensure_ascii=False) + (", " if servers else "")
    else:
        pos = text.index("{") + 1
        member = '"mcpServers": ' + json.dumps({"rongda": old}, ensure_ascii=False) + (", " if current else "")
        current["mcpServers"] = servers
    servers["rongda"] = old
    return _checked(text[:pos] + member + text[pos:], raw, current)


def _check_target(target: Path):
    for item in [target, target / "assets", target / "sidecars", target / "sidecars/queue", *(target / f for f in FILES + WAKE_FILES)]:
        if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
            raise ValueError("插件路径为链接，未覆盖。")
    if not target.exists():
        return
    manifest = _config((target / "plugin.json").read_bytes())
    servers = _config((target / "mcp_config.json").read_bytes()).get("mcpServers", {})
    if (manifest.get("name") != "rongda" or manifest.get("displayName") != "荣大智慧云"
            or set(servers) != {"agent"} or not isinstance(servers["agent"], dict)
            or servers["agent"].get("env") not in ({"RONGDA_HOST": "antigravity"}, {"RONGDA_HOST":"antigravity","RONGDA_QUEUE_WAKE":"1"})):
        raise ValueError("已有其他同名插件，未覆盖。")


def _replace_config(path, before, after, temp: Path):
    path = path.resolve()
    replacement = temp / "global.json"
    replacement.write_bytes(after)
    shutil.copymode(path, replacement)
    if path.read_bytes() != before:
        raise ValueError("全局配置已被其他程序修改，已停止操作。")
    replacement.replace(path)


def _undo_migration(settings, backup, before, after, temp):
    # If a concurrent writer changed the config, keep both their file and our backup.
    if settings.read_bytes() == after:
        _replace_config(settings, after, before, temp)
    if settings.read_bytes() == before:
        backup.unlink()


def install(root: Path, config: Path, *, python: Path | None = None, validator: str | None = None):
    target = config / "plugins/rongda"
    _check_target(target)
    settings = config / "mcp_config.json"
    backup = config / BACKUP
    if not target.exists() and backup.exists():
        raise ValueError(f"已有上次迁移的备份，请先核查 {backup}。")
    config.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=config, prefix=".rongda-stage-") as tmp, ExitStack() as undo:
        temp = Path(tmp)
        stage = temp / "rongda"
        version, server = render(stage, root, python)
        if validator:
            subprocess.run([validator, "plugin", "validate", str(stage), "--strict"], check=True, stdout=subprocess.DEVNULL)
        before = settings.read_bytes() if settings.exists() else None
        after = migrate(before, server) if before is not None else None
        files = FILES + tuple(f for f in WAKE_FILES if (stage / f).is_file())
        if target.exists() and any((target / f).exists() for f in WAKE_FILES):
            old_env=_config((target/"mcp_config.json").read_bytes())["mcpServers"]["agent"].get("env",{})
            if "RONGDA_QUEUE_WAKE" not in old_env or files == FILES:
                raise ValueError("原插件已有其他钩子或后台服务，未覆盖。")
        changed = [f for f in files if not (target / f).is_file() or (target / f).read_bytes() != (stage / f).read_bytes()]
        if before != after:
            with backup.open("xb") as out:
                undo.callback(_undo_migration, settings, backup, before, after, temp)
                out.write(before)
            shutil.copymode(settings, backup)
            _replace_config(settings, before, after, temp)
        if not target.exists():
            target.parent.mkdir(exist_ok=True)
            stage.rename(target)
            undo.callback(target.rename, stage)
        else:
            (target / "assets").mkdir(exist_ok=True)
            for name in changed:
                dst = target / name
                dst.parent.mkdir(parents=True,exist_ok=True)
                if dst.exists():
                    prev = temp / ("old-" + dst.name)
                    shutil.copyfile(dst, prev)
                    undo.callback(prev.replace, dst)
                else:
                    undo.callback(dst.unlink, missing_ok=True)
                (stage / name).replace(dst)
        if (settings.read_bytes() if settings.exists() else None) != after:
            raise ValueError("安装期间全局配置已变化，已取消插件更新。")
        undo.pop_all()
    return version, bool(changed), backup if before != after else None


def rollback(config: Path):
    """Deactivate only this plugin. Archive files outside Antigravity's plugin path."""
    target = config / "plugins/rongda"
    _check_target(target)
    if not target.is_dir():
        raise ValueError("未找到已安装的荣大插件。")
    backup = config / BACKUP
    settings = config / "mcp_config.json"
    has_backup = backup.exists()
    if has_backup:
        before = settings.read_bytes()
        after = restore(before, backup.read_bytes())
    archive = config / ("rongda-rollback-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    archive.mkdir()
    with ExitStack() as undo:
        target.rename(archive / "rongda")
        undo.callback((archive / "rongda").rename, target)
        if has_backup:
            backup.rename(archive / BACKUP)
            undo.callback((archive / BACKUP).rename, backup)
            _replace_config(settings, before, after, archive)
        undo.pop_all()
    return archive


def main():
    parser = argparse.ArgumentParser(description="安装或撤回荣大智慧云 Antigravity 插件。")
    parser.add_argument("--root", type=Path, default=HERE.parents[1], help="核心目录，含 .venv 和 scripts/server.py")
    parser.add_argument("--config-dir", type=Path, default=Path.home() / ".gemini/config", help="Antigravity 配置目录")
    parser.add_argument("--python", type=Path, help="已有的荣大核心解释器路径")
    parser.add_argument("--rollback", action="store_true", help="撤回插件并恢复原裸 MCP 条目，保留核心")
    args = parser.parse_args()
    config = args.config_dir.expanduser().resolve()
    if args.rollback:
        print("已撤回插件。备份目录", rollback(config))
        return
    agy = shutil.which("agy.exe" if os.name == "nt" else "agy")
    if not agy:
        print("未发现 agy，跳过宿主命令行校验。")
    python = args.python.expanduser() if args.python else None
    version, changed, backup = install(args.root.expanduser().resolve(), config, python=python, validator=agy)
    print(f"荣大智慧云 {version} 插件{'已安装或更新' if changed else '已是当前版本'}，服务名 rongda_agent。")
    print(config / "plugins/rongda")
    if backup:
        print("已迁移裸 rongda。原配置备份", backup)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Antigravity 操作失败。{exc}")
