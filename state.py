"""Persistent daily plans, diaries and conservative delivery reservations."""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import tempfile
import threading
import uuid
from datetime import datetime
from pathlib import Path

from .records import DIARY_KINDS, PublicBrowseRecords
from .settings import Settings

logger = logging.getLogger("astrbot")
RUN_ONLY_KINDS = ("auth", "empty", "error", "media_failed", "risk")


class StateError(RuntimeError):
    """Stored data cannot be safely read or written."""


class StateStore:
    """Own the state, machine-readable diary, monthly views and run log.

    Operations are synchronous and atomic within one plugin process. Callers
    must serialize whole browse/send operations; file writes do not make the
    external QQ delivery transaction atomic. Pending deliveries count toward
    quota and deduplication until explicitly marked unsuccessful.
    """

    SHARE_RETENTION_DAYS = 100
    DIARY_LIMIT = 1000
    DIARY_ENTRY_LIMIT = 32768

    def __init__(self, path: Path | str, *, settings: Settings | None = None):
        self.path = Path(path)
        self.diary_path = self.path.parent / "diary.jsonl"
        self.diary_dir = self.path.parent / "diary"
        self.run_errors_path = self.path.parent / "run_errors.jsonl"
        self._lock = threading.RLock()
        self._records = PublicBrowseRecords(settings if settings is not None else Settings())
        self._markdown_dirty = False
        self.data = {
            "version": 1,
            "learned_likes": [],
            "likes": [],
            "dislikes": [],
            "target_umo": "",
            "plans": {},
            "next_wakeup_at": None,
            "interest_updates": {},
            "last_targeted_update_at": 0,
            "last_browse_at": 0,
            "pause_until": 0,
            "shares": [],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                stored = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(stored, dict):
                    raise ValueError("State root must be an object")
                self.data.update(stored)
                self._validate()
            except (ValueError, TypeError, OSError) as exc:
                raise StateError("Cannot load state safely; original file was preserved") from exc
        if self.diary_path.is_file():
            try:
                self.rebuild_diary()
            except Exception as exc:
                logger.warning(
                    "Bilibili diary archive initialization failed: %s", type(exc).__name__
                )

    def _validate(self):
        if self.data.get("version") != 1:
            raise ValueError("Unsupported state version")
        for key in ("learned_likes", "likes", "dislikes"):
            value = self.data.get(key)
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise ValueError(f"Invalid state field: {key}")
        if "interest_config" in self.data:
            snapshot = self.data["interest_config"]
            values = snapshot.get("values") if isinstance(snapshot, dict) else None
            if (
                not isinstance(values, dict)
                or any(
                    not isinstance(values.get(key), list)
                    or any(not isinstance(item, str) for item in values[key])
                    for key in ("initial_likes", "likes", "learned_likes", "dislikes")
                )
                or type(snapshot.get("pending")) is not bool
                or (snapshot.get("mtime") is not None and type(snapshot["mtime"]) is not int)
            ):
                raise ValueError("Invalid interest config snapshot")
        if not isinstance(self.data.get("target_umo"), str) or not isinstance(
            self.data.get("plans"), dict
        ):
            raise ValueError("Invalid target or plans")
        for key in ("last_browse_at", "pause_until"):
            value = self.data.get(key)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"Invalid state field: {key}")
        wake = self.data["next_wakeup_at"]
        if wake is not None and (type(wake) not in (int, float) or not math.isfinite(wake)):
            raise ValueError("Invalid next wake time")
        for key in ("interest_updates", "owner_interest_updates"):
            updates = self.data.get(key, {})
            if not isinstance(updates, dict) or any(
                not isinstance(topic, str)
                or type(at) not in (int, float)
                or not math.isfinite(at)
                for topic, at in updates.items()
            ):
                raise ValueError("Invalid interest update times")
        last_targeted = self.data["last_targeted_update_at"]
        if type(last_targeted) not in (int, float) or not math.isfinite(last_targeted):
            raise ValueError("Invalid last targeted interest time")
        for plan in self.data["plans"].values():
            if not isinstance(plan, dict):
                raise ValueError("Invalid daily plan")
            for key in ("auto_browses", "manual_browses"):
                if key in plan and (type(plan[key]) is not int or plan[key] < 0):
                    raise ValueError("Invalid daily browse count")
        shares = self.data.get("shares")
        if not isinstance(shares, list):
            raise ValueError("Invalid share reservations")
        ids = set()
        for share in shares:
            if not isinstance(share, dict):
                raise ValueError("Invalid share reservation")
            if not isinstance(share.get("id"), str) or not share["id"] or share["id"] in ids:
                raise ValueError("Invalid share reservation ID")
            ids.add(share["id"])
            if not isinstance(share.get("bvid"), str) or not share["bvid"]:
                raise ValueError("Invalid share video ID")
            at = share.get("at")
            if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
                raise ValueError("Invalid share timestamp")
            if share.get("status") not in {"pending", "sent"}:
                raise ValueError("Invalid share status")

    def _atomic_write(self, path: Path, text: str):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary = Path(handle.name)
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except OSError as exc:
            raise StateError("Atomic state write failed") from exc
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def save(self):
        """Atomically save all fields, preserving caller-owned extension fields."""
        with self._lock:
            try:
                self._validate()
                payload = json.dumps(self.data, ensure_ascii=False, allow_nan=False, indent=2)
            except (ValueError, TypeError) as exc:
                raise StateError("Refusing to save invalid state") from exc
            self._atomic_write(self.path, payload + "\n")

    def update(self, **fields):
        """Save related state fields together and restore them if the write fails."""
        with self._lock:
            previous = self.data.copy()
            self.data.update(fields)
            try:
                self.save()
            except Exception:
                self.data.clear()
                self.data.update(previous)
                raise

    def daily_share_count(self, now: datetime) -> int:
        """Count sent and pending deliveries for the local date."""
        with self._lock:
            return sum(
                datetime.fromtimestamp(item["at"], now.tzinfo).date() == now.date()
                for item in self.data["shares"]
            )

    def can_share(
        self,
        bvid: str,
        now: datetime,
        daily_limit: int = 3,
        dedup_days: int = 7,
        cooldown_minutes: int = 60,
    ) -> bool:
        """Check daily quota, video deduplication and global share cooldown."""
        if not isinstance(bvid, str) or not bvid:
            raise ValueError("bvid must be non-empty")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        if type(daily_limit) is not int or daily_limit < 0:
            raise ValueError("daily_limit must be a non-negative integer")
        if type(dedup_days) is not int or not 1 <= dedup_days <= 90:
            raise ValueError("dedup_days must be an integer from 1 to 90")
        if (
            isinstance(cooldown_minutes, bool)
            or not isinstance(cooldown_minutes, (int, float))
            or not 0 <= cooldown_minutes <= 1440
        ):
            raise ValueError("cooldown_minutes must be between 0 and 1440")
        with self._lock:
            self._validate()
            shares = self.data["shares"]
            current = now.timestamp()
            if self.daily_share_count(now) >= daily_limit:
                return False
            for item in shares:
                elapsed = current - item["at"]
                if elapsed < cooldown_minutes * 60:
                    return False
                if item["bvid"] == bvid and elapsed < dedup_days * 86400:
                    return False
            return True

    def reserve_share(self, bvid: str, now: datetime) -> str:
        """Persist a pending delivery before sending; return its reservation ID.

        Args:
            bvid: Video chosen after ``can_share`` succeeds.
            now: Timezone-aware delivery time.

        Returns:
            A reservation ID accepted by ``finish_share``.
        """
        if not isinstance(bvid, str) or not bvid:
            raise ValueError("bvid must be non-empty")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        with self._lock:
            original = self.data["shares"]
            cutoff = now.timestamp() - self.SHARE_RETENTION_DAYS * 86400
            reservation = uuid.uuid4().hex
            self.data["shares"] = [item for item in original if item["at"] >= cutoff]
            self.data["shares"].append(
                {
                    "id": reservation,
                    "bvid": bvid,
                    "at": now.timestamp(),
                    "status": "pending",
                }
            )
            try:
                self.save()
            except Exception:
                self.data["shares"] = original
                raise
            return reservation

    def finish_share(self, reservation_id: str, success: bool):
        """Commit a confirmed send or release an explicitly rejected send.

        Args:
            reservation_id: ID returned by ``reserve_share``.
            success: Exactly True or False; uncertainty must remain pending.
        """
        if type(success) is not bool:
            raise ValueError("Delivery success must be explicitly True or False")
        with self._lock:
            original = copy.deepcopy(self.data["shares"])
            entry = next(
                (item for item in self.data["shares"] if item["id"] == reservation_id),
                None,
            )
            if entry is None:
                raise KeyError("Unknown share reservation")
            if entry["status"] == "sent" and not success:
                raise ValueError("A confirmed delivery cannot be released")
            if success:
                entry["status"] = "sent"
            else:
                self.data["shares"] = [
                    item for item in self.data["shares"] if item["id"] != reservation_id
                ]
            try:
                self.save()
            except Exception:
                self.data["shares"] = original
                raise

    def append_diary(self, entry: dict):
        """Commit a diary entry, then refresh both views of its local month."""
        if not isinstance(entry, dict):
            raise ValueError("Diary entry must be an object")
        if entry.get("kind") in RUN_ONLY_KINDS:
            at = self._records.time(entry.get("at")) or datetime.now(self._records.zone)
            self.append_run_error(at, entry["kind"])
            return
        encoded = json.dumps(entry, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode("utf-8")) > self.DIARY_ENTRY_LIMIT:
            raise ValueError("Diary entry exceeds 32 KiB")
        with self._lock:
            entries = self.recent_diary(self.DIARY_LIMIT - 1, private=True)
            entries.append(entry)
            payload = "".join(
                json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n" for item in entries
            )
            self._atomic_write(self.diary_path, payload)
            if entry.get("kind") in DIARY_KINDS:
                at = self._records.time(entry.get("at"))
                if at is None:
                    return
                try:
                    month = None if self._markdown_dirty else at.strftime("%Y-%m")
                    self._write_diary_views(entries, month=month)
                except Exception as exc:
                    self._markdown_dirty = True
                    logger.warning("Bilibili diary archive update failed: %s", type(exc).__name__)
                else:
                    self._markdown_dirty = False

    def append_run_error(self, at: datetime, kind: str, *, error: Exception | None = None):
        """Commit a bounded diagnostic record with no provider messages or diary text."""
        if kind not in RUN_ONLY_KINDS:
            raise ValueError("Unknown browse diagnostic kind")
        entry = {"at": at.isoformat(), "kind": kind}
        if error is not None:
            entry["error_type"] = type(error).__name__
        with self._lock:
            try:
                entries = self._read_jsonl(self.run_errors_path)
                entries.append(entry)
                self._atomic_write(
                    self.run_errors_path,
                    "".join(
                        json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n"
                        for item in entries[-self.DIARY_LIMIT :]
                    ),
                )
            except (OSError, StateError, ValueError) as exc:
                logger.warning("Bilibili run log update failed: %s", type(exc).__name__)

    def _read_jsonl(self, path: Path) -> list[dict]:
        """Read a bounded JSONL snapshot without changing the source file."""
        if not path.exists():
            return []
        try:
            with path.open(encoding="utf-8-sig") as handle:
                if (
                    os.fstat(handle.fileno()).st_size
                    > (self.DIARY_ENTRY_LIMIT + 1) * self.DIARY_LIMIT
                ):
                    raise ValueError("JSONL file exceeds size limit")
                entries = []
                for line in handle:
                    if not line.strip():
                        continue
                    entry = json.loads(line)
                    if not isinstance(entry, dict):
                        raise ValueError("JSONL entry must be an object")
                    entries.append(entry)
            return entries
        except (ValueError, OSError) as exc:
            raise StateError("Cannot read JSONL safely; original file was preserved") from exc

    def _write_diary_views(self, entries: list[dict], *, month: str | None = None) -> int:
        """Replace generated files for each source month, optionally selecting one month."""
        by_month = {}
        for entry in entries:
            if entry.get("kind") not in DIARY_KINDS:
                continue
            at = self._records.time(entry.get("at"))
            if at is not None:
                key = at.strftime("%Y-%m")
                if month is None or key == month:
                    by_month.setdefault(key, []).append(entry)

        for key, monthly_entries in sorted(by_month.items()):
            views = {}
            for visibility in ("public", "private"):
                sections = [
                    self._records.render_diary(
                        entry, private=visibility == "private", markdown=True
                    )
                    for entry in monthly_entries
                ]
                sections = list(filter(None, sections))
                views[visibility] = "\n\n".join(sections) + "\n" if sections else ""
            for visibility, content in views.items():
                folder = self.diary_dir / visibility
                path = folder / f"{key}.md"
                if not content and not path.is_file():
                    continue
                folder.mkdir(
                    parents=True, exist_ok=True, mode=0o700 if visibility == "private" else 0o755
                )
                if not path.is_file() or path.read_bytes() != content.encode("utf-8"):
                    self._atomic_write(path, content)
        return len(by_month)

    def rebuild_diary(self) -> int:
        """Regenerate monthly Markdown from the existing machine-readable diary.

        Returns:
            The number of source months containing real diary entries.
        """
        with self._lock:
            self._markdown_dirty = True
            months = self._write_diary_views(self._read_jsonl(self.diary_path))
            self._markdown_dirty = False
            return months

    def recent_diary(self, limit: int = 10, private: bool = False) -> list[dict]:
        """Read recent entries chronologically, omitting private diary text by default."""
        if type(limit) is not int or not 0 <= limit <= self.DIARY_LIMIT:
            raise ValueError("Diary limit must be between 0 and 1000")
        if limit == 0:
            return []
        with self._lock:
            entries = self._read_jsonl(self.diary_path)[-limit:]
            if not private:
                for entry in entries:
                    for key in ("private", "private_diary", "self_diary"):
                        entry.pop(key, None)
            return entries

    def recent_diaries(self, limit: int = 3) -> list[dict]:
        """Return both diaries for the companion's bounded internal memory."""
        return self.recent_diary(limit, private=True)
