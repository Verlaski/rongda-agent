"""Shared core installer. Only files named by the build manifest are managed."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import venv

if __package__:
    from .setup_probe import probe
else:
    from setup_probe import probe

STATE = "installations.json"


def python_at(root):
    return root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def launch(root):
    return dict(command=str(python_at(root)), args=["-B", "-X", "utf8", str(root / "scripts/server.py")])


def installed(root):
    meta = root / "SKILL.md"
    if not meta.is_file():
        if root.exists() and (not root.is_dir() or any(
            p.name != ".update.lock" and not (p.name == "scripts" and p.is_dir() and not any(p.iterdir()))
            for p in root.iterdir()
        )):
            raise ValueError("目标目录已有其他内容，请指定空的 --target。")
        return {}
    parts = meta.read_text("utf-8-sig").split("---", 2)
    if len(parts) != 3 or parts[0] or "name: rongda-cli" not in parts[1].splitlines():
        raise ValueError("目标目录不属于荣大安装，已保留原件。")
    ver = re.search(r"(?m)^\s*version:\s*['\"]?(\d+\.\d+\.\d+)['\"]?\s*$", parts[1])
    if not ver:
        raise ValueError("荣大安装版本无法识别。")
    return {"version": ver[1], "profile": "full" if (root / "scripts/server.py").is_file() else "cli"}


def registry(root):
    path = root / STATE
    if not path.exists():
        return {"hosts": {}}
    state = json.loads(path.read_text("utf-8-sig"))
    if not isinstance(state, dict) or not isinstance(state.get("hosts"), dict):
        raise ValueError("荣大安装记录格式无效，原文件已保留。")
    return state


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("安装目标文件为链接，已停止写入。")
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(data)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def write_json(path, obj):
    data = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode()
    if not path.is_file() or path.read_bytes() != data:
        atomic(path, data)


@contextmanager
def exclusive(root):
    # Use the same lock as the updater without importing any runtime dependency.
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".update.lock").open("a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("同一核心正在安装或更新，请稍后复查。") from None
        yield


def action(current, version, profile, *, upgrade=False, repair=False):
    if not current:
        return "create"
    old = tuple(map(int, current["version"].split(".")))
    new = tuple(map(int, version.split(".")))
    promote = current["profile"] == "cli" and profile == "full"
    if old > new and (repair or promote):
        raise ValueError("本机版本较新，请使用对应新版安装器，已阻止降级。")
    if old < new:
        if not upgrade:
            raise ValueError("发现旧核心。请先告知用户共享影响，明确升级后加 --upgrade，或选择 --isolated。")
        if current["profile"] == "full" and profile == "cli":
            raise ValueError("已有完整核心，请用完整版升级或另选 --isolated。")
        return "upgrade"
    if promote:
        return "extend"
    if repair:
        if current["profile"] == "full" and profile == "cli":
            raise ValueError("不能用 CLI 轻量包修复完整核心。")
        return "repair"
    return "reuse"


def install_dependencies(root, requirements):
    py = python_at(root)
    if not py.is_file():
        venv.create(root / ".venv", with_pip=True)
    uv = shutil.which("uv")
    cmd = ([uv, "pip", "install", "--python", str(py)] if uv else
           [str(py), "-m", "pip", "install", "--disable-pip-version-check", "--no-input"])
    with tempfile.TemporaryFile() as log:
        result = subprocess.run([*cmd, "-r", str(requirements)], stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log)
        if result.returncode:
            raise ValueError("依赖安装失败，请核对 Python 版本及软件源。宿主配置未改动。")


def verify(root, profile, sidebar):
    result = probe(root, cli_only=profile == "cli", antigravity=sidebar)
    if not result["ok"]:
        raise ValueError(result.get("error", "核心自检未通过") + " 先检查环境，可用 install --repair 修复同版。")
    return result


def deploy(source, root, payload, profile, op, sidebar):
    if op == "reuse":
        return verify(root, profile, sidebar)
    overrides = payload.CLI_OVERRIDES if profile == "cli" else {}
    files = payload.FILES[profile]
    if any((root / name).is_symlink() or getattr(root / name, "is_junction", lambda: False)()
           for name in ("scripts", ".venv")):
        raise ValueError("核心脚本或虚拟环境指向其他目录，已停止。")
    backup = {}
    created_env = not (root / ".venv").exists()
    try:
        for name in files:
            path = root / name
            if Path(name).is_absolute() or ".." in Path(name).parts:
                raise ValueError("安装清单路径错误")
            data = overrides[name].encode() if name in overrides else (source / name).read_bytes()
            before = path.read_bytes() if path.exists() else None
            if data != before:
                atomic(path, data)
                backup[path] = before
        install_dependencies(root, root / "requirements.txt")
        report = verify(root, profile, sidebar)
        if report["version"] != payload.MANIFEST["version"]:
            raise ValueError("安装清单与实际核心版本不一致。")
        write_json(root / ".rongda-install.json", dict(version=report["version"], source="installer",
                   installed_at=datetime.now(timezone.utc).isoformat(timespec="seconds")))
        return report
    except BaseException:
        for path, before in reversed(list(backup.items())):
            if before is None:
                path.unlink(missing_ok=True)
            else:
                atomic(path, before)
        if created_env and (root / ".venv").resolve().parent == root:
            shutil.rmtree(root / ".venv", ignore_errors=True)
        raise
