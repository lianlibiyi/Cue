"""Tests for Douban 'watched' high-rating archive and weekly AI recommendations."""

from __future__ import annotations

import json
import time
import types

import httpx
import pytest
from fastapi.testclient import TestClient

from cinebridge import ai as ai_mod
from cinebridge.app import create_app
from cinebridge.connectors import DoubanSource
from cinebridge.core import Store
from cinebridge.engine import Engine

UCOOKIE = "BDUSS=secretbdussvalue; STOKEN=secretstokenvalue"
MAG_A = "magnet:?xt=urn:btih:" + "aa" * 20
MAG_B = "magnet:?xt=urn:btih:" + "bb" * 20


def _douban_item(sid: str, title: str, year: int, rating: int | None, cls: str = "") -> str:
    rating_span = f'<span class="rating{rating}-t"></span>' if rating else ""
    item_cls = f"item {cls}".strip()
    return f"""
      <div class="{item_cls}">
        <div class="pic"><a href="https://movie.douban.com/subject/{sid}/" class="nbg" title="{title}">
          <img alt="{title}" src="https://img1.doubanio.com/view/photo/{sid}.jpg"></a></div>
        <div class="info">
          <ul>
            <li class="title"><a href="https://movie.douban.com/subject/{sid}/"><em>{title}</em></a></li>
            <li class="intro">{year}-01-02 / 导演 / 100分钟</li>
            <li>{rating_span}<span class="date">2024-01-01</span></li>
          </ul>
        </div>
      </div>"""


def _douban_page() -> str:
    return (
        "<html><head><title>测试看过的影视(3)</title></head><body>"
        '<h1>测试看过的影视(3)</h1><div class="grid-view">'
        + _douban_item("101", "五星好片", 2020, 5)
        + _douban_item("102", "四星好片", 2019, 4)
        + _douban_item("103", "一星烂片", 2018, 1)
        + "</div></body></html>"
    )


