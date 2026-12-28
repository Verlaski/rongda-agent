"""Per-user, cross-process native editing. No credentials or document bytes in receipts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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


def save(s, item=None, **changes):
    with SAVE:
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


def report(s, status, *, retry=False):
    keys = ("id","parent","name","version","status","local_path","new_version","remark","crc64","message",
            "cloud_version","cloud_state","matches_upload","lock_time","origin_warning","cos_attempts",
            "preflight","reason","owner","lock_type","occupied_since")
    progress = {}
    if s.get("stage"):
        progress.update(stage=s["stage"], safe_to_retry=retry)
        if s["stage"] == PREUPLOAD:
            # Only temporary COS objects can exist here. No /doc/insert or version writes.
            progress.update(cloud_mutated=False, preuploaded=sum(x["status"]=="cos_ready" for x in s["items"]),
                            to_upload=sum(x.get("changed",False) for x in s["items"]))
    # A hint never authorizes a write or a handoff.
    action = {"completed":"done","aborted":"done","ready":"edit_local","handed_off":"manual",
              "attention":"edit_status","blocked":"review","inspected":"review"}.get(status,"review")
    review=status in ("attention","inspected") and (
        s.get("stage") in ("register","publish") or
        any(x["status"] in ("registering","releasing","submitting","unverified") for x in s["items"]))
    if retry:
        action="commit_edit"
        progress["retry_scope"]="same_session_existing_authorization"
    # Permission to resume is only valid inside the unchanged, already authorized
    # request. An uncertain write needs reconciliation, not a second commit.
    progress.update(next_action=action,requires_user_approval=review,requires_manual_review=review)
    items=[]
    for x in s["items"]:
        item=rdapi.pick(x,*keys)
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


def waves(s,api,run,fn):
    """Never retain page or lock data for items still waiting for a worker."""
    ok=True
    for start in range(0,len(s["items"]),WORKERS):
        group=s["items"][start:start+WORKERS]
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
                if phase in ("acquiring","releasing","submitting"):
                    phase = "unverified"
                elif "VERSION_CONFLICT" in msg or "LOCK_CHANGED" in msg or "文件身份" in msg:
                    phase = "conflict"
                save(s,x,status=phase,message=msg)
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
    fields.update(reason="STATUS_UNKNOWN")
    ids=[fid for group in lookup.targets.values() for fid in group]
    states=lookup.once("states",lambda:control.states(a,ids))
    st=control.live(a,r,states[x["id"]])
    fields.update(cloud_state=st["state"],cloud_version=version(r))
    if st.get("lockState") is True:
        fields.update(preflight="occupied",reason="FILE_OCCUPIED",owner=st.get("userName"),
                      lock_type=st.get("lockType"),occupied_since=st.get("lockTime"))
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


def acquire(s,x,a):
    r,st = evidence(s,x,a,locked=False)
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
    p = Path(a.download(r,folder)["file"])
    with p.open("rb") as f:
        digest=hashlib.file_digest(f,"sha256").hexdigest()
    evidence(s,x,a)
    save(s,x,status="ready",local_path=str(p),original=digest)


def release(s,x,a,final):
    guard(s,x,a,False)
    save(s,x,status="releasing")
    actor(s,a)
    check(a.post(BASE+"setDocUnLock",dict(docId=x["doc"],logType=6),**headers(s)) is not False, "解锁未成功")
    _,st=evidence(s,x,a,locked=False)
    check(st["state"]=="未锁定","解锁后出现新的占用，请核查")
    save(s,x,status=final,cloud_state=st["state"])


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


def find_session(api,org,pid,requested):
    """Bind only the exact local set, within one login. Never inherit a lock by account alone."""
    found=list(_matches(api,org,pid,requested))
    if not found:
        return None
    documents.verify(api)
    def signature(rows):
        return {(x["parent"],x["id"],x["name"],x["version"]) for x in rows}
    def blocked(reason,message,**extra):
        return dict(view="edit",logged_in=True,project=found[0]["project"],status="blocked",
                    reason=reason,locks_acquired=0,next_action="edit_status",requires_user_approval=False,
                    items=[dict(x,status="not_started",message=message) for x in requested],**extra)
    if len(found)!=1 or signature(found[0]["items"])!=signature(requested):
        return blocked("SESSION_OVERLAP","与未完成会话部分重合，请核对原会话",
                       session_ids=[s["session_id"] for s in found])
    sid=found[0]["session_id"]
    with exclusive(root()/sid/"busy"):
        s=load(sid)
        actor(s,api)
        if s.get("queue_job"):
            result=blocked("QUEUE_PENDING","排队任务尚未交接，请查排队进度",queue_job=s["queue_job"])
            result["next_action"]="list_edit_jobs"
            return result
        if s.get("stage") or not all(x["status"]=="ready" for x in s["items"]):
            return blocked("CHECK_SESSION","原会话未结束，请按编号核实进度，勿重新取稿",session_id=sid)
        for x in s["items"]:
            try:
                evidence(s,x,api)
                local(s,x)
                check(not manual_open(x["name"]),"检测到人工编辑窗口")
            except Exception as exc:
                return blocked("SESSION_UNVERIFIED",str(exc)[:150] if isinstance(exc,ValueError)
                               else "原锁或原稿无法核实",session_id=sid)
        return dict(report(s,"existing_session"),reason="EXISTING_SESSION",locks_acquired=0,
                    next_action="review_existing",requires_user_approval=True)


def begin(files, *, queue_job="", expected=None, sid=None, epoch=None, active=None):
    org,pid,items=parse_files(files)
    if expected:
        for x,f in zip(items,expected,strict=True):
            x["expected_doc"]=f["doc"]
    with operation(org,pid) as (a,run,checks):
        check(epoch is None or a.epoch==epoch, "登录变化，请重新排队")
        project=next((p["name"] for p in a.projects() if str(p["id"])==str(pid)),None)
        check(project,"项目不可见")
        sid=sid or "edit_"+secrets.token_hex(12)
        s=dict(session_id=sid,queue_job=queue_job,org=org,pid=pid,account=a.h["crmId"],user=a.h["userId"],
               epoch=a.epoch,project=project,items=items)
        folder=root()/sid
        root().mkdir(parents=True,exist_ok=True,mode=0o700)
        with exclusive(root()/"begin.lock"):
            if not queue_job:
                existing=find_session(a,org,pid,items)
                if existing is not None:
                    return existing
            folder.mkdir(mode=0o700)
            with exclusive(folder/"busy"):
                return _begin_locked(s,items,a,run,checks,active)


def _begin_locked(s,items,a,run,checks,active):
    save(s)
    if not waves(s,a,run,partial(preflight,checks=checks)) or len({x.get("doc") for x in items})!=len(items):
        return blocked_preflight(s)
    if active and not active():
        for x in items:
            x.update(status="not_started")
        save(s)
        return report(s,"stopped")
    if not run(s,items,acquire):
        run(s,[x for x in items if x["status"] in ("locked","ready")],cancel)
        return report(s,"attention")
    return report(s,"ready")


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
    if s.get("stage")==PREUPLOAD:
        check(digest==x["digest"],"本地稿与首次预传时不一致，停止续传，请核对原稿")
    if origins is not None and digest!=x["original"]:
        origins[x["id"]]=upload_core.guard_upload(a,row,path)
    save(s,x,digest=digest,changed=digest!=x["original"],message="")


def can_resume(s):
    # Legacy "staging" also covered /doc/insert. Never infer replay safety from it.
    return s.get("stage")==PREUPLOAD and all(
        x["status"] in PREUPLOAD_STATES and "digest" in x and "target" not in x
        and (x["status"]!="cos_ready" or (x.get("cos_key") and x.get("md5") and x.get("size")))
        for x in s["items"])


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
    pending=[x for x in s["items"] if x["changed"] and x["status"]!="cos_ready"]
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
    check(all(not x["changed"] or x["status"]=="cos_ready" for x in s["items"]),
          "仍有修订稿未完成预传，禁止登记")
    if any(x.get("cos_errors") for x in s["items"]):
        # Earlier files may have changed during backoff for a later one.
        if not waves(s,a,run,partial(last_check,origins=origins,checks=checks)):
            return report(s,"attention")
    return None


def register(s,x,a,*,origins,checks):
    if not x["changed"]:
        return
    check(x["status"]=="cos_ready","缺少预传结果")
    r,_=evidence(s,x,a)
    uid=int(s["user"])
    common=dict(docName=x["name"],docSize=x["size"],projId=s["pid"],updateBy=uid,docPath=x["cos_key"],
                xbType=r.get("xbType") or 0,docDescript=x["remark"])
    save(s,x,status="registering")
    info=a.post("/doc/insert",dict(**common,parentId=x["parent"],docSource=0,createBy=uid,
                                  validateName=False,docHashcode=x["md5"]))
    check(info.get("rfsId"),"未取得文件存储编号")
    save(s,x,status="staged",target=info["rfsId"],
         payload=dict(**common,id=x["id"],docId=x["doc"],docRfs=info["rfsId"]))


def last_check(s,x,a,*,origins,checks,lookup=None):
    path=local(s,x)
    with path.open("rb") as f:
        check(hashlib.file_digest(f,"sha256").hexdigest()==x["digest"],"暂存后本地内容已变")
    row=guard(s,x,a,checks=checks,lookup=lookup)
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
    if origin is not None:
        origin.submitting(x["target"],x["size"],x["digest"])
    # Durable intent before release. No I/O or model turn between the two writes.
    save(s,x,status="submitting")
    actor(s,a)
    check(a.post(BASE+"setDocUnLock",dict(docId=x["doc"],logType=6),**headers(s)) is not False, "解锁未成功")
    check(a.post(BASE+"addDocVersion",x["payload"],sourceName="项目文档",projectName=s["project"]) is not False, "未确认新版，禁止自动重传")
    current=a.file(x["parent"],x["id"])
    check(matches(s,x,current),"未核实新版，禁止自动重传")
    warning=origin.published(current,x["digest"]) if origin is not None else {}
    st=control.live(a,current)
    save(s,x,status="verified",new_version=version(current),cloud_state=st["state"],**warning,
         message="" if st["state"]=="未锁定" else "新版已核实，当前有占用或状态未知，不再解锁")


def finish(session_id, *, abort=False, remark="", remarks=None, queue_job=""):
    s=load(session_id)
    with exclusive(root()/session_id/"busy"):
        s=load(session_id)
        check(s.get("queue_job","")==queue_job or (abort and not queue_job and queue_recoverable(s)),
              "排队保留中，用 claim_edit_job 接手或 cancel_edit_job 取消")
        items=s["items"]
        if abort:
            eligible=[x for x in items if x["status"] in PREUPLOAD_STATES | {"locked","staged","preupload_blocked","registering"}]
            check(eligible,"无可自动释放的会话项，请查 edit_status，勿重复操作")
            s["stage"]="abort"
            save(s)
            with operation(s["org"],s["pid"]) as (_,run,_):
                run(s,eligible,cancel)
            return report(s,"aborted" if all(x["status"] in DONE for x in items) else "attention")
        check(not s.get("draft_only"),"本会话只改不传，请保留本地稿并用 abort_edit 释放锁")
        resume=can_resume(s)
        check(resume or ("stage" not in s and all(x["status"]=="ready" for x in items)),
              "不是可提交或可续传的会话，先查 edit_status，不重复提交")
        remarks={} if remarks is None else remarks
        check(isinstance(remarks,dict) and set(remarks)<={str(x["id"]) for x in items},
              "逐项说明请用文件行 ID 字符串作为键")
        for x in items:
            value=remarks.get(str(x["id"]),remark)
            if resume:
                # A pre-v1.5.20 COS-only checkpoint may have a 15–50 character log.
                # It has not reached /doc/insert yet. Require an explicit shorter replacement.
                if len(x["remark"])>rdapi.OPERATION_LOG_LIMIT:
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
            if not waves(s,a,run,partial(inspect_draft,origins=origins,checks=checks)):
                return report(s,"blocked")
            s["stage"]=PREUPLOAD
            save(s)
            stopped=preupload(s,a,run,checks,origins)
            if stopped is not None:
                return stopped
            # Commit the no-replay boundary before the first registration request.
            s["stage"]="register"
            save(s)
            if not write_step(register) or not waves(s,a,run,partial(last_check,origins=origins,checks=checks)):
                return report(s,"attention")
            s["stage"]="publish"
            save(s)
            ok=write_step(publish)
            if ok:
                s["stage"]="completed"
                save(s)
            return report(s,("completed" if ok else "attention"))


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
    if can_resume(s):
        # Checkpoint data from a running worker must not invite another commit.
        with exclusive(root()/session_id/"busy"):
            return inspect_status(load(session_id))
    return inspect_status(s)


def inspect_status(s):
    retry=can_resume(s)
    with documents.project(s["org"],s["pid"]) as a:
        check(s["account"]==a.h["crmId"] and s["user"]==a.h["userId"],"账号不匹配")
        for x in s["items"]:
            try:
                r=a.file(x["parent"],x["id"])
                st=control.live(a,r)
                x.update(cloud_version=version(r),cloud_state=st["state"],matches_upload=matches(s,x,r))
                if retry:
                    retry=(same_lock(s,x,st) and base_identity(s,x).matches(r) and s["epoch"]==a.epoch)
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
                retry=False
                x.update(cloud_state="无法核实",message=type(e).__name__)
        if retry:
            with ThreadPoolExecutor(1) as checks:
                for x in s["items"]:
                    try:
                        row=guard(s,x,a,checks=checks)
                        path=local(s,x)
                        with path.open("rb") as f:
                            check(hashlib.file_digest(f,"sha256").hexdigest()==x["digest"],"本地稿已变化，停止续传")
                        if x["changed"]:
                            upload_core.guard_upload(a,row,path)
                    except Exception as exc:
                        x["message"]=str(exc)[:180] if isinstance(exc,ValueError) else type(exc).__name__
                        retry=False
    return report(s,"inspected",retry=retry)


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
