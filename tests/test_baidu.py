"""Baidu Netdisk (百度网盘) adapter and integration tests with a mocked Baidu web API."""

from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from cinebridge import app as app_mod
from cinebridge.app import create_app
from cinebridge.baidu import (
    BaiduAuthError,
    BaiduCaptchaRequired,
    BaiduPan,
    cookie_has_bduss,
    normalize_cookie,
)
from cinebridge.core import Store
from cinebridge.engine import Engine

SAMPLE_MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Dune.2024.2160p"
SAMPLE_HASH = "0123456789abcdef0123456789abcdef01234567"
COOKIE = "BDUSS=secretbdussvalue; STOKEN=secretstokenvalue"


class FakeBaiduState:
    def __init__(self):
        self.dirs = {"/", "/Cue影音"}
        self.files: dict[str, list[dict]] = {}
        self.tasks: list[dict] = []
        self.created: list[str] = []
        self.submitted: list[dict] = []
        self.auth_fail = False
        self.add_errno = 0
        self.captcha_required = False
        self.captcha_token = "cap-token-123"
        self.captcha_answer = "AB12"

    def add_dir(self, path: str):
        cur = ""
        for part in [p for p in path.split("/") if p]:
            cur += "/" + part
            self.dirs.add(cur)
        self.created.append(path)


def make_fake_baidu(state: FakeBaiduState):
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        params = dict(request.url.params)
        if path == "/genimage":
            return httpx.Response(
                200, content=b"\xff\xd8\xff\xe0fakejpeg", headers={"content-type": "image/jpeg"}
            )
        if state.auth_fail:
            return httpx.Response(200, json={"errno": -6, "show_msg": "请重新登录"})
        if host == "pcs.baidu.com" and path == "/rest/2.0/pcs/quota":
            return httpx.Response(200, json={"errno": 0, "quota": 10 * 1024**4, "used": 1024**4})
        if path == "/api/gettemplatevariable":
            assert "secretbdussvalue" in request.headers.get("cookie", "")
            return httpx.Response(200, json={"errno": 0, "result": {"bdstoken": "tok-xyz"}})
        if path == "/rest/2.0/xpan/nas":
            assert params.get("method") == "uinfo"
            return httpx.Response(200, json={"errno": 0, "baidu_name": "测试号", "uk": 10001})
        if path == "/api/list":
            assert params.get("bdstoken") == "tok-xyz"
            d = params.get("dir", "/")
            if d not in state.dirs:
                return httpx.Response(200, json={"errno": -9, "show_msg": "文件或目录不存在"})
            rows = []
            for item in sorted(state.dirs):
                if item != d and item.rsplit("/", 1)[0] == (d.rstrip("/") or "") and item != "/":
                    rows.append({"server_filename": item.rsplit("/", 1)[1], "isdir": 1, "size": 0})
            for f in state.files.get(d, []):
                rows.append(f)
            return httpx.Response(200, json={"errno": 0, "list": rows})
        if path == "/api/create":
            assert params.get("bdstoken") == "tok-xyz"
            form = parse_qs(request.content.decode())
            target = form.get("path", [""])[0]
            if target in state.dirs:
                return httpx.Response(200, json={"errno": -8, "show_msg": "该目录下已有同名文件"})
            state.add_dir(target)
            return httpx.Response(200, json={"errno": 0, "fs_id": 1})
        if path == "/rest/2.0/services/cloud_dl":
            assert params.get("bdstoken") == "tok-xyz"
            if request.content:
                params.update(
                    {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
                )
            method = params.get("method")
            if method == "query_magnetinfo":
                return httpx.Response(
                    200,
                    json={
                        "magnet_info": [
                            {"file_name": "trailer.mp4", "size": "100"},
                            {"file_name": "movie.mkv", "size": "9000"},
                            {"file_name": "readme.txt", "size": "10"},
                        ]
                    },
                )
            if method == "add_task":
                if str(params.get("source_url", "")).startswith("magnet:"):
                    assert params.get("type") == "4"
                    assert params.get("selected_idx") == "2"
                if state.captcha_required and (
                    params.get("input") != state.captcha_answer
                    or params.get("vcode") != state.captcha_token
                ):
                    return httpx.Response(
                        403,
                        json={
                            "error_code": -19,
                            "error_msg": "vcode is needed",
                            "show_msg": "需要验证码",
                            "vcode": state.captcha_token,
                            "img": "https://pan.baidu.com/genimage?test",
                        },
                    )
                if state.add_errno:
                    return httpx.Response(200, json={"error_code": state.add_errno, "error_msg": "任务已存在"})
                save_path = params.get("save_path", "")
                if save_path not in state.dirs:
                    return httpx.Response(200, json={"errno": 31023, "show_msg": "保存目录不存在"})
                state.submitted.append({"save_path": save_path, "source_url": params.get("source_url", "")})
                task = {
                    "task_id": str(len(state.tasks) + 1000),
                    "source_url": params.get("source_url", ""),
                    "save_path": save_path,
                    "task_name": "Dune.2024.2160p.mkv",
                    "status": 1,
                    "file_size": 1000,
                    "finished_size": 400,
                }
                state.tasks.append(task)
                return httpx.Response(200, json={"errno": 0, "task_id": task["task_id"]})
            if method == "list_task":
                return httpx.Response(200, json={"errno": 0, "task_info": state.tasks})
        raise AssertionError(f"Unexpected Baidu request: {request.method} {host}{path}?{request.url.query}")

    return handler


def baidu_http(state: FakeBaiduState, cookie: str = COOKIE) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(make_fake_baidu(state)), headers={"Cookie": cookie})


