from functools import lru_cache
from concurrent.futures import Future
from contextlib import closing, nullcontext
import json, os, random, sqlite3, threading, time, uuid
import platform_store as store
from pathlib import Path
import httpx,auth,logging,tempfile
import upload_core
from doc_contract import OPERATION_LOG_LIMIT
from urllib.parse import urlsplit,urljoin
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)

def check(ok,msg):
    if not ok:raise ValueError(msg)
def rows(data):
    if isinstance(data,list):return data
    if isinstance(data,dict):
        for k in ('content','list','records','rows','projectList','orgList','orgInfos','projects','data'):
            if isinstance(data.get(k),list):return data[k]
    raise ValueError('未识别列表结构')
def pick(obj,*names):
    return {k:obj[k] for k in names if k in obj}
def version(r):return 'V'+str(r['docVersionNumber']).lstrip('V')
@lru_cache(maxsize=1)
def tls_context():
    # Reuse only the trust configuration. Each account keeps its own client and cookies.
    return httpx.create_ssl_context()


READ_PATHS = frozenset({
    "/rfs/downloadOuterNet","/rfs/downloadOuterNetByDocId","/global/org/v420/getOrgInfosByCrmId",
    "/sys/getUserId","/sys/v350/userInfo","/info/project/getProjectIdAndNameList",
    "/doc/project/auditAndLockDocStatus","/doc/project/docStatus","/doc/project/query",
    "/doc/project/get","/doc/project/v355/getDocVersionList","/doc/validateFilePermByUserId",
    "/doc/lock/doc/getDocLockInfo","/doc/project/v345/queryFileByCondition","/doc/project/queryDir",
    "/doc/project/getFileInfo","/doc/project/getDocAttributeInfo","/doc/project/otherDocStatus",
})
_pending_users={}
_user_lock=threading.Lock()


def _settings():
    try:
        attempts=int(os.getenv("RONGDA_READ_ATTEMPTS","4"))
        delay=float(os.getenv("RONGDA_READ_BACKOFF","0.5"))
    except ValueError:
        raise ValueError("只读重试配置无效") from None
    check(1<=attempts<=10 and 0<=delay<=10,"只读尝试次数应为 1～10，退避基数应为 0～10 秒")
    return attempts,delay


class RequestFailure(RuntimeError):
    def __init__(self,path,history):
        self.api_error={**history[-1],"attempts":len(history),"history":history}
        super().__init__(path+" 请求异常 "+history[-1]["error_type"])


