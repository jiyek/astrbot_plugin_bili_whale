"""Validated settings shared by the plugin and its independent engine."""

import os
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import date
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from .schedule import window_intervals

INTEREST_LIMITS = {"initial_likes": 30, "likes": 30, "learned_likes": 20, "dislikes": 60}
DEFAULT_COOKIE_ENV = "BILIBILI_BROWSING_COOKIE"
LEGACY_COOKIE_ENV = "BILI_WHALE_COOKIE"
UNSAFE_INTEREST = re.compile(
    r"https?://|\[CQ:|\b(?:cookie|authorization|sessdata|bili_jct|buvid3|dedeuserid)\s*[:=]",
    re.IGNORECASE,
)


@dataclass
class Settings:
    enabled: bool = False
    owner_qq: str = ""
    provider_id: str = ""
    persona_id: str = ""
    cookie: str = field(default="", repr=False)
    sessdata: str = field(default="", repr=False)
    bili_jct: str = field(default="", repr=False)
    buvid3: str = field(default="", repr=False)
    cookie_env: str = DEFAULT_COOKIE_ENV
    require_login: bool = True
    media_enabled: bool = True
    require_media_analysis: bool = True
    vision_provider_id: str = ""
    stt_provider_id: str = ""
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    frame_interval_seconds: int = 20
    max_frames: int = 60
    vision_batch_size: int = 6
    audio_chunk_seconds: int = 90
    max_video_minutes: int = 20
    max_media_mb: int = 300
    media_timeout_seconds: int = 180
    timezone: str = "Asia/Shanghai"
    windows: list[str] = field(default_factory=lambda: ["12:00-13:00", "20:00-23:00"])
    wakeups_per_day: int = 2
    skip_probability: float = 0.3
    feed_mode: str = "popular"
    initial_likes: list[str] = field(default_factory=list)
    likes: list[str] = field(default_factory=list)
    learned_likes: list[str] = field(default_factory=list)
    dislikes: list[str] = field(default_factory=list)
    candidate_limit: int = 8
    deep_read_limit: int = 2
    daily_share_limit: int = 3
    min_score: int = 7
    share_cooldown_minutes: int = 60
    dedup_days: int = 7
    browse_cooldown_minutes: int = 10
    risk_pause_minutes: int = 60
    request_interval: float = 2.0

    @classmethod
    def from_mapping(cls, config: Mapping):
        """Build settings, rejecting invalid schedules and unbounded budgets."""
        result = cls(**{f.name: config[f.name] for f in fields(cls) if f.name in config})
        for key, low, high in [
            ("wakeups_per_day", 1, 6),
            ("candidate_limit", 2, 20),
            ("deep_read_limit", 1, 3),
            ("daily_share_limit", 0, 10),
            ("min_score", 0, 10),
            ("share_cooldown_minutes", 1, 1440),
            ("dedup_days", 1, 90),
            ("browse_cooldown_minutes", 1, 1440),
            ("risk_pause_minutes", 30, 1440),
            ("frame_interval_seconds", 5, 120),
            ("max_frames", 2, 240),
            ("vision_batch_size", 1, 12),
            ("audio_chunk_seconds", 10, 120),
            ("max_video_minutes", 1, 120),
            ("max_media_mb", 20, 2048),
            ("media_timeout_seconds", 10, 1800),
        ]:
            value = getattr(result, key)
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f"{key} 必须是 {low}～{high} 的整数")
        for key, low, high in [("skip_probability", 0, 1), ("request_interval", 1, 30)]:
            value = getattr(result, key)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not low <= value <= high
            ):
                raise ValueError(f"{key} 必须介于 {low}～{high}")
        for key in ["enabled", "require_login", "media_enabled", "require_media_analysis"]:
            if not isinstance(getattr(result, key), bool):
                raise ValueError(f"{key} 必须是布尔值")
        for key in [
            "owner_qq",
            "provider_id",
            "persona_id",
            "cookie_env",
            "timezone",
            "cookie",
            "sessdata",
            "bili_jct",
            "buvid3",
            "vision_provider_id",
            "stt_provider_id",
            "ffmpeg_path",
            "ffprobe_path",
        ]:
            if not isinstance(getattr(result, key), str):
                raise ValueError(f"{key} 必须是字符串")
        if not result.ffmpeg_path.strip() or not result.ffprobe_path.strip():
            raise ValueError("ffmpeg_path 和 ffprobe_path 不能为空")
        result.bilibili_cookie()
        if result.owner_qq and not result.owner_qq.isdigit():
            raise ValueError("owner_qq 必须填写 QQ 号")
        if result.feed_mode not in {"popular", "recommend", "dynamic"}:
            raise ValueError("feed_mode 只能是 popular、recommend 或 dynamic")
        if (
            not isinstance(result.windows, list)
            or len(result.windows) > 30
            or any(not isinstance(x, str) or not x.strip() or len(x) > 80 for x in result.windows)
        ):
            raise ValueError("windows 必须是最多 30 项的非空短文本列表")
        for key in INTEREST_LIMITS:
            values = getattr(result, key)
            if not isinstance(values, list):
                raise ValueError(f"{key} 必须是短文本列表")
            setattr(result, key, result.interest_list(key, values))
        window_intervals(date(2026, 1, 1), result.windows, ZoneInfo(result.timezone))
        return result

    def interest_list(self, key: str, values: object) -> list[str]:
        """Normalize topics from the WebUI, chat, model, or legacy state.

        Args:
            key: Preference field that determines the count limit.
            values: Candidate list of topic strings.

        Returns:
            Bounded plain-text topics in first-occurrence order.
        """
        if not isinstance(values, list) or not values:
            return []
        secrets = self.bilibili_credential_values()
        topics = {}
        for item in values:
            if not isinstance(item, str) or len(item) > 1024:
                continue
            text = unicodedata.normalize("NFKC", item)
            text = "".join(
                c for c in text if unicodedata.category(c) not in {"Cc", "Cf", "Cs"} or c.isspace()
            )
            text = " ".join(text.split())
            if not text or len(text) > 80 or UNSAFE_INTEREST.search(text):
                continue
            if any(text == secret or (len(secret) >= 8 and secret in text) for secret in secrets):
                continue
            topics.setdefault(text.casefold(), text)
            if len(topics) == INTEREST_LIMITS[key]:
                break
        return list(topics.values())

    def bilibili_credential_values(self) -> set[str]:
        """Return configured credential values for local redaction."""
        secrets = {
            value
            for entry in (self.bilibili_cookie() + ";" + self.cookie).split(";")
            if (value := entry.strip().partition("=")[2])
        }
        secrets.update(filter(None, (self.sessdata, self.bili_jct, self.buvid3)))
        return secrets | {unquote(value) for value in secrets}

    def bilibili_cookie(self) -> str:
        """Merge saved credentials without decoding or exposing their contents."""
        raw = self.cookie.strip()
        if not raw and not any((self.sessdata, self.bili_jct, self.buvid3)):
            raw = os.environ.get(self.cookie_env, "").strip()
            if not raw and self.cookie_env == DEFAULT_COOKIE_ENV:
                raw = os.environ.get(LEGACY_COOKIE_ENV, "").strip()
        if len(raw) > 32768 or any(ord(c) < 32 or ord(c) > 126 for c in raw):
            raise ValueError("Cookie 格式无效，请填写单行 HTTP Cookie")
        values = {}
        for item in raw.split(";"):
            if not item.strip():
                continue
            name, separator, value = item.strip().partition("=")
            if not separator or not re.fullmatch(r"[A-Za-z0-9_\-]+", name):
                raise ValueError("Cookie 格式无效，请填写 name=value 格式")
            values[name] = value
        for name, value in [
            ("SESSDATA", self.sessdata),
            ("bili_jct", self.bili_jct),
            ("buvid3", self.buvid3),
        ]:
            if value:
                if len(value) > 8192 or any(ord(c) < 33 or ord(c) > 126 or c == ";" for c in value):
                    raise ValueError("B 站凭据字段格式无效，请仅填写对应值")
                values[name] = value
        # Bilibili separates SESSDATA fields with "%2C", while browser DevTools
        # displays the decoded form with literal commas. Most endpoints accept the
        # decoded form, but the player endpoint answers HTTP 412 for it, so always
        # put the separators back into their encoded form.
        return "; ".join(f"{name}={value.replace(',', '%2C')}" for name, value in values.items())
