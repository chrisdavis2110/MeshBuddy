"""
Command History Tracking Module

Tracks command usage history and relevant events to prevent spam.
Commands can be used again if:
- A new node was added
- A new reservation was made
- A reservation was released
- It's a different day
"""

import json
import os
from datetime import datetime, timezone
from typing import Dict, Optional, Set
from bot.core import logger
from helpers.json_store import file_lock, write_json


class CommandHistoryTracker:
    """Tracks command usage history and relevant events per category"""

    def __init__(self, history_file: str = "command_history.json"):
        self.history_file = history_file
        self.history: Dict[str, Dict] = {}
        self._load_history()

    def _load_history(self):
        """Load command history from file"""
        if os.path.exists(self.history_file):
            try:
                with open(self.history_file, 'r') as f:
                    self.history = json.load(f)
            except Exception as e:
                logger.error(f"Error loading command history: {e}")
                self.history = {}
        else:
            self.history = {}

    def _save_history(self):
        """Save command history to file"""
        try:
            with file_lock(self.history_file):
                write_json(self.history_file, self.history)
        except Exception as e:
            logger.error(f"Error saving command history: {e}")

    def _get_category_key(self, category_id: int) -> str:
        """Get storage key for a category"""
        return str(category_id)

    def _get_today_date(self) -> str:
        """Get today's date as YYYY-MM-DD string"""
        return datetime.now(timezone.utc).date().isoformat()

    _EVENT_NAMES = ("new_node_added", "reservation_made", "reservation_released")

    # Events that make each command's output change; it may run again once
    # one of them happens after its last run.
    _COMMAND_EVENTS = {
        "list": _EVENT_NAMES,
        "offline": _EVENT_NAMES,
        "rlist": ("reservation_made", "reservation_released"),
        "dupes": ("new_node_added",),
    }

    _BLOCKED_REASONS = {
        "list": "No changes detected since last use. Scroll up to look at the list. Use `/list` again when a new node is added, a reservation is made/released, or tomorrow.",
        "rlist": "No changes detected since last use. Scroll up to look at the list. Use `/rlist` again when a reservation is made/released, or tomorrow.",
        "dupes": "No changes detected since last use. Scroll up to look at the list. Use `/dupes` again when a new node is added or tomorrow.",
        "offline": "No changes detected since last use. Scroll up to look at the list. Use `/offline` again when a new node is added or tomorrow.",
    }

    def _get_category_data(self, category_id: int) -> Dict:
        """Get or create category data structure.

        events maps each event name to the UTC ISO time it last happened (or None).
        Older files stored booleans; a pending True becomes "now" so it still
        unlocks commands once, and False becomes None.
        """
        category_key = self._get_category_key(category_id)
        data = self.history.setdefault(category_key, {})
        data.setdefault("last_commands", {})
        events = data.setdefault("events", {})
        for name in self._EVENT_NAMES:
            value = events.get(name)
            if value is True:
                events[name] = datetime.now(timezone.utc).isoformat()
            elif not isinstance(value, str):
                events[name] = None
        data.pop("last_date", None)  # no longer used
        return data

    @staticmethod
    def _parse(ts) -> Optional[datetime]:
        try:
            dt = datetime.fromisoformat(ts)
        except (ValueError, TypeError):
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    def can_execute_command(self, command_name: str, category_id: int) -> tuple[bool, Optional[str]]:
        """
        Check if a command can be executed based on history and events.

        Allowed if the command hasn't run today (UTC), or a relevant event
        happened after its last run. Each command tracks its own last run, so
        one command running doesn't use up another's events.

        Returns:
            (can_execute: bool, reason: Optional[str])
        """
        relevant = self._COMMAND_EVENTS.get(command_name)
        if relevant is None:
            return True, None  # Unknown command - allow it

        category_data = self._get_category_data(category_id)
        last_run = self._parse(category_data["last_commands"].get(command_name))
        if last_run is None:
            return True, None  # never run, or unreadable time - allow it

        if last_run.date() != datetime.now(timezone.utc).date():
            return True, None  # first use today

        for name in relevant:
            happened = self._parse(category_data["events"].get(name))
            if happened is not None and happened > last_run:
                return True, None

        return False, self._BLOCKED_REASONS[command_name]

    def record_command(self, command_name: str, category_id: int):
        """Record that a command was executed"""
        category_data = self._get_category_data(category_id)
        category_data["last_commands"][command_name] = datetime.now(timezone.utc).isoformat()
        self._save_history()

    def _mark_event(self, category_id: int, name: str):
        category_data = self._get_category_data(category_id)
        category_data["events"][name] = datetime.now(timezone.utc).isoformat()
        self._save_history()

    def mark_new_node_added(self, category_id: int):
        """Mark that a new node was added"""
        self._mark_event(category_id, "new_node_added")

    def mark_reservation_made(self, category_id: int):
        """Mark that a reservation was made"""
        self._mark_event(category_id, "reservation_made")

    def mark_reservation_released(self, category_id: int):
        """Mark that a reservation was released"""
        self._mark_event(category_id, "reservation_released")


# Global instance
command_history = CommandHistoryTracker()