def _record_failure(event):
    # Bounded, process-safe local diagnostics. Never serialize headers, URLs,
    # file/project identifiers, payloads, response bodies or exception messages.
    try:
        folder=store.state_dir()
        folder.mkdir(parents=True,exist_ok=True)
        with closing(sqlite3.connect(folder/"api-diagnostics.sqlite3",timeout=.15)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS errors(id INTEGER PRIMARY KEY,event TEXT)")
            db.execute("INSERT INTO errors(event) VALUES (?)",(json.dumps(event,ensure_ascii=False),))
            db.execute("DELETE FROM errors WHERE id <= (SELECT MAX(id)-512 FROM errors)")
    except Exception:
        pass  # A diagnostic failure must never change a request outcome.


def _failure(path,exc,attempt,elapsed):
    status=getattr(getattr(exc,"response",None),"status_code",None)
    retry=isinstance(exc,(httpx.NetworkError,httpx.TimeoutException,httpx.RemoteProtocolError,
                          httpx.ProxyError)) or status in (408,500,502,503,504)
    causes=[]
    current=exc
    while current is not None and len(causes)<6:
        causes.append(type(current).__name__)
        current=current.__cause__ or current.__context__
    detail=f"HTTP {status}" if status else "响应格式异常或客户端错误"
    if isinstance(exc,httpx.TransportError):
        match=_transport_detail(exc)
        detail=match[1] if match else "业务接口传输异常"
        if (match and not match[2]) or (isinstance(exc,httpx.ProxyError) and "407" in str(exc)):
            retry=False
    return dict(endpoint=path if path in READ_PATHS or path in {
        "/doc/insert","/doc/project/addDocVersion","/doc/project/setDocUnLock","/doc/project/setDocLock"
    } else "other",attempt=attempt,elapsed_ms=round(elapsed*1000),time=time.time(),
        error_type=type(exc).__name__,error_detail=detail,causes=causes,http_status=status,
        transient=retry,new_connection=attempt>1)


def _client():
    return httpx.Client(timeout=30,verify=tls_context())


class API:
    def __init__(self,org=0,project=0):
        self.login_epoch=auth.generation()
        s=auth.load()
        self.h={k:str(v or 0) for k,v in s.items()}
        self.h.update(v='653',loginType='web',projectId=str(project),Origin=auth.BASE,Referer=auth.BASE+'/')
        if org:self.h.update(orgId=str(org),userId='0')
        self.client=_client()
        try:
            if org or (self.h['orgId']!='0' and self.h['userId']=='0'):
                self.h["userId"]=self._resolve_user()
        except BaseException:
            self.client.close()
            raise

    def _resolve_user(self):
        # Coalesce only in-flight reads. No cross-login cache, no shared clients.
        key=(self.login_epoch,self.h["crmId"],self.h["orgId"],self.h["token"])
        promise=Future()
        with _user_lock:
            shared=_pending_users.setdefault(key,promise)
        if shared is promise:
            try:
                result=self.post("/sys/getUserId",dict(orgId=int(self.h["orgId"])))
                if isinstance(result,dict):
                    result=result.get("userId") or result.get("id")
                check(result,"未解析组织用户编号")
                promise.set_result(str(result))
            except BaseException as exc:
                promise.set_exception(exc)
            finally:
                with _user_lock:
                    del _pending_users[key]
        result=shared.result()
        check(self.login_epoch==auth.generation(),"账号已变化，请重新查询")
        return result

    def post(self,path,data=None,params=None,*,_single_request=False,**kw):
        payload=dict(data=data or {},**kw)
        for k in ('token','loginType','userId','projectId','orgId','crmId'):payload.setdefault(k,self.h[k])
        attempts,base=_settings() if path in READ_PATHS and not _single_request else (1,0)
        history=[]
        for attempt in range(1,attempts+1):
            if attempt>1:
                check(self.login_epoch==auth.generation(),"账号已变化，取消重试")
            start=time.monotonic()
            try:
                # Never close or replace the shared pool under a sibling worker.
                with (nullcontext(self.client) if attempt==1 else closing(_client())) as client:
                    resp=client.post(auth.BASE+path,headers=self.h,json=payload,params=params,timeout=30)
                    resp.raise_for_status()
                    j=resp.json()
                    if not isinstance(j,dict):
                        raise ValueError("无效业务响应")
                break
            except Exception as exc:
                event=_failure(path,exc,attempt,time.monotonic()-start)
                again=attempt<attempts and event["transient"]
                delay=min(10,base*2**(attempt-1))*random.uniform(.75,1.25) if again else 0
                event.update(request_id=history[0]["request_id"] if history else uuid.uuid4().hex,
                             retry_in_ms=round(1000*delay))
                history.append(event)
                _record_failure(event)
                if not again:
                    raise RequestFailure(path,history) from None
                if delay:
                    time.sleep(delay)
        if str(j.get('code'))!='0':
            raise ValueError(path+' 返回 '+str(j.get('code'))+' '+str(j.get('msg',''))[:120].replace(self.h['token'],'***'))
        return j.get('data')
    def projects(self):
        from locator import project_pages
        return project_pages(self.post)
    def listing(self,parent,page=0,size=300):
        data=self.post('/doc/project/query',dict(projectId=int(self.h['projectId']),parentId=parent),pageNo=page,pageSize=size)
        return rows(data),data.get('totalElements') if isinstance(data,dict) else None
    def file(self,parent,id_):
        page=0
        seen=set()
        while True:
            items,total=self.listing(parent,page)
            for r in items:
                if str(r.get('id'))==str(id_):
                    check(str(r.get('docType'))!='1' and r.get('docId'),'目标不是文件')
                    check(str(r.get('projectId',self.h['projectId']))==self.h['projectId'] and str(r.get('parentId',parent))==str(parent),'项目或目录不匹配')
                    return r
            prev=len(seen)
            seen.update(str(r.get('id')) for r in items)
            if len(seen)==prev or (total is not None and len(seen)>=int(total)) or (total is None and len(items)<300):break
            page+=1
        raise ValueError('该目录下未找到文件，请重新查询列表')
    def download(self,r,dest,history=None):
        name=r['docName']
        check(Path(name).name==name and ':' not in name and name not in ('.','..'),'文件名异常')
        if history:
            name=Path(name).stem+'_'+version(history)+Path(name).suffix
        out=Path(dest)/name
        check(out.is_absolute() and not out.exists(),'请指定绝对目录，不能覆盖本地文件')
        check(r.get('hasDownBtn') not in (False,0,'0'),'无下载权限')
        out.parent.mkdir(exist_ok=True,parents=True)
        if history:
            permission(self,r,'history_file_download')
            meta=self.post('/rfs/downloadOuterNet',dict(rfsId=history['docRfs']),params=dict(docId=r['docId'],rfsId=history['docRfs']))
        else:
            permission(self,r,'file_download')
            meta=self.post('/rfs/downloadOuterNetByDocId',dict(rfsId=r.get('rfsId')),params=dict(docId=r['docId'],orgId=self.h['orgId']))
        url=urljoin(auth.BASE,meta['url'])
        check(urlsplit(url).scheme=='https','未返回 HTTPS 下载地址')
        self.post('/doc/project/log/addDownload',dict(projectId=int(self.h['projectId']),docName=name,id=r['id']),sourceName='项目文档',projectName=r.get('projectName',''))
        with tempfile.NamedTemporaryFile(dir=out.parent,delete=False) as tmp:
            temp=Path(tmp.name)
        try:
            import subprocess
            check(not any(c in url for c in ('"',chr(92),chr(13),chr(10))),'下载地址无效')
            curl=store.curl()
            for attempt in range(3):
                transport=[[],['--tls-max','1.2'],['--tls-max','1.2','-4']][attempt]
                result=subprocess.run([str(curl),'-q',*transport,'-fsS','--http1.1','--proto','=https','--location',
                    '--connect-timeout','30','--speed-time','90','--speed-limit','1','--output',str(temp),'--config','-'],
                    input=('url = "'+url+'"'+chr(10)).encode(),capture_output=True,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
                if result.returncode==0:break
                if result.returncode not in (18,28,35,52,55,56):break
            check(result.returncode==0,'下载失败，curl 错误码 '+str(result.returncode))
            size=temp.stat().st_size
            expected=(history or r).get('docSize')
            check(size==int(expected) if expected not in (None,'') else size>0,'下载大小不符')
            store.place_download(temp,out)
            return dict(file=str(out),bytes=size,source=summary(history or r))
        except httpx.HTTPError as e:raise RuntimeError('文件下载失败 '+type(e).__name__) from None
        finally:temp.unlink(missing_ok=True)
def summary(r):
    return {k:v for k,v in pick(r,'id','docId','parentId','projId','projectId','createUserName','userName','docDescript','docName','docSize','docType','docVersionNumber','updateUserName','updateTime','lockState','hasDownBtn','hasUploadBtn').items() if v is not None}

def permission(a,r,key):
    ok=a.post('/doc/validateFilePermByUserId',dict(ids=str(r['id']),key=key,docSource=0))
    check(ok is True,'未确认权限 '+key)

class UploadBlocked(ValueError):
    def __init__(self, reason, message, **details):
        super().__init__(message)
        self.details = dict(status="blocked", can_upload=False, reason=reason,
                            message=message, **details)


OPERATION_LOG_PATTERN = r"^[\u0000-\uFFFF]*$"


def operation_log(remark, *, new=False):
    import re
    check(isinstance(remark,str), "操作日志需为文本")
    text = " ".join(remark.split())
    text = re.sub(r"^(?:【Rongda[- ](?:CLI|MCP)】\s*)+", "", text, flags=re.I)
    units = len(text.encode("utf-16-le", errors="surrogatepass")) // 2
    check(units <= OPERATION_LOG_LIMIT,
          f"操作日志超过 {OPERATION_LOG_LIMIT} 字（当前 {units}，部分表情计 2 字），请精简为 8～12 字后重新预检")
    check(all(ord(c) <= 65535 and not 0xD800 <= ord(c) <= 0xDFFF for c in text),
          "操作日志含荣大可能拒绝的扩展字符，请改用普通文字和标点，勿用表情")
    return text or ("新增文件" if new else "上传修订稿")


class PreuploadError(RuntimeError):
    """Only allowlisted diagnostics cross the SDK boundary."""

    def __init__(self, issue):
        if isinstance(issue, str):
            issue = dict(error_type=type(self).__name__, error_stage="cos",
                         error_detail="COS 请求中断", retryable=isinstance(self,PreuploadInterrupted))
        self.issue = issue
        super().__init__(f"{issue['error_stage']} · {issue['error_type']} · {issue['error_detail']}")


class PreuploadInterrupted(PreuploadError):
    """A transient failure before any Rongda registration."""


# Some SDK versions stringify requests exceptions. Never store the raw message:
# it can contain temporary credentials, object names or a signed URL.
_TRANSPORT_ERRORS = (
    ("SSLCertVerificationError", r"certificate.verify.failed|hostname mismatch|self.signed certificate|certificateerror", "TLS 证书校验失败", False),
    ("ProxyError", r"proxy authentication required|407 proxy", "代理身份验证失败", False),
    ("ProxyError", r"proxyerror|cannot connect to proxy|tunnel connection failed", "代理连接中断", True),
    ("SSLEOFError", r"ssleoferror|unexpected.eof.while.reading|eof occurred in violation", "TLS 对端提前关闭连接", True),
    ("SSLError", r"bad.record.mac", "TLS 记录校验失败", True),
    ("RemoteDisconnected", r"remotedisconnected|remote end closed", "对端关闭连接，未返回响应", True),
    ("RemoteProtocolError", r"remoteprotocolerror|incompleteread|chunkedencodingerror", "对端响应不完整", True),
    ("ReadTimeout", r"readtimeout|read timed out", "读取响应超时", True),
    ("ConnectTimeout", r"connecttimeout|connection timed out", "建立连接超时", True),
    ("WriteTimeout", r"writetimeout|write timed out", "发送请求超时", True),
    ("ConnectionResetError", r"connectionreseterror|connection reset|winerror 10054", "连接被重置", True),
    ("BrokenPipeError", r"brokenpipeerror|broken pipe", "发送时连接已断开", True),
    ("SSLError", r"sslerror|tlsv1.alert", "TLS 连接异常", True),
    ("TimeoutError", r"timeout|timed out", "网络请求超时", True),
    ("ConnectionError", r"connectionerror|connectionabortederror|connecterror|readerror|writeerror|networkerror", "网络连接中断", True),
)
_COS_CODES = {"ExpiredToken","TokenExpired","RequestExpired","AccessDenied","InvalidAccessKeyId",
              "SignatureDoesNotMatch","InvalidToken","SlowDown","RequestTimeout","InternalError",
              "ServiceUnavailable","NoSuchBucket","NoSuchUpload","InvalidArgument","InvalidPart"}


def _transport_detail(exc):
    import re
    chain=[]
    while exc is not None and len(chain)<8:
        chain.append(type(exc).__name__+" "+str(exc))
        exc=exc.__cause__ or exc.__context__
    text=" ".join(chain)
    for kind,pattern,detail,retry in _TRANSPORT_ERRORS:
        if re.search(pattern,text,re.I):
            return kind,detail,retry


def cos_issue(exc, stage="cos", part=None):
    import re
    if isinstance(exc,PreuploadError):
        return exc.issue.copy()
    result=dict(error_stage=stage,error_type=type(exc).__name__,retryable=False,
                error_detail="预传未完成，请核对服务或本地文件")
    if part is not None:
        result["part_number"]=part
    if isinstance(exc,UploadBlocked):
        if exc.details.get("reason")=="CRC64_MISMATCH":
            result.update(error_type="CRC64_MISMATCH",error_detail="COS 完整文件校验失败")
        return result
    if isinstance(exc,ValueError) or stage=="read_snapshot":
        if stage=="credentials":
            result.update(error_detail="临时授权不可用或返回数据无效")
        elif stage=="read_snapshot":
            result.update(error_detail="本地预传副本读取失败")
        elif stage=="object_path":
            result.update(error_detail="服务未返回有效的临时对象路径")
        return result
    chain=[]
    current=exc
    while current is not None and current not in chain and len(chain)<8:
        chain.append(current)
        # API.post wraps the original transport exception using 'from None'.
        current=current.__cause__ or current.__context__
    for item in chain:
        status=getattr(getattr(item,"response",None),"status_code",None)
        code=None
        if hasattr(item,"get_status_code"):
            status=item.get_status_code()
            try:
                code=item.get_error_code()
            except (AttributeError,KeyError,TypeError):
                pass
        if re.fullmatch(r"[1-5][0-9]{2}",str(status)):
            status=int(status)
            retry=status in (408,429,500,502,503,504)
            detail=f"HTTP {status}"
            if isinstance(code,str) and code in _COS_CODES:
                result["cos_code"]=code
                detail+=" "+code
            if code in ("ExpiredToken","TokenExpired","RequestExpired") and status in (400,401,403):
                retry=True
                detail+="，临时凭证已过期"
            elif status in (401,403,407):
                detail+="，授权被拒绝" if status!=407 else "，代理身份验证失败"
            result.update(error_type=type(item).__name__,http_status=status,error_detail=detail,retryable=retry)
            return result
    # Class names are preferred. Only transport exceptions need message parsing;
    # a business error mentioning e.g. "timeout" must not initiate a retry.
    if not any(isinstance(item,(OSError,httpx.TransportError,PreuploadInterrupted)) or
               type(item).__name__ in ("CosClientError","ProtocolError","MaxRetryError")
               for item in chain):
        return result
    match=_transport_detail(exc)
    if match:
        kind,detail,retry=match
        result.update(error_type=kind,error_detail=detail,retryable=retry)
        return result
    if stage=="credentials":
        result.update(error_detail="临时授权请求失败")
    return result


def transient_cos_error(exc):
    return cos_issue(exc)["retryable"]


def stage(a,path,source,single_attempt=False):
    if single_attempt:
        # By default CosS3Client instances share an SDK-wide pool.
        import requests
        with requests.Session() as session:
            return _stage(a,path,source,session)
    return _stage(a,path,source,None)


def _stage(a,path,source,session):
    import crcmod
    from qcloud_cos import CosConfig,CosS3Client
    logging.getLogger('qcloud_cos').setLevel(logging.CRITICAL)
    phase="credentials"
    part=None
    try:
        response=a.client.post(auth.BASE+'/rfs/cos/uploadOuterNetSts',headers=a.h,json={'token':a.h['token']},timeout=30)
        response.raise_for_status()
        m=response.json()
        check(m.get('code')==0,'未获取荣大 COS 授权')
        m=m['data']
        domain=m['uploadDomain']
        check(domain.endswith(('.myqcloud.com','.rongdasoft.com')),'未知上传域名')
        phase="object_path"
        key=a.post('/rfs/getStsUploadPath',params={'fileType':path.suffix[1:].lower(),'token':a.h['token']},
                   _single_request=session is not None)['path']
        phase="cos_client"
        cfg=CosConfig(Region=m['region'],SecretId=m['accessKeyId'],SecretKey=m['accessKeySecret'],Token=m['securityToken'],Scheme='https',Domain=domain,Timeout=60)
        client=CosS3Client(cfg, retry=0, session=session) if session is not None else CosS3Client(cfg)
        ref=dict(Bucket=m['bucketName'],Key=key)
        crc=crcmod.Crc(0x142F0E1EBA9EA3693,initCrc=0,rev=True,xorOut=0xffffffffffffffff)
        chunk=10*1024*1024
        # Edit snapshots are private seekable files. A one-part upload needs only one PUT.
        if session is not None:
            size=source.seek(0,2)
            source.seek(0)
        if session is not None and size<=chunk:
            phase="read_snapshot"
            data=source.read()
            check(len(data)==size and size>0,"预传副本读取不完整")
            crc.update(data)
            phase="put_object"
            completed=client.put_object(**ref,Body=data,EnableMD5=True)
        else:
            phase="create_multipart_upload"
            uid=client.create_multipart_upload(**ref)['UploadId']
            try:
                parts=[]
                while True:
                    phase="read_snapshot"
                    block=source.read(chunk)
                    if not block:
                        break
                    crc.update(block)
                    part=len(parts)+1
                    phase="upload_part"
                    item=client.upload_part(**ref,UploadId=uid,PartNumber=part,Body=block,EnableMD5=True)
                    parts.append(dict(PartNumber=part,ETag=item['ETag']))
                part=None
                phase="complete_multipart_upload"
                completed=client.complete_multipart_upload(**ref,UploadId=uid,MultipartUpload={'Part':parts})
            except Exception:
                try:client.abort_multipart_upload(**ref,UploadId=uid)
                except Exception:pass
                raise
        phase="verify_crc64"
        remote=completed.get("x-cos-hash-crc64ecma")
        if remote is not None and str(remote)!=str(crc.crcValue):
            raise UploadBlocked("CRC64_MISMATCH","COS 完整文件 CRC64 不匹配，未登记荣大版本")
        return key, "verified" if remote is not None else "unavailable"
    except UploadBlocked:
        raise
    except Exception as exc:
        issue=cos_issue(exc,phase,part)
        error=PreuploadInterrupted if issue["retryable"] else PreuploadError
        raise error(issue) from None


def upload(a,parent,file_id,expected_name,expected_version,local_file,commit,
           approved_digest=None,expected_doc_id=None,expected_generation=None,remark="",
           *, row=None, project_name=None, expected_ref=None):
    from control import live, writable
    remark=operation_log(remark)
    p=Path(local_file)
    check(p.is_absolute() and p.is_file() and p.stat().st_size,'本地文件无效')
    upload_core.standalone_draft(p)
    check(p.suffix and p.suffix.lower()==Path(expected_name).suffix.lower(),'扩展名不匹配')
    r=row if row is not None else a.file(parent,file_id)
    if commit:
        check(expected_doc_id and r['docId']==expected_doc_id,'目标文档已变化，请重新预检')
    base=upload_core.FileIdentity(int(a.h['projectId']),parent,file_id,r['docId'],
                                  expected_name,expected_version,
                                  expected_ref if expected_ref is not None else r.get('rfsId'),
                                  r.get('docSize'),int(a.h['orgId']))
    check(base.same_file(r),"文件身份或目录不匹配")
    state = live(a,r)
    detail = dict(expected_version=expected_version,current_version=version(r),
                  version_conflict=version(r)!=expected_version,state=state)
    if detail["version_conflict"]:
        raise UploadBlocked("VERSION_CONFLICT","版本已变化，当前 "+version(r),**detail)
    if r['docName']!=expected_name:
        raise UploadBlocked("RENAMED","文件名已变化",**detail)
    if state.get("state")!="未锁定" or r.get("lockState") not in (None,-1):
        raise UploadBlocked("LOCKED" if state.get("lockState") else "LOCK_UNKNOWN",
                            "禁止上传，"+state["state"]+" "+str(state.get("userName") or ""),**detail)
    check(base.matches(r),"文件身份或存储版本已变化，请重新预检")
    origin=upload_core.guard_upload(a,r,p)
    permission(a,r,'file_upload')
    project=project_name or next((x['name'] for x in a.projects() if str(x['id'])==a.h['projectId']),None)
    check(project,'项目不在可用列表内')
    def guard(checked=None):
        if commit:check(auth.generation()==expected_generation,'登录状态已变化，请重新预检')
        if origin is not None:origin.recheck(a,r,p)
        writable(a,r,checked)
        now=a.post('/doc/project/get',dict(id=file_id))
        check(base.matches(now,detail=True) and now.get('lockState') in (None,-1),'远端已变化，停止提交')
    guard(state)
    info=dict(remark=remark,project=project,org_id=a.h['orgId'],target=summary(r),local_file=str(p),bytes=p.stat().st_size)
    if not commit:return dict(status='preview',can_upload=True,**detail,**info)
    with upload_core.snapshot(p,approved_digest,info['bytes']) as (snapshot,_,md5):
        guard()
        for attempt in range(3):
            try:
                snapshot.seek(0)
                key,info['crc64']=stage(a,p,snapshot)
                break
            except RuntimeError as e:
                if attempt==2 or not any(x in str(e) for x in ('SSLError','RemoteDisconnected','ConnectionError','Timeout','ReadError')):raise
                guard()
    guard()
    uid=int(a.h['userId'])
    common=dict(docDescript=remark,docName=r['docName'],docSize=info['bytes'],projId=int(a.h['projectId']),updateBy=uid,docPath=key,xbType=r.get('xbType') or 0)
    try:
        doc=a.post('/doc/insert',dict(**common,parentId=parent,docSource=0,createBy=uid,validateName=False,docHashcode=md5))
        check(doc.get('rfsId'),'未返回文件存储编号')
        guard()
        if origin is not None:
            origin.submitting(doc['rfsId'],info['bytes'],approved_digest)
        result=a.post('/doc/project/addDocVersion',dict(**common,id=file_id,docId=r['docId'],docRfs=doc['rfsId']),sourceName='项目文档',projectName=project)
        check(result is not False,'未确认新版，禁止自动重传')
        current=a.file(parent,file_id)
        ok=base.next_version(doc['rfsId'],info['bytes']).matches(current)
        if ok and origin is not None:
            info.update(origin.published(current,approved_digest))
        if not ok:
            info['message']='回读未能核实目标文件、版本、存储编号或大小，请查版本历史，禁止自动重试。'
        return dict(status='verified' if ok else 'unverified',current=summary(current),**info)
    except Exception as e:
        return dict(status='unverified',message='已上传存储，需查版本历史，禁止自动重试。'+(str(e) if isinstance(e,(RuntimeError,ValueError)) else type(e).__name__),**info)
