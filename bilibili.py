"""Bounded, read-only Bilibili client.

WBI protocol and subtitle endpoint selection reference dsh-bili-whale (MIT),
Copyright (c) 2026 ALTERSSSS. See NOTICE.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urljoin, urlsplit, urlunsplit

import httpx

_API = "https://api.bilibili.com"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_BV = re.compile(r"BV[0-9A-Za-z]{10}\Z")
_RISK_CODES = {-412, -352, -799, -509, -10403}
_MIXIN = (
    46,
    47,
    18,
    2,
    53,
    8,
    23,
    32,
    15,
    50,
    10,
    31,
    58,
    3,
    45,
    35,
    27,
    43,
    5,
    49,
    33,
    9,
    42,
    19,
    29,
    28,
    14,
    39,
    12,
    38,
    41,
    13,
    37,
    48,
    7,
    16,
    24,
    55,
    40,
    61,
    26,
    17,
    0,
    1,
    60,
    51,
    30,
    4,
    22,
    25,
    54,
    21,
    56,
    59,
    6,
    63,
    57,
    62,
    11,
    36,
    20,
    34,
    44,
    52,
)


class BiliError(RuntimeError):
    """An API error safe to show without disclosing response bodies or cookies."""


class RiskControlError(BiliError):
    """A rate limit or captcha signal; callers must stop the current outing."""


class AuthenticationError(BiliError):
    """The configured login session has expired or was rejected."""


def _media_url(value: Any) -> str:
    """Validate a media URL before fetching; never forward API credentials."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 8192
        or any(ord(c) < 32 for c in value)
    ):
        raise BiliError("视频资源地址无效")
    if value.startswith("//"):
        value = "https:" + value
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise BiliError("视频资源地址无效") from None
    host = parsed.hostname or ""
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or port not in (None, 443)
        or not any(
            host == domain or host.endswith("." + domain)
            for domain in ("bilivideo.com", "bilivideo.cn", "hdslb.com")
        )
    ):
        raise BiliError("视频资源不在允许的 B 站 HTTPS CDN 范围内")
    # Some API responses use HTTP URLs. Only make an HTTPS request to that CDN.
    return urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, ""))


def _text(value: Any, limit: int = 2000) -> str:
    return html.unescape(re.sub(r"<[^>]*>", "", str(value or ""))).strip()[:limit]


def _duration(value: Any) -> int:
    try:
        parts = str(value or 0).split(":")
        if len(parts) > 3:
            return 0
        total = 0
        for part in parts:
            total = total * 60 + int(float(part))
        return max(0, total)
    except (TypeError, ValueError, OverflowError):
        return 0


def format_duration(seconds: object) -> str:
    """Format positive video lengths for readers, omitting unknown lengths.

    Args:
        seconds: A numeric duration in seconds.

    Returns:
        A Chinese duration such as `4分10秒`, or an empty string.
    """
    if type(seconds) not in (int, float):
        return ""
    try:
        total = int(seconds)
    except (ValueError, OverflowError):
        return ""
    if total < 1:
        return ""
    hours, remainder = divmod(total, 3600)
    minutes, seconds_left = divmod(remainder, 60)
    if not hours and not seconds_left:
        return f"{minutes}分钟"
    return (
        (f"{hours}小时" if hours else "")
        + (f"{minutes}分" if minutes else "")
        + (f"{seconds_left}秒" if seconds_left else "")
    )


@dataclass(slots=True)
class Video:
    bvid: str
    title: str
    author: str
    description: str = ""
    duration: int = 0
    aid: int = 0
    cid: int = 0
    part_count: int = 1
    part_title: str = ""
    part_duration: int = 0

    @property
    def url(self) -> str:
        return f"https://www.bilibili.com/video/{self.bvid}"

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "url": self.url}