def test_douban_collect_rating_parse_and_min_rating_filter():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "movie.douban.com"
        assert "/people/199215372/collect" in request.url.path
        return httpx.Response(200, text=_douban_page(), headers={"content-type": "text/html"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    src = DoubanSource(http=client, sleep=lambda *_: None, allow_truncate=True)
    all_items = src.fetch("199215372", ["collect"])
    assert [(x["subject_id"], x["rating"]) for x in all_items] == [
        ("101", 5),
        ("102", 4),
        ("103", 1),
    ]
    assert all_items[0]["title"] == "五星好片"
    assert all_items[0]["year"] == 2020

    src2 = DoubanSource(http=client, sleep=lambda *_: None, allow_truncate=True)
    filtered = src2.fetch("199215372", ["collect"], min_rating=3)
    assert [x["subject_id"] for x in filtered] == ["101", "102"]
    assert src2.snapshot["visible"] == 2
    assert src2.snapshot["declared"] == 3
    assert src2.snapshot["filtered"] == 1
    assert src2.snapshot["min_rating"] == 3

    with pytest.raises(ValueError):
        src2.fetch("199215372", ["collect"], min_rating=9)
    client.close()


def test_store_ai_config_encrypted_and_recommendations_dedupe(tmp_path):
    store = Store(tmp_path)
    public = store.save_ai_config(
        {
            "base_url": "https://api.example.com/v1/chat/completions",
            "model": "deepseek-chat",
            "api_key": "sk-super-secret-xyz",
            "enabled": True,
        }
    )
    assert public["has_key"] is True
    assert "api_key" not in public
    assert "sk-super-secret-xyz" not in json.dumps(public)
    raw = store.get_setting("ai_config")
    assert "sk-super-secret-xyz" not in raw
    assert "api.example.com" not in raw
    private = store.get_ai_config(private=True)
    assert private["api_key"] == "sk-super-secret-xyz"
    assert private["base_url"] == "https://api.example.com/v1/chat/completions"

    # Empty api_key keeps stored secret; clear_api_key removes it.
    store.save_ai_config({"base_url": "https://api.example.com/v1", "model": "m2", "api_key": "", "enabled": False})
    assert store.get_ai_config(private=True)["api_key"] == "sk-super-secret-xyz"
    store.save_ai_config(
        {"base_url": "https://api.example.com/v1", "model": "m2", "api_key": "", "enabled": False, "clear_api_key": True}
    )
    assert store.get_ai_config(private=True)["api_key"] == ""
    with pytest.raises(ValueError):
        store.save_ai_config({"base_url": "ftp://bad", "model": "m", "enabled": True})

    recs = store.save_ai_recommendations(
        [
            {"title": "冷门片甲", "year": 1999, "reason": "理由甲"},
            {"title": "冷门片甲", "year": 1999, "reason": "重复"},
            {"title": "冷门片乙", "year": None, "reason": "理由乙"},
        ],
        batch="2027-01-01",
    )
    assert [r["title"] for r in recs] == ["冷门片甲", "冷门片乙"]
    again = store.save_ai_recommendations([{"title": "冷门片甲", "year": 1999, "reason": "再来"}])
    assert again == []
    rows = store.ai_recommendations()
    assert len(rows) == 2
    assert all(r["status"] == "pending" for r in rows)
    updated = store.update_ai_recommendation(rows[0]["id"], status="rejected", decided=1.0)
    assert updated["status"] == "rejected"


def test_ai_prompt_parse_and_openai_compatible_request(monkeypatch):
    msgs = ai_mod.build_recommendation_messages(
        [{"title": "五星神作", "year": 2001}, {"title": "另一部五星", "year": 1998}],
        ["已经看过的片", "五星神作"],
    )
    user_text = msgs[1]["content"]
    assert "《五星神作》 (2001)" in user_text
    assert "《另一部五星》" in user_text
    assert "《已经看过的片》" in user_text
    assert "JSON" in user_text

    content = """<think>分析一下</think>
```json
[
  {"title": "《冷门好片A》", "year": 2003, "reason": "符合口味"},
  {"title": "冷门好片A", "year": 2003, "reason": "重复"},
  {"title": "已经看过的片", "year": 2000, "reason": "应被排除"},
  {"title": "冷门好片B", "year": "1997", "reason": "另一部"},
  {"title": "", "year": 2000, "reason": "无效"}
]
```"""
    parsed = ai_mod.parse_recommendations(content, excluded_titles=["已经看过的片"])
    assert [r["title"] for r in parsed] == ["冷门好片A", "冷门好片B"]
    assert parsed[0]["year"] == 2003 and parsed[1]["year"] == 1997

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer sk-test-key"
        body = json.loads(request.content)
        assert body["model"] == "test-model"
        assert body["messages"][0]["role"] == "system"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                [
                                    {"title": f"片{i}", "year": 1990 + i, "reason": "理由"}
                                    for i in range(1, 6)
                                ],
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    out = ai_mod.request_recommendations(
        {"base_url": "https://api.example.com/v1", "model": "test-model", "api_key": "sk-test-key"},
        [{"title": "五星神作", "year": 2001}],
        ["已经看过的片"],
        http=http,
    )
    assert [r["title"] for r in out] == ["片1", "片2", "片3", "片4", "片5"]
    assert len(calls) == 1
    http.close()

    def fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="bad key sk-test-key")

    http2 = httpx.Client(transport=httpx.MockTransport(fail_handler))
    with pytest.raises(ValueError) as ei:
        ai_mod.request_recommendations(
            {"base_url": "https://api.example.com/v1/chat/completions", "model": "m", "api_key": "sk-test-key"},
            [{"title": "x"}],
            [],
            http=http2,
        )
    assert "HTTP 401" in str(ei.value)
    assert "sk-test-key" not in str(ei.value)
    http2.close()


class FakeDoubanWatched:
    calls: list[tuple] = []
    items = [
        {"subject_id": "201", "title": "五星冷门", "year": 2020, "rating": 5, "cover": ""},
        {"subject_id": "202", "title": "四星佳片", "year": 2019, "rating": 4, "cover": ""},
        {"subject_id": "203", "title": "二星普通", "year": 2018, "rating": 2, "cover": ""},
    ]

    def __init__(self, allow_truncate=False):
        self.nickname = "测试用户"
        self.http = types.SimpleNamespace(close=lambda: None)
        self.snapshot = {}

    def fetch(self, user_id, statuses, max_pages=100, on_preview=None, min_rating=None):
        FakeDoubanWatched.calls.append((user_id, list(statuses), min_rating))
        items = [
            dict(x)
            for x in FakeDoubanWatched.items
            if min_rating is None or (x.get("rating") or 0) >= min_rating
        ]
        self.snapshot = {
            "visible": len(items),
            "declared": len(FakeDoubanWatched.items),
            "filtered": len(FakeDoubanWatched.items) - len(items),
            "visibility_gap": False,
            "min_rating": min_rating,
        }
        return items


def _engine_with_drive(tmp_path):
    store = Store(tmp_path)
    conn = store.save_connection(
        {"name": "百度网盘", "kind": "baidu", "config": {"cookie": UCOOKIE, "root": "/Cue影音"}, "enabled": True}
    )
    store.set_setting("mode", "115")
    store.set_setting("drive_kind", "baidu")
    store.save_subscription(
        {
            "name": "我的豆瓣想看",
            "user_id": "199215372",
            "statuses": ["wish"],
            "enabled": True,
            "auto_download": True,
            "downloader_id": conn["id"],
        }
    )
    return store, Engine(store, downloader_factory=lambda c: None)


def test_watched_sync_archive_search_and_queue(tmp_path, monkeypatch):
    FakeDoubanWatched.calls = []
    monkeypatch.setattr("cinebridge.engine.DoubanSource", FakeDoubanWatched)
    store, engine = _engine_with_drive(tmp_path)
    store.cache_resource(
        {"title": "五星冷门", "name": "五星冷门.2020.2160p.mkv", "magnet": MAG_A, "year": 2020}, "import"
    )
    store.cache_resource(
        {"title": "四星佳片", "name": "四星佳片.2019.1080p.mkv", "magnet": MAG_B, "year": 2019}, "import"
    )
    store.set_setting("watched_min_rating", "3")
    store.set_setting("watched_last_attempt", "0")

    res = engine.sync_watched(manual=True)
    assert FakeDoubanWatched.calls == [("199215372", ["collect"], 3)]
    assert res["total"] == 2 and res["inserted"] == 2 and res["filtered"] == 1
    rows = store.watched_archive()
    assert {r["title"] for r in rows} == {"五星冷门", "四星佳片"}
    assert {r["rating"] for r in rows} == {5, 4}
    assert all(r["status"] == "waiting" for r in rows)
    assert "归档 2 部" in store.get_setting("watched_message")

    engine._search_watched_inner()
    rows = {r["title"]: r for r in store.watched_archive()}
    tasks = store.tasks()
    assert len(tasks) == 2
    assert rows["五星冷门"]["status"] == "queued" and rows["五星冷门"]["task_id"]
    assert rows["四星佳片"]["status"] == "queued" and rows["四星佳片"]["task_id"]
    assert all(t["downloader_id"] for t in tasks)


def test_ai_generation_uses_five_star_taste_then_approve_or_reject(tmp_path, monkeypatch):
    store, engine = _engine_with_drive(tmp_path)
    store.ingest_watched(
        [
            {"subject_id": "301", "title": "我的五星A", "year": 2001, "rating": 5, "cover": ""},
            {"subject_id": "302", "title": "我的四星B", "year": 2002, "rating": 4, "cover": ""},
            {"subject_id": "303", "title": "我的五星C", "year": 2003, "rating": 5, "cover": ""},
        ]
    )
    store.save_ai_config(
        {
            "base_url": "https://api.example.com/v1",
            "model": "taste-model",
            "api_key": "sk-ai-secret",
            "enabled": True,
        }
    )
    captured = {}

    def fake_request(config, five_star, excluded, **kwargs):
        captured["config"] = config
        captured["five_star"] = five_star
        captured["excluded"] = excluded
        return [
            {"title": "AI冷门甲", "year": 1998, "reason": "气质接近五星A"},
            {"title": "AI冷门乙", "year": 1999, "reason": "延续你的审美"},
        ]

    monkeypatch.setattr("cinebridge.engine.request_recommendations", fake_request)
    out = engine.generate_ai_recommendations(manual=True)
    assert len(out["inserted"]) == 2
    assert {x["title"] for x in captured["five_star"]} == {"我的五星A", "我的五星C"}
    assert "我的四星B" in captured["excluded"]
    assert captured["config"]["api_key"] == "sk-ai-secret"
    meta = store.ai_meta()
    assert meta["last_run"] > 0 and "已生成 2 部" in meta["message"]

    recs = store.ai_recommendations()
    assert all(r["status"] == "pending" for r in recs)
    rec_by_title = {r["title"]: r for r in recs}
    store.cache_resource(
        {"title": "AI冷门甲", "name": "AI冷门甲.1998.2160p.mkv", "magnet": MAG_A, "year": 1998}, "import"
    )
    approved = engine.approve_ai_recommendation(rec_by_title["AI冷门甲"]["id"])
    assert approved["ok"] is True
    assert approved["recommendation"]["status"] == "queued"
    task = store.task(approved["task_id"])
    assert task and task["title"] == "AI冷门甲"
    rejected = engine.reject_ai_recommendation(rec_by_title["AI冷门乙"]["id"])
    assert rejected["status"] == "rejected"
    with pytest.raises(ValueError):
        engine.approve_ai_recommendation(rec_by_title["AI冷门乙"]["id"])


def test_weekly_ai_scheduler_due_and_retry_guard(tmp_path, monkeypatch):
    store, engine = _engine_with_drive(tmp_path)
    store.save_ai_config(
        {"base_url": "https://api.example.com/v1", "model": "m", "api_key": "k", "enabled": True}
    )
    started = []
    monkeypatch.setattr(engine, "start_ai_generation", lambda manual=True: started.append(manual))

    now = time.time()
    store.set_ai_meta(last_run=now - 3600, last_attempt=now - 3600)
    engine.maybe_start_ai_weekly()
    assert started == []

    store.set_ai_meta(last_run=now - 8 * 86400, last_attempt=now - 8 * 86400)
    engine.maybe_start_ai_weekly()
    assert started == []  # no five-star entries yet -> sets message instead of calling API

    store.ingest_watched([{"subject_id": "401", "title": "五星", "year": 2000, "rating": 5, "cover": ""}])
    store.set_ai_meta(last_run=now - 8 * 86400, last_attempt=now - 8 * 86400)
    engine.maybe_start_ai_weekly()
    assert started == [False]

    # A failed attempt within the retry window must not spam the LLM API.
    started.clear()
    store.set_ai_meta(last_run=0, last_attempt=now - 3600)
    engine.maybe_start_ai_weekly()
    assert started == []


def test_api_endpoints_no_secret_leak_and_background_sync(tmp_path, monkeypatch):
    FakeDoubanWatched.calls = []
    monkeypatch.setattr("cinebridge.engine.DoubanSource", FakeDoubanWatched)
    app = create_app(tmp_path, worker=False, use_default_source=False)
    client = TestClient(app)
    store = client.app.state.store
    store.save_subscription({"name": "我的豆瓣想看", "user_id": "199215372", "statuses": ["wish"], "enabled": True})

    r = client.post(
        "/api/ai/config",
        json={
            "base_url": "https://api.example.com/v1",
            "model": "deepseek-chat",
            "api_key": "sk-api-secret-999",
            "enabled": True,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ai"]["configured"] is True and body["ai"]["has_key"] is True
    assert "sk-api-secret-999" not in r.text
    state_text = client.get("/api/cue/state").text
    assert "sk-api-secret-999" not in state_text
    assert '"has_key":true' in state_text
    diag_text = client.get("/api/diagnostics").text
    assert "sk-api-secret-999" not in diag_text
    assert "api.example.com" not in diag_text

    # Preserve stored key when frontend leaves the password field blank.
    r2 = client.post(
        "/api/ai/config",
        json={"base_url": "https://api.example.com/v1", "model": "deepseek-chat", "api_key": "", "enabled": True},
    )
    assert r2.status_code == 200
    assert store.get_ai_config(private=True)["api_key"] == "sk-api-secret-999"

    # Watched sync endpoint runs in background and stores archive rows.
    r3 = client.post("/api/cue/douban/watched", json={"enabled": True, "min_rating": 3, "sync_now": True})
    assert r3.status_code == 200, r3.text
    for _ in range(150):
        st = client.get("/api/cue/state").json()
        if st["watched"]["total"] == 2 and "正在同步" not in st["watched"]["message"]:
            break
        time.sleep(0.02)
    st = client.get("/api/cue/state").json()
    assert st["watched"]["total"] == 2
    assert st["watched"]["min_rating"] == 3
    assert st["watched"]["enabled"] is True
    assert {i["rating"] for i in st["watched"]["items"]} == {5, 4}
    assert FakeDoubanWatched.calls and FakeDoubanWatched.calls[-1] == ("199215372", ["collect"], 3)

    # Add a drive + imported source so approved AI recommendation can enqueue.
    store.save_connection(
        {"name": "百度网盘", "kind": "baidu", "config": {"cookie": UCOOKIE, "root": "/Cue影音"}, "enabled": True}
    )
    store.set_setting("mode", "115")
    store.set_setting("drive_kind", "baidu")
    store.cache_resource(
        {"title": "接口冷门片", "name": "接口冷门片.1997.2160p.mkv", "magnet": MAG_A, "year": 1997}, "import"
    )

    def fake_req(config, five_star, excluded, **kwargs):
        return [
            {"title": "接口冷门片", "year": 1997, "reason": "测试"},
            {"title": "接口忽略片", "year": 1996, "reason": "测试忽略"},
        ]

    monkeypatch.setattr("cinebridge.engine.request_recommendations", fake_req)
    r4 = client.post("/api/ai/recommendations/generate")
    assert r4.status_code == 200, r4.text
    for _ in range(150):
        recs = client.get("/api/cue/state").json()["recommendations"]
        if len(recs) == 2:
            break
        time.sleep(0.02)
    recs = client.get("/api/cue/state").json()["recommendations"]
    assert {x["title"] for x in recs} == {"接口冷门片", "接口忽略片"}
    by_title = {x["title"]: x for x in recs}
    r5 = client.post(f"/api/ai/recommendations/{by_title['接口冷门片']['id']}/approve")
    assert r5.status_code == 200, r5.text
    assert r5.json()["recommendation"]["status"] == "queued"
    r6 = client.post(f"/api/ai/recommendations/{by_title['接口忽略片']['id']}/reject")
    assert r6.status_code == 200, r6.text
    assert r6.json()["recommendation"]["status"] == "rejected"
    st = client.get("/api/cue/state").json()
    assert any(t["title"] == "接口冷门片" for t in st["tasks"])
    diag = client.get("/api/diagnostics").json()
    assert diag["watched_archive"] == 2
    assert diag["ai"]["has_key"] is True
    assert "api_key" not in json.dumps(diag)

    # Generate without five-star entries or config should return a clear 400 instead of 500.
    empty_app = create_app(tmp_path / "empty", worker=False, use_default_source=False)
    c2 = TestClient(empty_app)
    rr = c2.post("/api/ai/recommendations/generate")
    assert rr.status_code == 400
    assert "配置大模型" in rr.json()["detail"]
