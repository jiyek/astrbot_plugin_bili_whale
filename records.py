"""Bounded public projections of the browsing diary and confirmed send ledger."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from html import unescape
from zoneinfo import ZoneInfo

from .bilibili import format_duration
from .settings import Settings

DIARY_KINDS = ("browse", "rest")
BVID = re.compile(r"BV[0-9A-Za-z]{10}")
CQ_CODE = re.compile(r"\[\s*cq\s*:[^\]]*(?:\]|$)", re.IGNORECASE)
URL = re.compile(
    r"(?:[a-z][a-z0-9+.-]*[:：]//|www\.|(?:[\w.-]+\.)?bilibili\.com/|b23\.tv/)"
    r"[^\s<>「」，。；！？]+",
    re.IGNORECASE,
)
AUTH_HEADER = re.compile(
    r"(?<![a-z0-9_])(?:set-cookie|cookies?|authorization)[ \t]*[:：][^\r\n]*",
    re.IGNORECASE,
)
CREDENTIAL = re.compile(
    r"(?<![a-z0-9_])(?:sessdata|bili_jct|buvid3|dedeuserid(?:__ckmd5)?|cookies?|"
    r"authorization|password|api[ _-]?key|access_key|sessionid|ticket|signature|"
    r"(?:(?:access|refresh|csrf|auth)[ _-]?)?token|client[ _-]?secret|密码|密钥|令牌)"
    r"""['"]?[ \t]*[:=：][ \t]*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^;\s，。；<>"']+)"""
    r"|(?<![a-z0-9_])(?:bearer[ \t]+[^\s，。；,<>]+|sk-[a-z0-9_-]{12,}|"
    r"eyJ[\w-]+\.eyJ[\w-]+\.[\w-]+)"
    r"|-----BEGIN [^\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^\n]*PRIVATE KEY-----|\Z)",
    re.IGNORECASE,
)
TAG = re.compile(r"<[^>]*>")
ESCAPED_NEWLINE = re.compile(r"\\+r\\+n|\\+[rn]")
MARKDOWN_SPECIAL = re.compile(r"([\\\x60*_[\]<>#!~|])")
EVIDENCE_LABELS = {
    "frames_and_audio": "已完成音画分析",
    "frames_no_audio_track": "已抽样分析画面，视频无音轨",
    "subtitles": "已读取字幕，未分析音画",
    "metadata_and_comments": "已查看视频信息和评论",
    "metadata_only": "仅查看视频信息",
}


class PublicBrowseRecords:
    """Render the public portions of the diary and the send ledger."""

    def __init__(self, settings: Settings):
        self.zone = ZoneInfo(settings.timezone)
        credentials = settings.bilibili_credential_values()
        self._secrets = sorted(
            credentials | {unicodedata.normalize("NFKC", value) for value in credentials},
            key=len,
            reverse=True,
        )

    def paragraphs(self, value: object, limit: int | None = None) -> str:
        """Clean diary prose while preserving Chinese punctuation and paragraph breaks.

        Args:
            value: A diary or video metadata field.
            limit: Optional maximum output characters.

        Returns:
            Plain text with normalized line breaks and sensitive material removed.
        """
        if not isinstance(value, str):
            return ""
        value = unescape(value)
        for secret in self._secrets:
            value = value.replace(secret, " ")
        value = ESCAPED_NEWLINE.sub("\n", value)
        value = value.replace("\r\n", "\n").replace("\r", "\n")
        value = "".join(
            char
            if char in "，。！？、；：（）《》“”‘’「」"
            else unicodedata.normalize("NFKC", char)
            for char in value
            if char in "\n\t" or unicodedata.category(char) not in {"Cc", "Cf", "Cs"}
        )
        value = CQ_CODE.sub(" ", value)
        value = AUTH_HEADER.sub(" ", value)
        value = CREDENTIAL.sub(" ", value)
        for secret in self._secrets:
            value = value.replace(secret, " ")
        value = TAG.sub(" ", URL.sub(" ", value))
        value = "\n".join(" ".join(line.split()) for line in value.splitlines())
        return re.sub(r"\n{3,}", "\n\n", value).strip()[:limit].rstrip()

    def text(self, value: object, limit: int) -> str:
        """Return a bounded single-line projection for summaries and metadata."""
        return " ".join(self.paragraphs(value).split())[:limit]

    def time(self, value: object) -> datetime | None:
        """Parse legacy ISO diary dates and Unix send times in the browsing timezone."""
        try:
            if isinstance(value, str):
                stamp = datetime.fromisoformat(value)
                if stamp.tzinfo is None:
                    return stamp.replace(tzinfo=self.zone)
                return stamp.astimezone(self.zone)
            if type(value) in (int, float):
                return datetime.fromtimestamp(value, self.zone)
        except (ValueError, OverflowError, OSError):
            pass
        return None

    def render_diary(self, entry: dict, *, private: bool = False, markdown: bool = False) -> str:
        """Render a diary entry in the selected visibility and display format.

        Args:
            entry: A machine-readable diary entry.
            private: Select the private diary body.
            markdown: Render an archive entry with links and a quoted reading list.

        Returns:
            A complete diary section, or an empty string for a non-diary entry.
        """
        kind = entry.get("kind")
        if kind not in DIARY_KINDS:
            return ""
        if private:
            body = entry.get("private") or entry.get("private_diary") or entry.get("self_diary")
        else:
            body = entry.get("public")
        body = self.paragraphs(body)
        at = self.time(entry.get("at"))
        stamp = at.strftime("%Y-%m-%d %H:%M") if at else "时间未记录"
        label = "刷视频" if kind == "browse" else "休息日"
        sections = [f"{'## ' if markdown else ''}{stamp} · {label}"]

        readings = entry.get("readings")
        lines = []
        if isinstance(readings, list):
            for reading in readings[:3]:
                bvid = reading.get("bvid") if isinstance(reading, dict) else None
                if not isinstance(bvid, str) or not BVID.fullmatch(bvid):
                    continue
                title = self.text(reading.get("title"), 150) or "标题未记录"
                author = self.text(reading.get("author"), 80)
                level = reading.get("evidence_level")
                status = (
                    EVIDENCE_LABELS.get(level, "分析状态未记录")
                    if isinstance(level, str)
                    else "分析状态未记录"
                )
                coverage = reading.get("coverage")
                if not isinstance(coverage, dict):
                    coverage = {}
                parts = coverage.get("part_count")
                first_part = type(parts) is int and parts > 1
                if level in ("frames_and_audio", "frames_no_audio_track"):
                    if first_part or coverage.get("full_timeline") is False:
                        status = "已分析首个分 P" if first_part else "已分析部分时间轴"
                    if coverage.get("audio_complete") is False or reading.get("analysis_truncated"):
                        status = f"{status}，部分材料不完整" if first_part else "音画分析材料不完整"
                if reading.get("media_analysis_failed") is True:
                    status = f"音画分析未完成，{status}"
                duration = format_duration(reading.get("duration_seconds"))
                duration_label = "约 "
                if not duration:
                    duration = format_duration(coverage.get("duration_seconds"))
                    if first_part:
                        duration_label = "首 P 约 "
                url = f"https://www.bilibili.com/video/{bvid}"
                if markdown:
                    title = MARKDOWN_SPECIAL.sub(r"\\\1", title)
                    author = MARKDOWN_SPECIAL.sub(r"\\\1", author)
                detail = " · ".join(
                    filter(None, (author, duration_label + duration if duration else ""))
                )
                title = f"《{title}》" + (f" — {detail}" if detail else "")
                if markdown:
                    lines.append(f"> - {title} · [{bvid}]({url})（{status}）")
                else:
                    lines.append(f"- {title}（{status}）\n  {url}")
        if lines:
            heading = "> **观看清单**" if markdown else "观看清单"
            sections.append("\n".join([heading, *lines]))
        if body:
            sections.append(MARKDOWN_SPECIAL.sub(r"\\\1", body) if markdown else body)
        if not (lines or body):
            return ""
        if markdown:
            sections.append("---")
        return "\n\n".join(sections)

    def diary(self, entry: dict) -> dict:
        """Project a diary entry onto its summary and basic reading metadata."""
        at = self.time(entry.get("at"))
        readings = []
        raw_readings = entry.get("readings")
        if isinstance(raw_readings, list):
            for item in raw_readings[:3]:
                bvid = item.get("bvid") if isinstance(item, dict) else None
                if isinstance(bvid, str) and BVID.fullmatch(bvid):
                    readings.append(
                        {
                            "bvid": bvid,
                            "title": self.text(item.get("title"), 120),
                            "author": self.text(item.get("author"), 60),
                        }
                    )
        return {
            "at": at.isoformat(sep=" ", timespec="seconds") if at else "",
            "summary": self.text(entry.get("public"), 260),
            "readings": readings,
        }

    def sent_shares(
        self,
        shares: list[dict],
        entries: list[dict],
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[dict]:
        """Resolve the latest confirmed sends and match titles from preceding readings.

        Args:
            shares: Send ledger entries.
            entries: Public diary entries in append order.
            since: Earliest send time to include, if set.
            until: Latest send time to include, if set.

        Returns:
            Up to three confirmed sends, newest first.
        """
        confirmed = []
        for item in shares:
            if not isinstance(item, dict) or item.get("status") != "sent":
                continue
            bvid = item.get("bvid")
            at = self.time(item.get("at"))
            if not (
                isinstance(bvid, str)
                and BVID.fullmatch(bvid)
                and at is not None
                and (since is None or since <= at)
                and (until is None or at <= until)
            ):
                continue
            confirmed.append((at, bvid))
        confirmed.sort(reverse=True)

        records = []
        for at, bvid in confirmed[:3]:
            title = ""
            for entry in reversed(entries):
                if entry.get("kind") != "browse":
                    continue
                readings = entry.get("readings")
                read_at = self.time(entry.get("at"))
                if not isinstance(readings, list) or read_at is None or read_at > at:
                    continue
                title = next(
                    (
                        self.text(item.get("title"), 120)
                        for item in readings[:3]
                        if isinstance(item, dict) and item.get("bvid") == bvid
                    ),
                    "",
                )
                if title:
                    break
            records.append(
                {"at": at.isoformat(sep=" ", timespec="seconds"), "bvid": bvid, "title": title}
            )
        return records
