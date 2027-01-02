"""Native Baidu Netdisk (百度网盘) adapter using the web cookie API.

Implements the same downloader contract as ``P115Direct`` / ``CD2``:
``prepare / submit / status / media_files / ls / ls_dirs / user_info / close``.

Authentication relies on the user's browser cookie (at minimum ``BDUSS``; ``STOKEN`` is
recommended and required by some endpoints). The cookie is stored encrypted by the Store,
never returned by the API, and only sent to ``*.baidu.com`` hosts.
"""

from __future__ import annotations

import base64
import json
import posixpath
import re
import time
from urllib.parse import urlsplit

import httpx

from .connectors import _TLS_CTX, _classify_resolved_ip, _discover_system_http_proxy
from .core import normalize_cloud_path, normalize_magnet

BAIDU_APP_ID = "250528"
_BAIDU_AUTH_ERRNOS = {-4, -6, -11, 3, 31045}
_BAIDU_NOT_FOUND_ERRNOS = {-3, -9, 31066, 31064}


class BaiduAuthError(ValueError):
    """Raised when the Baidu Netdisk cookie/session is invalid or expired."""


class BaiduCaptchaRequired(ValueError):
    """Raised when Baidu requires a per-request image captcha (challenge vcode token + img)."""

    def __init__(self, vcode: str, img: str, message: str = ""):
        super().__init__(
            message
            or "百度网盘需要验证码，请输入图中字符后继续提交（也可改用 115 网盘入库）"
        )
        self.vcode = str(vcode or "")
        self.img = str(img or "")


MEDIA_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".iso", ".wmv", ".flv", ".webm", ".rmvb"
}
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _http_client(cookie: str = "", host_hint: str = "pan.baidu.com") -> httpx.Client:
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://pan.baidu.com/disk/main",
    }
    if cookie:
        headers["Cookie"] = cookie
    proxy_url = ""
    if _classify_resolved_ip(host_hint) == "fake_ip":
        proxy_url = _discover_system_http_proxy(allow_port_probe=True)
    return httpx.Client(
        verify=_TLS_CTX,
        timeout=httpx.Timeout(15.0, connect=5.0),
        follow_redirects=True,
        trust_env=False,
        proxy=proxy_url or None,
        headers=headers,
    )


def normalize_cookie(raw: str) -> str:
    """Accept a full browser Cookie header, a bare BDUSS value, or a one-line paste."""
    text = str(raw or "").strip()
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    text = re.sub(r"[\r\n]+", "", text).strip()
    if not text:
        raise ValueError("请粘贴百度网盘 Cookie（至少包含 BDUSS，推荐同时包含 STOKEN）")
    if "=" not in text:
        # User pasted only the BDUSS value from developer tools.
        return f"BDUSS={text}"
    return text


def cookie_has_bduss(cookie: str) -> bool:
    return bool(re.search(r"(?:^|;\s*)BDUSS=([^;\s]+)", cookie or "", re.I))


def cookie_has_stoken(cookie: str) -> bool:
    return bool(re.search(r"(?:^|;\s*)STOKEN=([^;\s]+)", cookie or "", re.I))


def _cookie_value(cookie: str, name: str) -> str:
    m = re.search(rf"(?:^|;\s*){re.escape(name)}=([^;\s]+)", cookie or "", re.I)
    return m.group(1) if m else ""


def _human_size(num: float) -> str:
    value = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if value < 1024 or unit == "PB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.2f} PB"


