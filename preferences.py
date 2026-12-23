"""Keep AstrBot's editable browsing preferences and durable state in sync."""

from __future__ import annotations

import logging
from collections.abc import Mapping, MutableMapping
from pathlib import Path

from .settings import INTEREST_LIMITS, Settings
from .state import StateStore

logger = logging.getLogger("astrbot")
STATE_FIELDS = ("likes", "learned_likes", "dislikes")
LIKE_FIELDS = ("initial_likes", "likes", "learned_likes")


def active_topics(groups: dict[str, list[str]]) -> list[str]:
    """Return all unblocked topics in preference order.

    Args:
        groups: Initial, manual, learned and disliked topics.

    Returns:
        Unblocked topics before deduplication or recency ranking.
    """
    blocked = [topic.casefold() for topic in groups["dislikes"]]
    return [
        topic
        for key in LIKE_FIELDS
        for topic in groups[key]
        if not any(word in topic.casefold() for word in blocked)
    ]


class Preferences:
    def __init__(self, settings: Settings, store: StateStore, config: Mapping | None = None):
        self.settings = settings
        self.store = store
        self.config = config
        self._warned = False

    def groups(self) -> dict[str, list[str]]:
        """Read the preference groups used for browsing and inspection."""
        groups = {
            "initial_likes": self.settings.initial_likes,
            **{key: self.store.data.get(key, []) for key in STATE_FIELDS},
        }
        if self.config is None:
            for key in STATE_FIELDS:
                groups[key] = self.settings.interest_list(
                    key, getattr(self.settings, key) + groups[key]
                )
        return groups

    def owner_updates(self, groups: dict[str, list[str]] | None = None) -> dict[str, float]:
        """Return timestamps eligible for the owner-directed scheduling shortcut."""
        data = self.store.data
        if "owner_interest_updates" in data:
            return data["owner_interest_updates"]
        # Old state did not distinguish learning from edits. Retain known owner topics.
        values = groups if groups is not None else self.groups()
        owner_topics = set(values["initial_likes"] + values["likes"])
        return {
            topic: stamp for topic, stamp in data["interest_updates"].items()
            if topic in owner_topics
        }

    def _read_config(self) -> dict[str, list[str]]:
        return {
            key: self.settings.interest_list(key, self.config.get(key, []))
            for key in INTEREST_LIMITS
        }

    def _config_mtime(self) -> int | None:
        # If WebUI saved even the same list after a failed write, accept that edit.
        path = getattr(self.config, "config_path", None)
        try:
            return Path(path).stat().st_mtime_ns if path else None
        except OSError:
            return None

    def load(self, at: float) -> bool:
        """Apply config on load, with a one-time migration from legacy state.

        Args:
            at: Time of this config application as a Unix timestamp.

        Returns:
            Whether preferences changed and scheduling should be refreshed.
        """
        configured = self._read_config()
        previous = {
            key: self.settings.interest_list(key, values)
            for key, values in self.groups().items()
        }
        snapshot = self.store.data.get("interest_config", {})
        values = configured.copy()
        if "values" not in snapshot:
            for key in ("likes", "learned_likes"):
                values[key] = configured[key] or previous[key]
            values["dislikes"] = self.settings.interest_list(
                "dislikes", configured["dislikes"] + previous["dislikes"]
            )
        else:
            previous["initial_likes"] = snapshot["values"]["initial_likes"]
            if (
                snapshot.get("pending")
                and snapshot["values"] == configured
                and snapshot.get("mtime") == self._config_mtime()
            ):
                values.update({key: previous[key] for key in STATE_FIELDS})
        self._apply(values, previous, at)
        return values != previous

    def _refresh_config(self, at: float) -> bool:
        if self.config is None:
            return False
        snapshot = self.store.data.get("interest_config", {})
        if "values" not in snapshot:
            self.load(at)
            return False
        if (
            self._read_config() != snapshot["values"]
            or (snapshot.get("pending") and snapshot.get("mtime") != self._config_mtime())
        ):
            self.load(at)
            return True
        return False

    def set_preference(self, topic: str, *, like: bool, at: float) -> None:
        """Apply an explicit preference and remove its conflicting manual entry.

        Args:
            topic: An already validated chat topic.
            like: Whether to add a manual interest.
            at: Time of the command as a Unix timestamp.
        """
        self._refresh_config(at)
        previous = self.groups()
        key, opposite = ("likes", "dislikes") if like else ("dislikes", "likes")
        folded = topic.casefold()
        kept = [value for value in previous[key] if value.casefold() != folded]
        values = {
            **previous,
            key: kept[-(INTEREST_LIMITS[key] - 1) :] + [topic],
            opposite: [value for value in previous[opposite] if value.casefold() != folded],
        }
        self._apply(values, previous, at, touched=topic if like else "")

    def learn(self, suggestions: object, at: float) -> bool:
        """Record model suggestions up to the learned-interest limit.

        Args:
            suggestions: Untrusted topic list returned by the model.
            at: Time of this learning step as a Unix timestamp.

        Returns:
            Whether a preference update already saved the state.
        """
        # The dashboard mutates this config before awaiting reload. Discard
        # suggestions from a browse started with the previous preferences.
        if self._refresh_config(at):
            return False
        if not isinstance(suggestions, list):
            return False
        previous = self.groups()
        known = {topic.casefold() for key in LIKE_FIELDS for topic in previous[key]}
        added = [
            topic
            for topic in self.settings.interest_list("learned_likes", suggestions[:3])
            if topic.casefold() not in known
            and not any(word.casefold() in topic.casefold() for word in previous["dislikes"])
        ]
        if not added:
            return False
        values = {
            **previous,
            "learned_likes": (previous["learned_likes"] + added)[-INTEREST_LIMITS["learned_likes"] :],
        }
        return self._apply(values, previous, at, owner_edit=False)

    def _apply(
        self,
        values: dict[str, list[str]],
        previous: dict[str, list[str]],
        at: float,
        *,
        touched: str = "",
        owner_edit: bool = True,
    ) -> bool:
        active = set(active_topics(values))
        fresh = active - set(active_topics(previous))
        for key in LIKE_FIELDS:
            fresh.update(active.intersection(set(values[key]) - set(previous[key])))
        if touched in active:
            fresh.add(touched)
        updates = {
            topic: stamp
            for topic, stamp in self.store.data["interest_updates"].items()
            if topic in active
        }
        updates.update(dict.fromkeys(fresh, at))
        fields = {key: values[key] for key in STATE_FIELDS}
        fields["interest_updates"] = updates
        owner_updates = {
            topic: stamp for topic, stamp in self.owner_updates(previous).items()
            if topic in active
        }
        if owner_edit:
            owner_updates.update(dict.fromkeys(fresh, at))
        fields["owner_interest_updates"] = owner_updates
        if self.config is not None:
            # A committed config remains authoritative if the state save fails.
            saved = self._publish(values)
            pending = saved != values
            fields["interest_config"] = {
                "values": {key: topics.copy() for key, topics in saved.items()},
                "pending": pending,
                "mtime": self._config_mtime() if pending else None,
            }
        changed = any(self.store.data.get(key) != value for key, value in fields.items())
        if changed:
            self.store.update(**fields)
        self.settings.initial_likes = values["initial_likes"]
        return changed

    def _publish(self, values: dict[str, list[str]]) -> dict[str, list[str]]:
        changes = {
            key: topics.copy()
            for key, topics in values.items()
            if topics != self.config.get(key, [])
        }
        if not changes:
            return values
        save = getattr(self.config, "save_config", None)
        reason = "configuration is read-only"
        if callable(save) and isinstance(self.config, MutableMapping):
            original = {key: self.config[key] for key in changes if key in self.config}
            try:
                self.config.update(changes)
                save()
            except Exception as exc:
                for key in changes:
                    if key in original:
                        self.config[key] = original[key]
                    else:
                        self.config.pop(key, None)
                reason = type(exc).__name__
            else:
                self._warned = False
                return values
        if not self._warned:
            logger.warning("Bilibili preference config write skipped (%s)", reason)
            self._warned = True
        return self._read_config()