def test_cookie_normalization_and_validation():
    assert normalize_cookie("  BDUSS=abc; STOKEN=def\n") == "BDUSS=abc; STOKEN=def"
    assert normalize_cookie("Cookie: BDUSS=x; STOKEN=y") == "BDUSS=x; STOKEN=y"
    assert normalize_cookie("barebdussvalue") == "BDUSS=barebdussvalue"
    assert cookie_has_bduss("BDUSS=abc; STOKEN=def")
    assert not cookie_has_bduss("STOKEN=def")
    with pytest.raises(ValueError):
        normalize_cookie("   ")
    with pytest.raises(ValueError, match="BDUSS"):
        BaiduPan({"cookie": "STOKEN=only"})


def test_baidu_adapter_full_contract():
    state = FakeBaiduState()
    p = BaiduPan({"cookie": COOKIE, "root": "/Cue影音"}, http=baidu_http(state))

    info = p.user_info()
    assert info["ok"] is True
    assert info["account"] == "测试号"
    assert info["uk"] == "10001"
    assert info["space_remain"].endswith("TB")

    # prepare creates missing nested folders and is idempotent
    folder = p.prepare("/Cue影音/沙丘 [abcd1234]")
    assert folder == "/Cue影音/沙丘 [abcd1234]"
    assert "/Cue影音/沙丘 [abcd1234]" in state.dirs
    assert state.created == ["/Cue影音/沙丘 [abcd1234]"]
    assert p.prepare(folder) == folder
    assert state.created == ["/Cue影音/沙丘 [abcd1234]"]

    # submit sends canonical magnet + save_path
    p.submit(SAMPLE_MAGNET + "&tr=udp://tracker.example:80", folder)
    assert len(state.submitted) == 1
    assert state.submitted[0]["save_path"] == folder
    assert f"btih:{SAMPLE_HASH}" in state.submitted[0]["source_url"]
    assert state.submitted[0]["source_url"] == f"magnet:?xt=urn:btih:{SAMPLE_HASH}&dn=Dune.2024.2160p&tr=udp://tracker.example:80"

    # downloading → finished → media file verification
    st = p.status(SAMPLE_HASH, folder)
    assert st == {"status": "downloading", "progress": 40.0}
    state.tasks[0]["status"] = 0
    st2 = p.status(SAMPLE_HASH, folder)
    assert st2 == {"status": "finished", "progress": 100.0}
    state.files[folder] = [{"server_filename": "Dune.2024.2160p.mkv", "isdir": 0, "size": 123456 }]
    assert p.media_files(folder) == [f"{folder}/Dune.2024.2160p.mkv"]

    # error status mapping
    state.tasks[0]["status"] = 5
    assert p.status(SAMPLE_HASH, folder)["status"] == "error"
    # unknown hash + folder without media → unknown
    state.dirs.add("/空目录")
    assert p.status("f" * 40, "/空目录")["status"] == "unknown"


