"""User-level Rongda installer. Entry point shared by humans and local agents."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "scripts"))

import setup_payload as payload
import setup_runtime as core

MANIFEST = payload.MANIFEST
HOSTS = MANIFEST["hosts"]
LITE = "full" not in payload.FILES


def candidates():
    if LITE:
        return ["cli"]
    import setup_hosts, setup_kimi
    result = setup_hosts.detect()
    if (Path.home()/".gemini/config").is_dir() or shutil.which("agy"):
        result.append("antigravity")
    if setup_kimi.detect():
        result.append("kimi-work")
    return result


def selection(args, detected):
    if args.cli_only or LITE:
        if args.config or (args.host and args.host not in ("cli", "auto")):
            raise ValueError("仅 CLI 模式不能注册 MCP 宿主。")
        return ["cli"], "cli"
    if args.config:
        return ["generic"], "config"
    if args.host and args.host != "auto":
        hosts = list(dict.fromkeys(n.strip() for n in args.host.split(",")))
        if hosts == ["manual"]:
            hosts = ["generic"]
        if not set(hosts) <= HOSTS.keys() or ("cli" in hosts and len(hosts) > 1):
            raise ValueError("请用 --host 指定一个或多个已支持的宿主，或单独使用 --cli-only。")
        return hosts, "explicit"
    hint = os.environ.get("RONGDA_INSTALL_HOST")
    if hint:
        if hint not in HOSTS:
            raise ValueError("未知的 RONGDA_INSTALL_HOST。")
        return [hint], "environment"
    if os.environ.get("CODEX_THREAD_ID") and "codex" in detected:
        return ["codex"], "session"
    if len(detected) == 1:
        return detected, "single_candidate"
    return [], "ambiguous"


def resolve_root(args, hosts):
    if args.target:
        return args.target.expanduser().resolve()
    parent = Path(os.environ.get("LOCALAPPDATA") or Path.home()/".local/share")
    if args.isolated:
        if len(hosts) != 1:
            raise ValueError("--isolated 需要指定一个宿主。")
        return (parent / "Rongda/hosts" / hosts[0]).resolve()
    shared = Path(MANIFEST["shared_root"]).expanduser().resolve()
    if hosts == ["kimi-work"] and sys.platform == "win32":
        import setup_kimi
        return setup_kimi.existing_root(shared, (parent / "Rongda/hosts/kimi-work").resolve())
    return shared


def ag_config():
    return Path.home()/".gemini/config"


def inspect_host(name, root, config):
    if name == "cli":
        return {"status": "current" if (root/"scripts/rongda.py").is_file() else "absent"}
    if name == "antigravity":
        import setup_antigravity as ag
        base = ag_config()
        directory = base/"plugins/rongda"
        ag._check_target(directory)
        current = base/"mcp_config.json"
        if directory.exists():
            item = ag._config((directory/"mcp_config.json").read_bytes())["mcpServers"]["agent"]
            if any(item.get(k) != v for k,v in core.launch(root).items()):
                return {"status": "conflict", "reason": "插件已关联其他核心，未切换。"}
        if current.exists():
            raw = current.read_bytes()
            if ag.migrate(raw, root/"scripts/server.py") != raw:
                return {"status": "migrate", "config": str(current)}
        if not directory.exists():
            return {"status": "absent"}
        data = json.loads((directory/"plugin.json").read_bytes())
        return {"status": "current" if data.get("version")==core.installed(root).get("version") else "refresh",
                "config": str(directory)}
    if name == "kimi-work":
        import setup_kimi
        return setup_kimi.inspect(root)
    import setup_hosts
    return setup_hosts.inspect(name,core.launch(root),config)


def previous_links(root, detected, known):
    """Older installers never wrote an inventory. Match only identifiable entries."""
    found = set(known)
    if not LITE:
        for name in detected:
            try:
                if name == "antigravity":
                    import setup_antigravity as ag
                    settings = ag_config() / "mcp_config.json"
                    if settings.is_file():
                        entry = ag._config(settings.read_bytes()).get("mcpServers", {}).get("rongda", {})
                        if isinstance(entry, dict) and (entry.get("args") or [None])[-1] == core.launch(root)["args"][-1]:
                            found.add(name)
                if inspect_host(name,root,None)["status"] in ("current","refresh"):
                    found.add(name)
            except (OSError,ValueError,TypeError,KeyError):
                continue
    return sorted(found)


def register(name, root, args):
    if name == "cli":
        return {"status": "current", "command": core.launch(root)["command"],
                "script": str(root / "scripts/rongda.py")}
    if name not in payload.TEMPLATES:
        import setup_hosts
        return setup_hosts.register(name,core.launch(root),args.config,args.replace)
    import base64
    with tempfile.TemporaryDirectory() as folder:
        src = Path(folder)
        for key, value in payload.TEMPLATES[name].items():
            path = src/key
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(base64.b64decode(value) if key.endswith(".png") else value.encode())
        if name == "kimi-work":
            import setup_kimi
            node_info = setup_kimi.ensure_node_runtime(replace=args.replace)
            if node_info.get("status") != "ready":
                raise ValueError("未找到可运行的 node.exe，已中止插件注册，核心已保留。")
            entry = setup_kimi.register(root,src,replace=args.replace)
            entry["node_runtime"] = node_info
            if entry["status"] != "manual" and not setup_kimi.verify_launcher(root, entry, payload.TEMPLATES[name]):
                entry["status"] = "attention"
            return entry
        import setup_antigravity as ag
        ag.HERE = src
        agy = shutil.which("agy")
        version, changed, backup = ag.install(root, ag_config(), validator=agy)
        if inspect_host(name, root, None)["status"] != "current":
            raise ValueError("Antigravity 插件回读未通过。")
        return {"status": "registered" if changed or backup else "unchanged", "version":version,
                "plugin": str(ag_config() / "plugins/rongda"), "server": "rongda_agent",
                "validated":bool(agy), "backup":str(backup) if backup else None}


def run(args):
    if args.action == "manifest":
        return MANIFEST
    if args.rollback_antigravity:
        if LITE:
            raise ValueError("请使用通用包撤回插件。")
        import setup_antigravity as ag
        settings = ag_config() / "plugins/rongda/mcp_config.json"
        ag._check_target(settings.parent)
        if not settings.exists():
            raise ValueError("未找到荣大插件。")
        server = ag._config(settings.read_bytes())["mcpServers"]["agent"]
        previous_root = Path(server["args"][-1]).parent.parent
        archive = ag.rollback(ag_config())
        if (previous_root/core.STATE).is_file() and server == {**core.launch(previous_root), "env":server["env"]}:
            with core.exclusive(previous_root):
                state = core.registry(previous_root)
                state["hosts"].pop("antigravity", None)
                core.write_json(previous_root / core.STATE, state)
        return {"status":"rolled_back","archive":str(archive)}
    detected = candidates()
    hosts, why = selection(args, detected)
    result = {"status":"detected", "package_version":MANIFEST["version"], "detected":detected,
              "selected":hosts,"selection":why,"python":sys.version.split()[0],"platform":sys.platform}
    if not hosts and args.isolated:
        raise ValueError("请同时指定 --host 和 --isolated。")
    root = resolve_root(args,hosts)
    if root == ROOT or root == ROOT / "scripts":
        raise ValueError("请从下载目录运行安装器，并使用独立的安装位置。")
    current = core.installed(root)
    state = core.registry(root)
    result.update(root=str(root), installed=current or None, linked_hosts=sorted(state["hosts"]))
    if current and current["version"] != MANIFEST["version"]:
        result["linked_hosts"] = previous_links(root,detected,state["hosts"])
        result["scope_note"] = "列出记录中和本机可识别的入口，旧版自定义配置可能不在其中。"
    if args.action == "detect":
        return result
    if args.action == "doctor" and why in ("ambiguous", "single_candidate") and state["hosts"]:
        hosts = result["selected"] = [n for n in state["hosts"] if n in HOSTS and n != "cli"]
        if not hosts and "cli" in state["hosts"]:
            hosts = result["selected"] = ["cli"]
        result["selection"] = "inventory"
    if not hosts:
        return dict(result,status="needs_selection",options=list(HOSTS),
                    next_step="请确认要接入哪个助手。确认前不写入任何配置。")
    if sys.platform not in MANIFEST["platforms"] or sys.version_info < (3,11):
        raise ValueError("请使用 Windows 或 macOS 和 Python 3.11 以上版本。")
    profile = "cli" if hosts == ["cli"] else "full"
    sidebar = "antigravity" in hosts
    result.update(profile=profile, modules=MANIFEST["profiles"][profile], hosts={})
    for name in hosts:
        if sys.platform not in HOSTS[name].get("platforms", MANIFEST["platforms"]):
            raise ValueError(HOSTS[name]["name"]+" 暂不支持当前系统。")
        config = args.config
        if name == "generic" and args.action == "doctor" and not config:
            config = state["hosts"].get(name,{}).get("config")
        result["hosts"][name] = inspect_host(name,root,config)
    if args.action == "doctor":
        check = core.probe(root,cli_only=profile=="cli",antigravity=sidebar)
        if "kimi-work" in result["hosts"]:
            import setup_kimi
            setup_kimi.verify_launcher(root, result["hosts"]["kimi-work"], payload.TEMPLATES["kimi-work"])
        ok = check["ok"] and all(v["status"]=="current" for v in result["hosts"].values())
        return dict(result, status="verified" if ok else "attention", probe=check)
    item = result["hosts"].get("kimi-work")
    if item:
        import setup_kimi
        node = item["node_runtime"] = setup_kimi.node_plan()
        if node["status"] == "missing":
            item.update(status="unavailable", reason="未找到可运行的 node.exe，请先安装 Node.js。")
        elif node["status"] == "replace" and not args.replace:
            item.update(status="conflict", reason="Kimi Work 的 node.exe 无法运行。核对后可用 --replace 备份替换。")
    try:
        op = core.action(current, MANIFEST["version"], profile, upgrade=args.upgrade, repair=args.repair)
    except ValueError as exc:
        return dict(result, status="blocked", error=str(exc))
    if item and item["status"] != "unavailable":
        desired = current["version"] if op=="reuse" else MANIFEST["version"]
        if setup_kimi.needs_replace(root,payload.TEMPLATES["kimi-work"],desired):
            item.update(status="conflict", reason="插件源需要替换，请先核对原文件及版本。")
    blocked = [name for name, info in result["hosts"].items() if info["status"]=="unavailable"
               or (info["status"]=="conflict" and not args.replace)]
    if blocked:
        return dict(result,status="blocked",blocked=blocked,next_step="原配置保留，请核对目标宿主和冲突条目。")
    result["core_action"] = op
    if args.action == "plan" or args.dry_run:
        return dict(result,status="planned")
    with core.exclusive(root):
        if core.installed(root) != current:
            raise ValueError("目标核心已发生变化，请重新检测。")
        state = core.registry(root)
        if op == "upgrade":
            for linked in result["linked_hosts"]:
                if linked in HOSTS:
                    state["hosts"].setdefault(linked, {"adapter":HOSTS[linked]["adapter"]})
        report = core.deploy(ROOT,root,payload,profile,op,sidebar)
        result.update(probe=report, installed=core.installed(root))
        for name in hosts:
            try:
                entry = register(name,root,args)
            except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                reason = str(exc) if isinstance(exc, ValueError) else "配置写入或宿主验证失败。"
                result["hosts"][name] = {"status":"failed","reason":reason}
                return dict(result,status="partial",next_step="核心自检已通过。请逐项核对失败和待接入的助手。")
            result["hosts"][name] = entry
            # Keep a local inventory, never the contents of a host's config.
            if entry["status"] not in ("manual", "attention"):
                state["hosts"][name] = {"adapter": HOSTS[name]["adapter"]}
                if name == "generic" and args.config:
                    state["hosts"][name]["config"] = str(args.config.expanduser().resolve())
            state["version"] = report["version"]
            result["linked_hosts"] = sorted(state["hosts"])
            core.write_json(root/core.STATE,state)
    pending = [k for k,v in result["hosts"].items() if v["status"]=="manual"]
    if any(v["status"] == "attention" for v in result["hosts"].values()):
        return dict(result,status="attention",pending=pending,next_step="核心自检已通过，请核对宿主启动结果与插件安装记录。")
    if pending:
        return dict(result,status="manual",pending=pending,next_step="按对应宿主说明完成手动接入。")
    return dict(result,status="verified",next_step="CLI 已通过自检。" if profile=="cli" else
                "本机核心和注册配置已核验。请重载所选助手的连接，再在助手内调用 rongda_help 验证。")


def describe(result):
    labels = {"detected":"环境检测", "planned":"安装预览", "verified":"本机验证通过",
              "manual":"等待手动接入", "blocked":"保留现有配置", "needs_selection":"请选择助手",
              "attention":"需要检查", "partial":"部分完成", "error":"未完成", "rolled_back":"插件已撤回"}
    status = result["status"]
    print("荣大 Agent", result.get("package_version", ""), "·", labels.get(status,status))
    if result.get("error"):
        print(result["error"])
    if result.get("root"):
        print("安装目录", result["root"])
    if result.get("installed"):
        print("已装版本", result["installed"]["version"], " · 关联入口", "、".join(result["linked_hosts"]) or "暂无记录")
    if result.get("scope_note"):
        print(result["scope_note"])
    if status in ("detected","needs_selection"):
        print("检测到", "、".join(result["detected"]) or "暂无可识别的助手")
        print("可选入口", "、".join(HOSTS))
        print("指定助手示例  python install.py install --host codex")
    if result.get("core_action"):
        print("核心", {"create":"新建运行环境","reuse":"复用已有环境","extend":"补装 MCP",
                       "repair":"修复同版","upgrade":"升级共享核心"}[result["core_action"]])
    if result.get("probe"):
        check = result["probe"]
        print("本机自检",check.get("error") or ("CLI 正常" + (f' · {check["tools"]} 个 MCP 工具' if check["mcp"] else "")))
    for name, item in result.get("hosts",{}).items():
        print(HOSTS[name]["name"]," ".join(filter(None, [item.get("reason"), item.get("next_step")])) or
              {"registered":"已注册","unchanged":"已接入","current":"已就绪","manual":"需要手动接入"}.get(item["status"],item["status"]))
        if item.get("source"):
            print("插件源",item["source"])
        if item.get("mcpServers"):
            print(json.dumps({"mcpServers":item["mcpServers"]},ensure_ascii=False,indent=2))
        if item.get("backup"):
            print("原配置备份",item["backup"])
        if item.get("node_runtime",{}).get("provisioned"):
            print("Node 运行器", "已部署 node.exe 到 Kimi Work 可见的", item["node_runtime"]["path"])
        elif item.get("node_runtime",{}).get("status") in ("copy","replace"):
            print("Node 运行器计划部署到", item["node_runtime"]["path"])
        if item.get("node_runtime",{}).get("backup"):
            print("原 Node 运行器备份", item["node_runtime"]["backup"])
        if item.get("launcher_probe",{}).get("ok"):
            launch = item["launcher_probe"]
            print("本机启动器自检", f'已通过 · {launch["tools"]} 个工具 · 当前会话仍需验证')
        if item.get("last_host_failure"):
            event = item["last_host_failure"]
            print("宿主最近一次失败记录", event["time"], event["reason"])
    if result.get("next_step"):
        print(result["next_step"])
    if result.get("archive"):
        print("撤回备份",result["archive"])


def main():
    parser = argparse.ArgumentParser(description="荣大 Agent 安装与本机检查")
    parser.add_argument("action", nargs="?", default="install",
                        choices=["detect", "plan", "install", "doctor", "manifest"])
    host = parser.add_mutually_exclusive_group()
    host.add_argument("--host",help="如 codex、antigravity、kimi-code、kimi-work、cursor、generic，多个以逗号分隔")
    host.add_argument("--cli-only",action="store_true",help="仅命令行和技能")
    host.add_argument("--config",type=Path, help="仅合并指定的 MCP JSON 文件")
    host.add_argument("--rollback-antigravity",action="store_true")
    location = parser.add_mutually_exclusive_group()
    location.add_argument("--target",type=Path)
    location.add_argument("--isolated",action="store_true",help="此助手使用独立核心")
    parser.add_argument("--replace",action="store_true",help="允许切换已有宿主入口")
    parser.add_argument("--upgrade",action="store_true",help="允许升级旧核心，可能影响共用它的助手")
    parser.add_argument("--repair",action="store_true",help="重新安装当前版本的托管文件及依赖")
    parser.add_argument("--dry-run",action="store_true")
    parser.add_argument("--json",action="store_true",help="输出单行 JSON")
    args=parser.parse_args()
    if args.rollback_antigravity and (args.action != "install" or args.dry_run):
        parser.error("撤回不能与检测或预演合用。")
    try:
        result = run(args)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        result = {"status":"error", "error":str(exc) if isinstance(exc, (ValueError,RuntimeError))
                  else "本机安装未完成。请检查 Python、软件源及目录写入权限。"}
    if args.json or args.action == "manifest":
        print(json.dumps(result,ensure_ascii=False,indent=None if args.json else 2))
    else:
        describe(result)
    if result.get("status") in {"error","blocked","partial","attention","needs_selection","manual"}:
        return 2
    return 0


if __name__=="__main__":
    sys.exit(main())
