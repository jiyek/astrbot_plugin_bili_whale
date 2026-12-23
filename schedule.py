"""Availability snapshots and calendar arithmetic for autonomous browsing."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

SCHEDULE_HORIZON = timedelta(days=2)

SCHEDULE_DIAGNOSTICS = {
    "plugin_not_found": "未找到陪伴插件",
    "plugin_disabled": "陪伴插件已停用",
    "availability_api_missing": "当前陪伴插件版本缺少作息接口",
    "companion_unconfigured": "陪伴宿主尚未配置",
    "companion_disabled": "陪伴宿主已关闭",
    "companion_starting": "陪伴宿主正在启动或重载",
    "session_binding_mismatch": "QQ 私聊绑定与陪伴宿主的账号或会话不匹配",
    "persona_mapping_missing": "缺少对应的陪伴人格映射",
    "role_context_missing": "陪伴宿主尚无该 QQ 私聊的人格上下文",
    "schedule_timeout": "读取陪伴日程超时",
    "schedule_read_failed": "读取陪伴日程失败",
    "schedule_access_denied": "当前会话无权读取陪伴日程",
    "sleep_settings_unavailable": "无法读取陪伴睡眠设置",
    "calendar_partial": "陪伴日程包含无法读取的条目",
    "invalid_snapshot": "陪伴作息返回的数据无效",
}


@dataclass(frozen=True)
class Availability:
    state: str
    free_windows: tuple[tuple[float, float], ...] = ()
    next_transition_at: float | None = None
    source: str = "private_companion"
    reason: str | None = None

    @classmethod
    def from_companion(cls, value):
        """Validate the plugin boundary before trusting any available window."""
        states = {"free", "sleep", "busy", "dnd", "unknown", "unavailable"}
        if (
            not isinstance(value, dict)
            or type(value.get("state")) is not str
            or value["state"] not in states
        ):
            return cls("unknown", reason="invalid_snapshot")
        state = value["state"]
        reason = value.get("reason")
        if not isinstance(reason, str) or reason not in SCHEDULE_DIAGNOSTICS:
            reason = None
        if state == "unavailable":
            return cls(state, reason=reason or "companion_unconfigured")
        if state == "unknown":
            return cls(state, reason=reason or "schedule_read_failed")
        windows = value.get("free_windows", ())
        transition = value.get("next_transition_at")
        if not isinstance(windows, (list, tuple)) or len(windows) > 128:
            return cls("unknown", reason="invalid_snapshot")
        if transition is not None and not _timestamp(transition):
            return cls("unknown", reason="invalid_snapshot")
        for window in windows:
            if (
                not isinstance(window, (list, tuple))
                or len(window) != 2
                or not all(_timestamp(part) for part in window)
                or window[0] >= window[1]
            ):
                return cls("unknown", reason="invalid_snapshot")
        return cls(
            state,
            tuple(sorted((start, end) for start, end in windows)),
            transition,
            reason=reason,
        )


def _timestamp(value):
    return type(value) in (int, float) and 0 < value < 253402300800


def window_intervals(day: date, windows: list[str], zone: ZoneInfo) -> list[tuple[float, float]]:
    """Convert configured fallback windows to absolute, merged time intervals.

    Args:
        day: Local date on which the windows start.
        windows: Local HH:MM-HH:MM intervals, allowing an overnight end.
        zone: Time zone for local dates and times.

    Returns:
        Sorted half-open intervals in epoch seconds.

    Raises:
        ValueError: A window is invalid or contains no elapsed time.
    """
    if not isinstance(windows, list) or not 1 <= len(windows) <= 30:
        raise ValueError("Activity windows must contain between 1 and 30 intervals")
    intervals = []
    for window in windows:
        match = (
            re.fullmatch(r"(\d{2}):(\d{2})-(\d{2}):(\d{2})", window)
            if isinstance(window, str)
            else None
        )
        if match is None:
            raise ValueError("Activity windows must use HH:MM-HH:MM")
        sh, sm, eh, em = map(int, match.groups())
        if not (0 <= sh < 24 and 0 <= sm < 60 and 0 <= eh <= 24 and 0 <= em < 60):
            raise ValueError("Activity window contains an invalid time")
        if eh == 24 and em != 0:
            raise ValueError("24:00 is only valid as a window end")
        start_minutes, end_minutes = sh * 60 + sm, eh * 60 + em
        if start_minutes == end_minutes:
            raise ValueError("Activity window start and end must differ")
        start = datetime.combine(day, time(sh, sm), zone)
        end_day = day + timedelta(days=1) if end_minutes < start_minutes or eh == 24 else day
        end = datetime.combine(end_day, time(eh % 24, em), zone)
        if end.timestamp() <= start.timestamp():
            raise ValueError("Activity window has no elapsed time in this timezone")
        intervals.append((start.timestamp(), end.timestamp()))
    return _merge_intervals(intervals)


def _merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def local_availability(
    now: datetime, windows: list[str], zone: ZoneInfo, *, reason: str | None = None,
) -> Availability:
    """Project fallback windows, including intervals carried over from yesterday."""
    at = now.timestamp()
    intervals = _merge_intervals(
        interval
        for offset in range(-1, SCHEDULE_HORIZON.days + 1)
        for interval in window_intervals(now.date() + timedelta(days=offset), windows, zone)
        if interval[1] > at
    )
    current = next(((start, end) for start, end in intervals if start <= at < end), None)
    transition = current[1] if current else (intervals[0][0] if intervals else None)
    return Availability(
        "free" if current else "outside", tuple(intervals), transition, source="local", reason=reason
    )


def next_eligible_window(availability: Availability, at: float, earliest: float):
    """Return the first eligible wake and its window end."""
    for start, end in availability.free_windows:
        if start <= at and availability.state != "free":
            continue
        wake = max(start, earliest, at)
        if wake < end:
            return wake, end
    return None