class BaiduPan:
    """Baidu Netdisk adapter implementing prepare / submit / status / media_files / ls / user_info."""

    def __init__(self, config: dict, http: httpx.Client | None = None):
        self.config = dict(config or {})
        self.cookie = normalize_cookie(self.config.get("cookie") or "")
        if not cookie_has_bduss(self.cookie):
            raise ValueError("百度网盘 Cookie 缺少 BDUSS，请重新从浏览器获取完整 Cookie")
        self.http = http or _http_client(self.cookie)
        self._own_http = http is None
        self._bdstoken = ""
        self._bdstoken_ts = 0.0

    def close(self):
        if self._own_http:
            self.http.close()

    # ---------- request helpers ----------

    @staticmethod
    def _parse_json(r: httpx.Response, action: str) -> dict:
        try:
            obj = r.json()
        except (json.JSONDecodeError, ValueError):
            raise BaiduAuthError(
                f"{action}失败：百度网盘登录态可能已失效或触发安全验证，请重新获取 Cookie 绑定"
            ) from None
        if not isinstance(obj, dict):
            raise ValueError(f"{action}返回格式异常")
        return obj

    @staticmethod
    def _errno(obj: dict) -> int:
        for k in ("errno", "error_code", "errNo"):
            v = obj.get(k)
            if v is not None and str(v).lstrip("-").isdigit():
                code = int(v)
                if code != 0:
                    return code
        return 0

    @staticmethod
    def _remote_msg(obj: dict) -> str:
        for k in ("show_msg", "error_msg", "errmsg", "msg"):
            v = obj.get(k)
            if v:
                return str(v).strip()
        return ""

    def _common(self, bdstoken: str = "") -> dict:
        params = {
            "app_id": BAIDU_APP_ID,
            "channel": "chunlei",
            "web": "1",
            "clienttype": "0",
        }
        if bdstoken:
            params["bdstoken"] = bdstoken
        return params

    def _get_bdstoken(self, force: bool = False) -> str:
        now = time.time()
        if not force and self._bdstoken and now - self._bdstoken_ts < 3600:
            return self._bdstoken
        r = self.http.get(
            "https://pan.baidu.com/api/gettemplatevariable",
            params={
                "clienttype": "0",
                "app_id": BAIDU_APP_ID,
                "web": "1",
                "fields": '["bdstoken"]',
            },
        )
        r.raise_for_status()
        obj = self._parse_json(r, "读取百度网盘 bdstoken")
        code = self._errno(obj)
        if code != 0:
            msg = self._remote_msg(obj)
            if code in _BAIDU_AUTH_ERRNOS or "重新登录" in msg:
                raise BaiduAuthError("百度网盘登录已失效，请重新获取 Cookie 绑定")
            raise ValueError(f"读取百度网盘 bdstoken 失败：{msg or f'错误码 {code}'}")
        tok = str(((obj.get("result") or {}).get("bdstoken")) or "")
        if not tok:
            raise BaiduAuthError("百度网盘登录已失效，请重新获取 Cookie 绑定")
        self._bdstoken = tok
        self._bdstoken_ts = now
        return tok

    def _bdstoken_or_empty(self) -> str:
        try:
            return self._get_bdstoken()
        except BaiduAuthError:
            raise
        except Exception:
            return ""

    def _raise_for_code(self, obj: dict, action: str, *, not_found: str = ""):
        code = self._errno(obj)
        if code == 0:
            return
        msg = self._remote_msg(obj)
        if code == -19 or "验证码" in msg or "vcode" in msg.lower():
            raise ValueError(
                "百度网盘触发安全验证（需要验证码），请先在百度网盘 App/网页完成验证或稍后再试，也可改用 115 网盘入库"
            )
        if code in _BAIDU_AUTH_ERRNOS or "重新登录" in msg:
            raise BaiduAuthError("百度网盘登录已失效，请重新获取 Cookie 绑定")
        if not_found and code in _BAIDU_NOT_FOUND_ERRNOS:
            raise ValueError(not_found)
        raise ValueError(f"{action}失败：{msg or f'错误码 {code}'}")

    # ---------- account ----------

    def user_info(self) -> dict:
        r = self.http.get(
            "https://pan.baidu.com/rest/2.0/xpan/nas",
            params={"method": "uinfo", **self._common(self._bdstoken_or_empty())},
        )
        r.raise_for_status()
        obj = self._parse_json(r, "读取百度网盘账号状态")
        self._raise_for_code(obj, "读取百度网盘账号状态")
        account = str(
            obj.get("baidu_name")
            or obj.get("netdisk_name")
            or obj.get("username")
            or self.config.get("account")
            or "我的百度网盘"
        )
        uk = str(obj.get("uk") or self.config.get("uid") or "")
        return {
            "ok": True,
            "account": account,
            "uk": uk,
            "space_remain": self._quota_remain(),
        }

    def _quota_remain(self) -> str:
        try:
            r = self.http.get(
                "https://pcs.baidu.com/rest/2.0/pcs/quota",
                params={"method": "info", "app_id": BAIDU_APP_ID},
            )
            r.raise_for_status()
            obj = r.json()
            if self._errno(obj) != 0:
                return ""
            total = float(obj.get("quota") or 0)
            used = float(obj.get("used") or 0)
            if total <= 0:
                return ""
            return _human_size(max(total - used, 0))
        except Exception:
            return ""

    # ---------- directory listing / creation ----------

    def _list_page(self, norm_path: str, page: int, num: int = 1000) -> list[dict]:
        params = {
            **self._common(self._bdstoken_or_empty()),
            "dir": norm_path,
            "order": "name",
            "desc": "0",
            "num": str(num),
            "page": str(page),
        }
        r = self.http.get("https://pan.baidu.com/api/list", params=params)
        r.raise_for_status()
        obj = self._parse_json(r, "读取百度网盘目录")
        self._raise_for_code(obj, "读取百度网盘目录", not_found=f"百度网盘中找不到目录 {norm_path}")
        rows = obj.get("list") or []
        return rows if isinstance(rows, list) else []

    def ls(self, path: str = "/", only_dirs: bool = False) -> list[dict]:
        norm = normalize_cloud_path(path or "/", default="/")
        out: list[dict] = []
        for page in range(1, 11):
            rows = self._list_page(norm, page)
            for e in rows:
                if not isinstance(e, dict):
                    continue
                name = str(e.get("server_filename") or e.get("filename") or "")
                if not name:
                    continue
                is_dir = str(e.get("isdir", "0")).strip() in ("1", "True", "true")
                if only_dirs and not is_dir:
                    continue
                full = (norm.rstrip("/") + "/" + name) if norm != "/" else ("/" + name)
                out.append(
                    {
                        "name": name,
                        "path": full,
                        "is_dir": is_dir,
                        "size": int(e.get("size") or 0),
                    }
                )
            if len(rows) < 1000:
                break
        return out

    def ls_dirs(self, path: str = "/") -> list[dict]:
        return self.ls(path, only_dirs=True)

    def _create_dir(self, path: str) -> None:
        tok = self._get_bdstoken()
        r = self.http.post(
            "https://pan.baidu.com/api/create",
            params={**self._common(tok), "a": "commit"},
            data={"path": path, "isdir": "1", "block_list": "[]", "size": "0"},
        )
        r.raise_for_status()
        obj = self._parse_json(r, "创建百度网盘目录")
        code = self._errno(obj)
        if code == 0:
            return
        if code in _BAIDU_AUTH_ERRNOS:
            raise BaiduAuthError("百度网盘登录已失效，请重新获取 Cookie 绑定")
        # Concurrent creation or already-existing folder: verify by re-listing the parent.
        parent = posixpath.dirname(path.rstrip("/")) or "/"
        name = posixpath.basename(path.rstrip("/"))
        try:
            if any(e["is_dir"] and e["name"] == name for e in self.ls(parent)):
                return
        except Exception:
            pass
        msg = self._remote_msg(obj)
        raise ValueError(f"无法在百度网盘创建目录 {path}：{msg or f'错误码 {code}'}")

    def _ensure_dir(self, path: str, create: bool = False) -> str:
        norm = normalize_cloud_path(path or "/", default="/")
        if norm == "/":
            return "/"
        cur = ""
        for part in [p for p in norm.split("/") if p]:
            parent = cur or "/"
            cur = (cur + "/" + part) if cur else "/" + part
            try:
                entries = self.ls(parent)
            except ValueError:
                if not create:
                    raise ValueError(f"百度网盘中找不到目录 {cur}") from None
                self._ensure_dir(parent, create=True)
                entries = self.ls(parent)
            if any(e["is_dir"] and e["name"] == part for e in entries):
                continue
            if not create:
                raise ValueError(f"百度网盘中找不到目录 {cur}")
            self._create_dir(cur)
        return norm

    # ---------- downloader contract ----------

    def prepare(self, folder: str) -> str:
        return self._ensure_dir(normalize_cloud_path(folder, default="/"), create=True)

    def _magnet_selected_idx(self, magnet: str, folder: str, tok: str) -> str:
        """Pick the largest video file in a multi-file torrent."""
        try:
            r = self.http.post(
                "https://pan.baidu.com/rest/2.0/services/cloud_dl",
                params=self._common(tok),
                data={
                    "method": "query_magnetinfo",
                    "app_id": BAIDU_APP_ID,
                    "type": "4",
                    "save_path": folder,
                    "source_url": magnet,
                    "t": str(int(time.time())),
                },
            )
            obj = r.json()
            info = obj.get("magnet_info") if isinstance(obj, dict) else None
            if not isinstance(info, list) or not info:
                return "1"
            exts = (
                ".mkv", ".mp4", ".avi", ".mov", ".ts", ".m2ts", ".rmvb", ".wmv",
                ".flv", ".webm", ".m4v", ".mpg", ".mpeg",
            )
            best_i = 0
            best_score = (-1, -1)
            for i, item in enumerate(info):
                if not isinstance(item, dict):
                    continue
                name = str(item.get("file_name") or item.get("file_path") or "").lower()
                try:
                    size = int(item.get("size") or 0)
                except (TypeError, ValueError):
                    size = 0
                score = (1 if name.endswith(exts) else 0, size)
                if score > best_score:
                    best_score = score
                    best_i = i
            return str(best_i + 1)
        except Exception:
            return "1"

    def submit(
        self, magnet: str, folder: str, captcha_code: str = "", vcode: str = ""
    ) -> None:
        canonical_magnet, _ = normalize_magnet(magnet)
        norm = normalize_cloud_path(folder, default="/")
        self._ensure_dir(norm, create=True)
        tok = self._get_bdstoken()
        # Match the web client: only auth metadata goes in the query string;
        # add_task fields (including captcha input/vcode) go in the form body.
        body = {
            "method": "add_task",
            "app_id": BAIDU_APP_ID,
            "task_from": "0",
            "save_path": norm,
            "source_url": canonical_magnet,
            "t": str(int(time.time())),
        }
        if canonical_magnet.lower().startswith("magnet:"):
            body["type"] = "4"
            body["selected_idx"] = self._magnet_selected_idx(canonical_magnet, norm, tok)
        # Baidu cloud_dl expects the typed answer in `input` and the challenge
        # token returned by the -19 response in `vcode`.
        if captcha_code and vcode:
            body["input"] = captcha_code
            body["vcode"] = vcode
        r = self.http.post(
            "https://pan.baidu.com/rest/2.0/services/cloud_dl",
            params=self._common(tok),
            data=body,
        )
        try:
            obj = r.json()
        except Exception:
            obj = {}
        if isinstance(obj, dict) and obj:
            code = self._errno(obj)
            msg = self._remote_msg(obj)
            if code == -19 or "验证码" in msg or "vcode" in msg.lower():
                token = str(obj.get("vcode") or "")
                img = str(obj.get("img") or "")
                if token and img:
                    raise BaiduCaptchaRequired(token, img)
                raise ValueError(
                    "百度网盘需要验证码，请在网盘页面完成安全验证后重试（也可改用 115 网盘入库）"
                )
            if r.status_code >= 400:
                if code in _BAIDU_AUTH_ERRNOS or "重新登录" in msg:
                    raise BaiduAuthError("百度网盘登录已失效，请重新获取 Cookie 绑定")
                raise ValueError(
                    f"百度网盘提交离线任务被拒绝（HTTP {r.status_code}）：{msg or f'错误码 {code}'}"
                )
            if code == 0:
                return
            if code in _BAIDU_AUTH_ERRNOS or "重新登录" in msg:
                raise BaiduAuthError("百度网盘登录已失效，请重新获取 Cookie 绑定")
            raise ValueError(f"百度网盘离线添加失败：{msg or f'错误码 {code}'}")
        if r.status_code >= 400:
            raise ValueError(
                f"百度网盘提交离线任务被拒绝（HTTP {r.status_code}），请稍后再试或检查账号登录状态"
            )
        r.raise_for_status()
        raise ValueError("百度网盘离线添加失败：返回内容无法识别")

    def fetch_captcha_image(self, url: str) -> str:
        """Fetch a Baidu captcha image through the authenticated session as a data URL."""
        try:
            parsed = urlsplit(str(url or "").strip())
        except ValueError:
            return ""
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not (host == "pan.baidu.com" or host.endswith(".baidu.com")):
            return ""
        target = parsed.geturl()
        try:
            r = self.http.get(target, timeout=10.0)
            if r.status_code != 200 or not r.content or len(r.content) > 512 * 1024:
                return target
            mime = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
            if mime == "image/jpg":
                mime = "image/jpeg"
            if mime not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
                mime = "image/jpeg"
            encoded = base64.b64encode(r.content).decode("ascii")
            return f"data:{mime};base64,{encoded}"
        except Exception:
            return target

    def _list_tasks(self) -> list[dict]:
        r = self.http.post(
            "https://pan.baidu.com/rest/2.0/services/cloud_dl",
            params={
                **self._common(self._get_bdstoken()),
                "method": "list_task",
                "need_task_info": "1",
                "status": "255",
                "start": "0",
                "limit": "1000",
            },
        )
        r.raise_for_status()
        obj = self._parse_json(r, "查询百度网盘离线队列")
        self._raise_for_code(obj, "查询百度网盘离线队列")
        tasks = obj.get("task_info") or []
        if isinstance(tasks, dict):
            tasks = list(tasks.values())
        return [t for t in tasks if isinstance(t, dict)] if isinstance(tasks, list) else []

    def status(self, info_hash: str, folder: str = "") -> dict:
        target = (info_hash or "").lower()
        if target:
            for t in self._list_tasks():
                src = str(t.get("source_url") or "").lower()
                name = str(t.get("task_name") or "").lower()
                if target not in src and target not in name:
                    continue
                try:
                    st = int(str(t.get("status", "0")).strip() or 0)
                except ValueError:
                    st = -1
                try:
                    total = float(t.get("file_size") or 0)
                    done = float(t.get("finished_size") or 0)
                except (TypeError, ValueError):
                    total, done = 0.0, 0.0
                pct = 100.0 if st == 0 else (round(done / total * 100, 1) if total > 0 else 0.0)
                if st == 0:
                    return {"status": "finished", "progress": 100.0}
                if st == 1:
                    return {"status": "downloading" if pct > 0 else "pending", "progress": pct}
                # 2 系统错误, 3 资源不存在, 4 下载超时, 5 下载失败, 6 存储空间不足, 7 任务取消
                return {"status": "error", "progress": pct}
        if folder and self.media_files(folder):
            return {"status": "finished", "progress": 100.0}
        return {"status": "unknown", "progress": 0.0}

    def media_files(self, folder: str) -> list[str]:
        found: list[str] = []

        def walk(path: str, depth: int):
            if depth > 5:
                return
            try:
                items = self.ls(path)
            except BaiduAuthError:
                raise
            except Exception:
                return
            for it in items:
                if it["is_dir"]:
                    walk(it["path"], depth + 1)
                else:
                    ext = posixpath.splitext(it["name"])[1].lower()
                    if ext in MEDIA_EXTS and int(it.get("size") or 0) > 0:
                        found.append(it["path"])

        try:
            walk(normalize_cloud_path(folder, default="/"), 0)
        except BaiduAuthError:
            raise
        except Exception:
            return found
        return found
