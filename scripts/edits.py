"""Per-user, cross-process native editing. No credentials or document bytes in receipts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from pathlib import Path
import hashlib
import json
import os
import re
import random
import secrets
from functools import partial
import upload_core
import threading
import time

import auth
import control
import documents
import platform_store as store
import rdapi
from folder_download import component
from rdapi import check, permission, version, operation_log

BASE = "/doc/project/"
DONE = {"handed_off", "verified", "unchanged", "aborted", "not_started"}
SAVE = threading.Lock()
WORKERS = 4
PREUPLOAD = "preupload_cos"
PREUPLOAD_STATES = {"ready", "staging", "cos_ready", "preupload_failed"}
CHECKPOINTS = {"register_check", "register", "publish_check"}  # includes v1.5.22 journals
UNCERTAIN = {"acquiring","registering","releasing","submitting","unverified"}
EXTERNAL_STATES = {"ready","locked","staged","cos_ready","preupload_failed","conflict"}


def root():
    return store.state_dir() / "edits"


@contextmanager
def exclusive(path):
    """OS releases this guard on crash. Never leave a database transaction across HTTP."""
    with path.open("a+b") as f:
        if store.WINDOWS:
            import msvcrt
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ValueError("另一个编辑操作正在执行，请稍后查看状态") from None
        else:
            import fcntl
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("另一个编辑操作正在执行，请稍后查看状态") from None
        yield


def save(s, item=None, *, phase=None, **changes):
    with SAVE:
        if phase:
            s["stage"]=phase
        if item is not None:
            item.update(changes)
        folder = root() / s["session_id"]
        tmp = folder / "state.tmp"
        with tmp.open("w", encoding="utf8") as f:
            json.dump(s, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, folder / "state.json")


def load(sid):
    check(re.fullmatch(r"edit_[0-9a-f]{24}", sid), "编辑会话编号无效")
    path = root() / sid / "state.json"
    check(path.is_file(), "找不到本机编辑会话")
    s = json.loads(path.read_text("utf8"))
    check(s["session_id"] == sid, "编辑记录不一致")
    return s


def batch_items(s):
    """A durable in-flight selection, distinct from the full session journal."""
    if "batch_ids" not in s:
        return s["items"]
    ids=s["batch_ids"]
    check(isinstance(ids,list) and ids and all(type(i) is int and i>0 for i in ids)
          and len(set(ids))==len(ids),"会话提交范围异常，先核对原会话")
    wanted=set(ids)
    rows=[x for x in s["items"] if x["id"] in wanted]
    check([x["id"] for x in rows]==ids,"会话提交范围不匹配，禁止重放")
    return rows


def report(s, status, *, retry=False, selection=None, action_name=None):
    keys = ("id","parent","name","version","status","local_path","new_version","remark","crc64","message",
            "cloud_version","cloud_state","matches_upload","lock_time","origin_warning","cos_attempts",
            "preflight","reason","owner","lock_type","occupied_since","download_attempts",
            "resolution","closed_at","cloud_lock_time","same_lock","base_unchanged","external_close_allowed",
            "write_step","api_error")
    scope=batch_items(s) if selection is None else selection
    progress = {}
    rows=scope
    if status=="inspected":
        rows=s["items"]
    elif status=="existing_session":
        rows=[x for x in s["items"] if x["status"] not in DONE]
    if status=="inspected" or s.get("stage")=="partial" or len(scope)!=len(s["items"]):
        pending=[x for x in s["items"] if x["status"] not in DONE]
        progress["pending_file_ids"]=[x["id"] for x in pending]
        if s.get("stage")=="partial":
            progress["session_status"]="partial"
        if selection is not None or "batch_ids" in s:
            selected={x["id"] for x in scope}
            progress["selected_file_ids"]=[x["id"] for x in scope]
            progress["remaining"]=[rdapi.pick(x,"id","name","version","status","local_path")
                                   for x in pending if x["id"] not in selected]
            progress["operation"]=action_name or ("abort" if s.get("stage") in ("abort","abort_check") else "commit")
    if s.get("stage"):
        progress.update(stage=s["stage"], safe_to_retry=retry)
        if s["stage"] == PREUPLOAD:
            # Only temporary COS objects can exist here. No /doc/insert or version writes.
            progress.update(cloud_mutated=False, preuploaded=sum(x["status"]=="cos_ready" for x in scope),
                            to_upload=sum(x.get("changed",False) for x in scope))
        elif s["stage"] in CHECKPOINTS:
            progress.update(registered=sum(bool(x.get("target")) for x in scope),
                            to_upload=sum(x.get("changed",False) for x in scope),
                            publication_started=False)
    # A hint never authorizes a write or a handoff.
    action = {"completed":"done","aborted":"done","external_closed":"done","ready":"edit_local","partial":"edit_local","handed_off":"manual",
              "attention":"edit_status","blocked":"review","inspected":"review"}.get(status,"review")
    review=status in ("attention","inspected") and (
        s.get("stage")=="publish" or
        (s.get("stage") in CHECKPOINTS and not retry and (status=="inspected" or not can_resume(s))) or
        any(x["status"] in UNCERTAIN for x in s["items"]))
    if retry:
        action="commit_edit"
        progress["retry_scope"]="same_session_existing_authorization"
    # Permission to resume is only valid inside the unchanged, already authorized
    # request. An uncertain write needs reconciliation, not a second commit.
    progress.update(next_action=action,requires_user_approval=review,requires_manual_review=review)
    items=[]
    for x in rows:
        item=rdapi.pick(x,*keys)
        if not item.get("api_error"):
            item.pop("api_error",None)
        else:
            details=x["api_error"]
            progress.setdefault("errors",[]).append(dict(id=x["id"],**rdapi.pick(
                details,"endpoint","attempts","error_type","error_detail","request_id")))
        if x.get("cos_error") and x["status"] in ("preupload_failed","preupload_blocked"):
            item.update(x["cos_error"])
            progress.setdefault("errors",[]).append(dict(id=x["id"],**x["cos_error"]))
        elif x.get("cos_errors") and status=="inspected":
            item["last_cos_error"]=x["cos_errors"][-1]
        items.append(item)
    return dict(view="edit", draft_only=s.get("draft_only",False), queue_job=s.get("queue_job",""), logged_in=True, session_id=s["session_id"], status=status, project=s["project"],
                org_id=s["org"], project_id=s["pid"], **progress,
                items=items)


def actor(s, a):
    documents.verify(a)
    check(s["epoch"] == a.epoch and s["account"] == a.h["crmId"] and
          s["user"] == a.h["userId"], "账号或登录会话变化，停止操作，请人工核对锁")


def same_lock(s,x,st):
    return (st["state"] == "本地编辑" and st.get("lockType") == 0 and
            str(st.get("lockUserId")) == s["user"] and bool(x.get("lock_time")) and
            st.get("lockTime") == x["lock_time"])


def base_identity(s, x):
    return upload_core.FileIdentity(s["pid"],x["parent"],x["id"],x["doc"],x["name"],
                                    x["version"],x["rfs"],org=s["org"])


def evidence(s, x, a, *, locked=True, lookup=None):
    actor(s,a)
    r = (lookup or a).file(x["parent"], x["id"])
    check(version(r) == x["version"] and r.get("rfsId") == x["rfs"],
          f"VERSION_CONFLICT 基准 {x['version']}，云端 {version(r)}，保留本地稿")
    check(base_identity(s,x).matches(r), "文件身份或路径已变化")
    st = control.live(a,r)
    if locked:
        check(same_lock(s,x,st), "LOCK_CHANGED 蓝锁已丢失或已更换")
    actor(s,a)
    return r,st


def manual_open(name):
    # Best effort only. Another PC and saved-but-not-yet-uploaded copies are not visible.
    if not store.WINDOWS:
        return False
    import win32gui
    hits = []
    def inspect(hwnd, _):
        title = win32gui.GetWindowText(hwnd)
        if "智慧云编辑" in title and name.casefold() in title.casefold():
            hits.append(True)
        return True
    win32gui.EnumWindows(inspect, None)
    return bool(hits)


def guard(s,x,a,writing=True,*,checks=None,lookup=None):
    if writing:
        # Both are read-only. Join before taking fresh version and lock evidence.
        allowed = checks.submit(permission,a,dict(id=x["id"]),"file_upload")
        try:
            a.post(BASE+"docStatus",dict(ids=[x["id"]],doType=2))
        finally:
            allowed.result()
    row,st = evidence(s,x,a,lookup=lookup)
    if writing:
        check(st.get("auditStatus") not in (None,0,1,6,8), "审核状态不允许更新")
    check(not manual_open(x["name"]), "检测到同名智慧云编辑窗口，请先核对人工稿")
    return row


def headers(s):
    return dict(sourceName="项目文档",projectName=s["project"],paperFlag=False)


@contextmanager
def operation(org,pid):
    # The operation pool handles reads and publication. Each preupload attempt
    # opens a separate project connection and COS session.
    with documents.project(org,pid) as api, ThreadPoolExecutor(WORKERS) as workers, ThreadPoolExecutor(WORKERS) as checks:
        yield api, partial(parallel,api=api,workers=workers), checks


def lookups(api,items):
    targets={}
    for item in items:
        targets.setdefault(item["parent"],set()).add(item["id"])
    return upload_core.PhaseLookups(api,targets)


def waves(s,api,run,fn,*,selection=None):
    """Never retain page or lock data for items still waiting for a worker."""
    ok=True
    rows=batch_items(s) if selection is None else selection
    for start in range(0,len(rows),WORKERS):
        group=rows[start:start+WORKERS]
        if not run(s,group,partial(fn,lookup=lookups(api,group))):
            ok=False
    return ok


def parallel(s, items, fn, *, api, workers):
    def worker(x):
        try:
            actor(s,api)
            fn(s,x,api)
            actor(s,api)
            return True
        except Exception as exc:
            msg = str(exc)[:180] if isinstance(exc,(ValueError,RuntimeError)) else type(exc).__name__
            phase = x["status"]
            if phase not in DONE:
                if phase=="checked" and fn is acquire:
                    # No intent to send a lock request was persisted. This cannot own a lock.
                    phase="not_started"
                elif phase in ("acquiring","releasing","submitting"):
                    phase = "unverified"
                elif phase!="registering" and ("VERSION_CONFLICT" in msg or "LOCK_CHANGED" in msg or "文件身份" in msg):
                    phase = "conflict"
                save(s,x,status=phase,message=msg,api_error=getattr(exc,"api_error",None))
            return False
    # Drain every worker before deciding whether to roll back or advance.
    return all(list(workers.map(worker,items)))


def preflight(s,x,a,*,checks,lookup):
    fields={"preflight":"unknown","reason":"PREFLIGHT_FAILED"}
    try:
        _preflight(s,x,a,checks,lookup,fields)
    except Exception:
        save(s,x,**fields)
        raise


def _preflight(s,x,a,checks,lookup,fields):
    r = lookup.file(x["parent"],x["id"])
    fields.update(reason="IDENTITY_CHANGED")
    check(r["docName"] == x["name"] and not r.get("isLink") and r.get("docType",0)==0,
          "文件改名或不是可编辑原件")
    if version(r)!=x["version"]:
        fields.update(reason="VERSION_CONFLICT",cloud_version=version(r))
    check(version(r)==x["version"], f"VERSION_CONFLICT 基准 {x['version']}，云端 {version(r)}")
    check(x.get("expected_doc",r["docId"])==r["docId"],"排队文件身份已变化")
    check(r.get("rfsId") and r.get("docId"), "缺少文档或存储编号")
    check(base_identity(s,dict(x,doc=r["docId"],rfs=r["rfsId"])).matches(r), "文件身份或路径已变化")
    # A partial batch status is not proof that a file is free. Re-query such
    # rows individually and always obtain fresh individual evidence at acquire.
    fields.update(reason="STATUS_UNKNOWN",candidate_doc=r["docId"])
    ids=[fid for group in lookup.targets.values() for fid in group]
    states=lookup.once("states",lambda:control.states(a,ids))
    st=control.live(a,r,states[x["id"]])
    fields.update(cloud_state=st["state"],cloud_version=version(r))
    if st.get("lockState") is True:
        fields.update(occupancy(st))
        raise ValueError(f"无法取稿，{st.get('userName') or '占用人未返回'} · {st['state']}")
    check(st["state"]=="未锁定","无法确认锁状态，未取稿")
    fields.update(reason="NOT_WRITABLE")
    control.writable(a,r,st)
    fields.update(reason="LOCAL_EDITOR_OPEN")
    check(not manual_open(x["name"]), "已有人工编辑窗口")
    fields.update(reason="PERMISSION_UNCONFIRMED")
    allowed = checks.submit(permission,a,r,"file_upload")
    try:
        permission(a,r,"file_download")
    finally:
        allowed.result()
    save(s,x,doc=r["docId"],rfs=r["rfsId"],status="checked")


def blocked_preflight(s):
    rows=s["items"]
    docs=[x.get("doc") for x in rows if x.get("doc")]
    for x in rows:
        if x["status"]=="checked":
            if docs.count(x["doc"])>1:
                x.update(preflight="unknown",reason="DUPLICATE_TARGET",message="同一原稿重复，需去重")
            else:
                x.update(preflight="available",cloud_state="未锁定",message="预检通过，整批未加锁")
        x["status"]="not_started"
    save(s)
    counts={k:sum(x.get("preflight")==k for x in rows) for k in ("available","occupied","unknown")}
    wait=counts["occupied"]>0 and not counts["unknown"]
    return dict(report(s,"blocked"),summary=dict(total=len(rows),**counts),locks_acquired=0,
                reason="FILE_OCCUPIED" if wait else "PREFLIGHT_FAILED",
                next_action="wait_edit" if wait else "review",requires_user_approval=wait)


def occupancy(st):
    return dict(preflight="occupied",reason="FILE_OCCUPIED",owner=st.get("userName"),
                cloud_state=st["state"],lock_type=st.get("lockType"),occupied_since=st.get("lockTime"))


def download_locked(s,x,a,r,folder):
    # The underlying transfer already retries curl. Renew its URL once, never the lock.
    for attempt in (1,2):
        save(s,x,download_attempts=attempt)
        try:
            return Path(a.download(r,folder)["file"])
        except Exception as exc:
            transient=isinstance(exc,(TimeoutError,ConnectionError,rdapi.httpx.TransportError)) or (
                isinstance(exc,(RuntimeError,ValueError)) and re.search(
                    r"(?:curl 错误码 (?:6|7|18|28|35|52|55|56)|请求异常 (?:ConnectError|ReadError|\w*Timeout))$",str(exc)))
            if not transient or attempt==2:
                save(s,x,reason="DOWNLOAD_FAILED")
                raise
            time.sleep(1)
            r,_=evidence(s,x,a)
            check(not manual_open(x["name"]),"检测到人工编辑窗口")


def acquire(s,x,a):
    r,st = evidence(s,x,a,locked=False)
    if st.get("lockState") is True:
        save(s,x,**occupancy(st))
    control.writable(a,r,st)
    check(not manual_open(x["name"]), "已有人工编辑窗口")
    save(s,x,status="acquiring")
    actor(s,a)
    ok = a.post(BASE+"setDocLock",dict(docId=str(x["doc"]),projid=str(s["pid"]),
                                     logType=1,lockType="0",id=None),**headers(s))
    check(ok is True,"未确认取得蓝锁，需核查")
    r,st = evidence(s,x,a,locked=False)
    check(st["state"]=="本地编辑" and str(st.get("lockUserId"))==s["user"] and
          st.get("lockTime"), "无法确认本次蓝锁，请核查")
    save(s,x,status="locked",lock_time=st["lockTime"])
    folder = root()/s["session_id"]/str(x["id"])
    p = download_locked(s,x,a,r,folder)
    with p.open("rb") as f:
        digest=hashlib.file_digest(f,"sha256").hexdigest()
    evidence(s,x,a)
    save(s,x,status="ready",local_path=str(p),original=digest)


def release(s,x,a,final):
    guard(s,x,a,False)
    save(s,x,status="releasing",write_step="unlocking",phase="publish" if final=="unchanged" else None)
    actor(s,a)
    check(a.post(BASE+"setDocUnLock",dict(docId=x["doc"],logType=6),**headers(s)) is not False, "解锁未成功")
    _,st=evidence(s,x,a,locked=False)
    check(st["state"]=="未锁定","解锁后出现新的占用，请核查")
    save(s,x,status=final,cloud_state=st["state"],write_step="released",message="",api_error=None)


def cancel(s,x,a):
    release(s,x,a,"aborted")


def parse_files(files):
    check(isinstance(files,list) and files,"请提供一个或多个带版本的文件地址")
    parsed=[control.parse_address(url) for url in files]
    org,pid=parsed[0][:2]
    check(all(p[:2]==(org,pid) for p in parsed),"不同项目请分批编辑")
    check(len({p[3] for p in parsed})==len(parsed),"文件重复")
    items=[dict(id=i,parent=parent,name=component(name),version=v,status="checking")
           for _,_,parent,i,name,v in parsed]
    return org,pid,items


def _matches(api,org,pid,requested):
    wanted={(x["parent"],x["id"]) for x in requested}
    for path in root().glob("edit_*/state.json"):
        if not re.fullmatch(r"edit_[0-9a-f]{24}",path.parent.name):
            continue
        old=load(path.parent.name)
        if (old["org"],old["pid"],old["account"],old["user"],old["epoch"]) != (
                org,pid,api.h["crmId"],api.h["userId"],api.epoch):
            continue
        if any(x["status"] not in DONE and (x["parent"],x["id"]) in wanted for x in old["items"]):
            yield old


def _retire_unissued(s):
    """Old versions left pre-lock rows checked after a failed acquire. Caller owns busy."""
    if s.get("stage") or s.get("queue_job"):
        return
    for x in s["items"]:
        if x["status"] in ("checking","checked") and not x.get("lock_time") and not x.get("local_path"):
            save(s,x,status="not_started",message="未发出取锁请求，已结束")


def _signature(x):
    return x["parent"],x["id"],x["name"],x["version"]


def _combine(requested, reports, fresh=None):
    """Only combine receipts. Never move a draft or give a session rights over another."""
    if not reports:
        return fresh
    if not fresh and len(reports)==1 and len(reports[0]["items"])==len(requested):
        return reports[0]
    members={}
    sessions=[]
    for group in reports+([fresh] if fresh else []):
        new=group is fresh
        sid=group["session_id"]
        sessions.append(dict(session_id=sid,source="new" if new else "existing",
                             ids=[x["id"] for x in group["items"]],draft_only=group["draft_only"]))
        for row in group["items"]:
            members[row["id"]]=dict(row,session_id=sid,reused=not new,draft_only=group["draft_only"])
    base=dict(fresh or reports[0])
    if len(sessions)>1:
        base.pop("session_id",None)
        base.pop("draft_only",None)
    missing=[dict(x,status="not_started",reason="NO_SESSION") for x in requested
             if x["id"] not in members and not fresh]
    base.update(sessions=sessions,items=[members[x["id"]] for x in requested if x["id"] in members],
                reused=sum(len(r["items"]) for r in reports),requires_user_approval=True,
                next_action="review_existing")
    if missing:
        base["skipped"]=missing
    return base


def overlap_rows(found,requested):
    """A request may reuse a whole active group, never borrow a subset of its drafts."""
    wanted={_signature(x) for x in requested}
    groups=[]
    owners={}
    blocked=set()
    for old in found:
        active=[x for x in old["items"] if x["status"] not in DONE]
        keys={(x["parent"],x["id"]) for x in active}
        groups.append(keys)
        if not all(_signature(x) in wanted for x in active):
            blocked.update(keys)
        for x in active:
            key=x["parent"],x["id"]
            if key in owners:
                blocked.add(key)
            owners.setdefault(key,[]).append((old["session_id"],x["version"]))
    # A shared file also invalidates reuse of the rest of its group.
    for group in groups:
        if group & blocked:
            blocked.update(group)
    remaining,skipped=[],[]
    for x in requested:
        key=x["parent"],x["id"]
        if key not in blocked:
            remaining.append(x)
            continue
        refs=owners[key]
        versions="、".join(sorted({v for _,v in refs}))
        skipped.append(dict(x,status="not_started",reason="SESSION_OVERLAP",
                            blocking_session_ids=[sid for sid,_ in refs],previous_version=versions,
                            message=f"旧会话 {versions} 尚未结束，本次未取稿。请按会话编号核对。"))
    return remaining,skipped


def find_session(api,org,pid,requested,*,start=None,strict=False):
    """Reuse whole, independently verified sessions only. A subset cannot authorize a larger commit."""
    found=list(_matches(api,org,pid,requested))
    if not found:
        return start(requested) if start else None
    documents.verify(api)
    if start:
        remaining,skipped=overlap_rows(found,requested)
        if skipped:
            ids=list(dict.fromkeys(sid for item in skipped for sid in item["blocking_session_ids"]))
            if not remaining or strict:
                return dict(view="edit",logged_in=True,project=found[0]["project"],status="blocked",
                            reason="SESSION_OVERLAP",session_ids=ids,locks_acquired=0,
                            next_action="edit_status",requires_user_approval=False,
                            items=skipped+[dict(x,status="not_started",reason="STRICT_BATCH",
                                                message="要求整组取齐，本次未加锁") for x in remaining])
            # begin.lock still covers the second lookup. No locks or write rights
            # to the skipped groups are acquired or returned to the new session.
            result=find_session(api,org,pid,remaining,start=start)
            result["skipped"]=[*skipped,*result.get("skipped",[])]
            result["blocking_session_ids"]=ids
            if result["status"]=="ready":
                result.setdefault("locks_acquired",len(result["items"])-result.get("reused",0))
            return result
    wanted={_signature(x) for x in requested}
    covered=set()
    finished={}
    reports=[]
    def blocked(reason,message,**extra):
        return dict(view="edit",logged_in=True,project=found[0]["project"],status="blocked",
                    reason=reason,locks_acquired=0,next_action="edit_status",requires_user_approval=False,
                    items=[dict(x,status="not_started",message=message) for x in requested],**extra)
    with ExitStack() as guards:
        for old in sorted(found,key=lambda g:g["session_id"]):
            sid=old["session_id"]
            guards.enter_context(exclusive(root()/sid/"busy"))
            s=load(sid)
            actor(s,api)
            if start:
                _retire_unissued(s)
            active=[x for x in s["items"] if x["status"] not in DONE]
            if not active:
                continue
            group={_signature(x) for x in active}
            if not group<=wanted or covered & group:
                return blocked("SESSION_OVERLAP","请按完整会话核对，不能用部分文件代表整组",
                               session_ids=[g["session_id"] for g in found])
            if s.get("queue_job"):
                result=blocked("QUEUE_PENDING","排队任务尚未交接，请查排队进度",queue_job=s["queue_job"])
                result["next_action"]="list_edit_jobs"
                return result
            if s.get("stage") not in (None,"partial") or not all(x["status"]=="ready" for x in active):
                return blocked("CHECK_SESSION","原会话未结束，请按编号核实进度，勿重新取稿",session_id=sid)
            for x in active:
                try:
                    evidence(s,x,api)
                    local(s,x)
                    check(not manual_open(x["name"]),"检测到人工编辑窗口")
                except Exception as exc:
                    return blocked("SESSION_UNVERIFIED",str(exc)[:150] if isinstance(exc,ValueError)
                                   else "原锁或原稿无法核实",session_id=sid)
            reports.append(dict(report(s,"existing_session"),reason="EXISTING_SESSION",locks_acquired=0,
                                next_action="review_existing",requires_user_approval=True))
            covered.update(group)
            if s.get("stage")=="partial":
                for x in s["items"]:
                    if x["status"] in DONE and _signature(x) in wanted:
                        finished[_signature(x)]=dict(rdapi.pick(x,"id","name","version","status","new_version"),
                                                     session_id=sid)
        # An original group may be supplied again after a partial commit. Never
        # reacquire a released unchanged file just to recover the other drafts.
        for signature in covered:
            finished.pop(signature,None)
        requested=[x for x in requested if _signature(x) not in finished]
        remaining=[x for x in requested if _signature(x) not in covered]
        fresh=start(remaining) if remaining and start else None
        if fresh and fresh["status"]!="ready":
            if reports:
                if not strict and fresh.get("reason")=="FILE_OCCUPIED" and all(
                        x.get("preflight")=="occupied" for x in fresh["items"]):
                    result=_combine(requested,reports)
                    result["skipped"]=fresh["items"]
                    return result
                fresh["existing_sessions"]=reports
            return fresh
        result=_combine(requested,reports,fresh) if (reports or fresh) else None
        if result and finished:
            result["previously_finished"]=list(finished.values())
        return result


def begin(files, *, queue_job="", expected=None, sid=None, epoch=None, active=None, all_or_nothing=False,
          queue_occupied=False, queue_options=None):
    org,pid,items=parse_files(files)
    if expected:
        for x,f in zip(items,expected,strict=True):
            x["expected_doc"]=f["doc"]
    with operation(org,pid) as (a,run,checks):
        check(epoch is None or a.epoch==epoch, "登录变化，请重新排队")
        project=next((p["name"] for p in a.projects() if str(p["id"])==str(pid)),None)
        check(project,"项目不可见")
        sid=sid or "edit_"+secrets.token_hex(12)
        root().mkdir(parents=True,exist_ok=True,mode=0o700)
        def start(rows):
            s=dict(session_id=sid,queue_job=queue_job,org=org,pid=pid,account=a.h["crmId"],user=a.h["userId"],
                   epoch=a.epoch,project=project,items=rows)
            folder=root()/sid
            folder.mkdir(mode=0o700)
            with exclusive(folder/"busy"):
                return _begin_locked(s,rows,a,run,checks,active,all_or_nothing or bool(queue_job))
        with exclusive(root()/"begin.lock"):
            if queue_job:
                return start(items)
            result=find_session(a,org,pid,items,start=start,strict=all_or_nothing)
        # A file can become free immediately. Do not launch a competing worker
        # until the process-wide begin guard has been released.
        if queue_occupied:
            _enqueue(result,files,items,a,all_or_nothing,queue_options or {})
        return result


def _enqueue(result,files,items,api,strict,options):
    import edit_queue
    if result["status"] in ("ready","existing_session"):
        rows=result.get("skipped",[])
    elif result.get("reason")=="FILE_OCCUPIED":
        rows=result["items"]
    else:
        return
    ids={x["id"] for x in rows if x.get("reason")=="FILE_OCCUPIED" or
         (strict and x.get("preflight")=="available")}
    if not ids:
        return
    try:
        documents.verify(api)
        result["queue"]=edit_queue.start([url for x,url in zip(items,files) if x["id"] in ids],
                                         all_or_nothing=strict,expected_epoch=api.epoch,**options)
        if result["status"]=="blocked":
            result.update(next_action="list_edit_jobs",requires_user_approval=False)
    except Exception as exc:
        # A queue failure must never hide the newly acquired drafts.
        result["queue_error"]=str(exc)[:180] if isinstance(exc,ValueError) else type(exc).__name__
        if result["status"]=="blocked":
            result.update(next_action="list_edit_jobs",requires_user_approval=False)


def _begin_locked(s,items,a,run,checks,active,strict):
    save(s)
    passed=waves(s,a,run,partial(preflight,checks=checks))
    docs=[x.get("doc",x.get("candidate_doc")) for x in items]
    checked=[x for x in items if x["status"]=="checked"]
    occupied=[x for x in items if x.get("reason")=="FILE_OCCUPIED"]
    duplicates={doc for doc in docs if doc is not None and docs.count(doc)>1}
    can_split=not strict and checked and occupied and len(checked)+len(occupied)==len(items)
    if duplicates or (not passed and not can_split):
        if duplicates:
            for x,doc in zip(items,docs):
                if doc in duplicates:
                    x.update(preflight="unknown",reason="DUPLICATE_TARGET",status="not_started",
                             message="同一原稿重复，需去重")
        return blocked_preflight(s)
    if active and not active():
        for x in items:
            x.update(status="not_started")
        save(s)
        return report(s,"stopped")
    for x in occupied:
        x.update(status="not_started")
    save(s)
    ok=run(s,checked,acquire)
    if not ok:
        if all(x.get("reason")=="FILE_OCCUPIED" and x["status"]=="not_started" for x in items):
            return blocked_preflight(s)
        # Unknown lock ownership, permission/identity changes or an uncertain write
        # are never downgraded to an ordinary skip.
        recoverable=not strict and any(x["status"]!="ready" for x in checked) and all(
            x["status"]=="ready" or
            (x["status"]=="not_started" and x.get("reason")=="FILE_OCCUPIED") or
            (x["status"]=="locked" and x.get("reason")=="DOWNLOAD_FAILED") for x in checked)
        if recoverable:
            try:
                actor(s,a)
            except Exception:
                return report(s,"attention")
            failed=[x for x in checked if x["status"]=="locked"]
            if not run(s,failed,cancel):
                run(s,[x for x in checked if x["status"]=="ready"],cancel)
                return report(s,"attention")
        else:
            run(s,[x for x in checked if x["status"] in ("locked","ready")],cancel)
            return report(s,"attention")
    ready=[x for x in items if x["status"]=="ready"]
    if not ready:
        if all(x.get("reason")=="FILE_OCCUPIED" for x in items):
            return blocked_preflight(s)
        return report(s,"attention")
    if len(ready)==len(items):
        return report(s,"ready")
    skipped=[x for x in report(s,"ready")["items"] if x["status"]!="ready"]
    # Never let finish/abort operate on a skipped row, even after a process restart.
    s["items"]=ready
    save(s)
    return dict(report(s,"ready"),skipped=skipped,locks_acquired=len(ready))


def local(s,x):
    folder=root()/s["session_id"]/str(x["id"])
    p=folder/component(x["name"])
    check(p==Path(x["local_path"]) and p.is_file() and p.resolve()==p and p.stat().st_size,
          "本地稿缺失、为空或路径已变")
    check(not any(folder.glob("~$*")), "本地 Office 文件可能仍在编辑，请关闭后再提交")
    return p


def inspect_draft(s,x,a,*,checks,lookup,origins=None):
    row=guard(s,x,a,checks=checks,lookup=lookup)
    path=local(s,x)
    with path.open("rb") as f:
        digest=hashlib.file_digest(f,"sha256").hexdigest()
    if s.get("stage") in CHECKPOINTS | {PREUPLOAD}:
        check(digest==x["digest"],"本地稿与首次预传时不一致，停止续传，请核对原稿")
    if origins is not None and digest!=x["original"]:
        origins[x["id"]]=upload_core.guard_upload(a,row,path)
    save(s,x,digest=digest,changed=digest!=x["original"],message="",api_error=None)


def registration_fields(s,x,xb_type):
    return dict(docName=x["name"],docSize=x["size"],projId=s["pid"],updateBy=int(s["user"]),
                docPath=x["cos_key"],xbType=xb_type or 0,docDescript=x["remark"])


def known_registration(s,x):
    """Never infer a missing write receipt from a still-unchanged cloud version."""
    if not x.get("digest") or not x.get("original") or x["status"] in UNCERTAIN:
        return False
    if x.get("write_step") not in (None,"registered") or (x.get("write_step") and x["status"]!="staged"):
        return False
    changed=x["digest"]!=x["original"]
    if x.get("changed") is not changed:
        return False
    if not changed:
        return x["status"]=="ready" and "target" not in x and "payload" not in x
    if not all(x.get(k) for k in ("cos_key","md5","size")) or x.get("crc64")!="verified" or "remark" not in x:
        return False
    if x["status"]=="cos_ready":
        return s["stage"]!="publish_check" and "target" not in x and "payload" not in x
    p=x.get("payload")
    if x["status"]!="staged" or not isinstance(p,dict) or not x.get("target"):
        return False
    return str(x["target"])!=str(x["rfs"]) and p==dict(
        **registration_fields(s,x,p.get("xbType")),id=x["id"],docId=x["doc"],docRfs=x["target"])


def can_resume(s):
    if s.get("stage") in CHECKPOINTS:
        return all(known_registration(s,x) for x in batch_items(s))
    # Legacy "staging" also covered /doc/insert. Never infer replay safety from it.
    return s.get("stage")==PREUPLOAD and all(
        x["status"] in PREUPLOAD_STATES and "digest" in x and "target" not in x
        and (x["status"]!="cos_ready" or (x.get("cos_key") and x.get("md5") and x.get("size")))
        for x in batch_items(s))


def attempts_per_pass():
    value=os.getenv("RONGDA_COS_ATTEMPTS_PER_PASS","5")
    check(len(value)<=2 and value.isascii() and value.isdecimal() and 1<=int(value)<=20,
          "RONGDA_COS_ATTEMPTS_PER_PASS 须为 1～20 的整数")
    return int(value)


def backoff(index):
    # Keep the first four delays near 1, 2, 4, 8 seconds, with independent jitter.
    time.sleep(min(16,2**index)*random.uniform(.75,1.25))


def stage(s,x,a,*,origins,checks,limit,pass_no):
    """Run one bounded pass for one draft, retaining only safe error fields."""
    for attempt in range(limit):
        if attempt:
            backoff(attempt-1)
        # No pooled HTTPX handle from an earlier file for the STS/path requests.
        # rdapi.stage separately isolates the COS connection and signs a fresh object.
        phase="preupload_check"
        try:
            with documents.project(s["org"],s["pid"]) as api:
                row=guard(s,x,api,checks=checks)
                path=local(s,x)
                origin=origins.get(x["id"])
                if origin is not None:
                    origin.recheck(api,row,path)
                with upload_core.snapshot(path,x["digest"]) as (buf,size,md5):
                    save(s,x,status="staging",cos_attempts=x.get("cos_attempts",0)+1,message="")
                    phase="cos"
                    key,crc=rdapi.stage(api,path,buf,True)
                    phase="checkpoint"
                    save(s,x,status="cos_ready",cos_key=key,crc64=crc,size=size,md5=md5,
                         cos_error=None,message="")
            return
        except Exception as exc:
            if phase=="checkpoint":
                raise
            if isinstance(exc,rdapi.UploadBlocked) and exc.details.get("reason")=="CRC64_MISMATCH":
                phase="verify_crc64"
            issue=rdapi.cos_issue(exc,phase)
            if phase=="preupload_check" and not issue["retryable"]:
                raise
            # Persist the diagnostic before sleeping. Successful retries clear the
            # current error, but keep the journal for investigation after commit.
            entry=dict(issue,time=time.time(),pass_no=pass_no,attempt=attempt+1)
            status="preupload_failed" if issue["retryable"] else "preupload_blocked"
            save(s,x,status=status,cos_error=issue,cos_errors=[*x.get("cos_errors",[]),entry],
                 message=f"{issue['error_stage']} · {issue['error_type']} · {issue['error_detail']}")
            if not issue["retryable"]:
                raise rdapi.PreuploadError(issue) from None
    # Exhaustion is only deferrable while the lock, draft and version still match.
    last_check(s,x,a,origins=origins,checks=checks)


def preupload(s,a,run,checks,origins):
    """Serial transfers. A transport failure may defer a file, never a failed guard."""
    limit=attempts_per_pass()
    scope=batch_items(s)
    pending=[x for x in scope if x["changed"] and x["status"]!="cos_ready"]
    for pass_no in (1,2):
        if not pending:
            break
        if pass_no==2:
            backoff(2)
        deferred=[]
        upload=partial(stage,origins=origins,checks=checks,limit=limit,pass_no=pass_no)
        for x in pending:
            if not run(s,[x],upload):
                return report(s,"attention")
            if x["status"]=="preupload_failed":
                deferred.append(x)
        pending=deferred
    if pending:
        retry=can_resume(s) and waves(s,a,run,partial(last_check,origins=origins,checks=checks))
        return report(s,"attention",retry=retry)
    check(all(not x["changed"] or x["status"]=="cos_ready" for x in scope),
          "仍有修订稿未完成预传，禁止登记")
    if any(x.get("cos_errors") for x in scope):
        # Earlier files may have changed during backoff for a later one.
        if not waves(s,a,run,partial(last_check,origins=origins,checks=checks)):
            return report(s,"attention")
    return None


def register(s,x,a,*,origins,checks):
    if not x["changed"] or x["status"]=="staged":
        return
    check(x["status"]=="cos_ready","缺少预传结果")
    r,_=evidence(s,x,a)
    uid=int(s["user"])
    common=registration_fields(s,x,r.get("xbType"))
    save(s,x,status="registering",write_step="registering")
    info=a.post("/doc/insert",dict(**common,parentId=x["parent"],docSource=0,createBy=uid,
                                  validateName=False,docHashcode=x["md5"]))
    check(info.get("rfsId"),"未取得文件存储编号")
    save(s,x,status="staged",write_step="registered",target=info["rfsId"],
         payload=dict(**common,id=x["id"],docId=x["doc"],docRfs=info["rfsId"]))


def last_check(s,x,a,*,origins,checks,lookup=None):
    path=local(s,x)
    with path.open("rb") as f:
        check(hashlib.file_digest(f,"sha256").hexdigest()==x["digest"],"暂存后本地内容已变")
    row=guard(s,x,a,checks=checks,lookup=lookup)
    if x["status"]=="staged":
        check((row.get("xbType") or 0)==x["payload"]["xbType"],"登记后文档类型已变，请人工核实")
    origin=origins.get(x["id"])
    if origin is not None:
        origin.recheck(a,row,path)
    return origin


def matches(s,x,r):
    return bool(x.get("target") and base_identity(s,x).next_version(x["target"],x["size"]).matches(r))


def publish(s,x,a,*,origins,checks):
    origin=last_check(s,x,a,origins=origins,checks=checks)
    if not x["changed"]:
        return release(s,x,a,"unchanged")
    # The first durable write intent closes the entire batch to replay.
    save(s,x,status="submitting",write_step="unlocking",phase="publish")
    if origin is not None:
        origin.submitting(x["target"],x["size"],x["digest"])
    actor(s,a)
    check(a.post(BASE+"setDocUnLock",dict(docId=x["doc"],logType=6),**headers(s)) is not False, "解锁未成功")
    save(s,x,write_step="publishing")
    actor(s,a)
    check(a.post(BASE+"addDocVersion",x["payload"],sourceName="项目文档",projectName=s["project"]) is not False, "未确认新版，禁止自动重传")
    current=a.file(x["parent"],x["id"])
    check(matches(s,x,current),"未核实新版，禁止自动重传")
    warning=origin.published(current,x["digest"]) if origin is not None else {}
    st=control.live(a,current)
    save(s,x,status="verified",write_step="verified",new_version=version(current),cloud_state=st["state"],**warning,
         message="" if st["state"]=="未锁定" else "新版已核实，当前有占用或状态未知，不再解锁")


def select_pending(s,file_ids,abort):
    pending=[x for x in s["items"] if x["status"] not in DONE]
    if file_ids is not None:
        check(isinstance(file_ids,list) and file_ids and all(type(i) is int and i>0 for i in file_ids),
              "file_ids 需为非空正整数数组，请用取稿回执中的文件行 id")
        ids=set(file_ids)
        check(len(ids)==len(file_ids),"file_ids 不能重复")
        check(ids<={x["id"] for x in pending},"文件不属于本会话或已完成，请核对 pending_file_ids")
        pending=[x for x in pending if x["id"] in ids]
    if s.get("stage") in CHECKPOINTS | {PREUPLOAD,"abort_check"}:
        frozen=[x for x in batch_items(s) if x["status"]!="aborted"]
        check(frozen,"本轮没有可处理文件，请核对会话")
        if file_ids is not None:
            check([x["id"] for x in pending]==[x["id"] for x in frozen],
                  "此前操作中断，请按原 selected_file_ids 续传或放弃本轮，不能更换范围")
        return frozen
    check(pending,"已无待处理文件，请查 edit_status，勿重复操作")
    return pending


def can_finish_abort(s):
    # Never re-release a successfully retired file or an uncertain unlock.
    return s.get("stage")=="abort_check" and all(
        x["status"]=="aborted" or known_registration(s,x) for x in batch_items(s))


def start_batch(s,items,stage_name):
    # Write the phase and its exact scope together before any side effect.
    if len(items)!=len(s["items"]):
        s["batch_ids"]=[x["id"] for x in items]
    else:
        s.pop("batch_ids",None)
    s["stage"]=stage_name
    save(s)


def close_batch(s,items,*,abort=False):
    check(all(x["status"] in DONE for x in items),"本轮仍有文件未核实")
    partial=any(x["status"] not in DONE for x in s["items"])
    s.pop("batch_ids",None)
    s["stage"]="partial" if partial else ("abort" if abort else "completed")
    save(s)
    return report(s,"partial" if partial else ("aborted" if abort else "completed"),
                  selection=items,action_name="abort" if abort else "commit")


def external_evidence(s,x,r,st):
    """A released or superseded draft may be retired locally, never published by this path."""
    if (st["state"]!="未锁定" or not base_identity(s,x).same_file(r)
            or x["name"]!=r.get("docName") or not r.get("rfsId")):
        return False
    old,new=x["version"],version(r)
    return (base_identity(s,x).matches(r) or
            (bool(re.fullmatch(r"V\d+",new)) and int(new[1:])>int(old[1:])
             and str(r["rfsId"])!=str(x["rfs"])))


def close_external(s,items):
    """Explicit, session-wide acknowledgement. Never call release, register or publish."""
    check(not s.get("queue_job") and all(x["status"] in EXTERNAL_STATES for x in items),
          "仍有未核实的写入或排队任务，不能仅结束本地记录")
    proof=[]
    with documents.project(s["org"],s["pid"]) as api:
        actor(s,api)
        for x in items:
            r=api.file(x["parent"],x["id"])
            check(base_identity(s,x).same_file(r),"原文件身份已变，不能结束记录")
            st=control.live(api,r)
            check(external_evidence(s,x,r,st),"仍有锁或无法确认原文件已在外部处理，未结束记录")
            proof.append((x,version(r),r["rfsId"]))
        actor(s,api)
    # 'handed_off' is terminal even for older clients sharing this journal.
    now=time.time()
    for x,v,ref in proof:
        x["before_external_close"]=rdapi.pick(x,"status","message")
        x.update(status="handed_off",resolution="external_closed",closed_at=now,cloud_version=v,
                 closed_ref=ref,cloud_state="未锁定",message="已在外部处理，仅结束本地记录，保留本地稿")
    s.update(closed_stage=s.get("stage"),stage="external_closed")
    s.pop("batch_ids",None)
    save(s)
    return report(s,"external_closed")


def finish(session_id, *, abort=False, remark="", remarks=None, queue_job="", file_ids=None, external_only=False):
    s=load(session_id)
    with exclusive(root()/session_id/"busy"):
        s=load(session_id)
        check(s.get("queue_job","")==queue_job or (abort and not queue_job and queue_recoverable(s)),
              "排队保留中，用 claim_edit_job 接手或 cancel_edit_job 取消")
        if external_only:
            check(external_only is True and abort and file_ids is None and not queue_job,
                  "仅本地收尾须明确放弃整个会话，不传 file_ids")
            pending=[x for x in s["items"] if x["status"] not in DONE]
            check(pending,"会话已经结束")
            return close_external(s,pending)
        items=select_pending(s,file_ids,abort)
        checkpoint=s.get("stage") in CHECKPOINTS
        if abort:
            resuming_abort=s.get("stage")=="abort_check"
            check(s.get("stage")!="publish" and (not checkpoint or can_resume(s))
                  and (not resuming_abort or can_finish_abort(s)),
                  "登记或提交结果未核实，请人工核对版本和锁，不自动解锁")
            checked_abort=checkpoint or resuming_abort
            eligible=items if checked_abort else [x for x in items if x["status"] in PREUPLOAD_STATES | {"locked","preupload_blocked"}]
            check(eligible and (file_ids is None or len(eligible)==len(items)),
                  "无可自动释放的会话项或选定项存在异常，请查 edit_status，勿重复操作")
            with operation(s["org"],s["pid"]) as (api,run,_):
                if checked_abort:
                    # Check the entire frozen selection before the first unlock.
                    # release() repeats the individual lock check immediately before writing.
                    for x in items:
                        guard(s,x,api,False)
                start_batch(s,items,"abort_check" if checked_abort else "abort")
                run(s,eligible,cancel)
            if not all(x["status"] in DONE for x in items):
                return report(s,"attention")
            return close_batch(s,items,abort=True)
        check(not s.get("draft_only"),"本会话只改不传，请保留本地稿并用 abort_edit 释放锁")
        resume=can_resume(s)
        check(resume or (s.get("stage") in (None,"partial") and "batch_ids" not in s and
                         all(x["status"]=="ready" for x in s["items"] if x["status"] not in DONE)),
              "不是可提交或可续传的会话，先查 edit_status，不重复提交")
        remarks={} if remarks is None else remarks
        check(isinstance(remarks,dict) and set(remarks)<={str(x["id"]) for x in items},
              "逐项说明请用文件行 ID 字符串作为键")
        for x in items:
            value=remarks.get(str(x["id"]),remark)
            if resume:
                # A pre-v1.5.20 COS-only checkpoint may have a 15–50 character log.
                # It has not reached /doc/insert yet. Require an explicit shorter replacement.
                if not checkpoint and len(x["remark"])>rdapi.OPERATION_LOG_LIMIT:
                    check(isinstance(value,str) and value.strip(),
                          f"旧会话日志过长，请为文件 {x['id']} 提供最多 {rdapi.OPERATION_LOG_LIMIT} 字的说明")
                    x["remark"]=operation_log(value)
                else:
                    check(not value or operation_log(value)==x["remark"],"续传必须沿用原操作日志")
            else:
                x["remark"]=operation_log(value)
        with operation(s["org"],s["pid"]) as (a,run,checks):
            # Keep checks at both boundaries. Only the read-only whole-batch checks
            # coalesce directory pages. Stage, publish and readback use fresh rows.
            origins={}
            def write_step(fn):
                # Drain the in-flight group, never start another after an uncertain write.
                task=partial(fn,origins=origins,checks=checks)
                return all(run(s,items[i:i+WORKERS],task) for i in range(0,len(items),WORKERS))
            if not waves(s,a,run,partial(inspect_draft,origins=origins,checks=checks),selection=items):
                return report(s,"blocked",selection=items)
            if not checkpoint:
                start_batch(s,items,PREUPLOAD)
                stopped=preupload(s,a,run,checks,origins)
                if stopped is not None:
                    return stopped
            start_batch(s,items,"register_check")
            if not write_step(register):
                if any(x["status"]=="registering" for x in items):
                    save(s,phase="register")
                return report(s,"attention")
            save(s,phase="publish_check")
            if not waves(s,a,run,partial(last_check,origins=origins,checks=checks)):
                return report(s,"attention")
            ok=write_step(publish)
            return close_batch(s,items) if ok else report(s,"attention")


def status(session_id="", *, addresses=None):
    if addresses is not None:
        check(not session_id,"会话编号与文件地址请二选一")
        org,pid,items=parse_files(addresses)
        with documents.project(org,pid) as api:
            return find_session(api,org,pid,items) or dict(status="not_found",sessions=[],next_action="review")
    if not session_id:
        active=[]
        account=str(auth.load()["crmId"])
        for path in root().glob("edit_*/state.json"):
            s=load(path.parent.name)
            if s["account"]!=account:
                continue
            count=sum(x["status"] not in DONE for x in s["items"])
            if count:
                active.append(dict(session_id=s["session_id"],project=s["project"],queue_job=s.get("queue_job",""),pending=count))
        return dict(status="local",sessions=active)
    s=load(session_id)
    if can_resume(s) or s.get("stage") in CHECKPOINTS | {"abort_check"}:
        # Checkpoint data from a running worker must not invite another commit.
        with exclusive(root()/session_id/"busy"):
            return inspect_status(load(session_id))
    return inspect_status(s)


def inspect_status(s):
    retry=can_resume(s)
    scope=batch_items(s)
    selected={x["id"] for x in scope}
    pending=[x for x in s["items"] if x["status"] not in DONE]
    external=bool(pending) and not s.get("queue_job")
    releasable=bool(scope) and (retry or can_finish_abort(s) or (s.get("stage") in (None,"partial",PREUPLOAD) and
        all(x["status"] in PREUPLOAD_STATES | {"locked","preupload_blocked"} for x in scope)))
    with documents.project(s["org"],s["pid"]) as a:
        check(s["account"]==a.h["crmId"] and s["user"]==a.h["userId"],"账号不匹配")
        if s["epoch"]!=a.epoch or s.get("queue_job"):
            external=releasable=retry=False
        for x in s["items"]:
            try:
                r=a.file(x["parent"],x["id"])
                st=control.live(a,r)
                x.update(cloud_version=version(r),cloud_state=st["state"],matches_upload=matches(s,x,r),
                         cloud_lock_time=st.get("lockTime"),same_lock=same_lock(s,x,st),
                         base_unchanged=base_identity(s,x).matches(r))
                if x["id"] in selected and x["status"] not in DONE:
                    if not (x["same_lock"] and x["base_unchanged"]) or (releasable and manual_open(x["name"])):
                        retry=releasable=False
                if x["status"] not in DONE:
                    x["external_close_allowed"]=(s["epoch"]==a.epoch and not s.get("queue_job") and
                        x["status"] in EXTERNAL_STATES and external_evidence(s,x,r,st))
                    external=external and x["external_close_allowed"]
                if s["epoch"]!=a.epoch:
                    x["message"]="登录会话已变化，仅供核对"
                elif x["status"] not in DONE:
                    if x["matches_upload"]:
                        x["message"]="当前版本匹配本次预传，禁止重复提交"
                    elif version(r)!=x["version"] or r.get("rfsId")!=x.get("rfs"):
                        x["message"]="云端版本已变化，请保留本地稿，不要重传或解锁"
                    elif not same_lock(s,x,st):
                        x["message"]="无法确认原蓝锁，请核对客户端，不要提交或解锁"
            except Exception as e:
                if x["id"] in selected and x["status"] not in DONE:
                    retry=releasable=False
                if x["status"] not in DONE:
                    external=False
                x.update(cloud_state="无法核实",message=type(e).__name__)
        if retry:
            with ThreadPoolExecutor(1) as checks:
                for x in scope:
                    try:
                        row=guard(s,x,a,checks=checks)
                        if x["status"]=="staged":
                            check((row.get("xbType") or 0)==x["payload"]["xbType"],"登记后文档类型已变，请人工核实")
                        path=local(s,x)
                        with path.open("rb") as f:
                            check(hashlib.file_digest(f,"sha256").hexdigest()==x["digest"],"本地稿已变化，停止续传")
                        if x["changed"]:
                            upload_core.guard_upload(a,row,path)
                    except Exception as exc:
                        x["message"]=str(exc)[:180] if isinstance(exc,ValueError) else type(exc).__name__
                        retry=False
    result=report(s,"inspected",retry=retry)
    result.update(can_abort=releasable,can_close_external=external)
    if releasable and s.get("stage")=="abort_check":
        result.update(next_action="confirm_abort",requires_user_approval=True)
    if external:
        result.update(next_action="confirm_external_close",requires_user_approval=True)
    if not pending:
        result["next_action"]="done"
    return result


def queue_recoverable(s):
    import edit_queue
    return edit_queue.jobs(s["queue_job"])["status"]=="attention"


def handoff(sid, job, manual, draft_only=False):
    load(sid)
    with exclusive(root()/sid/"busy"):
        s=load(sid)
        check(s.get("queue_job")==job and all(x["status"]=="ready" for x in s["items"]),
              "会话已变化，请核对状态")
        with operation(s["org"],s["pid"]) as (a,run,checks):
            check(waves(s,a,run,partial(inspect_draft,checks=checks)),"接手时版本或锁已变化，请核对会话")
        check(not any(x["changed"] for x in s["items"]),"副本已修改，请人工核对")
        s["queue_job"]=""
        s["draft_only"]=draft_only
        if manual:
            for x in s["items"]:
                x.update(status="handed_off",message="请本人在荣大客户端本地编辑并负责解锁")
                x.pop("local_path",None)
        save(s)
        return report(s,"handed_off" if manual else "ready")
