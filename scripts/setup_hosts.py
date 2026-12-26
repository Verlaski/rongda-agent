"""User-level stdio host adapters. Only an explicitly selected host can be changed."""
import codecs
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def _path(host, config=None):
    if host not in ("codex", "kimi-code", "cursor", "generic"):
        raise ValueError("不支持的宿主。")
    if config is not None:
        if host == "codex":
            raise ValueError("Codex 的配置位置由 CODEX_HOME 指定。")
        return Path(config).expanduser().resolve()
    home = Path.home()
    if host == "codex":
        return Path(os.getenv("CODEX_HOME") or home / ".codex").expanduser().absolute() / "config.toml"
    if host == "kimi-code":
        return (Path(os.getenv("KIMI_CODE_HOME") or home / ".kimi-code").expanduser() / "mcp.json").resolve()
    if host == "cursor":
        return (home / ".cursor/mcp.json").resolve()
    return None


def _codex():
    if os.name == "nt":
        return shutil.which("codex.exe") or shutil.which("codex.cmd")
    return shutil.which("codex")


def detect():
    """Report candidates, never infer which of several installed hosts sent the request."""
    found = []
    if _codex() or _path("codex").is_file():
        found.append("codex")
    if shutil.which("kimi") or _path("kimi-code").is_file() or _path("kimi-code").with_name("config.toml").is_file():
        found.append("kimi-code")
    if shutil.which("cursor") or _path("cursor").is_file():
        found.append("cursor")
    return found


def _call(exe, path, *args):
    # Prefer the executable. For npm's .cmd shim, avoid cmd.exe expansion of paths.
    prefix = [exe]
    if exe.lower().endswith(".cmd"):
        js = Path(exe).parent / "node_modules/@openai/codex/bin/codex.js"
        node = shutil.which("node.exe")
        if js.is_file() and node:
            prefix = [node, str(js)]
        elif any(c in value for value in (exe, *args) for c in '%!^&|<>"()\r\n'):
            raise ValueError("请使用 codex.exe 或 npm 官方启动器注册当前路径。")
    # Ignore any project-local configuration in the directory used for installation.
    return subprocess.run([*prefix, "mcp", *args], env={**os.environ, "CODEX_HOME": str(path.parent)},
                          cwd=path.parent if path.parent.is_dir() else Path.home(),
                          stdin=subprocess.DEVNULL, capture_output=True, encoding="utf8", errors="replace")


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("配置中有重复键，请先核对。")
    return values


def _decode(raw):
    if raw is None:
        return {"mcpServers": {}}
    try:
        config = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError("宿主配置不是有效的 UTF-8 JSON，已保留原件。") from None
    if not isinstance(config, dict) or not isinstance(config.setdefault("mcpServers", {}), dict):
        raise ValueError("宿主配置和 mcpServers 都必须是 JSON 对象。")
    return config


