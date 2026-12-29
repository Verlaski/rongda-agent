"""Local wait jobs. Only the worker polls. SQLite arbitrates cancellation vs handoff."""
from contextlib import closing, contextmanager
from pathlib import Path
import json
import secrets
import sqlite3
import subprocess
import sys
import time

import control
import doc_jobs
import documents
import edits
import platform_store as store
from rdapi import check, version

ACTIVE = ('waiting', 'acquiring', 'held', 'cancelling', 'releasing', 'claiming')
MODES = ('notify', 'reserve', 'edit')


@contextmanager
def database():
    home = store.state_dir()
    home.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(home / "edit-queue.sqlite3", isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, owner TEXT, mode TEXT, state TEXT, files TEXT,
            created REAL, deadline REAL, hold INTEGER, expires REAL, sid TEXT,
            message TEXT, notification TEXT, heartbeat REAL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS options (
            job TEXT PRIMARY KEY, draft_only INTEGER, checked REAL, snapshot TEXT, tick INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS queue_wake(
            job TEXT PRIMARY KEY REFERENCES jobs(id), target TEXT, status TEXT NOT NULL,
            event TEXT, sent_at REAL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS queue_members(
            group_id TEXT, job TEXT PRIMARY KEY, seq INTEGER, arrived REAL, UNIQUE(group_id,seq))""")
        yield db


def lookup(db, job, owner):
    r = db.execute("SELECT * FROM jobs WHERE id=? AND owner=?", (job, owner)).fetchone()
    check(r, "当前登录会话无此排队任务")
    return r


def move(db, job, old, new, **fields):
    fields.update(state=new, heartbeat=time.time())
    cols = ','.join(k+'=?' for k in fields)
    return db.execute(f'UPDATE jobs SET {cols} WHERE id=? AND state=?',
                      (*fields.values(), job, old)).rowcount == 1


def summary(r):
    d = dict(job_id=r['id'], mode=r['mode'], status=r['state'],
             items=[dict(id=f['id'], name=f['name'], version=f['version']) for f in json.loads(r['files'])],
             notification=r['notification'], message=r['message'], hold_seconds=r['hold'])
    for name in ('deadline', 'expires'):
        if r[name]:
            d[name] = time.strftime('%Y-%m-%d %H:%M:%S %z', time.localtime(r[name]))
    if r['state'] in ('attention','claimed','handed_off') and r['sid'] and (edits.root()/r['sid']/'state.json').is_file():
        d['session_id'] = r['sid']
    if r['state'] in ACTIVE and time.time()-r['heartbeat'] > 120:
        d['warning'] = '后台长时间未报告进度，先核对编辑会话和云端锁，勿重复排队'
        if r['state'] in ('acquiring','cancelling'):
            d['next_action']='cancel_edit_job'
            if r['sid'] and (edits.root()/r['sid']/'state.json').is_file():
                d['session_id']=r['sid']
    if r['state']=='held':
        d['next_action']='claim_edit_job'
    with database() as conn:
        opt=conn.execute("SELECT * FROM options WHERE job=?",(r['id'],)).fetchone()
        route=conn.execute("SELECT status,event FROM queue_wake WHERE job=?",(r['id'],)).fetchone()
    if route:
        state=route["status"]
        if state in ("unbound","armed") and r["state"] not in ("waiting","acquiring","held","available"):
            state="skipped"
        try:
            online=0<=time.time()-(store.state_dir()/"ag-queue-wake.ready").stat().st_mtime<15
        except OSError:
            online=False
        d["conversation_wake"]={"status":state,"event":route["event"],"online":online}
        if not online and state=="armed":
            d["wake_hint"]="未检测到 Antigravity 提醒服务心跳，请检查插件是否已加载并主动查看进度。"
        if state=="unbound":
            d["wake_hint"]="等待宿主绑定发起对话。请用 list_edit_jobs 复查，未绑定时请安排原对话跟进。"
    d.update(view="queue",logged_in=True,timeout=round(r["deadline"]-r["created"]) if r["deadline"] else 0,
             draft_only=bool(opt and opt["draft_only"]),tick=opt["tick"] if opt else 0,
             heartbeat_at=time.strftime("%H:%M:%S",time.localtime(r["heartbeat"])))
    if opt and opt['snapshot']:
        d['checkpoint']=json.loads(opt['snapshot'])
    if r["state"]=="waiting":
        d["options"]="可调整总时长、保留时间，或改为仅提醒、本人占位、Agent 编辑、只改不传。"
    if r["state"]=="waiting" and r["mode"]=="edit":
        d["next_action"]="先告知用户期限、可选模式和只改不传；立即 prepare_edit_draft 并预改。接手后按最新稿迁移，不直接上传预改稿。"
    return d


def members(db, group, owner):
    return db.execute("""SELECT j.* FROM queue_members m JOIN jobs j ON j.id=m.job
                       WHERE m.group_id=? AND j.owner=? ORDER BY m.seq""",(group,owner)).fetchall()


def group_summary(group, rows):
    from collections import Counter
    parts=[summary(r) for r in rows]
    counts=Counter(p["status"] for p in parts)
    first=next((p for state in ("held","waiting","acquiring","claiming","releasing","cancelling",
                                 "attention","available") for p in parts if p["status"]==state),parts[0])
    result=dict(first,job_id=group,grouped=True,counts=dict(counts),active=any(k in ACTIVE for k in counts),
                items=[],tick=sum(p["tick"] for p in parts))
    for key in ("session_id","checkpoint","expires"):
        result.pop(key,None)
    for p in parts:
        info={k:p[k] for k in ("mode","status","message","deadline","expires","session_id","draft_only",
                               "conversation_wake","warning","next_action","notification") if k in p}
        result["items"].append(dict(p["items"][0],child_id=p["job_id"],**info))
    if counts["held"]:
        result["expires"]=min(p["expires"] for p in parts if p["status"]=="held")
    result["message"]="逐份到位，同组可一次接手当前已取得的文件。未到位的继续等待。"
    if not result["active"] and len(counts)>1:
        result.update(status="partial",message="已结束，请逐份核对结果。")
    return result


def jobs(job_id=''):
    owner = doc_jobs.owner()
    with database() as db:
        if job_id:
            rows=members(db,job_id,owner)
            return group_summary(job_id,rows) if rows else summary(lookup(db,job_id,owner))
        rows=db.execute("""SELECT j.*,m.group_id FROM jobs j LEFT JOIN queue_members m ON j.id=m.job
                           WHERE j.owner=? ORDER BY j.created DESC""",(owner,))
        items=[]
        seen=set()
        for r in rows:
            group=r['group_id']
            if group:
                if group in seen:
                    continue
                seen.add(group)
                parts=members(db,group,owner)
                if len(items)<20 or any(p["state"] in ACTIVE for p in parts):
                    items.append(group_summary(group,parts))
            elif r['state'] in ACTIVE or len(items)<20:
                items.append(summary(r))
        return dict(items=items)


def launch(job):
    flags = (dict(creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
             if store.WINDOWS else dict(start_new_session=True))
    subprocess.Popen([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), job],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags)


def start(files, mode='edit', timeout=10800, hold_seconds=600, draft_only=False, *, wake_origin=None, all_or_nothing=False, expected_epoch=None):
    check(mode in MODES and type(timeout) is int and timeout>=0 and
          type(hold_seconds) is int and hold_seconds>0, '等待秒数须非负，保留秒数须为正整数')
    check(not draft_only or mode=='edit','只改不传限 Agent 编辑模式')
    check(isinstance(files,list) and files, '请传同项目完整文件地址数组')
    parsed=[control.parse_address(u) for u in files]
    org,pid=parsed[0][:2]
    check(all(p[:2]==(org,pid) for p in parsed) and len({p[3] for p in parsed})==len(files),
          '请按项目分组并去重')
    owner=doc_jobs.owner()
    targets=[]
    with documents.project(org,pid) as a:
        check(expected_epoch is None or a.epoch==expected_epoch,"登录变化，未排队")
        for _,_,parent,i,name,v in parsed:
            row=a.file(parent,i)
            check(row['docName']==name and not row.get('isLink') and version(row)==v,
                  '排队前文件或版本已变化，请刷新目录确认原件')
            targets.append(dict(org=org,pid=pid,id=i,parent=parent,name=name,doc=row['docId'],version=v))
    keys={(org,pid,f['doc']) for f in targets}
    check(len(keys)==len(targets), '不能对同一文档重复排队')
    check(owner==doc_jobs.owner(),'登录已变化')
    job='wait_'+secrets.token_hex(12)
    now=time.time()
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        for r in db.execute("SELECT * FROM jobs WHERE owner=?", (owner,)):
            if r['state'] in ACTIVE:
                check(not any((f['org'],f['pid'],f['doc']) in keys for f in json.loads(r['files'])),
                      '已有排队任务 '+r['id'])
        split=len(targets)>1 and not all_or_nothing
        batches=[[t] for t in targets] if split else [targets]
        for seq,batch in enumerate(batches):
            child='wait_'+secrets.token_hex(12) if split else job
            db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (child,owner,mode,'waiting',json.dumps(batch),now,now+timeout if timeout else 0,
                        hold_seconds,0,'','','pending',now))
            db.execute("INSERT INTO options VALUES(?,?,?,'',0)",(child,int(draft_only),now))
            if split:
                db.execute("INSERT INTO queue_members(group_id,job,seq) VALUES(?,?,?)",(job,child,seq))
            if wake_origin is not None:
                db.execute("INSERT INTO queue_wake(job,target,status) VALUES(?,?,?)",
                           (child,wake_origin or None,"armed" if wake_origin else "unbound"))
        db.commit()
        try:
            launch(job)
        except Exception:
            for row in members(db,job,owner) or [lookup(db,job,owner)]:
                move(db,row["id"],'waiting','failed',message='无法启动后台进程')
            raise
        return group_summary(job,members(db,job,owner)) if split else summary(lookup(db,job,owner))


def notify(state, job):
    # Fixed strings only. Never include filenames or remote text in a shell command.
    text={'available':'文件已空闲，未加锁','held':'已取得编辑锁，请及时接手',
          'expired':'保留期结束，已释放编辑锁','timeout':'排队等待已到期',
          'attention':'请核对排队任务及云端锁'}.get(state,'请查看排队结果')
    text += ' · '+job[-6:]
    if store.WINDOWS:
        import base64
        script="""[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] > $null
$ErrorActionPreference='Stop'
$x=New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml('<toast><visual><binding template="ToastGeneric"><text>Rongda Agent</text><text>"""+text+"""</text></binding></visual></toast>')
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Microsoft.Windows.PowerShell').Show([Windows.UI.Notifications.ToastNotification]::new($x))"""
        cmd=['powershell.exe','-NoProfile','-NonInteractive','-EncodedCommand',
             base64.b64encode(script.encode('utf-16le')).decode()]
    elif store.MAC:
        cmd=['osascript','-e',f'display notification "{text}" with title "Rongda Agent"']
    else:
        return 'unsupported'
    try:
        subprocess.run(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                       creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),check=True,timeout=8)
        return 'sent'
    except (OSError,subprocess.SubprocessError):
        return 'failed'


def announce(db,job,state):
    if state in ("held","available"):
        db.execute("UPDATE queue_members SET arrived=? WHERE job=?",(time.time(),job))
    recent=db.execute("""SELECT 1 FROM queue_members me JOIN queue_members peer ON me.group_id=peer.group_id
        JOIN jobs j ON j.id=peer.job WHERE me.job=? AND peer.job!=? AND peer.arrived>? AND j.state=?
        AND j.notification='sent' LIMIT 1""",(job,job,time.time()-3,state)).fetchone()
    result='coalesced' if recent else notify(state,job)
    db.execute('UPDATE jobs SET notification=? WHERE id=? AND state=?',(result,job,state))


def release(db, r, why):
    job=r['id']
    if not move(db,job,r['state'],'releasing'):
        return
    try:
        result=edits.finish(r['sid'],abort=True,queue_job=job)
        check(result['status']=='aborted','未确认所有锁已释放')
    except Exception:
        why='attention'
    move(db,job,'releasing',why,message='请核对 edit_status 和人工编辑窗口' if why=='attention' else '')
    if why!='cancelled':
        announce(db,job,why)


def worker_guard(job_id):
    # A named file lock is released by the OS on process exit, including crashes.
    import re
    check(re.fullmatch(r"wait_[0-9a-f]{24}",job_id),"排队编号无效")
    home=store.state_dir()/"queue-workers"
    home.mkdir(parents=True,exist_ok=True,mode=0o700)
    return edits.exclusive(home/(job_id+".lock"))


def interrupted(db,r):
    if time.time()-r["heartbeat"]<=120:
        return False
    try:
        with worker_guard(r["id"]):
            # A stale heartbeat alone does not authorize unlocking a slow worker's file.
            cursor=db.execute("""UPDATE jobs SET state='attention',message=?,heartbeat=?
                             WHERE id=? AND state=? AND heartbeat=?""",
                              ("进程已中断，先核对 edit_status；只对已确认的本次锁调用 abort_edit。",time.time(),
                               r["id"],r["state"],r["heartbeat"]))
            return cursor.rowcount==1
    except ValueError:
        return False


def _apply_group(job_id,states,action):
    owner=doc_jobs.owner()
    with database() as db:
        rows=members(db,job_id,owner)
        if not rows:
            return None
        selected=[r for r in rows if r["state"] in states]
        check(selected,"本组没有符合条件的排队文件，请核对最新进度")
        if states==("held",):
            check(len({r["mode"] for r in selected})==1,
                  "接手模式不同，请按 child_id 分别接手")
        outcomes=[]
        errors=[]
        for r in selected:
            try:
                outcomes.append(action(r["id"]))
            except Exception as exc:
                errors.append(dict(child_id=r["id"],message=str(exc)[:140] if isinstance(exc,ValueError)
                                   else type(exc).__name__))
        result=group_summary(job_id,members(db,job_id,owner))
        if errors:
            result.update(errors=errors,warning="部分操作未完成，逐项核对，勿重复接手。")
        return result,outcomes


def cancel(job_id):
    grouped=_apply_group(job_id,("waiting","acquiring","cancelling","held"),cancel)
    if grouped:
        return grouped[0]
    owner=doc_jobs.owner()
    with database() as db:
        r=lookup(db,job_id,owner)
        if r['state']=='held':
            release(db,r,'cancelled')
        elif r['state']=='waiting':
            move(db,job_id,'waiting','cancelled')
        elif r['state'] in ('acquiring','cancelling'):
            if not interrupted(db,r) and r['state']=='acquiring':
                move(db,job_id,'acquiring','cancelling')
        else:
            check(r['state'] in ('cancelled','cancelling'), '任务已结束或接手中，请核对状态')
        return summary(lookup(db,job_id,owner))


def claim(job_id):
    grouped=_apply_group(job_id,("held",),claim)
    if grouped:
        progress,claimed=grouped
        if not claimed:
            return progress
        first=claimed[0]
        sessions=[dict(session_id=s["session_id"],child_id=s["job_id"],draft_only=s["draft_only"],
                       ids=[x["id"] for x in s["items"]]) for s in claimed]
        rows=[dict(x,session_id=s["session_id"],draft_only=s["draft_only"]) for s in claimed for x in s["items"]]
        result=dict(first,job_id=job_id,items=rows,sessions=sessions,queue=progress)
        if len(sessions)>1:
            result.pop("session_id",None)
            result.pop("draft_only",None)
        if progress.get("errors"):
            result.update(errors=progress["errors"],warning=progress["warning"])
        return result
    owner=doc_jobs.owner()
    with database() as db:
        r=lookup(db,job_id,owner)
        check(r['state']=='held' and time.time()<r['expires'] and
              move(db,job_id,'held','claiming'), '仅保留期内的 held 任务可接手，请重新查看任务')
        try:
            draft_only=summary(r)['draft_only']
            data=edits.handoff(r['sid'],job_id,r['mode']=='reserve',draft_only)
            if r['mode']=='edit':
                for x in data['items']:
                    x.update(draft_info(job_id,x))
        except Exception:
            move(db,job_id,'claiming','attention',message='接手失败，请核实锁和版本')
            raise
        move(db,job_id,'claiming','handed_off' if r['mode']=='reserve' else 'claimed')
        return dict(data,job_id=job_id,mode=r['mode'])


def poll(db, job, owner, api, files, checked=None):
    r=lookup(db,job,owner)
    if r['state']!='waiting':
        return True
    if r['deadline'] and time.time()>=r['deadline']:
        if move(db,job,'waiting','timeout'):
            announce(db,job,'timeout')
        return True
    documents.verify(api)
    opt=db.execute("SELECT * FROM options WHERE job=?",(job,)).fetchone()
    if opt and time.time()-opt['checked']>=1800:
        checkpoint(db,r,api,files)
    states=checked if checked is not None else control.states(api,[f['id'] for f in files])
    if any(st['state']!='未锁定' for st in states.values()):
        move(db,job,'waiting','waiting',message='等待全部文件空闲')
        return False
    urls=[]
    for f in files:
        row=api.file(f['parent'],f['id'])
        check(row['docId']==f['doc'] and row['docName']==f['name'], '文件身份变化，排队终止')
        f['version']=version(row)
        urls.append(control.address(api,row))
    documents.verify(api)
    db.execute('BEGIN IMMEDIATE')
    r=lookup(db,job,owner)
    if r['state']!='waiting' or (r['deadline'] and time.time()>=r['deadline']):
        db.commit()
        return r['state']!='waiting'
    if r['mode']=='notify':
        if move(db,job,'waiting','available',files=json.dumps(files),message='检测到空闲，未加锁'):
            db.commit()
            announce(db,job,'available')
        return True
    sid='edit_'+secrets.token_hex(12)
    if not move(db,job,'waiting','acquiring',sid=sid,files=json.dumps(files),message=''):
        db.rollback()
        return True
    db.commit()
    def active():
        cur=lookup(db,job,owner)
        return cur['state']=='acquiring' and (not cur['deadline'] or time.time()<cur['deadline'])
    result=edits.begin(urls,queue_job=job,expected=files,sid=sid,epoch=api.epoch,active=active)
    if result['status']=='stopped':
        if not move(db,job,'cancelling','cancelled'):
            move(db,job,'acquiring','timeout')
        return True
    if result['status']=='blocked':
        # A peer may have won the race. Repeat reads only if no lock was requested.
        causes={i.get('reason') for i in result['items'] if i.get('preflight')!='available'}
        if result.get('locks_acquired')==0 and causes and causes <= {'FILE_OCCUPIED','VERSION_CONFLICT'}:
            if move(db,job,'acquiring','waiting',sid='',message='文件又被占用或版本更新，继续等待'):
                return False
            move(db,job,'cancelling','cancelled')
            return True
    check(result['status']=='ready','开始编辑不完整，请查 edit_status')
    if active() and move(db,job,'acquiring','held',expires=time.time()+r['hold']):
        announce(db,job,'held')
    else:
        cur=lookup(db,job,owner)
        release(db,cur,'cancelled' if cur['state']=='cancelling' else 'timeout')
    return True


def work(job):
    with worker_guard(job), database() as db:
        group=db.execute("""SELECT j.owner FROM queue_members m JOIN jobs j ON j.id=m.job
                            WHERE m.group_id=? LIMIT 1""",(job,)).fetchone()
        if not group:
            return _work(job)
        # One poller per selection. Expirations must still run during a slow download.
        from concurrent.futures import ThreadPoolExecutor
        owner=group["owner"]
        with ThreadPoolExecutor(1) as pool:
            waiter=pool.submit(_wait_group,job,owner)
            while True:
                finished=waiter.done()
                held=[r for r in members(db,job,owner) if r["state"]=="held"]
                if finished and not held:
                    return waiter.result()
                for r in held:
                    if time.time()>=r["expires"]:
                        release(db,r,"expired")
                    else:
                        move(db,r["id"],"held","held")
                time.sleep(1)


def _group_error(db,job,owner,error):
    r=lookup(db,job,owner)
    if r["state"] in ("waiting","acquiring","cancelling"):
        message=str(error)[:140] if isinstance(error,ValueError) else type(error).__name__
        if move(db,job,r["state"],"attention",message=message):
            announce(db,job,"attention")


def _poll_group(db,group,owner,api):
    waiting=[r for r in members(db,group,owner) if r["state"]=="waiting"]
    if not waiting:
        return False
    documents.verify(api)
    files={r["id"]:json.loads(r["files"]) for r in waiting}
    ids=[f[0]["id"] for f in files.values()]
    states={}
    for pos in range(0,len(ids),100):
        try:
            states.update(control.states(api,ids[pos:pos+100]))
        except RuntimeError:
            pass  # Other pages and expiring waits can still make progress.
    for row in waiting:
        job=row["id"]
        fid=files[job][0]["id"]
        try:
            if fid not in states and not (row["deadline"] and time.time()>=row["deadline"]):
                move(db,job,"waiting","waiting",message="状态查询中断，稍后重查")
                continue
            with worker_guard(job):
                poll(db,job,owner,api,files[job],{fid:states.get(fid,{"state":"状态未知"})})
        except Exception as exc:
            if isinstance(exc,RuntimeError) and move(db,job,"waiting","waiting",message="网络异常，稍后重新查询"):
                continue
            _group_error(db,job,owner,exc)
    return any(r["state"]=="waiting" for r in members(db,group,owner))


def _wait_group(group,owner):
    with database() as db:
        rows=members(db,group,owner)
        first=json.loads(rows[0]["files"])[0]
        try:
            check(doc_jobs.owner()==owner,"登录已变化")
            with documents.project(first["org"],first["pid"]) as api:
                check(doc_jobs.owner()==owner,"登录已变化")
                while _poll_group(db,group,owner,api):
                    time.sleep(2 if time.time()-rows[0]["created"]<300 else 6)
        except Exception as exc:
            for r in rows:
                _group_error(db,r["id"],owner,exc)


def _work(job):
    with database() as db:
        row=db.execute("SELECT * FROM jobs WHERE id=?",(job,)).fetchone()
        owner=row['owner']
        files=json.loads(row['files'])
        try:
            check(owner==doc_jobs.owner(),'登录已变化')
            with documents.project(files[0]['org'],files[0]['pid']) as api:
                check(owner==doc_jobs.owner(),'登录已变化')
                delay=2
                while True:
                    try:
                        if poll(db,job,owner,api,files):
                            break
                        delay=2 if time.time()-row['created']<300 else 6
                    except RuntimeError:
                        if not move(db,job,'waiting','waiting',message='网络异常，稍后重新查询'):
                            raise
                        delay=min(30,delay*2)
                    deadline=lookup(db,job,owner)['deadline']
                    time.sleep(min(delay,max(0,deadline-time.time())) if deadline else delay)
            while True:
                r=lookup(db,job,owner)
                if r['state']!='held':
                    return
                remaining=r['expires']-time.time()
                if remaining<=0:
                    release(db,r,'expired')
                    return
                move(db,job,'held','held')
                time.sleep(min(5,remaining))
        except Exception as exc:
            r=lookup(db,job,owner)
            if r['state'] in ('waiting','acquiring','cancelling','held'):
                message=str(exc)[:140] if isinstance(exc,ValueError) else type(exc).__name__
                if move(db,job,r['state'],'attention',message=message):
                    announce(db,job,'attention')


def checkpoint(db,r,api,files):
    snap=dict(at=time.strftime('%Y-%m-%d %H:%M:%S'),versions={})
    for f in files:
        try:
            row=api.file(f['parent'],f['id'])
            check(row['docId']==f['doc'] and row['docName']==f['name'],'文件已变更')
            snap['versions'][str(f['id'])]=version(row)
        except RuntimeError:
            snap['versions'][str(f['id'])]='未知'
    documents.verify(api)
    db.execute('UPDATE options SET checked=?,snapshot=?,tick=tick+1 WHERE job=?',
               (time.time(),json.dumps(snap),r['id']))


def adjust(job_id,mode=None,timeout=None,draft_only=None,hold_seconds=None):
    grouped=_apply_group(job_id,("waiting",),lambda child:adjust(child,mode,timeout,draft_only,hold_seconds))
    if grouped:
        return grouped[0]
    owner=doc_jobs.owner()
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        r=lookup(db,job_id,owner)
        check(r['state']=='waiting','只能调整等待中的任务，已取锁请接手或取消')
        mode=r['mode'] if mode is None else mode
        hold=r['hold'] if hold_seconds is None else hold_seconds
        check(mode in MODES and type(hold) is int and hold>0,'请检查等待模式和保留秒数')
        check(timeout is None or (type(timeout) is int and timeout>=0),'等待秒数应为非负整数')
        deadline=r['deadline'] if timeout is None else (r['created']+timeout if timeout else 0)
        check(not deadline or deadline>time.time(),'总时长已过，请延长或取消')
        check(not draft_only or mode=='edit','只改不传仅限 Agent 编辑')
        if draft_only is not None or mode!='edit':
            db.execute('UPDATE options SET draft_only=? WHERE job=?',(int(bool(draft_only)),job_id))
        db.execute('UPDATE jobs SET mode=?,deadline=?,hold=? WHERE id=?',(mode,deadline,hold,job_id))
        db.commit()
        return summary(lookup(db,job_id,owner))


def draft_info(job,x):
    base=store.state_dir()/'previews'/job/str(x['id'])
    if not (base/'ready.json').is_file():
        return {}
    original=json.loads((base/'ready.json').read_text('utf8'))
    return dict(base_path=str(base/'base'/x['name']),draft_path=str(base/'draft'/x['name']),
                draft_version=original['version'],version_changed=original['version']!=x['version'])


def preview(job_id):
    grouped=_apply_group(job_id,("waiting",),preview)
    if grouped:
        progress,parts=grouped
        return dict(progress,drafts=[x for p in parts for x in p.get("drafts",[])])
    import shutil
    owner=doc_jobs.owner()
    with database() as db:
        r=lookup(db,job_id,owner)
        check(r['mode']=='edit','仅 Agent 编辑支持预改')
        if r['state']!='waiting':
            return summary(r)
        files=json.loads(r['files'])
        out=[]
        with documents.project(files[0]['org'],files[0]['pid']) as a:
            check(doc_jobs.owner()==owner,'登录变化')
            for f in files:
                live=lookup(db,job_id,owner)
                if live['state']!='waiting' or live['mode']!='edit':
                    break
                folder=store.state_dir()/'previews'/job_id/str(f['id'])
                folder.mkdir(mode=0o700,parents=True,exist_ok=True)
                with edits.exclusive(folder/'busy'):
                    if not draft_info(job_id,f):
                        row=a.file(f['parent'],f['id'])
                        check(row['docName']==f['name'] and row['docId']==f['doc'],'文件身份变化')
                        name=edits.component(f['name'])
                        base=Path(a.download(row,folder/'base')['file'])
                        after=a.file(f['parent'],f['id'])
                        check(after['docId']==f['doc'] and after['docName']==name and
                              version(row)==version(after) and row.get('rfsId')==after.get('rfsId'),
                              '下载中版本变化，请等待正式接手')
                        documents.verify(a)
                        (folder/'draft').mkdir()
                        shutil.copyfile(base,folder/'draft'/name)
                        (folder/'ready.json').write_text(json.dumps(dict(version=version(row))),encoding='utf8')
                    out.append(dict(id=f['id'],name=f['name'],**draft_info(job_id,f)))
        d=summary(lookup(db,job_id,owner))
        d['drafts']=out
        if d['status']=='waiting' and d['mode']=='edit':
            d['next_action']='仅预改 draft_path，保留 base_path。接手后对比三份文件，仅迁移自己的改动。'
        return d


if __name__=='__main__':
    work(sys.argv[1])