def _video(item: dict[str, Any]) -> Video | None:
    bvid = str(item.get("bvid", ""))
    title = _text(item.get("title"), 250)
    if not _BV.fullmatch(bvid) or not title:
        return None
    owner = item.get("owner") or {}
    if not isinstance(owner, dict):
        owner = {}
    pages = item.get("pages") or []
    pages = [page for page in pages if isinstance(page, dict)] if isinstance(pages, list) else []
    first_page = pages[0] if pages else {}
    return Video(
        bvid=bvid,
        title=title,
        author=_text(owner.get("name") or item.get("author"), 100),
        description=_text(item.get("desc") or item.get("description")),
        duration=_duration(item.get("duration") or item.get("duration_text")),
        aid=_duration(item.get("aid") or item.get("id")),
        cid=_duration(first_page.get("cid") or item.get("cid")),
        part_count=max(1, len(pages), _duration(item.get("videos"))),
        part_title=_text(first_page.get("part"), 250),
        part_duration=_duration(first_page.get("duration")),
    )


class BilibiliClient:
    """Read metadata, feeds, subtitles and comments without Bilibili writes.

    Args:
        cookie: Optional Bilibili Cookie header. It is sent only to the API host.
        request_interval: Minimum seconds between requests (at least 0.3 in use).
        client: Optional injected HTTP client for tests; owned by the caller.
    """

    def __init__(
        self,
        cookie: str = "",
        request_interval: float = 2.0,
        client: httpx.AsyncClient | None = None,
    ):
        if "\n" in cookie or "\r" in cookie:
            raise ValueError("Bilibili cookie must be a single line")
        self._cookie = cookie.strip()
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=20.0, follow_redirects=False)
        self._interval = max(0.3 if self._owns_client else 0.0, request_interval)
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._blocked_until = 0.0
        self._wbi_key = ""
        self._wbi_expiry = 0.0
        self._details: dict[str, tuple[float, Video]] = {}
        self._refresh_index = 0

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _json(self, url: str, *, api: bool = True) -> dict[str, Any]:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            raise BiliError("B 站资源地址格式错误") from None
        host = parsed.hostname or ""
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or port not in (None, 443)
        ):
            raise BiliError("拒绝不安全的 B 站资源地址")
        if api:
            if host != "api.bilibili.com":
                raise BiliError("拒绝非 B 站 API 地址")
        elif not any(host.endswith("." + domain) for domain in ("hdslb.com", "bilivideo.com")):
            raise BiliError("字幕地址不在允许的 B 站 CDN 域名内")
        headers = {"User-Agent": _UA, "Referer": "https://www.bilibili.com/"}
        if api and self._cookie:
            headers["Cookie"] = self._cookie
        # Construct a raw Request: injected client cookies/auth must never leak to
        # subtitle hosts. Redirects are deliberately not followed.
        request = httpx.Request("GET", url, headers=headers)
        async with self._lock:
            if time.monotonic() < self._blocked_until:
                raise RiskControlError("B 站风控冷却中，请 30 分钟后再试")
            delay = self._interval - (time.monotonic() - self._last_request)
            if delay > 0:
                await asyncio.sleep(delay)
            self._last_request = time.monotonic()
            try:
                response = await self._client.send(
                    request, stream=True, follow_redirects=False, auth=None
                )
                try:
                    if response.status_code in (412, 429) or (api and response.status_code == 403):
                        self._blocked_until = time.monotonic() + 1800
                        raise RiskControlError(f"B 站风控 HTTP {response.status_code}，已暂停请求")
                    if response.status_code != 200:
                        raise BiliError(f"B 站请求失败（HTTP {response.status_code}）")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > 3 * 1024 * 1024:
                            raise BiliError("B 站响应超过大小上限")
                    # HTML captcha responses sometimes arrive with HTTP 200.
                    if api and body.lstrip().startswith(b"<"):
                        self._blocked_until = time.monotonic() + 1800
                        raise RiskControlError("B 站返回了非 API 页面，可能需要验证，已暂停请求")
                    payload = json.loads(body)
                finally:
                    await response.aclose()
            except httpx.HTTPError:
                raise BiliError("B 站网络请求失败或超时") from None
            except (ValueError, UnicodeError):
                raise BiliError("B 站返回了无效 JSON") from None
        if not isinstance(payload, dict):
            raise BiliError("B 站返回的数据格式异常")
        if api:
            code = payload.get("code")
            if isinstance(code, int) and code in _RISK_CODES:
                self._blocked_until = time.monotonic() + 1800
                raise RiskControlError(f"B 站风控（code={code}），已暂停请求")
            # An anonymous nav response has code=-101 but still supplies WBI keys.
            anonymous_nav = parsed.path == "/x/web-interface/nav" and code == -101
            if code != 0 and not anonymous_nav:
                if code in (-101, -111):
                    raise AuthenticationError("B 站登录状态失效，请更新插件中的 Cookie")
                # Never include arbitrary upstream text that might contain secrets.
                safe_code = code if isinstance(code, int) else "unknown"
                raise BiliError(f"B 站接口失败（code={safe_code}）")
        return payload

    async def _get(
        self, path: str, params: dict[str, Any] | None = None, *, signed: bool = False
    ) -> dict[str, Any]:
        values = dict(params or {})
        if signed:
            if not self._wbi_key or time.monotonic() >= self._wbi_expiry:
                nav = await self._json(_API + "/x/web-interface/nav")
                images = (nav.get("data") or {}).get("wbi_img") or {}
                raw = "".join(
                    urlsplit(str(images.get(key, ""))).path.rsplit("/", 1)[-1].split(".")[0]
                    for key in ("img_url", "sub_url")
                )
                if len(raw) != 64:
                    raise BiliError("B 站 WBI 签名密钥不可用")
                self._wbi_key = "".join(raw[i] for i in _MIXIN)[:32]
                self._wbi_expiry = time.monotonic() + 600
            values["wts"] = int(time.time())
            values.pop("w_rid", None)
            values = {k: re.sub(r"[!'()*]", "", str(v)) for k, v in values.items()}
            query = urlencode(sorted(values.items()), quote_via=quote)
            digest = hashlib.md5((query + self._wbi_key).encode()).hexdigest()
            query += "&w_rid=" + digest
        else:
            query = urlencode(values, quote_via=quote)
        payload = await self._json(_API + path + ("?" + query if query else ""))
        data = payload.get("data")
        if not isinstance(data, dict):
            raise BiliError("B 站接口缺少数据")
        return data

    async def login_status(self) -> dict[str, Any]:
        """Check the active session without returning credentials or raw API data."""
        payload = await self._json(_API + "/x/web-interface/nav")
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            raise BiliError("B 站登录状态响应无效")
        logged_in = payload.get("code") == 0 and data.get("isLogin") is True
        if self._cookie and not logged_in:
            raise AuthenticationError("B 站登录状态失效，请更新插件中的 Cookie")
        return {
            "logged_in": logged_in,
            "mid": _duration(data.get("mid")) if logged_in else 0,
            "name": _text(data.get("uname"), 100) if logged_in else "",
        }

    async def media_sources(self, bvid: str) -> dict[str, Any]:
        """Select a complete first-part stream, preferring small AVC DASH video.

        Multi-part submissions are explicitly identified. Multi-segment FLV and
        preview-only media are rejected instead of being presented as complete.
        """
        video = await self.detail(bvid)
        if not video.cid:
            raise BiliError("视频缺少分 P 标识，无法读取媒体")
        params = {"bvid": bvid, "cid": video.cid, "qn": 32, "fnval": 4048, "fourk": 0}
        data = await self._get("/x/player/wbi/playurl", params, signed=True)
        if data.get("is_preview") or data.get("isPreview"):
            raise BiliError("当前账号只能获得试看内容，无法分析完整视频")
        duration = video.part_duration or video.duration
        media_duration = _duration(data.get("timelength")) / 1000
        if media_duration and duration and media_duration < duration - max(5, duration * 0.01):
            raise BiliError("播放地址时长不足，不能当作完整分 P 分析")
        result = {
            "duration": media_duration or duration,
            "video_url": "",
            "audio_url": "",
            "cid": video.cid,
            "part_count": video.part_count,
            "part_title": video.part_title or video.title,
            "has_audio": False,
            "muxed": False,
        }
        dash = data.get("dash") or {}
        if isinstance(dash, dict):
            videos = [item for item in (dash.get("video") or []) if isinstance(item, dict)]
            audios = [item for item in (dash.get("audio") or []) if isinstance(item, dict)]
            if not audios:
                for extra in (dash.get("dolby"), dash.get("flac")):
                    if not isinstance(extra, dict):
                        continue
                    audio = extra.get("audio")
                    if isinstance(audio, dict):
                        audios.append(audio)
                    elif isinstance(audio, list):
                        audios.extend(item for item in audio if isinstance(item, dict))
            videos.sort(
                key=lambda item: (
                    not (item.get("codecid") == 7 or str(item.get("codecs", "")).startswith("avc")),
                    _duration(item.get("bandwidth")),
                    _duration(item.get("height")),
                )
            )
            audios.sort(key=lambda item: _duration(item.get("bandwidth")))
            for items, key in ((videos, "video_url"), (audios, "audio_url")):
                for item in items:
                    urls = [item.get("baseUrl"), item.get("base_url")]
                    backups = item.get("backupUrl") or item.get("backup_url") or []
                    if isinstance(backups, list):
                        urls.extend(backups[:3])
                    for url in urls:
                        if not url:
                            continue
                        try:
                            result[key] = _media_url(url)
                            break
                        except BiliError:
                            continue
                    if result[key]:
                        break
            if result["video_url"]:
                if audios and not result["audio_url"]:
                    raise BiliError("音轨存在，但没有可用的安全下载地址，不能按无音轨处理")
                result["has_audio"] = bool(result["audio_url"])
                return result
        durl = data.get("durl") or []
        if not durl:
            # A separate progressive request is only a format fallback, never a
            # retry of a rejected/rate-limited API call.
            data = await self._get("/x/player/wbi/playurl", {**params, "fnval": 1}, signed=True)
            if data.get("is_preview") or data.get("isPreview"):
                raise BiliError("当前账号只能获得试看内容，无法分析完整视频")
            durl = data.get("durl") or []
        if not isinstance(durl, list) or len(durl) != 1 or not isinstance(durl[0], dict):
            raise BiliError("未取得完整视频流；多段 FLV 暂不支持")
        length = _duration(durl[0].get("length")) / 1000
        if length and duration and length < duration - max(5, duration * 0.01):
            raise BiliError("播放地址时长不足，不能当作完整分 P 分析")
        result.update(
            video_url=_media_url(durl[0].get("url")), audio_url="", muxed=True, has_audio=True
        )
        return result

    async def download_media(self, url: str, path: Path | str, max_bytes: int) -> None:
        """Download bounded media into a local file with no Cookie/auth forwarding.

        Both total elapsed time (180 seconds) and streamed bytes are limited.
        Redirects are followed only within the same explicit CDN allowlist.
        Incomplete files are removed on failure, cancellation or timeout.
        """
        current = _media_url(url)
        if type(max_bytes) is not int or not 1 <= max_bytes <= 2 * 1024**3:
            raise ValueError("max_bytes must be between 1 and 2 GiB")
        destination = Path(path)
        temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.part")

        async def download():
            nonlocal current
            async with self._lock:
                for redirect in range(4):
                    if time.monotonic() < self._blocked_until:
                        raise RiskControlError("B 站风控冷却中，请 30 分钟后再试")
                    delay = self._interval - (time.monotonic() - self._last_request)
                    if delay > 0:
                        await asyncio.sleep(delay)
                    self._last_request = time.monotonic()
                    request = httpx.Request(
                        "GET",
                        current,
                        headers={
                            "User-Agent": _UA,
                            "Referer": "https://www.bilibili.com/",
                            "Accept-Encoding": "identity",
                        },
                    )
                    response = await self._client.send(
                        request, stream=True, follow_redirects=False, auth=None
                    )
                    try:
                        if response.status_code in (412, 429):
                            self._blocked_until = time.monotonic() + 1800
                            raise RiskControlError("B 站媒体请求触发限流，已暂停")
                        if response.status_code in (301, 302, 303, 307, 308):
                            location = response.headers.get("location", "")
                            if not location or redirect == 3:
                                raise BiliError("视频资源重定向过多或无效")
                            current = _media_url(urljoin(current, location))
                            continue
                        if response.status_code != 200:
                            raise BiliError(f"视频下载失败（HTTP {response.status_code}）")
                        content_type = response.headers.get("content-type", "").lower()
                        if "text/" in content_type or "json" in content_type:
                            raise BiliError("视频下载返回了非媒体内容")
                        raw_length = response.headers.get("content-length")
                        expected = None
                        if raw_length is not None:
                            try:
                                expected = int(raw_length)
                            except ValueError:
                                raise BiliError("视频下载长度无效") from None
                            if expected < 0 or expected > max_bytes:
                                raise BiliError("视频资源超过下载大小上限")
                        total = 0
                        with temporary.open("xb") as handle:
                            async for chunk in response.aiter_bytes(chunk_size=65536):
                                total += len(chunk)
                                if total > max_bytes:
                                    raise BiliError("视频资源超过下载大小上限")
                                handle.write(chunk)
                        if not total or (expected is not None and total != expected):
                            raise BiliError("视频下载未完整完成")
                        os.replace(temporary, destination)
                        return
                    finally:
                        await response.aclose()

        try:
            await asyncio.wait_for(download(), timeout=180)
        except (httpx.HTTPError, asyncio.TimeoutError):
            raise BiliError("视频下载网络失败或超时") from None
        except OSError:
            raise BiliError("视频下载文件写入失败") from None
        finally:
            temporary.unlink(missing_ok=True)

    async def feed(self, mode: str = "recommend", limit: int = 12) -> list[Video]:
        """Read one bounded page; dynamic mode requires the configured cookie."""
        limit = max(1, min(30, int(limit)))
        if mode == "popular":
            data = await self._get("/x/web-interface/popular", {"pn": 1, "ps": limit})
            items = data.get("list") or []
        elif mode == "recommend":
            self._refresh_index += 1
            data = await self._get(
                "/x/web-interface/wbi/index/top/feed/rcmd",
                {
                    "ps": limit,
                    "fresh_type": 3,
                    "fresh_idx": self._refresh_index,
                    "fresh_idx_1h": self._refresh_index,
                    "feed_version": "V8",
                },
                signed=True,
            )
            items = [
                item
                for item in (data.get("item") or [])
                if isinstance(item, dict) and item.get("goto", "av") == "av"
            ]
        elif mode == "dynamic":
            if not self._cookie:
                raise BiliError("关注动态需要在本地配置 B 站 Cookie")
            data = await self._get("/x/polymer/web-dynamic/v1/feed/all", {"type": "video"})
            items = []
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                modules = item.get("modules") or {}
                archive = ((modules.get("module_dynamic") or {}).get("major") or {}).get("archive")
                if isinstance(archive, dict):
                    items.append(
                        {
                            **archive,
                            "author": (modules.get("module_author") or {}).get("name", ""),
                        }
                    )
        else:
            raise ValueError("feed mode must be recommend, popular or dynamic")
        result: dict[str, Video] = {}
        for item in items:
            video = _video(item) if isinstance(item, dict) else None
            if video:
                result.setdefault(video.bvid, video)
        return list(result.values())[:limit]

    async def search(self, keyword: str, limit: int = 12) -> list[Video]:
        keyword = keyword.strip()[:80]
        if not keyword:
            return []
        limit = max(1, min(30, int(limit)))
        data = await self._get(
            "/x/web-interface/wbi/search/type",
            {
                "search_type": "video",
                "keyword": keyword,
                "page": 1,
                "page_size": limit,
                "order": "totalrank",
            },
            signed=True,
        )
        result: dict[str, Video] = {}
        for item in data.get("result") or []:
            video = _video(item) if isinstance(item, dict) else None
            if video:
                result.setdefault(video.bvid, video)
        return list(result.values())[:limit]

    async def detail(self, bvid: str) -> Video:
        if not _BV.fullmatch(bvid):
            raise BiliError("视频 BV 号格式不正确")
        cached = self._details.get(bvid)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
        data = await self._get("/x/web-interface/wbi/view", {"bvid": bvid}, signed=True)
        video = _video(data)
        if video is None or video.bvid != bvid:
            raise BiliError("B 站视频详情无效")
        self._details[bvid] = (time.monotonic() + 3600, video)
        if len(self._details) > 128:
            self._details.pop(next(iter(self._details)))
        return video

    async def enrich(self, video: Video) -> dict[str, Any]:
        """Read available evidence; never claim metadata is watched video content."""
        video = await self.detail(video.bvid)
        result = {
            **video.to_dict(),
            "subtitles": "",
            "comments": [],
            "evidence_level": "metadata_only",
            "notes": [],
        }
        if video.cid:
            try:
                player = await self._get(
                    "/x/player/wbi/v2",
                    {"bvid": video.bvid, "cid": video.cid},
                    signed=True,
                )
                tracks = (player.get("subtitle") or {}).get("subtitles") or []
                tracks = [t for t in tracks if isinstance(t, dict)]
                preferred = sorted(
                    tracks,
                    key=lambda t: str(t.get("lan", "")) not in ("zh-CN", "ai-zh"),
                )
                if preferred:
                    url = str(preferred[0].get("subtitle_url", ""))
                    if url.startswith("//"):
                        url = "https:" + url
                    subtitles = await self._json(url, api=False)
                    lines = subtitles.get("body") or []
                    result["subtitles"] = "\n".join(
                        _text(line.get("content"), 500)
                        for line in lines[:500]
                        if isinstance(line, dict)
                    )[:6000]
                if not result["subtitles"]:
                    result["notes"].append("无可用字幕；未观看画面或音频，不能据此概括完整内容。")
            except (RiskControlError, AuthenticationError):
                raise
            except BiliError as exc:
                result["notes"].append("字幕不可用：" + str(exc))
        else:
            result["notes"].append("无字幕 CID；仅有视频元信息。")
        if video.aid:
            try:
                replies = await self._get(
                    "/x/v2/reply",
                    {"type": 1, "oid": video.aid, "sort": 2, "ps": 5, "pn": 1},
                )
                result["comments"] = [
                    _text((reply.get("content") or {}).get("message"), 300)
                    for reply in (replies.get("replies") or [])[:5]
                    if isinstance(reply, dict)
                ]
                result["comments"] = [comment for comment in result["comments"] if comment]
            except (RiskControlError, AuthenticationError):
                raise
            except BiliError as exc:
                result["notes"].append("评论不可用：" + str(exc))
        if result["subtitles"]:
            result["evidence_level"] = "subtitles"
            result["notes"].append("字幕仅作文字证据（最多 6000 字，可能截断）；未观看画面或音频。")
        elif result["comments"]:
            result["evidence_level"] = "metadata_and_comments"
            result["notes"].append("评论是观众观点，不等于视频事实。")
        return result
