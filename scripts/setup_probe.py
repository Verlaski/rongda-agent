"""Offline checks for an installed core. The installer itself only needs Python."""
import json
import os
from pathlib import Path
import re
import subprocess
import threading


MIME = "text/html;profile=mcp-app"
AUX = "com.google.antigravity/ui"
PANEL = "open_rongda_panel"
REQUIRED = {"rongda_help", "whoami", "list_all_projects", "list_documents", "search_documents",
            "list_versions", "read_document", "file_status", "download_selection", "prepare_upload_batch",
            "begin_edit", "commit_edit", "abort_edit"}
CLI_MODULES = {"httpx", "qrcode", "PIL", "docx", "openpyxl", "pypdf", "qcloud_cos", "crcmod",
               "win32cred", "win32crypt", "win32com", "win32event", "keyring"}


class ProbeError(Exception):
    """Only locally generated messages may reach the installer."""


def _check(condition, message):
    if not condition:
        raise ProbeError(message)


def _python(root):
    return root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _cli(command, env, scripts, timeout):
    check = subprocess.run([*command, "rongda.py", "doctor"], env=env, cwd=scripts,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=timeout)
    _check(check.returncode == 0, "CLI doctor 无法启动，请检查虚拟环境与依赖。")
    data = json.loads(check.stdout)
    if data.get("ready") is not True:
        # Don't include paths, environment variables or untrusted stderr in diagnostics.
        missing = [m for m in data.get("missing", []) if m in CLI_MODULES]
        if data.get("system_curl") is False:
            missing.append("curl")
        raise ProbeError("CLI 依赖缺失：" + "、".join(missing) if missing else "CLI 环境未就绪，请核对系统和 Python 版本。")


def _handshake(proc, report, antigravity, *, kimi_work=False):
    sequence = 0

    def request(method, params=None, *, notify=False):
        nonlocal sequence
        sequence += 1
        message = dict(jsonrpc="2.0", method=method, params=params or {})
        if not notify:
            message["id"] = sequence
        proc.stdin.write((json.dumps(message) + "\n").encode())
        proc.stdin.flush()
        if notify:
            return
        while True:
            raw = proc.stdout.readline()
            _check(raw, f"MCP 在 {method} 阶段提前退出，请检查核心及依赖。")
            reply = json.loads(raw)
            _check(isinstance(reply, dict), "MCP 响应格式无效。")
            if "method" in reply and "id" not in reply:
                continue  # Server notifications can precede a reply.
            result = reply.get("result")
            _check("error" not in reply and reply.get("id") == sequence and reply.get("jsonrpc") == "2.0" and
                   isinstance(result, dict) and not result.get("isError"), f"MCP {method} 返回异常。")
            return result

    ext = {"io.modelcontextprotocol/ui": {"mimeTypes": [MIME]}}
    if antigravity:
        ext[AUX] = {"entrypoints": ["aux_pane", "global"]}
    init = request("initialize", dict(protocolVersion="2025-11-25", capabilities={"extensions": ext},
                                     clientInfo={"name": "rongda-setup", "version": "1"}))
    _check(init.get("serverInfo", {}).get("name") == "rongda", "MCP 服务名称与荣大不符。")
    request("notifications/initialized", notify=True)
    listing = request("tools/list")["tools"]
    _check(isinstance(listing, list) and all(isinstance(t, dict) and isinstance(t.get("name"), str)
                                            for t in listing), "MCP 工具列表格式无效。")
    tools = {tool["name"]: tool for tool in listing}
    report["tools"] = len(tools)
    _check(len(tools) == len(listing), "MCP 工具列表有重名。")
    model = {k: v for k, v in tools.items() if
             v.get("_meta", {}).get("ui", {}).get("visibility") != ["app"]}
    report["model_tools"] = len(model)
    missing = REQUIRED - model.keys()
    _check(not missing, "缺少荣大工具：" + "、".join(sorted(missing)))
    if kimi_work:
        _check("rongda_live_panel" in model, "Kimi Work 启动器缺少实时面板工具。")
    props = tools["list_documents"]["inputSchema"]["properties"]
    report["directory_filters"] = {"folders_only", "prefix", "include_counts"} <= props.keys()
    report["panel"] = PANEL in tools
    if antigravity:
        entries = [(name, e.get("type")) for name, tool in tools.items()
                   for e in tool.get("_meta", {}).get(AUX, {}).get("entrypoints", [])]
        _check(len(entries) == 2 and set(entries) == {(PANEL, "aux_pane"), (PANEL, "global")}
               and PANEL in model and not tools[PANEL]["inputSchema"].get("required"),
               "Antigravity 需要同一个可空参打开的荣大全局入口和右侧栏入口。")
        report["entrypoints"] = [kind for _, kind in entries]
    # Never call open_rongda_panel: it could query cloud projects or launch a browser.
    help_result = request("tools/call", {"name": "rongda_help", "arguments": {"topic": "route"}})
    _check(any("list_documents" in c.get("text", "") for c in help_result.get("content", [])),
           "荣大 MCP 本地帮助缺失或不完整。")
    resources = {r["uri"]: r for r in request("resources/list")["resources"]}
    _check({"rongda://help/manual", "rongda://help/user-guide"} <= resources.keys(),
           "荣大 MCP 缺少本地帮助资源。")
    inline = tools["list_documents"]["_meta"]["ui"]["resourceUri"]
    if "rongda_download_progress" in tools:
        progress = tools["rongda_download_progress"]
        _check(progress.get("_meta", {}).get("ui") == {"visibility": ["app"]}
               and progress.get("annotations", {}).get("readOnlyHint") is True
               and tools["download_selection"].get("_meta", {}).get("ui", {}).get("resourceUri") == inline,
               "下载卡片或只读进度接口未正确注册。")
    if report["panel"] and not antigravity:
        _check(tools[PANEL]["_meta"]["ui"]["resourceUri"] == inline, "通用面板没有关联内联资源。")
    for tool in (["list_documents", PANEL] if antigravity else ["list_documents"]):
        uri = tools[tool]["_meta"]["ui"]["resourceUri"]
        _check(uri.startswith("ui://rongda/") and uri in resources and resources[uri]["mimeType"] == MIME,
               "MCP 卡片未关联有效的本地资源。")
        content = request("resources/read", {"uri": uri})["contents"][0]
        text = content["text"]
        _check(content["mimeType"] == MIME and "ui/initialize" in text, "MCP 卡片模板加载失败。")
        aux = tool == PANEL
        _check(('<html data-rongda-pane="aux_pane"' in text) == aux and (not aux or uri != inline),
               "内联卡片与侧栏资源不匹配。")
    report["resources"] = len(resources)


