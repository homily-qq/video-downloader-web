#!/usr/bin/env python3
"""多平台视频下载 Web 后端（视频号 / 抖音 / TikTok / YouTube / X / Instagram）

- GET  /                   Web 前端页面（static/index.html）
- POST /api/parse          解析分享链接（或分享文案），返回短期媒体令牌
- GET  /api/status/{token} 查询异步下载任务准备进度
- GET  /api/media/{token}  代理或本地输出视频流（支持 Range 与附件下载）
- GET  /api/cover/{token}  代理封面图
- GET  /api/health         健康检查

设计要点：
- 视频号 / 抖音：通过可配置的上游解析接口返回直链，流式代理转发，不落盘
- TikTok / YouTube / X / Instagram：通过 yt-dlp 子进程后台下载并封装为 MP4，
  文件按令牌存放于 media/ 目录，到期自动清理
- 仅允许白名单平台链接，令牌短期有效（默认 30 分钟），按 IP 限流
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import signal
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
STATIC_INDEX = BASE_DIR / "static" / "index.html"

API_PREFIX = os.getenv("DOWNLOAD_API_PREFIX", "/api").rstrip("/")
PARSE_ENDPOINT = os.getenv("DOWNLOAD_PARSE_ENDPOINT", "").strip()
PARSE_ORIGIN = os.getenv("DOWNLOAD_PARSE_ORIGIN", "").strip()
PARSE_REFERER = os.getenv("DOWNLOAD_PARSE_REFERER", "").strip()
USER_AGENT = os.getenv(
    "DOWNLOAD_USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
)
TOKEN_TTL = int(os.getenv("DOWNLOAD_TOKEN_TTL", "1800"))
PARSE_CACHE_TTL = int(os.getenv("DOWNLOAD_PARSE_CACHE_TTL", "240"))
MAX_VIDEO_BYTES = int(os.getenv("DOWNLOAD_MAX_BYTES", str(300 * 1024 * 1024)))
MAX_YTDLP_BYTES = int(os.getenv("DOWNLOAD_YTDLP_MAX_BYTES", str(400 * 1024 * 1024)))
MAX_COVER_BYTES = 5 * 1024 * 1024
PARSE_PER_MIN = int(os.getenv("DOWNLOAD_PARSE_PER_MIN", "6"))
PARSE_PER_HOUR = int(os.getenv("DOWNLOAD_PARSE_PER_HOUR", "30"))
PARSE_TIMEOUT = float(os.getenv("DOWNLOAD_PARSE_TIMEOUT", "30"))

_DEFAULT_YTDLP = str(BASE_DIR / "bin" / "yt-dlp") if (BASE_DIR / "bin" / "yt-dlp").is_file() else "yt-dlp"
YTDLP_BIN = os.getenv("DOWNLOAD_YTDLP_BIN", _DEFAULT_YTDLP).strip() or "yt-dlp"
YTDLP_PROXY = os.getenv("DOWNLOAD_YTDLP_PROXY", "").strip()
YTDLP_COOKIES = os.getenv("DOWNLOAD_YTDLP_COOKIES", "").strip()
MEDIA_DIR = Path(os.getenv("DOWNLOAD_MEDIA_DIR", str(BASE_DIR / "media")))
MAX_DURATION = int(os.getenv("DOWNLOAD_MAX_DURATION", "900"))
YTDLP_META_TIMEOUT = float(os.getenv("DOWNLOAD_YTDLP_META_TIMEOUT", "35"))
YTDLP_DL_TIMEOUT = float(os.getenv("DOWNLOAD_YTDLP_DL_TIMEOUT", "420"))
YTDLP_CONCURRENCY = int(os.getenv("DOWNLOAD_YTDLP_CONCURRENCY", "3"))
YTDLP_FORMAT = os.getenv(
    "DOWNLOAD_YTDLP_FORMAT",
    "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/bv*[height<=1080]+ba/b[height<=1080]/b",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("video-downloader-web")

PLATFORM_NAMES = {
    "wechat_channels": "视频号",
    "douyin": "抖音",
    "tiktok": "TikTok",
    "youtube": "YouTube",
    "x": "X",
    "instagram": "Instagram",
}
YTDLP_PLATFORMS = {"tiktok", "youtube", "x", "instagram"}
SUPPORTED_HINT = "微信视频号、抖音、TikTok、YouTube、X、Instagram"

URL_RE = re.compile(r"https?://[^\s<>\"'，。！？、；：）)】\]】]+", re.IGNORECASE)
BAD_FILENAME_RE = re.compile(r'[\x00-\x1f\x7f\\/:*?"<>|]+')
PROGRESS_RE = re.compile(r"\[download\]\s+([0-9]+(?:\.[0-9]+)?)%")

DL_SEMAPHORE: asyncio.Semaphore | None = None


class ParseError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# 工具：链接提取 / 平台识别 / 文件名
# ---------------------------------------------------------------------------


def extract_url(text: str) -> str:
    m = URL_RE.search(text or "")
    if not m:
        return ""
    return m.group(0).rstrip(".,;!?)]}'\"”’")


def detect_platform(url: str) -> str | None:
    try:
        u = urlparse(url)
    except Exception:
        return None
    host = (u.hostname or "").lower()
    path = u.path or ""
    if host in ("weixin.qq.com", "www.weixin.qq.com") and re.match(r"^/sph/[A-Za-z0-9_-]+", path):
        return "wechat_channels"
    if host == "channels.weixin.qq.com" and (
        path.startswith("/finder-preview/pages/sph") or path.startswith("/web/pages/feed")
    ):
        return "wechat_channels"
    if host == "douyin.com" or host.endswith(".douyin.com") or host.endswith(".iesdouyin.com"):
        return "douyin"
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "tiktok"
    if (
        host == "youtu.be"
        or host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtube-nocookie.com"
        or host.endswith(".youtube-nocookie.com")
    ):
        return "youtube"
    if host in (
        "x.com",
        "twitter.com",
        "mobile.twitter.com",
        "mobile.x.com",
        "t.co",
    ) or host.endswith(".twitter.com"):
        return "x"
    if host == "instagram.com" or host.endswith(".instagram.com") or host in ("instagr.am", "www.instagr.am"):
        return "instagram"
    return None


def sanitize_filename(name: str) -> str:
    name = BAD_FILENAME_RE.sub("", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    name = name[:60].strip(" .")
    return name or "video"


def clean_text(text: str, limit: int = 120) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


# ---------------------------------------------------------------------------
# 内存存储：令牌 / 解析缓存 / 限流
# ---------------------------------------------------------------------------


class TokenStore:
    def __init__(self, ttl: int, max_items: int = 800):
        self.ttl = ttl
        self.max_items = max_items
        self._items: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()

    def put(self, payload: dict) -> str:
        token = secrets.token_urlsafe(24)
        now = time.time()
        with self._lock:
            self._gc(now)
            if len(self._items) >= self.max_items:
                oldest = min(self._items.items(), key=lambda kv: kv[1][0])
                self._items.pop(oldest[0], None)
            self._items[token] = (now + self.ttl, payload)
        return token

    def get(self, token: str) -> dict | None:
        now = time.time()
        with self._lock:
            entry = self._items.get(token)
            if not entry:
                return None
            expires, payload = entry
            if expires < now:
                self._items.pop(token, None)
                return None
            return payload

    def _gc(self, now: float) -> None:
        expired = [k for k, v in self._items.items() if v[0] < now]
        for k in expired:
            self._items.pop(k, None)


class ParseCache:
    def __init__(self, ttl: int, max_items: int = 300):
        self.ttl = ttl
        self.max_items = max_items
        self._items: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> dict | None:
        now = time.time()
        with self._lock:
            entry = self._items.get(key)
            if not entry:
                return None
            expires, payload = entry
            if expires < now:
                self._items.pop(key, None)
                return None
            return payload

    def put(self, key: str, payload: dict) -> None:
        now = time.time()
        with self._lock:
            if len(self._items) >= self.max_items:
                oldest = min(self._items.items(), key=lambda kv: kv[1][0])
                self._items.pop(oldest[0], None)
            self._items[key] = (now + self.ttl, payload)


class RateLimiter:
    def __init__(self, per_min: int, per_hour: int, max_ips: int = 5000):
        self.per_min = per_min
        self.per_hour = per_hour
        self.max_ips = max_ips
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, ip: str) -> bool:
        now = time.time()
        with self._lock:
            q = self._hits[ip]
            while q and now - q[0] > 3600:
                q.popleft()
            if len(q) >= self.per_hour:
                return False
            recent = sum(1 for t in q if now - t < 60)
            if recent >= self.per_min:
                return False
            q.append(now)
            if len(self._hits) > self.max_ips:
                self._gc(now)
            return True

    def _gc(self, now: float) -> None:
        stale = [ip for ip, q in self._hits.items() if not q or now - q[-1] > 3600]
        for ip in stale:
            self._hits.pop(ip, None)


TOKENS = TokenStore(TOKEN_TTL)
CACHE = ParseCache(PARSE_CACHE_TTL)
LIMITER = RateLimiter(PARSE_PER_MIN, PARSE_PER_HOUR)


def client_ip(request: Request) -> str:
    host = request.client.host if request.client else ""
    if host in ("127.0.0.1", "::1"):
        real = request.headers.get("x-real-ip") or ""
        if real:
            return real.strip()
    return host or "unknown"


def error_response(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"ok": False, "code": code, "message": message}, status_code=status)


# ---------------------------------------------------------------------------
# 国内平台上游解析（视频号 / 抖音）
# ---------------------------------------------------------------------------


async def parse_upstream(url: str, platform: str) -> dict:
    if not PARSE_ENDPOINT:
        raise ParseError(503, "upstream_unconfigured", "未配置国内平台上游解析服务（请设置环境变量 DOWNLOAD_PARSE_ENDPOINT）")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": USER_AGENT,
    }
    if PARSE_ORIGIN:
        headers["Origin"] = PARSE_ORIGIN
    if PARSE_REFERER:
        headers["Referer"] = PARSE_REFERER
    timeout = httpx.Timeout(PARSE_TIMEOUT, connect=10.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, trust_env=False) as client:
            resp = await client.post(PARSE_ENDPOINT, json={"url": url}, headers=headers)
    except httpx.TimeoutException:
        raise ParseError(504, "parse_timeout", "解析超时，请稍后再试")
    except Exception as exc:
        logger.warning("upstream request error: %s", type(exc).__name__)
        raise ParseError(502, "parse_failed", "解析服务暂时不可用，请稍后再试")

    if resp.status_code != 200:
        logger.warning("upstream http %s", resp.status_code)
        if resp.status_code == 429:
            raise ParseError(429, "rate_limited", "解析服务繁忙，请稍后再试")
        raise ParseError(502, "parse_failed", "解析服务暂时不可用，请稍后再试")

    try:
        body = resp.json()
    except Exception:
        raise ParseError(502, "parse_failed", "解析服务返回异常，请稍后再试")

    if not body.get("success"):
        code = str(body.get("code") or "")
        msg = str(body.get("message") or "")
        logger.info("upstream parse failed code=%s msg=%s", code, msg[:80])
        if code == "429" or "频繁" in msg:
            raise ParseError(429, "rate_limited", "解析服务繁忙，请稍后再试")
        if "VALIDATION" in code.upper():
            raise ParseError(400, "invalid_url", "链接格式不正确，请重新复制分享链接")
        raise ParseError(422, "parse_failed", "解析失败，请确认链接完整，且作品未删除或未设为私密")

    d = body.get("data") or {}
    returned_platform = str(d.get("platform") or platform)
    if returned_platform in PLATFORM_NAMES:
        platform = returned_platform
    platform_name = PLATFORM_NAMES.get(platform, "视频")

    video_url = d.get("video_url") or ""
    if not video_url:
        urls = d.get("video_urls") or []
        if isinstance(urls, list) and urls:
            video_url = str(urls[0] or "")
    if not video_url:
        if (d.get("image_count") or 0) > 0 or d.get("images"):
            raise ParseError(422, "unsupported_content", "暂不支持图文作品，目前仅支持视频")
        raise ParseError(422, "parse_failed", "没有解析到视频地址，请稍后再试")

    content_type = str(d.get("content_type") or "video")
    if content_type and content_type != "video" and not video_url:
        raise ParseError(422, "unsupported_content", "暂不支持该类型内容，目前仅支持视频")

    if video_url.startswith("/"):
        video_url = PARSE_ORIGIN + video_url
        if "?" in video_url:
            video_url += "&download=1"
        else:
            video_url += "?download=1"
        media_headers = {"Referer": PARSE_REFERER, "Origin": PARSE_ORIGIN}
    else:
        media_headers = {
            "Referer": "https://www.douyin.com/" if platform == "douyin" else "https://channels.weixin.qq.com/"
        }

    cover = str(d.get("cover") or "")
    if not cover:
        covers = d.get("cover_urls") or []
        if isinstance(covers, list) and covers:
            cover = str(covers[0] or "")
    cover_headers = {}
    if cover:
        if "douyin" in cover or platform == "douyin":
            cover_headers = {"Referer": "https://www.douyin.com/"}
        else:
            cover_headers = {"Referer": "https://channels.weixin.qq.com/"}

    title = clean_text(d.get("title") or d.get("desc") or "", 120) or "未命名视频"
    author = clean_text(d.get("author_nickname") or d.get("author") or "", 60)
    work_id = str(d.get("work_id") or d.get("aweme_id") or "")

    parts = [platform_name]
    if author:
        parts.append(author)
    parts.append(title or work_id or "视频")
    filename = sanitize_filename("-".join(parts)) + ".mp4"

    return {
        "kind": "proxy",
        "platform": platform,
        "platform_name": platform_name,
        "title": title,
        "author": author,
        "work_id": work_id,
        "media_url": video_url,
        "media_headers": media_headers,
        "cover_url": cover,
        "cover_headers": cover_headers,
        "cover_proxy": "",
        "filename": filename,
        "ready": True,
    }


# ---------------------------------------------------------------------------
# 海外平台：私有 yt-dlp
# ---------------------------------------------------------------------------


def ytdlp_common_args() -> list[str]:
    args = [YTDLP_BIN, "--no-playlist", "--no-warnings", "--no-colors"]
    if YTDLP_PROXY:
        args += ["--proxy", YTDLP_PROXY]
    if YTDLP_COOKIES and os.path.isfile(YTDLP_COOKIES):
        args += ["--cookies", YTDLP_COOKIES]
    return args


def classify_ytdlp_error(text: str) -> tuple[int, str, str]:
    t = (text or "").lower()
    if "sign in to confirm" in t or "not a bot" in t:
        return 422, "platform_restricted", "该视频受平台安全验证限制，暂时无法解析，请换一个视频或稍后再试"
    if (
        "login required" in t
        or "log in" in t
        or "cookies" in t
        or "empty media response" in t
        or "private" in t
        or "members-only" in t
        or "age" in t and "restricted" in t
    ):
        return 422, "login_required", "该视频为私密内容或需要登录，暂不支持下载"
    if "there is no video" in t or "no video" in t:
        return 422, "unsupported_content", "暂不支持图文作品，目前仅支持视频"
    if "larger than max-filesize" in t or "file is larger" in t:
        return 413, "too_large", "视频文件过大，暂不支持下载"
    if "not available" in t or "no longer available" in t or "removed" in t or "unavailable" in t or "404" in t:
        return 422, "not_found", "视频不存在、已删除或暂不可访问"
    if "unsupported url" in t or "is not a valid url" in t:
        return 400, "invalid_url", "暂不支持该链接，请复制视频页面的分享链接"
    if "timed out" in t or "timeout" in t:
        return 504, "parse_timeout", "获取视频超时，请稍后再试"
    return 422, "parse_failed", "解析失败，请确认链接完整，且视频为公开内容"


async def kill_process(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        await proc.wait()
    except Exception:
        pass


async def ytdlp_metadata(url: str, platform: str) -> dict:
    args = ytdlp_common_args() + ["-J", "--skip-download", url]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except FileNotFoundError:
        logger.error("yt-dlp binary not found: %s", YTDLP_BIN)
        raise ParseError(502, "parse_failed", "解析服务暂时不可用，请稍后再试")

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=YTDLP_META_TIMEOUT)
    except asyncio.TimeoutError:
        await kill_process(proc)
        raise ParseError(504, "parse_timeout", "解析超时，请稍后再试")

    if proc.returncode != 0:
        err_text = stderr.decode("utf-8", "ignore") or stdout.decode("utf-8", "ignore")
        logger.info("ytdlp metadata failed platform=%s rc=%s err=%s", platform, proc.returncode, err_text[-300:])
        status, code, message = classify_ytdlp_error(err_text)
        raise ParseError(status, code, message)

    try:
        info = json.loads(stdout.decode("utf-8", "ignore"))
    except Exception:
        raise ParseError(502, "parse_failed", "解析服务返回异常，请稍后再试")

    if isinstance(info, dict) and info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
        if not entries:
            raise ParseError(422, "parse_failed", "没有解析到可下载的视频")
        info = entries[0]

    formats = info.get("formats") or []
    has_video = info.get("vcodec") not in (None, "none") or any(
        isinstance(f, dict) and f.get("vcodec") not in (None, "none") for f in formats
    )
    if not has_video:
        raise ParseError(422, "unsupported_content", "暂不支持图文或纯音频内容，目前仅支持视频")

    duration = info.get("duration")
    try:
        duration = float(duration) if duration is not None else 0.0
    except (TypeError, ValueError):
        duration = 0.0
    if duration and duration > MAX_DURATION:
        raise ParseError(422, "too_long", f"视频时长超过 {MAX_DURATION // 60} 分钟，暂不支持下载")

    platform_name = PLATFORM_NAMES.get(platform, "视频")
    author = clean_text(info.get("uploader") or info.get("channel") or info.get("creator") or "", 60)
    title = clean_text(info.get("title") or "", 120)
    if platform == "instagram":
        desc = clean_text(info.get("description") or "", 120)
        if desc and (not title or title.lower().startswith("video by")):
            title = desc
    if not title:
        title = clean_text(info.get("description") or "", 120) or "未命名视频"

    cover = str(info.get("thumbnail") or "")
    if not cover:
        thumbs = info.get("thumbnails") or []
        if isinstance(thumbs, list):
            for t in reversed(thumbs):
                if isinstance(t, dict) and t.get("url"):
                    cover = str(t["url"])
                    break

    work_id = str(info.get("id") or "")
    parts = [platform_name]
    if author:
        parts.append(author)
    parts.append(title or work_id or "视频")
    filename = sanitize_filename("-".join(parts)) + ".mp4"

    return {
        "kind": "ytdlp",
        "platform": platform,
        "platform_name": platform_name,
        "title": title,
        "author": author,
        "work_id": work_id,
        "media_url": "",
        "media_headers": {},
        "cover_url": cover,
        "cover_headers": {},
        "cover_proxy": YTDLP_PROXY,
        "filename": filename,
        "duration": duration,
        "ready": False,
    }


def remove_token_files(token: str) -> None:
    try:
        for p in MEDIA_DIR.glob(f"{token}.*"):
            try:
                p.unlink()
            except OSError:
                pass
    except Exception:
        pass


async def run_ytdlp_job(token: str, item: dict, url: str) -> None:
    global DL_SEMAPHORE
    if DL_SEMAPHORE is None:
        DL_SEMAPHORE = asyncio.Semaphore(YTDLP_CONCURRENCY)
    try:
        async with DL_SEMAPHORE:
            await _download_with_ytdlp(token, item, url)
    except Exception as exc:
        logger.exception("ytdlp job crashed token=%s err=%s", token[:8], type(exc).__name__)
        item["status"] = "error"
        item["error"] = "视频准备失败，请稍后再试"
        remove_token_files(token)


async def _download_with_ytdlp(token: str, item: dict, url: str) -> None:
    item["status"] = "downloading"
    item["progress"] = 0
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    template = str(MEDIA_DIR / f"{token}.%(ext)s")
    args = ytdlp_common_args() + [
        "--newline",
        "--progress",
        "-f",
        YTDLP_FORMAT,
        "--merge-output-format",
        "mp4",
        "--remux-video",
        "mp4",
        "--max-filesize",
        str(MAX_YTDLP_BYTES),
        "--socket-timeout",
        "20",
        "--retries",
        "2",
        "-o",
        template,
        url,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except FileNotFoundError:
        logger.error("yt-dlp binary not found: %s", YTDLP_BIN)
        item["status"] = "error"
        item["error"] = "解析服务暂时不可用，请稍后再试"
        return

    tail: deque[str] = deque(maxlen=15)

    async def consume() -> None:
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "ignore").strip()
            if not line:
                continue
            m = PROGRESS_RE.search(line)
            if m:
                try:
                    pct = int(float(m.group(1)))
                    if pct > item.get("progress", 0):
                        item["progress"] = min(99, pct)
                except ValueError:
                    pass
            if "[Merger]" in line or "[VideoRemuxer]" in line or "[VideoConvertor]" in line:
                item["progress"] = max(item.get("progress", 0), 97)
            tail.append(line)

    try:
        await asyncio.wait_for(consume(), timeout=YTDLP_DL_TIMEOUT)
        await asyncio.wait_for(proc.wait(), timeout=20)
    except asyncio.TimeoutError:
        await kill_process(proc)
        logger.info("ytdlp download timeout token=%s", token[:8])
        item["status"] = "error"
        item["error"] = "视频下载超时，请稍后再试或换一个视频"
        remove_token_files(token)
        return

    if proc.returncode != 0:
        err_text = "\n".join(tail)
        logger.info("ytdlp download failed token=%s rc=%s err=%s", token[:8], proc.returncode, err_text[-300:])
        _, _, message = classify_ytdlp_error(err_text)
        item["status"] = "error"
        item["error"] = message
        remove_token_files(token)
        return

    candidates = [
        p
        for p in MEDIA_DIR.glob(f"{token}.*")
        if p.is_file() and p.suffix.lower() not in (".part", ".ytdl", ".json", ".temp")
    ]
    if not candidates:
        logger.warning("ytdlp produced no file token=%s", token[:8])
        item["status"] = "error"
        item["error"] = "视频准备失败，请稍后再试"
        remove_token_files(token)
        return

    candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
    final = candidates[0]
    target = MEDIA_DIR / f"{token}.mp4"
    try:
        if final != target:
            final.replace(target)
            final = target
        for p in candidates[1:]:
            try:
                p.unlink()
            except OSError:
                pass
        size = final.stat().st_size
    except OSError as exc:
        logger.warning("ytdlp finalize error token=%s err=%s", token[:8], type(exc).__name__)
        item["status"] = "error"
        item["error"] = "视频准备失败，请稍后再试"
        remove_token_files(token)
        return

    item["local_path"] = str(final)
    item["file_size"] = size
    item["progress"] = 100
    item["status"] = "ready"
    item["ready_at"] = time.time()
    logger.info(
        "ytdlp ready platform=%s token=%s size=%d",
        item.get("platform"),
        token[:8],
        size,
    )


async def ytdlp_parse(url: str, platform: str) -> tuple[str, dict]:
    meta = await ytdlp_metadata(url, platform)
    meta.update(
        {
            "status": "queued",
            "progress": 0,
            "error": "",
            "local_path": "",
            "file_size": 0,
        }
    )
    token = TOKENS.put(meta)
    meta["local_path"] = str(MEDIA_DIR / f"{token}.mp4")
    asyncio.create_task(run_ytdlp_job(token, meta, url))
    return token, meta


# ---------------------------------------------------------------------------
# 本地文件输出（支持 Range）
# ---------------------------------------------------------------------------


def serve_local_file(path: str, request: Request, filename: str, download: bool) -> Response:
    try:
        size = os.path.getsize(path)
    except OSError:
        return error_response(404, "expired", "下载链接已过期，请重新解析")

    start = 0
    end = size - 1
    status = 200
    range_header = request.headers.get("range")
    if range_header:
        m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
        if m and (m.group(1) or m.group(2)):
            s, e = m.group(1), m.group(2)
            if s == "":
                length = int(e)
                start = max(0, size - length)
                end = size - 1
            else:
                start = int(s)
                end = int(e) if e else size - 1
            if start > end or start >= size:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            end = min(end, size - 1)
            status = 206

    length = max(0, end - start + 1)
    headers = {
        "Content-Type": "video/mp4",
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Cache-Control": "private, max-age=300",
        "X-Content-Type-Options": "nosniff",
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    disp = "attachment" if download else "inline"
    headers["Content-Disposition"] = (
        f'{disp}; filename="video.mp4"; filename*=UTF-8\'\'{quote(filename)}'
    )

    def iter_file():
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(iter_file(), status_code=status, headers=headers)


# ---------------------------------------------------------------------------
# 清理任务
# ---------------------------------------------------------------------------


def cleanup_media_dir() -> None:
    if not MEDIA_DIR.exists():
        return
    now = time.time()
    for p in MEDIA_DIR.iterdir():
        try:
            if p.is_file() and now - p.stat().st_mtime > TOKEN_TTL:
                p.unlink()
        except OSError:
            pass


def cleanup_worker() -> None:
    while True:
        try:
            cleanup_media_dir()
        except Exception:
            logger.exception("cleanup media failed")
        time.sleep(300)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global DL_SEMAPHORE
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    cleanup_media_dir()
    DL_SEMAPHORE = asyncio.Semaphore(YTDLP_CONCURRENCY)
    threading.Thread(target=cleanup_worker, daemon=True).start()
    yield


app = FastAPI(title="Video Downloader Web", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


@app.get("/")
async def index():
    if STATIC_INDEX.is_file():
        return FileResponse(STATIC_INDEX, media_type="text/html; charset=utf-8")
    return JSONResponse({"ok": True, "service": "video-downloader-web"})


@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "service": "video-downloader-web",
        "version": "2.0.0",
        "platforms": list(PLATFORM_NAMES.keys()),
        "time": int(time.time()),
    }


@app.post("/api/parse")
async def parse(request: Request):
    started = time.time()
    ip = client_ip(request)
    if not LIMITER.allow(ip):
        logger.info("parse rate_limited ip=%s", ip)
        return error_response(429, "rate_limited", "请求太频繁，请稍后再试")

    try:
        body = await request.json()
    except Exception:
        return error_response(400, "bad_request", "请求格式不正确")
    if not isinstance(body, dict):
        return error_response(400, "bad_request", "请求格式不正确")

    raw = str(body.get("url") or "")[:4000]
    url = extract_url(raw)
    if not url:
        return error_response(400, "invalid_url", "没有识别到链接，请粘贴完整的分享链接")
    if len(url) > 2000:
        return error_response(400, "invalid_url", "链接过长，请重新复制分享链接")

    platform = detect_platform(url)
    if not platform:
        return error_response(400, "unsupported_platform", f"暂不支持该链接，目前支持{SUPPORTED_HINT}")

    try:
        if platform in YTDLP_PLATFORMS:
            token, item = await ytdlp_parse(url, platform)
        else:
            cache_key = hashlib.sha256(url.encode("utf-8")).hexdigest()
            item = CACHE.get(cache_key)
            if item is None:
                item = await parse_upstream(url, platform)
                CACHE.put(cache_key, item)
            token = TOKENS.put(dict(item))
    except ParseError as exc:
        logger.info(
            "parse failed platform=%s code=%s ip=%s ms=%d",
            platform, exc.code, ip, int((time.time() - started) * 1000),
        )
        return error_response(exc.status, exc.code, exc.message)

    elapsed = int((time.time() - started) * 1000)
    logger.info(
        "parse ok platform=%s work_id=%s ready=%s ip=%s ms=%d",
        item["platform"], str(item.get("work_id") or "")[:32], item.get("ready"), ip, elapsed,
    )
    data = {
        "token": token,
        "platform": item["platform"],
        "platform_name": item["platform_name"],
        "title": item["title"],
        "author": item["author"],
        "filename": item["filename"],
        "media": f"{API_PREFIX}/media/{token}",
        "download": f"{API_PREFIX}/media/{token}?download=1",
        "cover": f"{API_PREFIX}/cover/{token}" if item.get("cover_url") else "",
        "ready": bool(item.get("ready")),
    }
    if not item.get("ready"):
        data["status"] = f"{API_PREFIX}/status/{token}"
    return {"ok": True, "data": data}


@app.get("/api/status/{token}")
async def status(token: str):
    item = TOKENS.get(token)
    if not item:
        return error_response(404, "expired", "下载链接已过期，请重新解析")
    if item.get("kind") != "ytdlp":
        return {"ok": True, "data": {"status": "ready", "progress": 100, "size": item.get("file_size", 0), "message": ""}}
    return {
        "ok": True,
        "data": {
            "status": item.get("status") or "queued",
            "progress": int(item.get("progress") or 0),
            "size": int(item.get("file_size") or 0),
            "message": item.get("error") or "",
        },
    }


@app.get("/api/media/{token}")
async def media(token: str, request: Request, download: int = 0):
    item = TOKENS.get(token)
    if not item:
        return error_response(404, "expired", "下载链接已过期，请重新解析")

    if item.get("kind") == "ytdlp":
        if item.get("status") != "ready":
            return error_response(409, "not_ready", "视频正在准备中，请稍候")
        local_path = item.get("local_path") or ""
        if not local_path or not os.path.isfile(local_path):
            return error_response(404, "expired", "下载链接已过期，请重新解析")
        return serve_local_file(local_path, request, item["filename"], bool(download))

    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    headers.update(item.get("media_headers") or {})
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0),
        follow_redirects=True,
        trust_env=False,
    )
    try:
        req = client.build_request("GET", item["media_url"], headers=headers)
        upstream = await client.send(req, stream=True)
    except Exception as exc:
        await client.aclose()
        logger.warning("media upstream error: %s", type(exc).__name__)
        return error_response(502, "upstream_error", "视频源暂时无法访问，请重新解析")

    if upstream.status_code not in (200, 206):
        status_code = upstream.status_code
        await upstream.aclose()
        await client.aclose()
        logger.warning("media upstream http %s", status_code)
        return error_response(502, "upstream_error", "视频源暂时无法访问，请重新解析")

    content_length = upstream.headers.get("content-length")
    if not range_header and content_length and content_length.isdigit() and int(content_length) > MAX_VIDEO_BYTES:
        await upstream.aclose()
        await client.aclose()
        return error_response(413, "too_large", "视频文件过大，暂不支持下载")

    resp_headers = {
        "Content-Type": upstream.headers.get("content-type") or "video/mp4",
        "Accept-Ranges": upstream.headers.get("accept-ranges") or "bytes",
        "Cache-Control": "private, max-age=300",
        "X-Content-Type-Options": "nosniff",
    }
    if content_length:
        resp_headers["Content-Length"] = content_length
    if upstream.headers.get("content-range"):
        resp_headers["Content-Range"] = upstream.headers["content-range"]
    disp = "attachment" if download else "inline"
    resp_headers["Content-Disposition"] = (
        f'{disp}; filename="video.mp4"; filename*=UTF-8\'\'{quote(item["filename"])}'
    )

    async def stream_body():
        sent = 0
        try:
            async for chunk in upstream.aiter_bytes(64 * 1024):
                if not chunk:
                    continue
                sent += len(chunk)
                if sent > MAX_VIDEO_BYTES:
                    logger.warning("media size cap reached token=%s", token[:8])
                    break
                yield chunk
        except (asyncio.CancelledError, GeneratorExit):
            pass
        except Exception as exc:
            logger.info("media stream interrupted: %s", type(exc).__name__)
        finally:
            try:
                await upstream.aclose()
            except Exception:
                pass
            try:
                await client.aclose()
            except Exception:
                pass

    return StreamingResponse(stream_body(), status_code=upstream.status_code, headers=resp_headers)


@app.get("/api/cover/{token}")
async def cover(token: str):
    item = TOKENS.get(token)
    if not item or not item.get("cover_url"):
        return Response(status_code=404)
    headers = {"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.8"}
    headers.update(item.get("cover_headers") or {})
    proxy = item.get("cover_proxy") or None
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=8.0),
            follow_redirects=True,
            trust_env=False,
            proxy=proxy,
        ) as client:
            resp = await client.get(item["cover_url"], headers=headers)
        if resp.status_code != 200 or len(resp.content) > MAX_COVER_BYTES:
            return Response(status_code=404)
        return Response(
            content=resp.content,
            media_type=resp.headers.get("content-type") or "image/jpeg",
            headers={"Cache-Control": "private, max-age=1800", "X-Content-Type-Options": "nosniff"},
        )
    except Exception:
        return Response(status_code=404)
