import contextlib
import inspect
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from .ai import request_recommendations
from .baidu import BaiduAuthError, BaiduCaptchaRequired, BaiduPan
from .cd2 import CD2
from .connectors import (
    AlistSource,
    DoubanRateLimitError,
    DoubanSource,
    GatewaySource,
    JsonSource,
    choose_candidate,
    is_valid_douban_uid,
    safe_poster_url,
)
from .core import is_safe_user_error, normalize_magnet
from .p115 import P115AuthError, P115Direct

DRIVE_KINDS = ("p115", "baidu", "cd2")
AUTH_ERRORS = (P115AuthError, BaiduAuthError)
DEFAULT_PUBLIC_GATEWAY = "https://cue-api.nyork.cn"
BUILTIN_SOURCE_ID = "builtin-gateway"


def _default_downloader(connection):
    if connection["kind"] == "p115":
        return P115Direct(connection["config"])
    if connection["kind"] == "baidu":
        return BaiduPan(connection["config"])
    return CD2(connection["config"])


def _drive_label(kind: str) -> str:
    return {"p115": "115 网盘", "baidu": "百度网盘", "cd2": "CloudDrive2"}.get(kind or "", "网盘")


class Engine:
    SEARCH_CACHE_TTL = 120.0
    WATCHED_SYNC_INTERVAL = 6 * 3600
    WATCHED_SEARCH_INTERVAL = 6 * 3600
    WATCHED_SEARCH_BATCH = 12
    AI_WEEKLY_INTERVAL = 7 * 24 * 3600
    AI_RETRY_INTERVAL = 6 * 3600
    VERIFY_MAX_TRIES = 4

    def __init__(self, store, downloader_factory=None, default_gateway: str = ""):
        self.store = store
        self.downloader_factory = downloader_factory or _default_downloader
        self.default_gateway = (default_gateway or "").strip()
        self.lock = threading.RLock()
        self._tick_lock = threading.Lock()
        self._search_waiting_lock = threading.Lock()
        self._search_pending = False
        self._syncing_sids: set[str] = set()
        self._syncing_watched = False
        self._ai_gate = threading.Lock()
        self._search_cache: dict[tuple, tuple[float, list[dict]]] = {}
        self._verify_retries: dict[str, int] = {}
        self._captcha_challenges: dict[str, dict] = {}
        self._captcha_answers: dict[str, dict] = {}
        self._last_auth_event_ts = 0.0
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.last_tick = 0
        self.worker_error = ""

    def wake(self):
        self.wake_event.set()

    def stop(self):
        self.stop_event.set()
        self.wake_event.set()

    # ---------- Baidu per-request captcha challenges ----------

    def _prune_captchas_locked(self):
        cutoff = time.time() - 1800
        for key in [k for k, v in self._captcha_challenges.items() if float(v.get("created", 0)) < cutoff]:
            self._captcha_challenges.pop(key, None)

    def remember_captcha(self, tid: str, exc: BaiduCaptchaRequired, remote=None):
        image = ""
        if remote is not None and hasattr(remote, "fetch_captcha_image"):
            try:
                image = remote.fetch_captcha_image(exc.img)
            except Exception:
                image = ""
        image = image or exc.img
        with self.lock:
            self._prune_captchas_locked()
            self._captcha_challenges[tid] = {
                "id": uuid.uuid4().hex[:12],
                "vcode": exc.vcode,
                "image": image,
                "created": time.time(),
            }
            self._captcha_answers.pop(tid, None)

    def clear_captcha(self, tid: str):
        with self.lock:
            self._captcha_challenges.pop(tid, None)
            self._captcha_answers.pop(tid, None)

    def submit_captcha(self, tid: str, code: str) -> bool:
        code = str(code or "").strip()
        if not code:
            raise ValueError("请输入验证码")
        with self.lock:
            challenge = self._captcha_challenges.pop(tid, None)
            if not challenge or not challenge.get("vcode"):
                return False
            self._captcha_answers[tid] = {"code": code, "vcode": challenge["vcode"]}
            return True

    def decorate_tasks(self, tasks: list[dict]) -> list[dict]:
        out = []
        with self.lock:
            for task in tasks:
                item = dict(task)
                if item.get("status") == "failed":
                    challenge = self._captcha_challenges.get(item["id"])
                    if challenge:
                        item["captcha"] = {
                            "id": challenge["id"],
                            "image": challenge["image"],
                        }
                out.append(item)
        return out

    def _builtin_source_conn(self) -> dict:
        tok = (
            os.environ.get("CUE_DEFAULT_GATEWAY_TOKEN")
            or os.environ.get("CUE_SOURCE_TOKEN")
            or ""
        ).strip()
        return {
            "id": BUILTIN_SOURCE_ID,
            "name": "云端片源网关",
            "kind": "gateway",
            "config": {"url": self.default_gateway or DEFAULT_PUBLIC_GATEWAY, "token": tok},
            "enabled": True,
        }

    def source(self, connection):
        return {"alist": AlistSource, "json": JsonSource, "gateway": GatewaySource}[connection["kind"]](
            connection["config"]
        )

    def search(self, query):
        results = self.store.imported_resources(query)
        errors = []
        active_sources = [
            c
            for c in self.store.connections(private=True)
            if c["kind"] not in DRIVE_KINDS and c["enabled"]
        ]
        if not active_sources and self.default_gateway:
            active_sources = [self._builtin_source_conn()]
        if not active_sources:
            return {"items": results, "errors": errors}

        q_clean = query.strip()
        cache_key = (
            q_clean.casefold(),
            tuple(
                (c["id"], c["kind"], c["config"].get("url", ""), c["config"].get("root", ""))
                for c in active_sources
            ),
        )
        now = time.time()
        with self.lock:
            cached = self._search_cache.get(cache_key)
            if cached and now - cached[0] < self.SEARCH_CACHE_TTL:
                return {"items": results + [dict(x) for x in cached[1]], "errors": []}

        # 若搜索词是“中文 + 空格 + 数字”（如 "沙丘 2"），优先用紧凑词 "沙丘2" 补充检索避免网关空格分词丢失主片源
        compact_q = re.sub(r"([\u4e00-\u9fff])\s+(\d+)\b", r"\1\2", q_clean)
        query_variants = [compact_q, q_clean] if compact_q != q_clean else [q_clean]

        remote_items = []
        for c in active_sources:
            source = self.source(c)
            merged_raw = []
            seen_refs = set()
            last_exc: Exception | None = None
            try:
                for idx_q, qv in enumerate(query_variants):
                    try:
                        batch = source.search(qv)
                    except Exception as exc:
                        last_exc = exc
                        if idx_q == 0 and len(query_variants) > 1:
                            continue
                        break
                    for item in batch:
                        dedup_k = item.get("ref") or item.get("path") or item.get("magnet") or item.get("name")
                        if dedup_k and dedup_k in seen_refs:
                            continue
                        if dedup_k:
                            seen_refs.add(dedup_k)
                        merged_raw.append(item)
                    # 紧凑片名（如“沙丘2”）已命中充足片源时，无需再发第二次带空格的冗余慢请求
                    if idx_q == 0 and len(merged_raw) >= 5:
                        break
                if merged_raw:
                    remote_items.extend(self.store.cache_resources(merged_raw, c["id"]))
                elif last_exc is not None:
                    raise last_exc
            except Exception as exc:
                msg = (
                    str(exc)
                    if is_safe_user_error(exc)
                    else "搜索失败，请检查片源连接或网络"
                )
                errors.append({"source": c["name"], "message": msg})
            finally:
                source.http.close()

        if not errors:
            with self.lock:
                if len(self._search_cache) >= 128:
                    cutoff = time.time() - self.SEARCH_CACHE_TTL
                    self._search_cache = {k: v for k, v in self._search_cache.items() if v[0] > cutoff}
                    if len(self._search_cache) >= 128:
                        oldest = min(self._search_cache, key=lambda k: self._search_cache[k][0])
                        self._search_cache.pop(oldest, None)
                self._search_cache[cache_key] = (time.time(), [dict(x) for x in remote_items])

        results.extend(remote_items)
        return {"items": results, "errors": errors}

    def resolve(self, rid):
        item = self.store.resource(rid)
        if not item:
            raise ValueError("资源不存在，请重新搜索")
        if item.get("magnet"):
            norm_mag, _ = normalize_magnet(item["magnet"])
            return norm_mag
        if item.get("source_id") == BUILTIN_SOURCE_ID:
            c = self._builtin_source_conn()
        else:
            c = self.store.connection(item["source_id"], private=True)
        if not c or not c["enabled"]:
            raise ValueError("资源源已停用")
        source = self.source(c)
        try:
            raw_magnet = source.resolve(item)
        finally:
            source.http.close()
        magnet, h = normalize_magnet(raw_magnet)
        self.store.update_resource_magnet(rid, magnet)
        with self.lock:
            for _, items in self._search_cache.values():
                for cached_item in items:
                    if cached_item.get("id") == rid:
                        cached_item["magnet"] = magnet
                        cached_item["info_hash"] = h
        return magnet

    def enqueue_resource(self, rid, downloader_id=""):
        if not downloader_id:
            choices = [c for c in self.store.connections() if c["kind"] in DRIVE_KINDS and c["enabled"]]
            if choices:
                pref = self.store.get_setting("drive_kind", "")
                order = [pref] if pref in DRIVE_KINDS else []
                order += [k for k in ("p115", "baidu", "cd2") if k not in order]
                for kind in order:
                    hit = next((c for c in choices if c["kind"] == kind), None)
                    if hit:
                        downloader_id = hit["id"]
                        break
        item = self.store.resource(rid)
        c = self.store.connection(downloader_id, private=True)
        if not item or not c or c["kind"] not in DRIVE_KINDS or not c["enabled"]:
            raise ValueError("请选择有效资源和已启用的网盘连接")
        return self.store.enqueue(item["title"], self.resolve(rid), c["id"], c["config"].get("root", "/Cue影音"))

    def tick(self):
        with self._tick_lock:
            self._tick()
            self.last_tick = time.time()

    def _safe_update_polled_task(self, tid, **fields) -> bool:
        with self.lock:
            cur = self.store.task(tid)
            if not cur or cur["status"] in ("queued", "cancelled"):
                return False
            self.store.update_task(tid, **fields)
            return True

    def _report_auth_expired(self, msg: str):
        now = time.time()
        if now - self._last_auth_event_ts >= 600:
            self._last_auth_event_ts = now
            self.store.event(msg)

    def _tick(self):
        while not self.stop_event.is_set():
            task = self.store.claim()
            if not task:
                break
            connection = self.store.connection(task["downloader_id"], private=True)
            remote = None
            with self.lock:
                captcha_answer = self._captcha_answers.pop(task["id"], None)
            try:
                if not connection or not connection["enabled"]:
                    raise ValueError("下载连接不可用或已停用")
                remote = self.downloader_factory(connection)
                remote.prepare(task["folder"])
            except Exception as exc:
                if isinstance(exc, AUTH_ERRORS):
                    self._report_auth_expired(str(exc))
                if is_safe_user_error(exc):
                    msg = str(exc)
                else:
                    kind = connection.get("kind") if connection else ""
                    if kind == "p115":
                        msg = "准备 115 目录失败，请检查扫码登录态与目录权限"
                    elif kind == "baidu":
                        msg = "准备百度网盘目录失败，请检查 Cookie 登录态与目录权限"
                    else:
                        msg = "准备目录失败；请检查 CD2 连接和目录权限"
                with self.lock:
                    self._captcha_challenges.pop(task["id"], None)
                    self._captcha_answers.pop(task["id"], None)
                    self.store.update_task(task["id"], status="failed", message=msg)
            else:
                try:
                    if captcha_answer and isinstance(remote, BaiduPan):
                        remote.submit(
                            task["magnet"],
                            task["folder"],
                            captcha_code=captcha_answer["code"],
                            vcode=captcha_answer["vcode"],
                        )
                    else:
                        remote.submit(task["magnet"], task["folder"])
                    with self.lock:
                        self._captcha_challenges.pop(task["id"], None)
                        self._captcha_answers.pop(task["id"], None)
                        self.store.update_task(
                            task["id"], status="submitted", message="已提交到离线队列，等待远端下载"
                        )
                except BaiduCaptchaRequired as exc:
                    self.remember_captcha(task["id"], exc, remote)
                    with self.lock:
                        self.store.update_task(
                            task["id"],
                            status="failed",
                            message="百度网盘需要验证码，请输入图中字符后继续提交",
                        )
                except Exception as exc:
                    with self.lock:
                        self._captcha_challenges.pop(task["id"], None)
                        self._captcha_answers.pop(task["id"], None)
                    if isinstance(exc, AUTH_ERRORS):
                        self._report_auth_expired(str(exc))
                    if is_safe_user_error(exc):
                        with self.lock:
                            self.store.update_task(
                                task["id"],
                                status="failed",
                                message=str(exc).strip() or "离线添加失败，请检查配额或登录状态",
                            )
                    else:
                        with self.lock:
                            self.store.update_task(
                                task["id"],
                                status="needs_review",
                                message="提交超时结果待核对，将自动核查远端；不会自动重复提交",
                            )
            finally:
                if remote and hasattr(remote, "close"):
                    remote.close()
        remotes_cache: dict[str, object] = {}
        try:
            for task in self.store.tasks():
                if task["status"] not in ("submitted", "downloading", "downloaded", "needs_review"):
                    self._verify_retries.pop(task["id"], None)
                    continue
                if task["status"] == "needs_review" and "未检出媒体文件" in str(task.get("message") or ""):
                    # 已完成但目录无媒体文件：保持待核对终态，等待用户确认重试/移除，避免在“正在验证”与“待核对”之间循环。
                    self._verify_retries.pop(task["id"], None)
                    continue
                try:
                    did = task["downloader_id"]
                    remote_entry = remotes_cache.get(did)
                    if remote_entry is None:
                        connection = self.store.connection(did, private=True)
                        if not connection or not connection["enabled"]:
                            continue
                        remote = self.downloader_factory(connection)
                        remotes_cache[did] = (remote, connection)
                    else:
                        remote, connection = remote_entry
                    status = remote.status(task["info_hash"], task["folder"])
                    if status["status"] == "finished" or task["status"] == "downloaded":
                        self._safe_update_polled_task(
                            task["id"], status="downloaded", progress=100, message="下载完成，正在验证媒体文件"
                        )
                        files = remote.media_files(task["folder"])
                        fallback_from_existing = False
                        if (
                            not files
                            and status.get("file_id")
                            and hasattr(remote, "media_files_by_cid")
                        ):
                            files = remote.media_files_by_cid(status["file_id"], prefix=task["folder"])
                            fallback_from_existing = bool(files)
                        if files:
                            self._verify_retries.pop(task["id"], None)
                            done_msg = (
                                "115 离线已完成（命中既有离线目录媒体文件）"
                                if fallback_from_existing
                                else "远端下载完成，媒体文件已验证"
                            )
                            if self._safe_update_polled_task(
                                task["id"],
                                status="completed",
                                files=files,
                                message=done_msg,
                            ):
                                self.store.event("任务完成，媒体文件已验证")
                        else:
                            tries = self._verify_retries.get(task["id"], 0) + 1
                            if tries >= self.VERIFY_MAX_TRIES:
                                self._verify_retries.pop(task["id"], None)
                                self._safe_update_polled_task(
                                    task["id"],
                                    status="needs_review",
                                    message="远端已完成但目标目录未检出媒体文件，请在网盘核对",
                                )
                            else:
                                self._verify_retries[task["id"]] = tries
                    elif status["status"] in ("pending", "downloading"):
                        self._verify_retries.pop(task["id"], None)
                        self._safe_update_polled_task(
                            task["id"], status="downloading", progress=status["progress"], message="远端正在下载"
                        )
                    elif status["status"] == "error":
                        self._verify_retries.pop(task["id"], None)
                        kind = connection.get("kind")
                        if kind == "p115":
                            err_msg = "115 离线下载失败，可稍后重试"
                        elif kind == "baidu":
                            err_msg = "百度网盘离线下载失败（资源失效、空间不足或已取消），可稍后重试"
                        else:
                            err_msg = "远端下载失败，请先处理 CD2 中的失败任务再重试"
                        self._safe_update_polled_task(task["id"], status="failed", message=err_msg)
                except AUTH_ERRORS as exc:
                    msg = str(exc) or "网盘登录态已过期，请重新绑定"
                    self._report_auth_expired(msg)
                    self._safe_update_polled_task(task["id"], message=msg)
                except Exception as exc:
                    msg = (
                        str(exc)
                        if is_safe_user_error(exc)
                        else "暂时无法核对远端状态，将在下一轮重试"
                    )
                    self._safe_update_polled_task(task["id"], message=msg)
        finally:
            for rem_pair in remotes_cache.values():
                rem_obj = rem_pair[0]
                if rem_obj and hasattr(rem_obj, "close"):
                    rem_obj.close()

    def ingest(self, sid, items, snapshot=None, finalize_init: bool = True, nickname: str = ""):
        sub = self.store.subscription(sid)
        if not sub:
            return
        baseline = not sub.get("initialized") and not sub.get("import_history", False)
        base_date_init = (
            datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
            if (not sub.get("initialized") and finalize_init)
            else None
        )
        clean_nick = nickname or (snapshot.get("nickname", "") if isinstance(snapshot, dict) else "")
        with self.store.write_db() as db:
            row_now = db.execute("SELECT data FROM subscriptions WHERE id=?", (sid,)).fetchone()
            if not row_now:
                return
            latest_sub = json.loads(row_now[0])
            baseline = not latest_sub.get("initialized") and not latest_sub.get("import_history", False)
            if base_date_init and not latest_sub.get("initialized"):
                latest_sub["baseline_date"] = base_date_init
            if clean_nick:
                latest_sub["nickname"] = clean_nick
            if snapshot and finalize_init:
                latest_sub["snapshot"] = snapshot
                latest_sub["visibility_guard"] = latest_sub.get("visibility_guard", False) or snapshot.get(
                    "visibility_gap", False
                )
            for item in items:
                item_status = "baseline" if baseline else "waiting"
                if not baseline and latest_sub.get("visibility_guard") and not latest_sub.get("import_history"):
                    try:
                        marked = datetime.strptime(item.get("marked_date", ""), "%Y-%m-%d").date().isoformat()
                    except ValueError:
                        marked = ""
                    if not marked or marked == latest_sub.get("baseline_date"):
                        item_status = "needs_review"
                    elif marked < latest_sub.get("baseline_date", ""):
                        item_status = "baseline"
                cover = safe_poster_url(item.get("cover", ""))
                db.execute(
                    "INSERT OR IGNORE INTO watchlist(id,subscription_id,subject_id,title,year,status,cover) VALUES (?,?,?,?,?,?,?)",
                    (
                        uuid.uuid4().hex,
                        sid,
                        item["subject_id"],
                        item["title"],
                        item.get("year"),
                        item_status,
                        cover,
                    ),
                )
                if cover:
                    # Only refresh artwork on existing rows; status/baseline stay untouched.
                    db.execute(
                        "UPDATE watchlist SET cover=? WHERE subscription_id=? AND subject_id=? AND cover!=?",
                        (cover, sid, item["subject_id"], cover),
                    )
                if item.get("title"):
                    # Backfill empty titles from v2.0.0 Douban selector bug without altering baseline/status.
                    db.execute(
                        "UPDATE watchlist SET title=?, year=COALESCE(year, ?) "
                        "WHERE subscription_id=? AND subject_id=? "
                        "AND (title IS NULL OR TRIM(title)='' OR title='未命名影片')",
                        (item["title"], item.get("year"), sid, item["subject_id"]),
                    )
                    db.execute(
                        "UPDATE watchlist SET last_search=0 "
                        "WHERE subscription_id=? AND subject_id=? AND status='waiting' "
                        "AND (best_magnet IS NULL OR best_magnet='')",
                        (sid, item["subject_id"]),
                    )
            if finalize_init:
                latest_sub.update(
                    initialized=True,
                    last_poll=time.time(),
                    backoff_until=0,
                    fail_streak=0,
                    message=(
                        f"已同步公开可见 {len(items)} 条"
                        + (
                            f"，页面标注 {snapshot['declared']} 条"
                            if snapshot and snapshot.get("visibility_gap")
                            else ""
                        )
                        + ("；历史基线已保留" if baseline else "")
                    ),
                )
            else:
                latest_sub.update(
                    message=f"已加载最新 {len(items)} 条，后台正在继续同步其余想看片单…",
                )
            db.execute("UPDATE subscriptions SET data=? WHERE id=?", (json.dumps(latest_sub), sid))

    def trigger_search_async(self):
        self.wake()

        def _bg():
            with contextlib.suppress(Exception):
                self.search_waiting()
                self.wake()

        threading.Thread(target=_bg, daemon=True, name="cinebridge-search-now").start()

    def sync(self, sid, manual: bool = True):
        cooldown = 15 if manual else 600
        attempt_ts = time.time()
        with self.lock:
            sub = self.store.subscription(sid)
            if not sub:
                raise ValueError("订阅不存在")
            if sid in self._syncing_sids:
                raise ValueError("豆瓣片单正在同步中，请稍候")
            if not manual and attempt_ts < sub.get("backoff_until", 0):
                raise ValueError("豆瓣反爬退避冷却中，请稍后再试")
            prev_attempt = sub.get("last_attempt", 0)
            elapsed = attempt_ts - prev_attempt
            if elapsed < cooldown:
                wait_s = max(1, int(cooldown - elapsed))
                if manual:
                    raise ValueError(f"刚刚同步过，请等 {wait_s} 秒后再试")
                raise ValueError("距离上次自动同步不足 10 分钟，请稍后再试")
            self._syncing_sids.add(sid)
            self.store.save_subscription(dict(sub, last_attempt=attempt_ts))
            user_id = sub["user_id"]
            statuses = list(sub["statuses"])

        source = DoubanSource(allow_truncate=True)
        try:
            def _on_sync_preview(preview_items, preview_snap, preview_nick, is_complete):
                if not is_complete:
                    with self.lock:
                        if self.store.subscription(sid):
                            self.ingest(
                                sid,
                                preview_items,
                                snapshot=preview_snap,
                                finalize_init=False,
                                nickname=preview_nick,
                            )

            if "on_preview" in inspect.signature(source.fetch).parameters:
                items = source.fetch(user_id, statuses, on_preview=_on_sync_preview)
            else:
                items = source.fetch(user_id, statuses)
            with self.lock:
                if self.store.subscription(sid):
                    self.ingest(
                        sid, items, snapshot=source.snapshot, finalize_init=True, nickname=source.nickname
                    )
        except Exception as exc:
            # Only our own parser errors are safe for display; upstream exceptions can contain URLs/tokens.
            message = (
                str(exc) if is_safe_user_error(exc) else "豆瓣访问失败，请检查公开片单与网络连接"
            )
            with self.lock:
                cur_sub = self.store.subscription(sid)
                if cur_sub:
                    updates = {"message": message}
                    if manual:
                        # 手动同步失败回滚 last_attempt，允许用户修复后立即手动重试
                        updates["last_attempt"] = prev_attempt
                    else:
                        # 后台自动同步失败绝不回滚 last_attempt，避免每 30 秒死循环高频刷豆瓣；遇反爬额外指数退避
                        updates["last_attempt"] = attempt_ts
                        if isinstance(exc, DoubanRateLimitError):
                            streak = int(cur_sub.get("fail_streak") or 0) + 1
                            backoff_s = min(7200, 1800 * (2 ** min(streak - 1, 2)))
                            updates["fail_streak"] = streak
                            updates["backoff_until"] = time.time() + backoff_s
                    self.store.save_subscription(dict(cur_sub, **updates))
            raise ValueError(message) from None
        finally:
            source.http.close()
            with self.lock:
                self._syncing_sids.discard(sid)
        if manual:
            with self.store.write_db() as db:
                db.execute("UPDATE watchlist SET last_search=0 WHERE subscription_id=? AND status='waiting'", (sid,))
            self.trigger_search_async()

    def sync_with_fast_preview(self, sid):
        """首次绑定或保存豆瓣时：前 3 页同步校验并落库预览（<=1.5s），若超过 3 页则后台无缝续拉全量片单。"""
        with self.lock:
            sub = self.store.subscription(sid)
            if not sub:
                raise ValueError("订阅不存在")
            if sid in self._syncing_sids:
                return
            prev_attempt = sub.get("last_attempt", 0)
            if time.time() - prev_attempt < 15 and sub.get("initialized"):
                raise ValueError("刚刚同步过，请稍后再试")
            self._syncing_sids.add(sid)
            self.store.save_subscription(dict(sub, last_attempt=time.time()))
            user_id = sub["user_id"]
            statuses = list(sub["statuses"])

        ready_evt = threading.Event()
        result_box: dict = {"error": None}

        def _worker():
            source = DoubanSource(allow_truncate=True)

            def _on_preview(preview_items, preview_snap, preview_nick, is_complete):
                if not is_complete:
                    with self.lock:
                        if self.store.subscription(sid):
                            self.ingest(
                                sid,
                                preview_items,
                                snapshot=preview_snap,
                                finalize_init=False,
                                nickname=preview_nick,
                            )
                    ready_evt.set()

            try:
                items = source.fetch(user_id, statuses, on_preview=_on_preview)
                with self.lock:
                    if self.store.subscription(sid):
                        self.ingest(
                            sid,
                            items,
                            snapshot=source.snapshot,
                            finalize_init=True,
                            nickname=source.nickname,
                        )
            except Exception as exc:
                msg = (
                    str(exc) if is_safe_user_error(exc) else "豆瓣访问失败，请检查公开片单与网络连接"
                )
                result_box["error"] = msg
                with self.lock:
                    cur_sub = self.store.subscription(sid)
                    if cur_sub:
                        self.store.save_subscription(dict(cur_sub, last_attempt=prev_attempt, message=msg))
            finally:
                source.http.close()
                with self.lock:
                    self._syncing_sids.discard(sid)
                ready_evt.set()
            if not result_box["error"]:
                self.trigger_search_async()

        th = threading.Thread(target=_worker, daemon=True, name="cinebridge-douban-fast")
        th.start()
        ready_evt.wait(timeout=18.0)
        if result_box["error"]:
            raise ValueError(result_box["error"])

    def promote_ready_magnets_to_drive(self, downloader_id: str) -> int:
        c = self.store.connection(downloader_id, private=True)
        if not c or c["kind"] not in DRIVE_KINDS or not c["enabled"]:
            return 0
        root = c["config"].get("root", "/Cue影音")
        promoted = 0
        for row in self.store.watchlist():
            if row["status"] != "ready_magnet" or not row.get("best_magnet"):
                continue
            try:
                task = self.store.enqueue(row["title"], row["best_magnet"], downloader_id, root)
                with self.store.db() as db:
                    db.execute(
                        "UPDATE watchlist SET status='queued', task_id=? WHERE id=?",
                        (task["id"], row["id"]),
                    )
                promoted += 1
            except Exception:
                with self.store.db() as db:
                    db.execute(
                        "UPDATE watchlist SET status='waiting', last_search=0 WHERE id=?",
                        (row["id"],),
                    )
        for row in self.store.watched_archive():
            if row["status"] != "ready_magnet" or not row.get("best_magnet"):
                continue
            try:
                task = self.store.enqueue(row["title"], row["best_magnet"], downloader_id, root)
                self.store.update_watched(row["id"], status="queued", task_id=task["id"], searched_at=time.time())
                promoted += 1
            except Exception:
                self.store.update_watched(row["id"], status="waiting", last_search=0)
        if promoted:
            self.wake()
        return promoted

    def search_waiting(self):
        self._search_pending = True
        if not self._search_waiting_lock.acquire(blocking=False):
            return
        try:
            while self._search_pending and not self.stop_event.is_set():
                self._search_pending = False
                self._search_waiting_inner()
                self._search_watched_inner()
        finally:
            self._search_waiting_lock.release()

    def _search_waiting_inner(self):
        drive_conns = [c for c in self.store.connections() if c["kind"] in DRIVE_KINDS and c["enabled"]]
        drive_ids = {c["id"] for c in drive_conns}
        mode = self.store.get_setting("mode", "") or ("115" if drive_conns else "magnet")
        magnet_mode = mode == "magnet"
        for item in self.store.watchlist():
            if self.stop_event.is_set():
                break
            now = time.time()
            if item["status"] != "waiting" or now - item["last_search"] < 6 * 3600:
                continue
            sub = self.store.subscription(item["subscription_id"])
            if not sub or not sub.get("enabled"):
                continue
            want_auto_dl = bool(sub.get("auto_download")) and bool(drive_conns)
            if not want_auto_dl and not magnet_mode:
                continue
            search_res = self.search(item["title"])
            items_found = search_res.get("items") or []
            had_error = bool(search_res.get("errors")) and not items_found
            short_retry_ts = now - 6 * 3600 + 180
            candidate = choose_candidate(
                item["title"], item["year"], items_found, allow_single_episode=False
            )
            cur_wl = self.store.watchlist_item(item["id"])
            cur_sub = self.store.subscription(item["subscription_id"])
            if not cur_wl or cur_wl["status"] != "waiting" or not cur_sub or not cur_sub.get("enabled"):
                continue
            if not candidate:
                next_ts = short_retry_ts if had_error else now
                with self.store.write_db() as db:
                    db.execute("UPDATE watchlist SET last_search=? WHERE id=? AND status='waiting'", (next_ts, item["id"]))
                continue
            if want_auto_dl:
                pref_did = cur_sub.get("downloader_id", "")
                target_did = pref_did if pref_did in drive_ids else ""
                try:
                    task = self.enqueue_resource(candidate["id"], target_did)
                    with self.store.write_db() as db:
                        db.execute(
                            "UPDATE watchlist SET status='queued',task_id=?,last_search=? WHERE id=? AND status='waiting'",
                            (task["id"], now, item["id"]),
                        )
                    self.wake()
                except Exception:
                    with self.store.write_db() as db:
                        db.execute(
                            "UPDATE watchlist SET last_search=? WHERE id=? AND status='waiting'",
                            (short_retry_ts, item["id"]),
                        )
                    self.store.event("订阅下载提交准备失败，保留片单等待下次重试")
            elif magnet_mode:
                try:
                    magnet = self.resolve(candidate["id"])
                    with self.store.write_db() as db:
                        db.execute(
                            "UPDATE watchlist SET status='ready_magnet',best_magnet=?,best_name=?,best_resolution=?,last_search=? WHERE id=? AND status='waiting'",
                            (
                                magnet,
                                candidate.get("name", candidate["title"]),
                                int(candidate.get("resolution") or 0),
                                now,
                                item["id"],
                            ),
                        )
                except Exception:
                    with self.store.write_db() as db:
                        db.execute(
                            "UPDATE watchlist SET last_search=? WHERE id=? AND status='waiting'",
                            (short_retry_ts, item["id"]),
                        )

    # ---------- 豆瓣「看过」≥3 星自动归档 ----------

    def _watched_uid(self, explicit: str = "") -> str:
        uid = str(explicit or "").strip()
        if not uid:
            uid = str(self.store.get_setting("watched_uid", "") or "").strip()
        if not uid:
            for sub in self.store.subscriptions():
                cand = str(sub.get("user_id") or "").strip()
                if cand and is_valid_douban_uid(cand):
                    uid = cand
                    break
        if not uid or not is_valid_douban_uid(uid):
            raise ValueError("请先绑定豆瓣账号，再同步「看过」片单")
        return uid

    def _run_watched_sync(self, user_id: str, manual: bool):
        source = None
        attempt_ts = time.time()
        try:
            with self.lock:
                uid = self._watched_uid(user_id)
                min_rating_raw = self.store.get_setting("watched_min_rating", "3")
                try:
                    min_rating = int(min_rating_raw)
                except (TypeError, ValueError):
                    min_rating = 3
                if min_rating < 1 or min_rating > 5:
                    min_rating = 3
                prev_attempt_raw = self.store.get_setting("watched_last_attempt", "")
                prev_attempt = 0.0
                with contextlib.suppress(TypeError, ValueError):
                    prev_attempt = float(prev_attempt_raw or 0)
                if manual and attempt_ts - prev_attempt < 15:
                    wait_s = max(1, int(15 - (attempt_ts - prev_attempt)))
                    raise ValueError(f"刚刚同步过「看过」片单，请等 {wait_s} 秒后再试")
                if not manual:
                    backoff_raw = self.store.get_setting("watched_backoff_until", "")
                    backoff = 0.0
                    with contextlib.suppress(TypeError, ValueError):
                        backoff = float(backoff_raw or 0)
                    if attempt_ts < backoff:
                        raise ValueError("豆瓣反爬退避冷却中，请稍后再试")
                self.store.set_setting("watched_uid", uid)
                self.store.set_setting("watched_last_attempt", attempt_ts)
                self.store.set_setting("watched_message", "正在同步豆瓣「看过」片单…")
            source = DoubanSource(allow_truncate=True)
            items = source.fetch(uid, ["collect"], min_rating=min_rating)
            snap = dict(source.snapshot or {})
            with self.lock:
                res = self.store.ingest_watched(items)
                self.store.set_setting("watched_last_attempt", attempt_ts)
                self.store.set_setting("watched_last_poll", time.time())
                self.store.set_setting("watched_backoff_until", 0)
                self.store.set_setting("watched_nickname", str(source.nickname or "")[:60])
                self.store.set_setting("watched_declared", int(snap.get("declared") or 0))
                self.store.set_setting("watched_visible", int(snap.get("visible") or len(items)))
                visible_note = ""
                declared = int(snap.get("declared") or 0)
                filtered_count = int(snap.get("filtered") or 0)
                if declared > res["total"]:
                    reasons = []
                    if filtered_count > 0:
                        reasons.append(f"{filtered_count} 条低于 {min_rating}★未收录")
                    remaining = declared - res["total"] - filtered_count
                    if remaining > 0:
                        reasons.append("部分未公开")
                    note = f"（{'，'.join(reasons)}）" if reasons else ""
                    visible_note = f"，页面标注 {declared} 条{note}"
                self.store.set_setting(
                    "watched_message",
                    f"已同步看过影视：归档 {res['total']} 部（≥{min_rating}★，本次新增 {res['inserted']} 部）"
                    + visible_note,
                )
            self.wake()
            if items:
                self.trigger_search_async()
            return {
                "total": res["total"],
                "inserted": res["inserted"],
                "fetched": len(items),
                "filtered": int(snap.get("filtered") or 0),
                "min_rating": min_rating,
            }
        except Exception as exc:
            message = str(exc) if is_safe_user_error(exc) else "豆瓣访问失败，请检查公开片单与网络连接"
            with self.lock:
                self.store.set_setting("watched_message", message)
                if not manual and isinstance(exc, DoubanRateLimitError):
                    self.store.set_setting("watched_backoff_until", time.time() + 1800)
            raise ValueError(message) from None
        finally:
            if source is not None:
                with contextlib.suppress(Exception):
                    source.http.close()
            with self.lock:
                self._syncing_watched = False

    def sync_watched(self, user_id: str = "", manual: bool = True):
        """Synchronize the user's public Douban 'watched' list, archiving entries with rating >= min_rating."""
        with self.lock:
            if self._syncing_watched:
                raise ValueError("看过片单正在同步中，请稍候")
            self._syncing_watched = True
        return self._run_watched_sync(user_id, manual)

    def start_watched_sync(self, user_id: str = ""):
        with self.lock:
            if self._syncing_watched:
                raise ValueError("看过片单正在同步中，请稍候")
            self._syncing_watched = True
            self.store.set_setting("watched_message", "正在同步豆瓣「看过」片单…")

        def _bg():
            with contextlib.suppress(Exception):
                self._run_watched_sync(user_id, manual=True)

        threading.Thread(target=_bg, daemon=True, name="cinebridge-watched-sync").start()

    def maybe_sync_watched(self):
        try:
            if self.store.get_setting("watched_enabled", "0") != "1":
                return
            try:
                uid = self._watched_uid()
            except ValueError:
                return
            now = time.time()
            backoff = 0.0
            with contextlib.suppress(TypeError, ValueError):
                backoff = float(self.store.get_setting("watched_backoff_until", "") or 0)
            if now < backoff:
                return
            last_attempt = 0.0
            with contextlib.suppress(TypeError, ValueError):
                last_attempt = float(self.store.get_setting("watched_last_attempt", "") or 0)
            if now - last_attempt < self.WATCHED_SYNC_INTERVAL:
                return
            self.start_watched_sync(uid)
        except Exception:
            pass

    def _search_watched_inner(self):
        drive_conns = [c for c in self.store.connections() if c["kind"] in DRIVE_KINDS and c["enabled"]]
        mode = self.store.get_setting("mode", "") or ("115" if drive_conns else "magnet")
        magnet_mode = mode == "magnet"
        if not magnet_mode and not drive_conns:
            return
        processed = 0
        for item in self.store.watched_archive():
            if self.stop_event.is_set():
                break
            now = time.time()
            if item["status"] != "waiting" or now - item["last_search"] < self.WATCHED_SEARCH_INTERVAL:
                continue
            if processed >= self.WATCHED_SEARCH_BATCH:
                break
            processed += 1
            search_res = self.search(item["title"])
            items_found = search_res.get("items") or []
            had_error = bool(search_res.get("errors")) and not items_found
            short_retry_ts = now - self.WATCHED_SEARCH_INTERVAL + 180
            candidate = choose_candidate(
                item["title"], item["year"], items_found, allow_single_episode=False
            )
            cur = self.store.watched_archive_item(item["id"])
            if not cur or cur["status"] != "waiting":
                continue
            if not candidate:
                next_ts = short_retry_ts if had_error else now
                self.store.update_watched(item["id"], last_search=next_ts)
                continue
            if magnet_mode:
                try:
                    magnet = self.resolve(candidate["id"])
                    self.store.update_watched(
                        item["id"],
                        status="ready_magnet",
                        best_magnet=magnet,
                        best_name=candidate.get("name", candidate["title"]),
                        best_resolution=int(candidate.get("resolution") or 0),
                        last_search=now,
                        searched_at=now,
                    )
                except Exception:
                    self.store.update_watched(item["id"], last_search=short_retry_ts)
                continue
            try:
                task = self.enqueue_resource(candidate["id"])
                self.store.update_watched(
                    item["id"], status="queued", task_id=task["id"], last_search=now, searched_at=now
                )
                self.wake()
            except Exception:
                self.store.update_watched(item["id"], last_search=short_retry_ts)
                self.store.event("看过归档下载提交准备失败，保留条目等待下次重试")

    # ---------- 大模型每周反推 5 部冷门高分片 ----------

    def _five_star_archive(self):
        return [r for r in self.store.watched_archive() if int(r.get("rating") or 0) >= 5]

    def generate_ai_recommendations(self, manual: bool = True):
        if not self._ai_gate.acquire(blocking=False):
            raise ValueError("AI 正在分析五星片单，请稍候")
        try:
            return self._generate_ai_inner(manual)
        finally:
            self._ai_gate.release()

    def _generate_ai_inner(self, manual: bool = True):
        attempt = time.time()
        cfg = self.store.get_ai_config(private=True)
        if not cfg.get("base_url") or not cfg.get("model"):
            msg = "请先配置大模型 API 地址与模型"
            self.store.set_ai_meta(last_attempt=attempt, message=msg)
            raise ValueError(msg)
        five_star_rows = self._five_star_archive()
        if not five_star_rows:
            msg = "还没有五星看过的电影，请先同步豆瓣「看过」片单并确认存在五星评分"
            self.store.set_ai_meta(last_attempt=attempt, message=msg)
            raise ValueError(msg)
        five_star = [{"title": r["title"], "year": r.get("year")} for r in five_star_rows[:200]]
        excluded: list[str] = []
        seen: set[str] = set()
        for row in self.store.watched_archive():
            title = str(row.get("title") or "").strip()
            if title and title not in seen:
                seen.add(title)
                excluded.append(title)
        for row in self.store.watchlist():
            title = str(row.get("title") or "").strip()
            if title and title not in seen:
                seen.add(title)
                excluded.append(title)
        for row in self.store.ai_recommendations():
            title = str(row.get("title") or "").strip()
            if title and title not in seen:
                seen.add(title)
                excluded.append(title)
        self.store.set_ai_meta(last_attempt=attempt, message="AI 正在根据你的五星片单反推口味并筛选冷门高分片…")
        try:
            recs = request_recommendations(cfg, five_star, excluded)
        except Exception as exc:
            msg = str(exc) if is_safe_user_error(exc) else "大模型推荐失败，请检查 API 配置与网络连接"
            self.store.set_ai_meta(last_attempt=attempt, message=msg)
            raise ValueError(msg) from None
        with self.lock:
            batch = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
            inserted = self.store.save_ai_recommendations(recs, batch=batch)
            now = time.time()
            if not inserted:
                msg = "大模型推荐结果均已在历史队列中，本次未新增，请稍后重试"
                self.store.set_ai_meta(last_attempt=attempt, message=msg)
                raise ValueError(msg)
            self.store.set_ai_meta(
                last_run=now,
                last_attempt=now,
                message=f"已生成 {len(inserted)} 部待审推荐（{batch}）",
            )
        self.wake()
        return {"inserted": inserted, "skipped": max(0, len(recs) - len(inserted)), "batch": batch}


    def start_ai_generation(self, manual: bool = True):
        cfg = self.store.get_ai_config(private=False)
        if not cfg.get("base_url") or not cfg.get("model"):
            raise ValueError("请先配置大模型 API 地址与模型")
        if not self._five_star_archive():
            raise ValueError("还没有五星看过的电影，请先同步豆瓣「看过」片单并确认存在五星评分")
        if not self._ai_gate.acquire(blocking=False):
            raise ValueError("AI 正在分析五星片单，请稍候")
        try:
            self.store.set_ai_meta(message="AI 正在根据你的五星片单反推口味并筛选冷门高分片…")

            def _bg():
                try:
                    self._generate_ai_inner(manual)
                except Exception:
                    pass
                finally:
                    self._ai_gate.release()

            threading.Thread(target=_bg, daemon=True, name="cinebridge-ai").start()
        except Exception:
            self._ai_gate.release()
            raise

    def maybe_start_ai_weekly(self):
        try:
            if self.stop_event.is_set():
                return
            cfg = self.store.get_ai_config(private=True)
            if not cfg.get("enabled") or not cfg.get("base_url") or not cfg.get("model"):
                return
            now = time.time()
            meta = self.store.ai_meta()
            if meta["last_run"] and now - meta["last_run"] < self.AI_WEEKLY_INTERVAL:
                return
            if meta["last_attempt"] and now - meta["last_attempt"] < self.AI_RETRY_INTERVAL:
                return
            if not self._five_star_archive():
                if "尚无五星看过记录" not in str(meta.get("message") or ""):
                    self.store.set_ai_meta(message="尚无五星看过记录，待同步「看过」片单后自动生成每周推荐")
                return
            self.start_ai_generation(manual=False)
        except Exception:
            pass

    def approve_ai_recommendation(self, rid: str):
        rec = self.store.ai_recommendation(rid)
        if not rec:
            raise ValueError("推荐条目不存在")
        if rec["status"] != "pending":
            raise ValueError("该推荐已处理，无需重复操作")
        drive_conns = [c for c in self.store.connections() if c["kind"] in DRIVE_KINDS and c["enabled"]]
        if not drive_conns:
            raise ValueError("请先连接网盘并选择影片去向")
        search_res = self.search(rec["title"])
        items_found = search_res.get("items") or []
        candidate = choose_candidate(rec["title"], rec.get("year"), items_found, allow_single_episode=False)
        if not candidate:
            raise ValueError("暂未找到匹配的可用片源，请稍后重试或忽略该推荐")
        with self.lock:
            cur = self.store.ai_recommendation(rid)
            if not cur or cur["status"] != "pending":
                raise ValueError("该推荐已处理，无需重复操作")
            task = self.enqueue_resource(candidate["id"])
            updated = self.store.update_ai_recommendation(
                rid, status="queued", task_id=task["id"], decided=time.time()
            )
        self.wake()
        return {"ok": True, "recommendation": updated, "task_id": task["id"]}

    def reject_ai_recommendation(self, rid: str):
        rec = self.store.ai_recommendation(rid)
        if not rec:
            raise ValueError("推荐条目不存在")
        if rec["status"] != "pending":
            return rec
        return self.store.update_ai_recommendation(rid, status="rejected", decided=time.time())

    def _arm_empty_title_repair(self):
        """Reset sync cooldown on startup for subscriptions whose watchlist has v2.0.0 empty titles."""
        with self.store.write_db() as db:
            broken_sids = [
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT subscription_id FROM watchlist "
                    "WHERE title IS NULL OR TRIM(title)='' OR title='未命名影片'"
                ).fetchall()
                if r and r[0]
            ]
            for bsid in broken_sids:
                row = db.execute("SELECT data FROM subscriptions WHERE id=?", (bsid,)).fetchone()
                if not row:
                    continue
                with contextlib.suppress(ValueError):
                    sub = json.loads(row[0])
                    if isinstance(sub, dict):
                        sub["last_attempt"] = 0
                        sub["backoff_until"] = 0
                        db.execute("UPDATE subscriptions SET data=? WHERE id=?", (json.dumps(sub), bsid))

    def run(self):
        self.store.recover()
        with contextlib.suppress(Exception):
            self._arm_empty_title_repair()
        while not self.stop_event.is_set():
            try:
                self.tick()
                for sub in self.store.subscriptions():
                    now = time.time()
                    if (
                        sub.get("enabled")
                        and now >= sub.get("backoff_until", 0)
                        and now - sub.get("last_attempt", 0) >= 600
                    ):
                        with contextlib.suppress(ValueError):
                            self.sync(sub["id"], manual=False)
                self.search_waiting()
                self.maybe_sync_watched()
                self.maybe_start_ai_weekly()
                self.store.cleanup_resources()
                self.worker_error = ""
            except Exception:
                self.worker_error = "后台任务出错，下一轮重试"
            self.wake_event.wait(30)
            self.wake_event.clear()
