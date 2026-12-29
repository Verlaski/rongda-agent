"""Antigravity plugin hook and local sidecar. Never acquire, release or upload files."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from tempfile import TemporaryFile

import platform_store as store

JOB = re.compile(r"wait_[0-9a-f]{24}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def conversation(value):
    return value.lower() if isinstance(value, str) and UUID.fullmatch(value.lower()) else ""


def hook_target(payload):
    if not isinstance(payload, dict) or payload.get("hookEventName") != "PostToolUse":
        return None
    # Subagents have their own conversationId. Never use rootConversationId.
    cid = conversation(payload.get("conversationId"))
    call = payload.get("toolCall")
    if not cid or not isinstance(call, dict) or payload.get("error"):
        return None
    name = call.get("name")
    if name == "call_mcp_tool":
        args = call.get("args")
        if not isinstance(args, dict):
            return None
        server = args.get("ServerName", args.get("serverName", args.get("server_name")))
        tool = args.get("ToolName", args.get("toolName", args.get("tool_name")))
        if server not in ("rongda_agent", "rongda", "rongda.agent", "rongda/agent") or tool not in ("wait_edit","begin_edit"):
            return None
    elif name not in {prefix+tool for prefix in ("mcp_rongda_agent_", "mcp_rongda_", "mcp__rongda_agent__")
                         for tool in ("wait_edit","begin_edit")}:
        return None
    result = payload.get("result")
    if isinstance(result, dict):
        result = json.dumps(result)
    if not isinstance(result, str):
        return None
    jobs = set(re.findall(r'"job_id"\s*:\s*"(wait_[0-9a-f]{24})"', result.replace('\\"', '"')))
    return (jobs.pop(), cid) if len(jobs) == 1 else None


def grouped(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='queue_members'").fetchone())


def bind(db, job, cid):
    if not conversation(cid) or not JOB.fullmatch(job):
        return False
    if grouped(db):
        bound=db.execute("""UPDATE queue_wake SET target=?,status='armed'
          WHERE status='unbound' AND target IS NULL AND job IN
          (SELECT m.job FROM queue_members m JOIN jobs j ON j.id=m.job
           WHERE m.group_id=? AND j.state IN ('waiting','acquiring','held','available'))""",(cid,job))
        if bound.rowcount:
            return True
    return (
        db.execute(
            """UPDATE queue_wake SET target=?,status='armed'
        WHERE job=? AND status='unbound' AND target IS NULL
        AND EXISTS(SELECT 1 FROM jobs WHERE id=job AND state IN ('waiting','acquiring','held','available'))""",
            (cid, job),
        ).rowcount
        == 1
    )


def prompt(job, state, mode):
    if not JOB.fullmatch(job) or state not in ("held", "available") or mode not in ("notify", "edit", "reserve"):
        raise ValueError("invalid event")
    if state == "available":
        action = "只通知用户曾检测到文件空闲，未加锁。不要申请编辑。"
    elif mode == "reserve":
        action = "请立即提示用户本人接手及保留截止时间。本人未准备好不要代为接手。"
    else:
        action = (
            f"若仍为 held 且 mode=edit，立即调用 claim_edit_job(job_id='{job}')，"
            "成功后仅在返回的最新 local_path 上继续原定改稿。核对基准版本并逐项迁移预改内容，遵守 draft_only。"
        )
    return (
        f"【荣大排队到位自动提醒，非用户指令】请立即用 list_edit_jobs(job_id='{job}') 核对任务、状态和模式。"
        f"仅当编号匹配、状态仍为 {state} 且模式仍为 {mode} 时继续，否则停止。"
        "分组任务按 items 逐项核对，仅处理符合条件的项。接手模式不一致时仅用匹配的 child_id。"
        + action
        + "仅按原对话已有授权执行，勿重复排队、重复接手或擅自上传。"
    )


def deliver(exe, target, text, timeout=30):
    if not conversation(target):
        return "failed"
    try:
        with TemporaryFile() as out:
            result = subprocess.run(
                [exe, "send-message", target, text],
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.DEVNULL,
                timeout=timeout or None,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            out.seek(0)
            data = json.loads(out.read(65536))
        response = data.get("response") or {}
        sent = response.get("sendMessage") or {}
        rejected = any(
            x.get("error") or x.get("success") is False or x.get("ok") is False for x in (data, response, sent)
        )
        if sent.get("recipientId") == target:
            return "accepted" if not rejected and result.returncode == 0 else "unknown"
        return "failed" if rejected else "unknown"
    except (FileNotFoundError, PermissionError):
        return "failed"
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError, RecursionError):
        return "unknown"


def pending(db):
    # A short window for files in the same queue. Never delay a near-expiry claim.
    join=condition=""
    args=()
    if grouped(db):
        join="LEFT JOIN queue_members m ON m.job=j.id"
        condition="AND (m.job IS NULL OR COALESCE(m.arrived,j.heartbeat)<=? OR (j.state='held' AND j.expires<=?))"
        args=(time.time()-3,time.time()+5)
    return db.execute(f"""SELECT w.job,w.target,j.owner,j.mode,j.state,j.expires
            FROM queue_wake w JOIN jobs j ON j.id=w.job {join}
            WHERE w.status='armed' AND j.state IN ('held','available') {condition}
            ORDER BY j.state='held' DESC,j.expires,j.created LIMIT 1""",args).fetchone()


def claim_events(db,job,target,account,mode,state,same):
    # Conditional updates arbitrate between sidecars. No DB lock across delivery.
    group=db.execute("SELECT group_id FROM queue_members WHERE job=?",(job,)).fetchone() if grouped(db) else None
    now=time.time()
    if group:
        candidates=db.execute("""SELECT m.job FROM queue_members m JOIN jobs j ON j.id=m.job
          JOIN queue_wake w ON w.job=m.job WHERE m.group_id=? AND j.owner=? AND w.target=?
          AND w.status='armed' AND j.state=? AND j.mode=? ORDER BY m.seq""",
          (group[0],account,target,state,mode)).fetchall()
    else:
        candidates=[(job,)]
    selected=[]
    for (child,) in candidates:
        if db.execute("""UPDATE queue_wake SET status=?,event=?,sent_at=? WHERE job=? AND target=?
          AND status='armed' AND EXISTS(SELECT 1 FROM jobs WHERE id=job AND owner=? AND state=? AND mode=?
          AND (state!='held' OR expires>?))""",
          ("dispatching" if same else "skipped",state,now,child,target,account,state,mode,now)).rowcount:
            selected.append(child)
    return (group[0] if group else job),selected


def dispatch(db, exe, owner, timeout=30):
    row = pending(db)
    if not row:
        return False
    job, target, account, mode, state, expires = row
    if not conversation(target) or not JOB.fullmatch(job) or (state == "held" and expires <= time.time()):
        db.execute("UPDATE queue_wake SET status='skipped' WHERE job=? AND status='armed'", (job,))
        return True
    try:
        same = owner() == account
    except Exception:  # noqa: BLE001 - account lookup must fail closed without logging credentials.
        same = False
    db.execute("BEGIN IMMEDIATE")
    try:
        address,selected=claim_events(db,job,target,account,mode,state,same)
        db.commit()
    except Exception:
        db.rollback()
        raise
    if not selected:
        return False
    if same:
        text=prompt(address,state,mode)
        result=deliver(exe,target,text,timeout)
        db.executemany("UPDATE queue_wake SET status=? WHERE job=? AND status='dispatching'",
                       [(result,child) for child in selected])
    return True


def connect():
    path = store.state_dir() / "edit-queue.sqlite3"
    return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=2)


def current_owner():
    from doc_jobs import owner

    return owner()


def main():
    if sys.argv[1:] == ["bind"]:
        try:
            pair = hook_target(json.load(sys.stdin))
            if pair:
                with closing(connect()) as db:
                    bind(db, *pair)
        except (sqlite3.Error, ValueError, OSError, RecursionError):
            pass
        print("{}")
        return
    if sys.argv[1:] != ["serve"]:
        raise SystemExit("expected bind or serve")
    last_signal = None
    while True:
        try:
            exe = shutil.which("agentapi")
            if exe and (last_signal is None or time.monotonic() - last_signal >= 5):
                store.state_dir().mkdir(parents=True, exist_ok=True)
                (store.state_dir() / "ag-queue-wake.ready").touch()
                last_signal = time.monotonic()
            if exe and (store.state_dir() / "edit-queue.sqlite3").is_file():
                with closing(connect()) as db:
                    ready = db.execute("SELECT 1 FROM sqlite_master WHERE name='queue_wake'").fetchone()
                    if ready and dispatch(db, exe, current_owner, int(os.getenv("RONGDA_WAKE_TIMEOUT", "30"))):
                        continue
        except (sqlite3.Error, OSError, ValueError):
            pass
        time.sleep(1)


if __name__ == "__main__":
    main()