def check_timeout():
    value = os.environ.get("RONGDA_CHECK_TIMEOUT", "30")
    _check(value.isdecimal() and len(value) <= 20 and int(value) <= threading.TIMEOUT_MAX,
           "RONGDA_CHECK_TIMEOUT 应为系统支持的非负秒数，0 表示不限时。")
    return int(value) or None


def _stdio(command, env, scripts, timeout, report, *, antigravity=False, kimi_work=False):
    # Use the registered stdio entry point. Wait for each response before EOF.
    with subprocess.Popen(command, cwd=scripts, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        expired = threading.Event()

        def cancel():
            expired.set()
            # start.cjs and its Python child inherit the same stdout pipe. Killing
            # just Node would leave readline() blocked on the child.
            if kimi_work and os.name == "nt" and proc.poll() is None:
                try:
                    taskkill = Path(os.environ["SystemRoot"]) / "System32/taskkill.exe"
                    subprocess.run([str(taskkill), "/PID", str(proc.pid), "/T", "/F"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=5)
                except (KeyError, OSError, subprocess.SubprocessError):
                    pass
            if proc.poll() is None:
                proc.kill()

        timer = threading.Timer(timeout, cancel) if timeout else None
        if timer:
            timer.start()
        try:
            _handshake(proc, report, antigravity, kimi_work=kimi_work)
            proc.stdin.close()
            _check(proc.wait() == 0, "MCP 服务未能正常退出。")
        finally:
            if timer:
                timer.cancel()
                timer.join()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if expired.is_set():
                raise subprocess.TimeoutExpired(command, timeout)
    report.update(mcp=True, sidebar=antigravity)


def probe_kimi(command, env, folder):
    """Exercise the installed Kimi launcher independently of the Python core."""
    report = dict(ok=False, tools=0, mode="local_stdio")
    try:
        timeout = check_timeout()
        _stdio(command, env, folder, timeout, report, kimi_work=True)
        report["ok"] = True
    except ProbeError as exc:
        report["error"] = str(exc)
    except subprocess.TimeoutExpired:
        report["error"] = f"Kimi Work 启动器自检超过 {timeout} 秒，可调大 RONGDA_CHECK_TIMEOUT 或设为 0。"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
        report["error"] = "Kimi Work 启动器无法启动或返回格式不正确。"
    return report


def probe(root: Path, *, cli_only=False, antigravity=False) -> dict:
    """Check an installed CLI or full runtime, without any business API calls."""
    report = dict(ok=False, version="", tools=0, cli=False, mcp=False, sidebar=False)
    stage = "core"
    try:
        root = Path(root).absolute()
        scripts = root / "scripts"
        _check((root/"SKILL.md").is_file(), "安装目录缺少 SKILL.md。")
        header = (root/"SKILL.md").read_text("utf-8-sig").split("---", 2)
        _check(len(header) == 3 and not header[0] and "name: rongda-cli" in header[1].splitlines(),
               "安装目录不属于荣大。")
        match = re.search(r'''(?m)^\s*version:\s*["']?(\d+\.\d+\.\d+)["']?\s*$''', header[1])
        _check(match, "无法读取荣大核心版本。")
        report["version"] = match[1]
        python = _python(root)
        _check(python.is_file(), "缺少 .venv 内的 Python 解释器。")
        _check((scripts/"rongda.py").is_file(), "缺少荣大 CLI 入口。")
        timeout = check_timeout()
        env = os.environ.copy()
        for key in ("PYTHONPATH", "PYTHONHOME", "RONGDA_HOST", "RONGDA_TOKEN"):
            env.pop(key, None)
        command = [str(python), "-B", "-X", "utf8"]
        stage = "cli"
        _cli(command, env, scripts, timeout)
        report["cli"] = True
        if not cli_only:
            stage = "mcp"
            _check((scripts/"server.py").is_file(), "缺少 MCP 入口，请安装完整版。")
            if antigravity:
                env["RONGDA_HOST"] = "antigravity"
            _stdio([*command, "server.py"], env, scripts, timeout, report, antigravity=antigravity)
        report["ok"] = True
    except ProbeError as exc:
        report.update(stage=stage, error=str(exc))
    except subprocess.TimeoutExpired:
        report.update(stage=stage, error=f"{stage.upper()} 自检超过 {timeout} 秒，可调大 RONGDA_CHECK_TIMEOUT 或设为 0。")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
        report.update(stage=stage, error=f"{stage.upper()} 无法启动或返回格式不正确，请检查本机依赖与安装文件。")
    return report