def _read(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _entry(host, path):
    if host == "codex":
        exe = _codex()
        if not exe:
            raise ValueError("未找到 Codex CLI。请使用可调用 codex 的终端或选择通用手动接入。")
        if not path.parent.exists():
            return None
        result = _call(exe, path, "get", "rongda", "--json")
        if result.returncode:
            if "no mcp server named 'rongda' found" in (result.stdout + result.stderr).lower():
                return None
            # Never treat a CLI failure as permission to overwrite a server.
            raise ValueError("Codex 无法查询荣大入口，请检查 codex mcp get 和配置文件。")
        try:
            item = json.loads(result.stdout)
        except json.JSONDecodeError:
            raise ValueError("Codex 返回了无法识别的工具配置。") from None
        if not isinstance(item, dict) or item.get("name") != "rongda":
            raise ValueError("Codex 返回了无法识别的工具配置。")
        return item
    servers = _decode(_read(path))["mcpServers"]
    if "rongda" not in servers:
        return None
    return servers["rongda"] if isinstance(servers["rongda"], dict) else {}


def _matches(entry, server):
    current = entry.get("transport", entry)
    if isinstance(current, str) and current == "stdio":
        current = entry
    if not isinstance(current, dict) or current.get("type", "stdio") != "stdio" or "url" in current:
        return False
    def launch(spec):
        command = spec.get("command")
        args = spec.get("args", [])
        if not isinstance(command, str) or not isinstance(args, list) or not all(isinstance(x, str) for x in args):
            return None
        # Older installers did not disable .pyc creation. Keep that equivalent
        # registration without ignoring arbitrary interpreter or server flags.
        if args[:3] == ["-B", "-X", "utf8"]:
            args = args[1:]
        if len(args) == 3 and args[:2] == ["-X", "utf8"] and os.path.isabs(args[-1]):
            args = [*args[:-1], os.path.normcase(os.path.normpath(args[-1]))]
        return os.path.normcase(os.path.normpath(command)) if os.path.isabs(command) else command, args
    expected = launch(server)
    return expected is not None and launch(current) == expected


def inspect(host, server, config=None):
    """No writes. Never expose other MCP arguments, URLs, environment or CLI stderr."""
    path = _path(host, config)
    info = dict(host=host, config=str(path) if path else None)
    if path is None:
        return dict(info, status="absent", reason="未指定配置文件，仅生成手动接入配置。")
    try:
        entry = _entry(host, path)
    except (OSError, ValueError) as exc:
        return dict(info, status="unavailable", reason=str(exc) if isinstance(exc, ValueError)
                    else "无法读取宿主配置或执行宿主命令。")
    if entry is None:
        return dict(info, status="absent", reason="未注册 rongda。")
    if entry.get("enabled") is False or entry.get("disabled") is True or entry.get("disabled_reason"):
        return dict(info, status="conflict", disabled=True, reason="原荣大入口已停用，保留当前选择。")
    if _matches(entry, server):
        return dict(info, status="current", reason="当前入口已指向目标核心。")
    return dict(info, status="conflict", reason="已有不同的 rongda 入口，未覆盖。")


def _backup(path, before):
    if before is None:
        return None
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, prefix=path.name+".rongda-",
                                     suffix=".bak", delete=False) as copy:
        copy.write(before)
    return copy.name


def _save(path, before, config):
    text = json.dumps(config, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    raw = before or b""
    if b"\r\n" in raw:
        text = text.replace("\n", "\r\n")
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as temp:
        temp.write(text.encode("utf-8-sig" if raw.startswith(codecs.BOM_UTF8) else "utf8"))
    tmp = Path(temp.name)
    try:
        if _read(path) != before:
            raise ValueError("宿主配置发生变化，已停止写入。")
        if before is not None:
            shutil.copymode(path, tmp)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def register(host, server, config=None, replace=False):
    """Register one host. Re-running an identical request does not rewrite config."""
    path = _path(host, config)
    if path is None:
        return dict(host=host, status="manual", config=None, mcpServers={"rongda": server})
    before = _read(path)
    state = inspect(host, server, config)
    if state["status"] == "current":
        return dict(host=host, status="unchanged", config=str(path))
    if state["status"] == "unavailable" or (state["status"] == "conflict" and not replace):
        raise ValueError(state["reason"])
    path.parent.mkdir(parents=True, exist_ok=True)
    if before != _read(path):
        raise ValueError("宿主配置发生变化，已停止写入。")
    backup = _backup(path, before)
    if host == "codex":
        cmd = _codex()
        if not cmd or _call(cmd, path, "add", "rongda", "--", server["command"], *server["args"]).returncode:
            raise ValueError(f"Codex 注册失败，请检查配置。备份路径 {backup or '无原配置'}")
    else:
        data = _decode(before)
        old = data["mcpServers"].get("rongda")
        if isinstance(old, dict) and _matches(old, server):
            if "enabled" in old:
                old["enabled"] = True
            old.pop("disabled", None)
            old.pop("disabled_reason", None)
        else:
            data["mcpServers"]["rongda"] = server
        _save(path, before, data)
    if inspect(host, server, config)["status"] != "current":
        raise ValueError(f"宿主注册后回读未通过，请检查配置。备份路径 {backup or '无原配置'}")
    return dict(host=host, status="registered", config=str(path), backup=backup)
