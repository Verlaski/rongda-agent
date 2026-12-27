"""On-demand loopback view for one Rongda result. No HTTP cloud write tools."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import threading
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


# Only fields emitted by visible buttons may cross the HTTP boundary.
_SCOPE = "org_id project_id "
_READ = " offset limit read_id keyword"
_ARGS = {
    "whoami": "",
    "list_organizations": "",
    "list_all_projects": "refresh",
    "list_projects": "org_id",
    "list_documents": _SCOPE + "parent_id page page_size keyword detailed folders_only prefix include_counts",
    "list_versions": _SCOPE + "parent_id file_id page page_size",
    "search_documents": _SCOPE + "name page",
    "directory_tree": _SCOPE + "parent_id",
    "file_status": "file_address",
    "read_document": _SCOPE + "parent_id file_id" + _READ,
    "read_version": "file_address version" + _READ,
    "download_address": "file_address",
    "download_version": "file_address version",
    "download_folder": _SCOPE + "folder_id",
    "list_edit_jobs": "job_id",
    "rongda_download_progress": "job_id page",
    "qr_session": "ticket",
}
_REQUIRED = {
    "list_projects": "org_id", "list_documents": _SCOPE, "list_versions": _SCOPE + "parent_id file_id",
    "search_documents": _SCOPE + "name", "directory_tree": _SCOPE,
    "file_status": "file_address", "read_document": _SCOPE + "parent_id file_id",
    "read_version": "file_address version", "download_address": "file_address",
    "download_version": "file_address version", "download_folder": _SCOPE + "folder_id",
    "list_edit_jobs": "job_id",
    "rongda_download_progress": "job_id",
}


def allowed(name, args):
    if name not in _ARGS or set(args) - set(_ARGS[name].split()):
        return False
    if not set(_REQUIRED.get(name, "").split()) <= args.keys():
        return False
    for key, value in args.items():
        if key in ("refresh", "detailed", "folders_only", "include_counts"):
            if type(value) is not bool:
                return False
        elif key in ("keyword", "name", "prefix", "version", "file_address", "read_id", "ticket", "job_id"):
            if not isinstance(value, str):
                return False
            if key == "file_address" and not re.fullmatch(
                    r"rongda://[0-9]+/[0-9]+/[0-9]+/[0-9]+/[^/?#\s\\]+\?version=V[0-9]+", value):
                return False
            if key in ("ticket", "job_id") and not value:
                return False
            if key == "version" and not re.fullmatch(r"V[1-9][0-9]*", value):
                return False
            if key in ("keyword", "name", "prefix") and len(value) > 256:
                return False
        else:
            minimum = 0 if key in ("parent_id", "folder_id", "offset", "page") else 1
            if key == "page" and name in ("list_versions", "rongda_download_progress"):
                minimum = 1
            maximum = {"page_size": 300, "limit": 50000}.get(key, 2**63 - 1)
            if type(value) is not int or not minimum <= value <= maximum:
                return False
    return True


_MARKER = "<!-- LIVE-BRIDGE -->"


def _adapt(html):
    """Use the same HTML as the MCP app; never inject results into executable code."""
    html = html.replace("\r\n", "\n").replace("\r", "\n")
    if html.count(_MARKER) != 1:
        raise ValueError("未找到唯一的荣大实时面板标记。")
    return html.replace(_MARKER, '<meta name="rongda-live" content="1">')


def _policy(page):
    # The bundled template has a single static inline script. Hash its exact
    # normalized bytes, so no inline handlers or extra scripts can execute.
    if len(re.findall(r"<script\b", page, re.I)) != 1 or page.count("</script>") != 1:
        raise ValueError("荣大面板脚本数量异常。")
    match = re.search(r"<script>(.*?)</script>", page, re.S)
    if match is None:
        raise ValueError("荣大面板脚本格式已变化。")
    digest = base64.b64encode(hashlib.sha256(match[1].encode()).digest()).decode("ascii")
    return (f"default-src 'none'; script-src 'sha256-{digest}'; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


class _Page:
    def __init__(self, data, epoch):
        self.initial = deepcopy(data)
        self.view = data["view"]
        self.job_id = data.get("job_id")
        self.epoch = epoch
        self.lock = threading.Lock()
        self.ticket = None

    def allows(self, name, args, confirmed):
        if not allowed(name, args):
            return False
        if name.startswith("download_") and confirmed is not True:
            return False
        if self.view == "login":
            return name == "qr_session" and ("ticket" not in args or args["ticket"] == self.ticket)
        if name == "qr_session":
            return False
        if name == "rongda_download_progress":
            return self.view == "downloads" and args["job_id"] == self.job_id
        if name == "list_edit_jobs":
            return self.view == "queue" and args["job_id"] == self.job_id
        return True


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, obj=None, token=None):
        page = obj is None and status == 200
        content = self.server.owner.content if page else json.dumps(obj or {}, ensure_ascii=True).encode()
        self.send_response(status)
        self.send_header("Content-Type", ("text/html" if page else "application/json") + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", self.server.owner.csp)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Length", str(len(content)))
        if token:
            self.send_header("X-Rongda", token)
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        if self.path not in {"/", "/view"} or self.headers.get_all("Host") != [self.server.owner.host]:
            return self._send(404)
        self._send(200)

    def do_POST(self):
        owner = self.server.owner
        if (self.path != "/tool" or self.headers.get_all("Host") != [owner.host]
                or self.headers.get_all("Origin") != ["http://" + owner.host]
                or self.headers.get_content_type() != "application/json"
                or self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1
                or len(self.headers.get_all("X-Rongda", [])) != 1):
            return self._send(403)
        try:
            count = int(self.headers["Content-Length"])
            if not 0 < count <= 65536:
                return self._send(400)
            message = json.loads(self.rfile.read(count))
        except (ValueError, RecursionError):
            return self._send(400)
        try:
            status, data, token = owner._handle(self.headers["X-Rongda"], message)
        except Exception:
            return self._send(500, {"error": "面板不可用，请回到对话重新打开。"})
        try:
            self._send(status, data, token)
        except ConnectionError:
            if token:
                with owner.lock:
                    owner._release(token)


class LivePanel:
    """One loopback listener per process. Exchange the fragment for a page-only key."""

    def __init__(self, html, dispatch, epoch, *, drop_ticket=None):
        page = _adapt(html)
        self.csp = _policy(page)
        self.content = page.encode()
        self.dispatch = dispatch
        self.epoch = epoch
        self.drop_ticket = drop_ticket
        self.lock = threading.Lock()
        self.pages = {}
        self.server = None
        self.stopped = False
        self.generation = None

    def _discard(self, ticket):
        if ticket and self.drop_ticket:
            self.drop_ticket(ticket)

    def _release(self, key):
        page = self.pages.pop(key, None)
        if page:
            page.initial = None
            self._discard(page.ticket)
            page.ticket = None

    def _sync(self):
        """Under the registry lock, retire all views of the previous sign-in."""
        generation = self.epoch()
        if generation != self.generation:
            for key in list(self.pages):
                self._release(key)
            self.generation = generation
        return generation

    def _handle(self, key, message):
        if not isinstance(message, dict) or set(message) - {"name", "arguments", "confirmed"}:
            return 400, {}, None
        name, args = message.get("name"), message.get("arguments", {})
        if not isinstance(name, str) or not isinstance(args, dict):
            return 400, {}, None
        with self.lock:
            page = self.pages.get(key)
            if not page:
                return 403, {}, None
            # Never wait for an in-flight read to release a closing tab.
            if name == "release" and not args:
                self._release(key)
                return 200, {}, None
            if self._sync() != page.epoch:
                return 410, {}, None
            if page.initial is not None:
                if name != "initial" or args:
                    return 403, {}, None
                token = secrets.token_urlsafe(32)
                self.pages[token] = self.pages.pop(key)
                data, page.initial = page.initial, None
                return 200, data, token
            if name == "check" and not args:
                return 200, {}, None
            if name == "initial":
                return 403, {}, None

        # Serialize actions from one page. Neither other tabs nor release need
        # this lock, and a queued request must recheck authorization on entry.
        with page.lock:
            with self.lock:
                if self.pages.get(key) is not page or self._sync() != page.epoch:
                    return 410, {}, None
                if not page.allows(name, args, message.get("confirmed")):
                    return 400, {"error": "请核对面板操作和下载确认。"}, None
            try:
                result = self.dispatch(name, args)
            except Exception:
                # Never return server URLs, local paths or raw exceptions.
                result = None
            with self.lock:
                current = self.pages.get(key) is page
                generation = self._sync()
                qr = name == "qr_session" and isinstance(result, dict)
                if current and qr and result.get("status") == 2:
                    self._release(key)
                    return 200, {"status": 2}, None
                if not current or generation != page.epoch:
                    if qr:
                        self._discard(result.get("ticket"))
                    return 410, {}, None
                if not isinstance(result, dict):
                    return 400, {"error": "操作未完成，请核实登录状态、访问权限及文件版本。"}, None
                if qr:
                    if "ticket" not in args or result.get("status") == 3:
                        self._discard(page.ticket)
                        page.ticket = result.get("ticket")
                    result = {k: result[k] for k in ("status", "image", "ticket") if k in result}
                return 200, result, None

    def open(self, data, *, expected_epoch=None):
        with self.lock:
            if self.stopped:
                raise RuntimeError("此面板服务已关闭。")
            if not isinstance(data, dict) or not data.get("view"):
                raise ValueError("无可展示的荣大视图。")
            generation = self._sync()
            if expected_epoch is not None and expected_epoch != generation:
                raise ValueError("登录状态已变化，请重新查询。")
            page = _Page(data, generation)
            if not self.server:
                self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
                self.server.owner = self
                self.host = "127.0.0.1:" + str(self.server.server_port)
                self.thread = threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True)
                self.thread.start()
            token = secrets.token_urlsafe(32)
            self.pages[token] = page
            # The browser clears /view#... to /. A subsequent /view#... in the
            # same tab must navigate, not just change the previous page's hash.
            return f"http://{self.host}/view#{token}"

    def close(self):
        with self.lock:
            if self.stopped:
                return
            self.stopped = True
            for key in list(self.pages):
                self._release(key)
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()
