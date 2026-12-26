"""Loopback presentation adapter. The listener is created only on an explicit open."""
from functools import lru_cache
from threading import Lock

from pydantic import validate_call


@lru_cache(maxsize=32)
def _validated(fn):
    return validate_call(fn)


class BrowserPanel:
    def __init__(self, html, handlers, unwrap, generation, drop_ticket):
        self.html = html
        self.handlers = handlers
        self.unwrap = unwrap
        self.generation = generation
        self.drop_ticket = drop_ticket
        self.lock = Lock()
        self.listener = None

    def dispatch(self, name, args):
        from live_panel import allowed
        # Only the explicitly bound handlers and browser-safe argument subset.
        if name not in self.handlers or not allowed(name, args):
            raise ValueError("请在原对话中操作。")
        result = _validated(self.handlers[name])(**args)
        return result.meta if name == "qr_session" else self.unwrap(result)

    def open(self, data, epoch):
        from live_panel import LivePanel
        with self.lock:
            if self.listener is None:
                self.listener = LivePanel(self.html(), self.dispatch, self.generation,
                                          drop_ticket=self.drop_ticket)
            return self.listener.open(data, expected_epoch=epoch)

    def close(self):
        with self.lock:
            active, self.listener = self.listener, None
        if active is not None:
            active.close()


def browser_result(url, data, display):
    result = dict(view="browser", display="browser", logged_in=data.get("logged_in"),
                  message="请用本机内置浏览器打开一次，保留完整临时地址。不要预取、转发或抄进回复。")
    if display == "system":
        import webbrowser
        try:
            if webbrowser.open_new_tab(url):
                return dict(result, display="system", message="已向系统默认浏览器请求打开荣大面板。")
        except (OSError, webbrowser.Error):
            pass
        result["message"] = "未能启动系统默认浏览器，可用本机内置浏览器打开一次。"
    return dict(result, url=url)