def test_baidu_adapter_errors():
    state = FakeBaiduState()
    p = BaiduPan({"cookie": COOKIE}, http=baidu_http(state))
    state.auth_fail = True
    with pytest.raises(BaiduAuthError, match="登录已失效"):
        p.user_info()
    # real-world expired cookie shape from cloud_dl: error_code 36004 + 请重新登录再试
    def relogin_handler(request):
        return httpx.Response(
            200,
            json={"error_code": 36004, "error_msg": "no permission", "show_msg": "请重新登录再试"},
        )
    p3 = BaiduPan({"cookie": COOKIE}, http=httpx.Client(transport=httpx.MockTransport(relogin_handler), headers={"Cookie": COOKIE}))
    with pytest.raises(BaiduAuthError):
        p3.status(SAMPLE_HASH, "/Cue影音")
    with pytest.raises(BaiduAuthError):
        p.ls("/Cue影音")
    state.auth_fail = False

    state.add_errno = 31071
    with pytest.raises(ValueError, match="任务已存在"):
        p.submit(SAMPLE_MAGNET, "/Cue影音")

    with pytest.raises(ValueError, match="找不到目录"):
        p.ls("/不存在的目录")

    # non-JSON body (e.g. redirected login page) → auth error
    def html_handler(request):
        return httpx.Response(200, text="<html>login</html>", headers={"content-type": "text/html"})

    p2 = BaiduPan({"cookie": COOKIE}, http=httpx.Client(transport=httpx.MockTransport(html_handler)))
    with pytest.raises(BaiduAuthError):
        p2.ls("/")


def test_store_baidu_connection_validation_and_encryption(tmp_path):
    store = Store(tmp_path)
    with pytest.raises(ValueError, match="BDUSS"):
        store.save_connection(
            {"name": "百度网盘", "kind": "baidu", "config": {"cookie": "STOKEN=abc", "root": "/Cue影音"}}
        )
    conn = store.save_connection(
        {"name": "百度网盘 · 测试号", "kind": "baidu", "config": {"cookie": COOKIE, "root": "/Cue影音"}}
    )
    assert conn["config"]["root"] == "/Cue影音"
    assert "secretbdussvalue" not in json.dumps(conn, ensure_ascii=False)
    raw = store.connection(conn["id"], private=True)
    assert raw["config"]["cookie"] == COOKIE
    # non-private listing only exposes has_cookie
    public = store.connections()[0]
    assert public["has_cookie"] is True
    assert "secretbdussvalue" not in json.dumps(public, ensure_ascii=False)


class DummyBaidu:
    def __init__(self, cfg):
        self.cfg = cfg

    def user_info(self):
        return {"ok": True, "account": "测试号", "uk": "10001", "space_remain": "9.00 TB"}

    def prepare(self, folder):
        return folder

    def ls(self, path="/"):
        return [
            {"name": "Cue影音", "path": "/Cue影音", "is_dir": True, "size": 0},
            {"name": "电影", "path": "/电影", "is_dir": True, "size": 0},
        ]

    def ls_dirs(self, path="/"):
        return self.ls(path)

    def submit(self, magnet, folder):
        pass

    def status(self, h, folder=""):
        return {"status": "unknown", "progress": 0}

    def media_files(self, folder):
        return []

    def close(self):
        pass


