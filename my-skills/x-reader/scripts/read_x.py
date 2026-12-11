#!/usr/bin/env python3
"""轻量两级免登录 X (Twitter) 读取脚本（纯 Python 3 标准库，零第三方依赖）。

Tier 1: GET https://api.fxtwitter.com/<user>/status/<id>
        免费取回：推文正文、引用推文、展开后的外链、媒体原图直链，
        以及 X Articles 长文的【逐字全文】（Draft.js blocks → Markdown，含标题/列表/代码块/配图/链接）。
Tier 2: POST <base_url>/responses + tools=[{"type": "x_search"}]
        只在 Tier 1 拿不到的场景触发：评论区、Thread 后续楼层、Tier 1 失败、长文正文缺失。
        Tier 2 是 Grok 的转述，不是原文；输出中会显式标注。

--save DIR 会把结果落盘为：
    DIR/raw.md      人类可读的完整原文（推文 + 长文全文 + 引用 + 评论区）
    DIR/meta.json   结构化结果（机器可读）
    DIR/media/      下载的图片（推文配图、长文配图、视频封面）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlparse

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = SKILL_DIR / "config.yaml"
USER_AGENT = "curl/8.7.1"

X_HOSTS = {
    "x.com",
    "www.x.com",
    "mobile.x.com",
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
    "fxtwitter.com",
    "vxtwitter.com",
    "fixupx.com",
    "fixvx.com",
}

STATUS_RE = re.compile(r"^/(?P<user>[^/]+)/status(?:es)?/(?P<id>\d+)")
ARTICLE_RE = re.compile(r"https?://(?:www\.)?(?:x|twitter)\.com/(?:i|[^/]+)/article/\d+", re.I)
URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.I)


def _open(req: urllib.request.Request, timeout: int, attempts: int = 3) -> bytes:
    """带重试的请求：对超时、连接中断（如 SSL EOF）和 5xx 指数退避重试；4xx 直接抛出。"""
    last: Optional[Exception] = None
    for i in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or i == attempts - 1:
                raise
            last = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            if i == attempts - 1:
                raise
            last = exc
        time.sleep(2 ** (i + 1))
    raise last  # pragma: no cover


def parse_x_url(raw_url: str) -> Tuple[str, Optional[str], Optional[str]]:
    """返回 (canonical_url, username, status_id)。"""
    url = raw_url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in X_HOSTS:
        return url, None, None
    m = STATUS_RE.match(parsed.path)
    if m:
        user, status_id = m.group("user"), m.group("id")
        return f"https://x.com/{user}/status/{status_id}", user, status_id
    return f"https://x.com{parsed.path}", None, None


def load_simple_yaml_config(path: Path) -> Dict[str, Any]:
    """零依赖解析本技能所需的简单嵌套 config.yaml。"""
    cfg: Dict[str, Any] = {"grok": {}}
    if not path.is_file():
        return cfg

    section: Optional[str] = None
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        key = key.strip()
        val = val.strip()
        if indent == 0 and not val:
            section = key
            cfg.setdefault(section, {})
            continue
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        if section and indent > 0:
            cfg.setdefault(section, {})[key] = val
        else:
            cfg[key] = val
    return cfg


def resolve_grok_config(config_path: Path) -> Dict[str, Any]:
    cfg = load_simple_yaml_config(config_path).get("grok", {})
    base_url = (os.environ.get("X_READER_BASE_URL") or cfg.get("base_url") or "").strip().rstrip("/")
    api_key = (os.environ.get("X_READER_API_KEY") or cfg.get("api_key") or "").strip()
    model = (os.environ.get("X_READER_MODEL") or cfg.get("model") or "grok-4.7").strip()
    try:
        timeout = int(os.environ.get("X_READER_TIMEOUT") or cfg.get("timeout_seconds") or 90)
    except ValueError:
        timeout = 90
    if api_key in ("", "sk-your-api-key-here"):
        api_key = ""
    return {
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "timeout": timeout,
    }


def _extract_external_links(tweet: Dict[str, Any]) -> List[str]:
    """从 fxtwitter 推文对象中提取去重后的非 X 外部真实链接。"""
    candidates: List[str] = []
    text = tweet.get("text") or ""
    candidates.extend(URL_RE.findall(text))

    raw_text = tweet.get("raw_text") or {}
    for facet in raw_text.get("facets") or []:
        if isinstance(facet, dict):
            for k in ("replacement", "original"):
                v = facet.get(k)
                if isinstance(v, str) and v.startswith(("http://", "https://")):
                    candidates.append(v)

    quote = tweet.get("quote")
    if isinstance(quote, dict):
        candidates.extend(_extract_external_links(quote))

    seen = set()
    external: List[str] = []
    for u in candidates:
        u = u.rstrip(".,;:!?)]}")
        host = (urlparse(u).hostname or "").lower()
        if not host or host in X_HOSTS or host == "t.co" or host.endswith(".twimg.com"):
            continue
        if u not in seen:
            seen.add(u)
            external.append(u)
    return external


# ---------------------------------------------------------------------------
# X Articles：Draft.js blocks → Markdown（逐字保留，不做任何摘要）
# ---------------------------------------------------------------------------

def _media_index(article: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """media_id → {"kind": "image"|"video", "url": 原图或视频封面, "video_url": 最高码率 mp4}。"""
    index: Dict[str, Dict[str, Any]] = {}
    entities = list(article.get("media_entities") or [])
    if isinstance(article.get("cover_media"), dict):
        entities.append(article["cover_media"])
    for ent in entities:
        if not isinstance(ent, dict):
            continue
        info = ent.get("media_info") or {}
        mid = str(ent.get("media_id") or "")
        if info.get("__typename") == "ApiImage" and info.get("original_img_url"):
            index[mid] = {"kind": "image", "url": info["original_img_url"]}
        elif info.get("__typename") == "ApiVideo":
            preview = (info.get("preview_image") or {}).get("original_img_url")
            mp4s = [v for v in info.get("variants") or [] if v.get("content_type") == "video/mp4"]
            best = max(mp4s, key=lambda v: v.get("bit_rate") or 0)["url"] if mp4s else None
            index[mid] = {"kind": "video", "url": preview, "video_url": best}
    return index


def _apply_links(text: str, ranges: List[Dict[str, Any]], entity_of) -> str:
    """把 LINK 实体渲染为 [文字](url)。Draft.js 偏移量是 UTF-16 码元，需按 UTF-16 切片。"""
    links = []
    for r in ranges:
        ent = entity_of(r.get("key"))
        if ent and ent.get("type") == "LINK" and (ent.get("data") or {}).get("url"):
            links.append((int(r.get("offset", 0)), int(r.get("length", 0)), ent["data"]["url"]))
    if not links:
        return text
    u16 = text.encode("utf-16-le")
    for offset, length, url in sorted(links, reverse=True):
        start, end = offset * 2, (offset + length) * 2
        label = u16[start:end].decode("utf-16-le", errors="replace").strip() or url
        u16 = u16[:start] + f"[{label}]({url})".encode("utf-16-le") + u16[end:]
    return u16.decode("utf-16-le", errors="replace")


def render_article(article: Dict[str, Any]) -> Dict[str, Any]:
    """返回 {"title", "markdown", "media": [{"kind","url","video_url"}], "chars"}。"""
    content = article.get("content") or {}
    blocks = content.get("blocks") or []
    raw_map = content.get("entityMap") or []
    if isinstance(raw_map, dict):
        entity_by_key = {str(k): v for k, v in raw_map.items()}
    else:
        entity_by_key = {str(e.get("key")): e.get("value") for e in raw_map if isinstance(e, dict)}

    def entity_of(key: Any) -> Optional[Dict[str, Any]]:
        return entity_by_key.get(str(key))

    media_idx = _media_index(article)
    media_list: List[Dict[str, Any]] = []
    out: List[str] = []
    ordered_n = 0

    cover = article.get("cover_media") or {}
    cover_info = media_idx.get(str(cover.get("media_id") or ""))
    if cover_info and cover_info.get("url"):
        media_list.append(cover_info)
        out.append(f"![cover]({cover_info['url']})\n")

    for b in blocks:
        btype = b.get("type") or "unstyled"
        text = b.get("text") or ""
        ordered_n = ordered_n + 1 if btype == "ordered-list-item" else 0

        if btype == "atomic":
            for r in b.get("entityRanges") or []:
                ent = entity_of(r.get("key")) or {}
                data = ent.get("data") or {}
                if ent.get("type") == "MARKDOWN" and data.get("markdown"):
                    out.append(data["markdown"].strip() + "\n")
                elif ent.get("type") == "MEDIA":
                    for item in data.get("mediaItems") or []:
                        m = media_idx.get(str(item.get("mediaId")))
                        if not m:
                            out.append(f"[媒体 {item.get('mediaId')}：未能解析]\n")
                            continue
                        media_list.append(m)
                        if m["kind"] == "image":
                            out.append(f"![]({m['url']})\n")
                        else:
                            out.append(f"[视频（未转录画面）：{m.get('video_url') or m.get('url')}]\n")
                elif ent.get("type") == "TWEET" and data.get("tweetId"):
                    out.append(f"[嵌入推文：https://x.com/i/status/{data['tweetId']}]\n")
                elif ent:
                    out.append(f"[嵌入内容 {ent.get('type')}：{json.dumps(data, ensure_ascii=False)[:200]}]\n")
            continue

        text = _apply_links(text, b.get("entityRanges") or [], entity_of)
        if btype == "header-one":
            out.append(f"\n## {text}\n")
        elif btype == "header-two":
            out.append(f"\n### {text}\n")
        elif btype == "header-three":
            out.append(f"\n#### {text}\n")
        elif btype == "unordered-list-item":
            out.append(f"- {text}")
        elif btype == "ordered-list-item":
            out.append(f"{ordered_n}. {text}")
        elif btype == "blockquote":
            out.append(f"> {text}\n")
        elif btype == "code-block":
            out.append(f"```\n{text}\n```\n")
        else:
            out.append(f"{text}\n" if text.strip() else "")

    markdown = "\n".join(out).strip()
    markdown = re.sub(r"\n{3,}", "\n\n", markdown)
    return {
        "title": article.get("title") or "",
        "markdown": markdown,
        "media": media_list,
        "chars": sum(len(b.get("text") or "") for b in blocks),
    }


def _tweet_media(tweet: Dict[str, Any]) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    for item in ((tweet.get("media") or {}).get("all") or []):
        if not isinstance(item, dict):
            continue
        if item.get("type") == "photo" and item.get("url"):
            result.append({"kind": "image", "url": item["url"]})
        elif item.get("type") in ("video", "gif"):
            result.append({"kind": "video", "url": item.get("thumbnail_url"), "video_url": item.get("url")})
    return result


def _summarize_tweet(tweet: Dict[str, Any]) -> Dict[str, Any]:
    text = (tweet.get("text") or "").strip()
    article = tweet.get("article") if isinstance(tweet.get("article"), dict) else None
    rendered = render_article(article) if article else None
    article_urls = ARTICLE_RE.findall(text)
    return {
        "url": tweet.get("url"),
        "author_name": (tweet.get("author") or {}).get("name"),
        "author_handle": f"@{(tweet.get('author') or {}).get('screen_name', '')}",
        "created_at": tweet.get("created_at"),
        "text": text,
        "likes": tweet.get("likes"),
        "retweets": tweet.get("retweets"),
        "replies": tweet.get("replies"),
        "bookmarks": tweet.get("bookmarks"),
        "views": tweet.get("views"),
        "is_article": bool(article_urls) or article is not None,
        "article": rendered,
        "media": _tweet_media(tweet),
    }


def fetch_fxtwitter(user: Optional[str], status_id: Optional[str]) -> Dict[str, Any]:
    if not status_id:
        return {"ok": False, "error": "URL 不是标准推文 status 链接，无法调用 fxtwitter"}
    user_seg = user or "i"
    api_url = f"https://api.fxtwitter.com/{user_seg}/status/{status_id}"
    req = urllib.request.Request(api_url, headers={"User-Agent": USER_AGENT})
    try:
        payload = json.loads(_open(req, 20).decode("utf-8", errors="replace"))
    except Exception as exc:
        return {"ok": False, "error": f"fxtwitter 请求失败: {exc}"}

    tweet = payload.get("tweet")
    if not isinstance(tweet, dict):
        return {"ok": False, "error": f"fxtwitter 未返回 tweet 字段 (code={payload.get('code')})"}

    result = {"ok": True, **_summarize_tweet(tweet)}
    result["external_links"] = _extract_external_links(tweet)
    result["quote"] = _summarize_tweet(tweet["quote"]) if isinstance(tweet.get("quote"), dict) else None
    return result


def _summarize_conv_item(item: Dict[str, Any]) -> Dict[str, Any]:
    author = item.get("author") or {}
    handle = author.get("screen_name") or ""
    return {
        "id": str(item.get("id") or ""),
        "url": item.get("url") or (f"https://x.com/{handle}/status/{item.get('id')}" if handle and item.get("id") else ""),
        "author_name": author.get("name") or "",
        "author_handle": f"@{handle}" if handle else "",
        "created_at": item.get("created_at") or "",
        "text": (item.get("text") or "").strip(),
        "likes": item.get("likes") or 0,
        "reposts": item.get("reposts") if item.get("reposts") is not None else (item.get("retweets") or 0),
        "replies": item.get("replies") or 0,
        "views": item.get("views"),
    }


def fetch_fxtwitter_conversation(
    status_id: Optional[str],
    max_replies: int = 40,
    max_pages: int = 3,
) -> Dict[str, Any]:
    """Tier 1 免费通道：通过 api.fxtwitter.com/2/conversation/<id> 分页获取 Thread 续楼与评论原文。"""
    if not status_id:
        return {"ok": False, "error": "URL 不是标准推文 status 链接，无法拉取评论区"}

    thread_items: List[Dict[str, Any]] = []
    replies: List[Dict[str, Any]] = []
    seen_ids = {str(status_id)}
    cursor: Optional[str] = None
    pages = 0

    try:
        while len(replies) < max_replies and pages < max_pages:
            params: Dict[str, Any] = {"count": min(50, max_replies - len(replies))}
            if cursor:
                params["cursor"] = cursor
            api_url = f"https://api.fxtwitter.com/2/conversation/{status_id}?{urlencode(params)}"
            req = urllib.request.Request(api_url, headers={"User-Agent": USER_AGENT})
            payload = json.loads(_open(req, 20).decode("utf-8", errors="replace"))
            if payload.get("code") not in (None, 200):
                return {"ok": False, "error": f"fxtwitter conversation 返回异常 code={payload.get('code')}"}

            if pages == 0:
                for t in payload.get("thread") or []:
                    if not isinstance(t, dict):
                        continue
                    tid = str(t.get("id") or "")
                    if tid and tid not in seen_ids:
                        seen_ids.add(tid)
                        thread_items.append(_summarize_conv_item(t))

            batch = payload.get("replies") or []
            added = 0
            for r in batch:
                if not isinstance(r, dict):
                    continue
                rid = str(r.get("id") or "")
                if rid and rid in seen_ids:
                    continue
                if rid:
                    seen_ids.add(rid)
                replies.append(_summarize_conv_item(r))
                added += 1
                if len(replies) >= max_replies:
                    break

            cursor = (payload.get("cursor") or {}).get("bottom")
            pages += 1
            if not batch or added == 0 or not cursor:
                break
            time.sleep(0.3)
    except Exception as exc:
        if not thread_items and not replies:
            return {"ok": False, "error": f"fxtwitter conversation 请求失败: {exc}"}

    return {
        "ok": True,
        "thread": thread_items,
        "replies": replies,
        "pages_fetched": pages,
        "has_more": bool(cursor),
    }


# ---------------------------------------------------------------------------
# Tier 2：Grok x_search（只补 Tier 1 拿不到的东西）
# ---------------------------------------------------------------------------

def fetch_grok_x_search(canonical_url: str, grok_cfg: Dict[str, Any], need: str) -> Dict[str, Any]:
    """need ∈ {"comments", "article", "post"}。"""
    if not grok_cfg["base_url"] or not grok_cfg["api_key"]:
        return {
            "ok": False,
            "error": (
                "未配置 Grok API Key。请复制 config.example.yaml 为 config.yaml 并填入 base_url/api_key，"
                "或设置环境变量 X_READER_BASE_URL / X_READER_API_KEY。"
            ),
        }

    tasks = {
        "comments": (
            "读取该帖作者本人在同一 Thread 中的全部后续楼层，以及评论区中信息量最高的回复（最多 20 条，"
            "优先：补充事实/数据/链接的、提出反驳或纠错的、作者本人的回复）。\n"
            "输出格式：\n"
            "## Thread 后续楼层\n按顺序逐条原文照录（保留原语言），每条前标注楼层序号；没有则写「无」。\n"
            "## 高价值评论\n每条一行：`@用户名`：原文照录（保留原语言）｜一句话说明为何有价值。"
        ),
        "article": (
            "读取该帖附带的 X Article 长文。逐段原文照录全文（保留原语言、原有标题层级、列表、代码块、数字和链接），"
            "不要概括、不要改写、不要省略任何段落；若输出长度不足以容纳全文，在截断处写「【以下未输出：剩余约 N 段】」。"
        ),
        "post": (
            "读取该帖完整正文，以及作者本人在同一 Thread 中的后续楼层。逐条原文照录（保留原语言），"
            "不要概括；正文中出现的外部链接、仓库名、论文名逐一列出。"
        ),
    }
    prompt = (
        f"使用 x_search 工具读取以下 X 链接的实际内容：{canonical_url}\n\n"
        f"任务：{tasks[need]}\n\n"
        "硬性规则：\n"
        "1. 只输出工具实际读到的内容；读不到的部分明确写「未读取到」，禁止补写或推测。\n"
        "2. 不要写开场白、结论或你的评价。\n"
        "3. 帖子图片中的文字如果工具能读到，标注「[图中文字]」后照录；读不到则写「[图片未识别]」。"
    )

    endpoint = f"{grok_cfg['base_url']}/responses"
    body = json.dumps(
        {"model": grok_cfg["model"], "input": prompt, "tools": [{"type": "x_search"}]}
    ).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {grok_cfg['api_key']}",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        data = json.loads(_open(req, grok_cfg["timeout"], attempts=2).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        return {"ok": False, "error": f"Grok HTTP {exc.code}: {detail}"}
    except Exception as exc:
        return {"ok": False, "error": f"Grok 请求失败: {exc}"}

    chunks: List[str] = []
    for item in data.get("output") or []:
        if isinstance(item, dict) and item.get("type") == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("text"):
                    chunks.append(part["text"])

    text = "\n".join(chunks).strip()
    if not text:
        return {"ok": False, "error": "Grok 未返回有效文本内容", "usage": data.get("usage")}

    return {
        "ok": True,
        "need": need,
        "model": data.get("model") or grok_cfg["model"],
        "text": text,
        "usage": data.get("usage") or {},
    }


def decide_grok(
    fx: Dict[str, Any],
    mode: str,
    include_comments: bool,
    conv: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], str]:
    """返回 (need, reason)；need=None 表示不调用 Tier 2。"""
    if mode == "fx":
        return None, "mode=fx"
    if mode == "grok":
        return ("comments" if include_comments else "post"), "mode=grok"
    if not fx.get("ok"):
        return "post", "fxtwitter_failed"
    if fx.get("is_article") and not (fx.get("article") or {}).get("markdown"):
        return "article", "article_body_missing_in_tier1"
    text = (fx.get("text") or "").strip()
    if len(text) < 40 and URL_RE.fullmatch(text):
        return "post", "url_only_card"
    if include_comments:
        conv_ok = bool(conv and conv.get("ok"))
        got_any = bool(conv_ok and (conv.get("thread") or conv.get("replies")))
        expected_replies = fx.get("replies") or 0
        if not conv_ok:
            return "comments", "conversation_tier1_failed"
        if not got_any and expected_replies > 0:
            return "comments", "conversation_tier1_empty"
    return None, "tier1_sufficient"


# ---------------------------------------------------------------------------
# 输出与落盘
# ---------------------------------------------------------------------------

def _render_post(lines: List[str], post: Dict[str, Any], heading: str, local_media: Dict[str, str]) -> None:
    def img(url: str) -> str:
        return local_media.get(url, url)

    lines.append(f"\n## {heading}\n")
    lines.append(
        f"{post.get('author_name') or ''} ({post.get('author_handle') or ''}) · {post.get('created_at') or ''} · "
        f"Likes {post.get('likes')} / RT {post.get('retweets')} / Replies {post.get('replies')} / "
        f"Bookmarks {post.get('bookmarks')}"
    )
    if post.get("url"):
        lines.append(f"\n原帖：{post['url']}")
    if post.get("text"):
        lines.append("\n" + post["text"])
    for m in post.get("media") or []:
        if m["kind"] == "image":
            lines.append(f"\n![]({img(m['url'])})")
        else:
            lines.append(f"\n[视频（未转录画面）：{m.get('video_url')}]" + (f" 封面：![]({img(m['url'])})" if m.get("url") else ""))
    art = post.get("article")
    if art and art.get("markdown"):
        md = art["markdown"]
        for remote, local in local_media.items():
            md = md.replace(f"]({remote})", f"]({local})")
        lines.append(f"\n### 长文全文：{art.get('title')}（Tier 1 逐字原文，{art.get('chars')} 字）\n")
        lines.append(md)


def render_markdown(result: Dict[str, Any], local_media: Optional[Dict[str, str]] = None) -> str:
    local_media = local_media or {}
    lines: List[str] = ["# X Reader Result"]
    lines.append(f"- **URL**: {result['canonical_url']}")
    lines.append(f"- **Status**: `{result['status']}`")
    lines.append(f"- **Tiers Used**: {', '.join(result['tiers_used']) or 'none'}")

    fx = result.get("tier1_fxtwitter")
    if fx and fx.get("ok"):
        if fx.get("external_links"):
            lines.append("- **External Links (Expanded)**:")
            for u in fx["external_links"]:
                lines.append(f"  - {u}")
        _render_post(lines, fx, "Tier 1：原帖（fxtwitter 原文）", local_media)
        if fx.get("quote"):
            _render_post(lines, fx["quote"], "Tier 1：被引用的帖子（原文）", local_media)

    conv = result.get("tier1_conversation")
    if conv and conv.get("ok"):
        thread = conv.get("thread") or []
        replies = conv.get("replies") or []
        lines.append(
            f"\n## Tier 1：Thread 与评论区（fxtwitter 原文，Thread {len(thread)} 条 / 评论 {len(replies)} 条，"
            f"已翻 {conv.get('pages_fetched', 0)} 页{'，仍有更多' if conv.get('has_more') else ''}）\n"
        )
        lines.append("### Thread 后续楼层（原文）\n")
        if thread:
            for idx, item in enumerate(thread, 1):
                lines.append(
                    f"{idx}. **{item['author_handle']}** ({item['created_at']} · Likes {item['likes']} / Replies {item['replies']})：\n"
                    f"   {item['text'].replace(chr(10), chr(10) + '   ')}"
                )
        else:
            lines.append("无")

        lines.append("\n### 评论区回复（原文，按热度排序）\n")
        if replies:
            ranked = sorted(replies, key=lambda r: (r.get("likes") or 0, r.get("replies") or 0), reverse=True)
            for item in ranked:
                body = item["text"].replace("\n", " ")
                lines.append(
                    f"- **{item['author_handle']}**（Likes {item['likes']} / Replies {item['replies']}）：{body}"
                )
        else:
            lines.append("无")

    grok = result.get("tier2_grok")
    if grok:
        if grok.get("ok"):
            tool_stats = (grok.get("usage") or {}).get("server_side_tool_usage_details") or {}
            lines.append(
                f"\n## Tier 2：Grok x_search 转述（need={grok.get('need')}, {grok.get('model')}, "
                f"x_search_calls={tool_stats.get('x_search_calls')}）\n"
            )
            lines.append("> 注意：本节由 Grok 读取后输出，可能存在转述误差，不等同于原文。\n")
            lines.append(grok["text"])
        else:
            lines.append(f"\n> **Tier 2 Note**: {grok.get('error')}")

    if result.get("notes"):
        lines.append("\n## Notes")
        for note in result["notes"]:
            lines.append(f"- {note}")

    return "\n".join(lines).strip() + "\n"


def _all_media(fx: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not fx or not fx.get("ok"):
        return []
    items: List[Dict[str, Any]] = []
    for post in (fx, fx.get("quote") or {}):
        items.extend(post.get("media") or [])
        items.extend(((post.get("article") or {}).get("media")) or [])
    return items


def download_media(fx: Optional[Dict[str, Any]], out_dir: Path) -> Tuple[Dict[str, str], List[str]]:
    """下载所有图片（视频只下载封面）。返回 (remote_url → 相对路径, 失败说明)。"""
    mapping: Dict[str, str] = {}
    errors: List[str] = []
    media_dir = out_dir / "media"
    n = 0
    for m in _all_media(fx):
        url = m.get("url")
        if not url or url in mapping:
            continue
        n += 1
        ext = os.path.splitext(urlparse(url).path)[1] or ".jpg"
        name = f"{n:02d}{'-video-cover' if m['kind'] == 'video' else ''}{ext}"
        fetch_url = url if "pbs.twimg.com" not in url or "name=" in url else f"{url}?name=orig"
        try:
            req = urllib.request.Request(fetch_url, headers={"User-Agent": USER_AGENT})
            data = _open(req, 30)
            media_dir.mkdir(parents=True, exist_ok=True)
            (media_dir / name).write_bytes(data)
            mapping[url] = f"media/{name}"
        except Exception as exc:
            errors.append(f"媒体下载失败 {url}: {exc}")
    return mapping, errors


def main() -> int:
    parser = argparse.ArgumentParser(description="轻量两级免登录 X / Twitter 内容读取器")
    parser.add_argument("url", help="X / Twitter 帖子或文章链接")
    parser.add_argument("--mode", choices=["auto", "fx", "grok"], default="auto", help="读取模式（默认 auto）")
    parser.add_argument("--comments", action="store_true", help="同时读取 Thread 后续与评论区讨论（触发 Tier 2）")
    parser.add_argument("--save", metavar="DIR", help="落盘目录：写入 raw.md、meta.json，并下载图片到 media/")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="config.yaml 路径")
    parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出到 stdout")
    args = parser.parse_args()

    canonical_url, user, status_id = parse_x_url(args.url)
    tiers_used: List[str] = []
    notes: List[str] = []

    fx_res: Optional[Dict[str, Any]] = None
    conv_res: Optional[Dict[str, Any]] = None
    if args.mode in ("auto", "fx"):
        fx_res = fetch_fxtwitter(user, status_id)
        if fx_res.get("ok"):
            tiers_used.append("tier1:fxtwitter")
        else:
            notes.append(fx_res.get("error") or "Tier 1 失败")

        if args.comments and status_id:
            conv_res = fetch_fxtwitter_conversation(status_id)
            if conv_res.get("ok"):
                tiers_used.append("tier1:fxtwitter_conversation")
            else:
                notes.append(f"Tier 1 评论通道失败（将按需回退 Tier 2）: {conv_res.get('error')}")

    need, reason = decide_grok(fx_res or {"ok": False}, args.mode, args.comments, conv_res)
    grok_res: Optional[Dict[str, Any]] = None
    if need:
        grok_res = fetch_grok_x_search(canonical_url, resolve_grok_config(Path(args.config).expanduser()), need)
        if grok_res.get("ok"):
            tiers_used.append(f"tier2:grok_x_search({need})")
        else:
            notes.append(f"Tier 2 ({reason}) 未完成: {grok_res.get('error')}")

    fx_ok = bool(fx_res and fx_res.get("ok"))
    grok_ok = bool(grok_res and grok_res.get("ok"))
    if (fx_ok or grok_ok) and (not need or grok_ok):
        status = "PASS"
    elif fx_ok:
        status = "PARTIAL"
    else:
        status = "FAIL"

    for post in (fx_res or {}, (fx_res or {}).get("quote") or {}):
        if any(m["kind"] == "video" for m in post.get("media") or []) or any(
            m["kind"] == "video" for m in ((post.get("article") or {}).get("media") or [])
        ):
            notes.append("含视频：只保存了封面与视频直链，画面与语音未转录。")
            break

    result = {
        "canonical_url": canonical_url,
        "status": status,
        "tiers_used": tiers_used,
        "tier2_trigger_reason": reason,
        "tier1_fxtwitter": fx_res,
        "tier1_conversation": conv_res,
        "tier2_grok": grok_res,
        "notes": notes,
    }

    local_media: Dict[str, str] = {}
    if args.save:
        out_dir = Path(args.save).expanduser()
        out_dir.mkdir(parents=True, exist_ok=True)
        local_media, errs = download_media(fx_res, out_dir)
        notes.extend(errs)
        result["local_media"] = local_media
        (out_dir / "meta.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        (out_dir / "raw.md").write_text(render_markdown(result, local_media), encoding="utf-8")

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(result, local_media))
        if args.save:
            print(f"\n[saved] {Path(args.save).expanduser().resolve()}  (raw.md / meta.json / media/ {len(local_media)} 张)")

    return 0 if status in ("PASS", "PARTIAL") else 1


if __name__ == "__main__":
    sys.exit(main())
