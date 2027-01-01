"""OpenAI-compatible LLM helper for weekly taste-based movie recommendations.

The API key is stored encrypted by :class:`cinebridge.core.Store`; this module only
handles validation, prompt construction, transport and response parsing.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

import httpx

DEFAULT_TIMEOUT = 90.0
MAX_RECOMMENDATIONS = 5


def normalize_ai_config(raw: dict | None, existing: dict | None = None) -> dict:
    """Validate and merge AI settings. An empty api_key keeps the stored one."""
    raw = raw or {}
    existing = existing or {}
    base_url = raw.get("base_url") if "base_url" in raw else existing.get("base_url", "")
    base_url = str(base_url or "").strip().rstrip("/")
    model = raw.get("model") if "model" in raw else existing.get("model", "")
    model = str(model or "").strip()
    api_key = str(existing.get("api_key") or "")
    if raw.get("clear_api_key"):
        api_key = ""
    elif "api_key" in raw and str(raw.get("api_key") or "").strip():
        api_key = str(raw.get("api_key")).strip()
    enabled = bool(raw.get("enabled", existing.get("enabled", False)))
    if not base_url and not model:
        if enabled:
            raise ValueError("请填写大模型 API 地址与模型名称")
        return {"base_url": "", "model": "", "api_key": "", "enabled": False}
    if not base_url:
        raise ValueError("请填写大模型 API 地址")
    if not model:
        raise ValueError("请填写模型名称")
    if len(base_url) > 500:
        raise ValueError("大模型 API 地址过长")
    if len(model) > 120:
        raise ValueError("模型名称过长")
    if len(api_key) > 2000:
        raise ValueError("API Key 过长")
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("大模型 API 地址须为 http:// 或 https:// 开头的完整地址")
    if parts.username or parts.password:
        raise ValueError("大模型 API 地址中不能包含账号或密码")
    if parts.query or parts.fragment:
        raise ValueError("大模型 API 地址不能包含查询参数")
    return {"base_url": base_url, "model": model, "api_key": api_key, "enabled": enabled}


def chat_completions_url(base_url: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _format_entries(entries: list[dict], limit: int) -> str:
    lines: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        title = str(entry.get("title") or "").strip()
        if not title or title in seen:
            continue
        seen.add(title)
        year = entry.get("year")
        suffix = f" ({year})" if year else ""
        lines.append(f"- 《{title}》{suffix}")
        if len(lines) >= limit:
            break
    return "\n".join(lines) if lines else "（暂无）"


def build_recommendation_messages(
    five_star: list[dict], excluded_titles: list[str] | set[str]
) -> list[dict]:
    liked = _format_entries(five_star, 200)
    excluded_lines = []
    seen: set[str] = set()
    for title in excluded_titles:
        t = str(title or "").strip()
        if not t or t in seen:
            continue
        seen.add(t)
        excluded_lines.append(f"《{t}》")
        if len(excluded_lines) >= 240:
            break
    excluded = "、".join(excluded_lines) if excluded_lines else "（暂无）"
    user_prompt = (
        "下面是我在豆瓣打过 5 星的电影片单：\n"
        f"{liked}\n\n"
        "我已经看过、已经入库或已经推荐过的电影（不要重复推荐）：\n"
        f"{excluded}\n\n"
        "请根据我在五星片单中体现出的题材、年代、地域、导演风格和情绪偏好，"
        "推荐 5 部「冷门但口碑很高」的电影（豆瓣评分通常 8 分以上、评价人数相对较少、"
        "不是大众榜单反复出现的常客，并且不在上面的排除名单中）。\n"
        "只返回一个 JSON 数组，不要使用 Markdown 代码块，也不要输出额外解释。"
        "数组必须包含 5 个元素，每个元素格式为："
        '{"title": "中文片名或通用片名", "year": 1999, "reason": "40到80字推荐理由，说明为什么符合我的口味"}。'
        "如果某部电影无法确认年份，year 用 null。"
    )
    return [
        {
            "role": "system",
            "content": (
                "你是一位资深影迷和电影策展人，擅长从一个人的豆瓣评分历史反推审美口味，"
                "并推荐被低估的冷门高分电影。你只输出合法 JSON，不编造不存在的电影。"
            ),
        },
        {"role": "user", "content": user_prompt},
    ]


def _extract_message_content(payload: object) -> str:
    if not isinstance(payload, dict):
        raise ValueError("大模型 API 返回格式异常，请确认接口兼容 OpenAI Chat Completions")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("大模型 API 未返回任何内容，请检查模型名称或额度")
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        return "".join(parts)
    raise ValueError("大模型 API 返回内容为空，请稍后重试")


def parse_recommendations(
    content: str, excluded_titles: list[str] | set[str] | None = None, limit: int = MAX_RECOMMENDATIONS
) -> list[dict]:
    """Extract a JSON recommendation list from model text, drop duplicates/invalid entries."""
    text = str(content or "").strip()
    if not text:
        raise ValueError("大模型返回内容为空，请稍后重试")
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I)
    text = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.I)
    text = re.sub(r"\s*```$", "", text.strip())
    raw_items = None
    for idx, ch in enumerate(text):
        if ch not in "[{":
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[idx:])
        except json.JSONDecodeError:
            continue
        if ch == "[" and isinstance(obj, list):
            raw_items = obj
            break
        if ch == "{" and isinstance(obj, dict):
            for key in ("recommendations", "items", "movies", "results"):
                if isinstance(obj.get(key), list):
                    raw_items = obj[key]
                    break
            if raw_items is not None:
                break
    if raw_items is None:
        raise ValueError("大模型返回内容不是有效的 JSON 推荐列表，请重试")
    excluded = {_norm_title(t).lower() for t in (excluded_titles or []) if _norm_title(t)}
    out: list[dict] = []
    seen: set[str] = set()
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        title = _norm_title(entry.get("title"))
        if not title or len(title) > 80:
            continue
        key = title.lower()
        if key in seen or key in excluded:
            continue
        year_raw = entry.get("year")
        year = None
        if year_raw not in (None, ""):
            try:
                year_int = int(str(year_raw).strip()[:4])
                if 1888 <= year_int <= 2100:
                    year = year_int
            except (TypeError, ValueError):
                year = None
        reason = str(entry.get("reason") or "").strip()
        reason = re.sub(r"\s+", " ", reason)[:300]
        seen.add(key)
        out.append({"title": title, "year": year, "reason": reason})
        if len(out) >= limit:
            break
    if not out:
        raise ValueError("大模型返回的推荐列表为空或全部与已看片单重复，请稍后重试")
    return out


def _norm_title(value: object) -> str:
    title = str(value or "").strip()
    title = title.strip("《》<>\"'“”‘’[]【】 ")
    title = re.sub(r"\s+", " ", title).strip()
    return title


def request_recommendations(
    config: dict,
    five_star: list[dict],
    excluded_titles: list[str] | set[str],
    http: httpx.Client | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[dict]:
    """Call an OpenAI-compatible /chat/completions endpoint and parse 5 recommendations."""
    base_url = str(config.get("base_url") or "").strip()
    model = str(config.get("model") or "").strip()
    api_key = str(config.get("api_key") or "").strip()
    if not base_url or not model:
        raise ValueError("请先配置大模型 API 地址与模型")
    endpoint = chat_completions_url(base_url)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Cue/2.1 (+movie-recommender)",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model,
        "messages": build_recommendation_messages(five_star, excluded_titles),
        "temperature": 0.7,
        "stream": False,
    }
    client = http
    owns_client = client is None
    if owns_client:
        client = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=15.0),
            follow_redirects=True,
        )
    try:
        try:
            resp = client.post(endpoint, headers=headers, json=payload, timeout=timeout)
        except httpx.TimeoutException:
            raise ValueError("大模型 API 请求超时，请检查网络或稍后重试") from None
        except httpx.HTTPError:
            raise ValueError("无法连接大模型 API，请检查地址与网络") from None
        if resp.status_code >= 400:
            raise ValueError(f"大模型 API 返回错误（HTTP {resp.status_code}），请检查 API Key、模型名称或账户额度")
        try:
            data = resp.json()
        except ValueError:
            raise ValueError("大模型 API 返回的不是 JSON，请确认接口兼容 OpenAI Chat Completions") from None
        content = _extract_message_content(data)
        # Include all watched/recommended titles in the dedupe check as well.
        return parse_recommendations(content, excluded_titles=excluded_titles)
    finally:
        if owns_client and client is not None:
            client.close()