def test_baidu_bind_folder_task_and_unbind_api(tmp_path, monkeypatch):
    app = create_app(tmp_path, worker=False)
    monkeypatch.setattr(app_mod, "BaiduPan", DummyBaidu)
    client = TestClient(app)

    # invalid cookie rejected before any network call
    bad = client.post("/api/baidu/bind", json={"cookie": "STOKEN=only", "root": "/Cue影音"})
    assert bad.status_code == 400
    assert "BDUSS" in bad.json()["detail"]

    # bind Douban first so auto_download gets wired to the Baidu drive
    db = client.post("/api/cue/douban", json={"input": "11223344", "enabled": True})
    assert db.status_code == 200

    r = client.post("/api/baidu/bind", json={"cookie": COOKIE, "root": "/Cue影音"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "confirmed"
    assert body["account"] == "测试号"
    assert body["space_remain"] == "9.00 TB"
    assert "secretbdussvalue" not in json.dumps(body, ensure_ascii=False)

    st = client.get("/api/cue/state").json()
    assert st["mode"] == "115"
    assert st["has_115"] is True
    assert st["has_baidu"] is True
    assert st["drive"]["kind"] == "baidu"
    assert st["douban"]["auto_download"] is True
    assert "secretbdussvalue" not in json.dumps(st, ensure_ascii=False)
    cid = st["drive"]["id"]
    assert st["douban"]["downloader_id"] == cid

    # diagnostics must mask the Baidu account name / cookie
    diag = client.get("/api/diagnostics").json()
    assert "secretbdussvalue" not in json.dumps(diag, ensure_ascii=False)
    assert any(c["kind"] == "baidu" and c["name"] == "百度网盘" for c in diag["connections"])

    # connection test reports Baidu provider
    t = client.post(f"/api/connections/{cid}/test")
    assert t.status_code == 200
    assert "百度网盘" in t.json()["message"]
    assert "测试号" in t.json()["message"]

    # folder browsing / folder root update go through the active Baidu drive
    fl = client.get("/api/115/folders?path=/")
    assert fl.status_code == 200
    assert [f["name"] for f in fl.json()["folders"]] == ["Cue影音", "电影"]
    upd = client.post("/api/115/folder", json={"root": "/电影", "create": True})
    assert upd.status_code == 200
    assert upd.json()["config"]["root"] == "/电影"

    # manual import + enqueue → routed to the Baidu connection even without downloader_id
    item = client.post("/api/import", json={"title": "Dune 2024", "magnet": SAMPLE_MAGNET}).json()
    task = client.post("/api/tasks", json={"resource_id": item["id"]})
    assert task.status_code == 200, task.text
    assert task.json()["downloader_id"] == cid

    # switch to magnet mode then back via drive_kind=baidu
    m1 = client.post("/api/cue/mode", json={"mode": "magnet", "setup_done": True})
    assert m1.json()["mode"] == "magnet"
    m2 = client.post("/api/cue/mode", json={"mode": "115", "drive_kind": "baidu", "setup_done": True})
    assert m2.json()["mode"] == "115"
    assert m2.json()["drive"]["kind"] == "baidu"

    # unbind Baidu → back to magnet, no residual Baidu connection
    un = client.delete("/api/cue/baidu")
    assert un.status_code == 200
    st2 = un.json()
    assert st2["has_baidu"] is False
    assert st2["has_115"] is False
    assert st2["mode"] == "magnet"


def test_engine_submits_and_completes_baidu_task(tmp_path):
    state = FakeBaiduState()
    store = Store(tmp_path)
    store.set_setting("mode", "115")
    store.set_setting("drive_kind", "baidu")
    conn = store.save_connection(
        {
            "id": "baidu-direct",
            "name": "百度网盘 · 测试号",
            "kind": "baidu",
            "config": {"cookie": COOKIE, "account": "测试号", "uid": "10001", "root": "/Cue影音"},
            "enabled": True,
        }
    )
    item = store.cache_resource(
        {
            "title": "Dune 2024",
            "name": "Dune.2024.2160p.mkv",
            "year": 2024,
            "resolution": 2160,
            "magnet": SAMPLE_MAGNET,
            "size": 5_000_000_000,
            "format": "magnet",
        },
        "import",
    )
    engine = Engine(store, downloader_factory=lambda c: BaiduPan(c["config"], http=baidu_http(state)))
    task = engine.enqueue_resource(item["id"])
    assert task["downloader_id"] == conn["id"]

    # tick 1: claim → prepare (creates folder) → submit → status polling sees downloading
    engine.tick()
    t = store.task(task["id"])
    assert t["status"] == "downloading"
    assert t["progress"] == 40.0
    assert len(state.submitted) == 1
    save_path = state.submitted[0]["save_path"]
    assert save_path.startswith("/Cue影音/")
    assert save_path in state.dirs

    # remote finishes and a media file appears → tick 2 completes with verified files
    state.tasks[0]["status"] = 0
    state.files[save_path] = [{"server_filename": "Dune.2024.2160p.mkv", "isdir": 0, "size": 8_000_000_000}]
    engine.tick()
    t2 = store.task(task["id"])
    assert t2["status"] == "completed"
    assert t2["files"] == [f"{save_path}/Dune.2024.2160p.mkv"]
    assert "已验证" in t2["message"]

    # second task: remote failure → failed with Baidu-specific guidance
    item2 = store.cache_resource(
        {
            "title": "Arrival 2016",
            "name": "Arrival.2016.2160p.mkv",
            "year": 2016,
            "resolution": 2160,
            "magnet": "magnet:?xt=urn:btih:" + "a" * 40,
            "size": 5_000_000_000,
            "format": "magnet",
        },
        "import",
    )
    task2 = engine.enqueue_resource(item2["id"])
    engine.tick()  # submit; fake list returns task0 (finished) + task1 (downloading)
    state.tasks[-1]["status"] = 5
    engine.tick()
    t3 = store.task(task2["id"])
    assert t3["status"] == "failed"
    assert "百度网盘" in t3["message"]

    # third task: expired cookie surfaces auth error message without crashing
    item3 = store.cache_resource(
        {
            "title": "Interstellar 2014",
            "name": "Interstellar.2014.2160p.mkv",
            "year": 2014,
            "resolution": 2160,
            "magnet": "magnet:?xt=urn:btih:" + "b" * 40,
            "size": 5_000_000_000,
            "format": "magnet",
        },
        "import",
    )
    task3 = engine.enqueue_resource(item3["id"])
    engine.tick()  # submits
    state.auth_fail = True
    engine.tick()
    t4 = store.task(task3["id"])
    assert "登录已失效" in t4["message"]


def test_baidu_submit_vcode_403_reports_security_verification():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/gettemplatevariable":
            return httpx.Response(200, json={"errno": 0, "result": {"bdstoken": "tok-xyz"}})
        if path == "/api/list":
            return httpx.Response(
                200,
                json={"errno": 0, "list": [{"server_filename": "Cue影音", "isdir": 1, "size": 0}]},
            )
        if path == "/rest/2.0/services/cloud_dl":
            return httpx.Response(
                403,
                json={
                    "error_code": -19,
                    "error_msg": "vcode is needed",
                    "show_msg": "需要验证码",
                    "vcode": "abc",
                    "img": "https://pan.baidu.com/genimage?abc",
                },
            )
        raise AssertionError(f"unexpected request: {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Cookie": COOKIE})
    p = BaiduPan({"cookie": COOKIE, "root": "/Cue影音"}, http=client)
    with pytest.raises(ValueError, match="需要验证码"):
        p.submit(SAMPLE_MAGNET, "/Cue影音")
    with pytest.raises(ValueError, match="115 网盘"):
        p.submit(SAMPLE_MAGNET, "/Cue影音")


def test_baidu_submit_captcha_challenge_and_solve():
    state = FakeBaiduState()
    state.captcha_required = True
    p = BaiduPan({"cookie": COOKIE, "root": "/Cue影音"}, http=baidu_http(state))

    with pytest.raises(BaiduCaptchaRequired) as excinfo:
        p.submit(SAMPLE_MAGNET, "/Cue影音")
    exc = excinfo.value
    assert exc.vcode == state.captcha_token
    assert exc.img == "https://pan.baidu.com/genimage?test"
    assert "需要验证码" in str(exc)
    image = p.fetch_captcha_image(exc.img)
    assert image.startswith("data:image/jpeg;base64,")
    assert state.submitted == []

    p.submit(SAMPLE_MAGNET, "/Cue影音", captcha_code="AB12", vcode=exc.vcode)
    assert len(state.submitted) == 1


def test_engine_baidu_captcha_challenge_roundtrip(tmp_path):
    state = FakeBaiduState()
    state.captcha_required = True
    store = Store(tmp_path)
    store.set_setting("mode", "115")
    store.set_setting("drive_kind", "baidu")
    store.save_connection(
        {
            "id": "baidu-direct",
            "name": "百度网盘 · 测试号",
            "kind": "baidu",
            "config": {"cookie": COOKIE, "account": "测试号", "uid": "10001", "root": "/Cue影音"},
            "enabled": True,
        }
    )
    item = store.cache_resource(
        {
            "title": "Dune 2024",
            "name": "Dune.2024.2160p.mkv",
            "year": 2024,
            "resolution": 2160,
            "magnet": SAMPLE_MAGNET,
            "size": 5_000_000_000,
            "format": "magnet",
        },
        "import",
    )
    engine = Engine(store, downloader_factory=lambda c: BaiduPan(c["config"], http=baidu_http(state)))
    task = engine.enqueue_resource(item["id"])

    engine.tick()
    failed = store.task(task["id"])
    assert failed["status"] == "failed"
    assert "需要验证码" in failed["message"]
    decorated = engine.decorate_tasks(store.tasks())
    captcha = next(t["captcha"] for t in decorated if t["id"] == task["id"])
    assert captcha["image"].startswith("data:image/jpeg;base64,")
    assert "vcode" not in captcha
    assert state.submitted == []

    # Wrong code refreshes the challenge instead of submitting.
    assert engine.submit_captcha(task["id"], "WR9") is True
    store.update_task(task["id"], status="queued", progress=0, message="正在提交验证码")
    engine.tick()
    assert store.task(task["id"])["status"] == "failed"
    decorated2 = engine.decorate_tasks(store.tasks())
    captcha2 = next(t["captcha"] for t in decorated2 if t["id"] == task["id"])
    assert captcha2["id"] != captcha["id"]
    assert state.submitted == []

    # Correct code reaches add_task with input/vcode and moves to downloading.
    assert engine.submit_captcha(task["id"], "AB12") is True
    store.update_task(task["id"], status="queued", progress=0, message="正在提交验证码")
    engine.tick()
    final = store.task(task["id"])
    assert final["status"] == "downloading"
    assert len(state.submitted) == 1
    assert "captcha" not in next(t for t in engine.decorate_tasks(store.tasks()) if t["id"] == task["id"])


def test_task_captcha_api_requires_challenge_and_queues_answer(tmp_path):
    app = create_app(tmp_path, worker=False)
    client = TestClient(app)
    store = app.state.store
    engine = app.state.engine
    conn = store.save_connection(
        {
            "id": "baidu-direct",
            "name": "百度网盘 · 测试号",
            "kind": "baidu",
            "config": {"cookie": COOKIE, "account": "测试号", "uid": "10001", "root": "/Cue影音"},
            "enabled": True,
        }
    )
    store.set_setting("mode", "115")
    store.set_setting("drive_kind", "baidu")
    item = store.cache_resource(
        {"title": "Dune 2024", "magnet": SAMPLE_MAGNET, "format": "magnet"}, "import"
    )
    task = client.post("/api/tasks", json={"resource_id": item["id"]}).json()
    tid = task["id"]
    with engine.lock:
        store.update_task(tid, status="failed", message="百度网盘需要验证码，请输入图中字符后继续提交")
        engine._captcha_challenges[tid] = {
            "id": "cap1",
            "vcode": "cap-token-123",
            "image": "data:image/jpeg;base64,abc",
            "created": 1_800_000_000,
        }

    st = client.get("/api/cue/state").json()
    captcha_task = next(t for t in st["tasks"] if t["id"] == tid)
    assert captcha_task["captcha"] == {"id": "cap1", "image": "data:image/jpeg;base64,abc"}

    bad = client.post(f"/api/tasks/{tid}/captcha", json={"code": ""})
    assert bad.status_code == 422
    ok = client.post(f"/api/tasks/{tid}/captcha", json={"code": "AB12"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "queued"
    assert engine._captcha_answers[tid] == {"code": "AB12", "vcode": "cap-token-123"}
    again = client.post(f"/api/tasks/{tid}/captcha", json={"code": "AB12"})
    assert again.status_code == 400
    assert conn["id"] == task["downloader_id"]
