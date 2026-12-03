#!/usr/bin/python
"""
Node watcher that monitors nodes.json and automatically:
1. Moves reserved nodes to offReserved.json when a repeater with the same hex prefix is detected
2. Removes nodes from removedNodes.json if they've advertised since being removed
3. Adds repeaters to removedNodes.json if they haven't been seen in over 14 days
"""

import os
import logging
import time
from datetime import datetime
from typing import Set, Dict, Optional

from helpers.config_utils import load_config
from helpers.device_utils import iso_to_epoch, node_heard_ts, reservation_matches_node, utc_now_iso
from helpers.json_store import JsonStoreError, read_json, update_json

# Initialize logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

# Configuration
CHECK_INTERVAL = 60  # Check every 60 seconds
RECENT_DAYS = 1  # Consider "recently advertised" if last_seen within 1 day
REMOVAL_THRESHOLD_DAYS = 14  # Add nodes to removedNodes if not seen in 14+ days


class NodeWatcher:
    """Watches nodes.json for changes and manages reserved/removed nodes"""

    def __init__(self, nodes_file: str, reserved_nodes_file: str, removed_nodes_file: str, category_id: Optional[int] = None, owners_file: Optional[str] = None, category_name: Optional[str] = None, prefix_length: int = 4):
        self.nodes_file = nodes_file
        self.reserved_nodes_file = reserved_nodes_file
        self.removed_nodes_file = removed_nodes_file
        self.owners_file = owners_file or "repeaterOwners.json"
        self.off_reserved_nodes_file = "offReserved.json"
        self.prefix_length = prefix_length  # hex chars for key prefix (2, 4, or 6 from hash_size 1, 2, 3)
        self.known_node_keys: Set[str] = set()
        self.known_nodes_map: Dict[str, Dict] = {}  # Store full node data for missing node tracking
        self.last_file_mtime = 0
        self.processed_lines = 0

    def load_nodes(self) -> Optional[Dict]:
        """Load nodes.json (read-only). Returns None if missing or unreadable."""
        try:
            data = read_json(self.nodes_file, default=None)
        except JsonStoreError as e:
            logger.error(str(e))
            return None
        if data is None:
            logger.warning(f"{self.nodes_file} not found or empty")
        return data

    def _update(self, path: str):
        """Locked read-modify-write of one of the managed files (see helpers.json_store.update_json)."""
        return update_json(path)

    def is_node_recently_seen(self, node: Dict, days: int = RECENT_DAYS) -> bool:
        """Check if a node has been seen recently (within the last N days)"""
        try:
            last_seen_str = node.get('last_seen', '')
            if not last_seen_str:
                return False

            last_seen = datetime.fromisoformat(last_seen_str.replace('Z', '+00:00'))
            now = datetime.now(last_seen.tzinfo)
            days_ago = (now - last_seen).days

            return days_ago < days
        except (ValueError, TypeError) as e:
            logger.debug(f"Error parsing last_seen timestamp '{last_seen_str}': {e}")
            return False

    def _add_owner_to_repeater_owners(self, node: Dict, reserved_node: Dict) -> bool:
        """Record the reserver as owner in repeaterOwners before the reservation is retired.

        Returns True if the owner entry exists afterwards (added now or already there),
        False if it could not be written (the caller should then keep the reservation).
        """
        username = reserved_node.get('username', 'Unknown')
        display_name = reserved_node.get('display_name', username)  # Fallback to username if display_name not present
        user_id = reserved_node.get('user_id', None)
        public_key = node.get('public_key', '')

        if not public_key:
            return False

        try:
            with self._update(self.owners_file) as owners_data:
                for owner in owners_data['data']:
                    if owner.get('public_key', '').upper() == public_key.upper():
                        return True  # Already exists

                owners_data['data'].append({
                    "public_key": public_key,
                    "name": node.get('name', 'Unknown'),
                    "username": username,
                    "display_name": display_name,
                    "user_id": user_id
                })
        except (JsonStoreError, OSError) as e:
            logger.error(f"Error adding owner to {self.owners_file}: {e}")
            return False

        logger.info(f"Added repeater owner: {username} (public_key: {public_key[:10]}...) to {self.owners_file}")
        return True

    def check_new_repeaters_for_reserved(self, nodes_data: Dict):
        """Check if new repeaters match reserved nodes, transfer owner to repeaterOwners, then move to offReserved list"""
        nodes_list = nodes_data.get('data', [])
        current_node_keys = set()
        current_nodes_map = {}

        # Extract all current node keys
        for node in nodes_list:
            public_key = node.get('public_key')
            if public_key and node.get('device_role') == 2:
                current_node_keys.add(public_key)
                current_nodes_map[public_key] = node

        # If this is the first check, initialize known_node_keys and known_nodes_map
        if not self.known_node_keys:
            self.known_node_keys = current_node_keys.copy()
            self.known_nodes_map = current_nodes_map.copy()
            # Still check reserved nodes even on first run
        else:
            # Find keys that have disappeared (were seen before but not now)
            missing_keys = self.known_node_keys - current_node_keys
            if missing_keys:
                self._add_missing_nodes_to_removed(missing_keys)

        try:
            # Lock order: reservedNodes -> offReserved -> repeaterOwners (only this method takes all three)
            with self._update(self.reserved_nodes_file) as reserved_data, \
                    self._update(self.off_reserved_nodes_file) as off_reserved_data:
                reserved_list = reserved_data['data']
                if not reserved_list:
                    return  # No reserved nodes, nothing to check

                off_reserved_list = off_reserved_data['data']
                # Track existing offReserved nodes to avoid duplicates
                off_reserved_prefixes = {n.get('prefix', '').upper() for n in off_reserved_list if n.get('prefix')}

                # Match by: public_key prefix (first prefix_length chars) AND node name contains reserved name (case-insensitive)
                updated_reserved_list = []
                for reserved_node in reserved_list:
                    reserved_prefix = reserved_node.get('prefix', '').upper()

                    matched_node = None
                    matched_public_key = None
                    for public_key, node in current_nodes_map.items():
                        if reservation_matches_node(reserved_node, node):
                            matched_node = node
                            matched_public_key = public_key
                            break

                    # Only retire the reservation once the owner is safely recorded
                    if matched_node and self._add_owner_to_repeater_owners(matched_node, reserved_node):
                        shown = f"{matched_public_key[:self.prefix_length].upper()} and name '{matched_node.get('name', '').strip()}'"
                        if reserved_prefix not in off_reserved_prefixes:
                            off_reserved_list.append(reserved_node)
                            off_reserved_prefixes.add(reserved_prefix)
                            logger.info(f"Repeater with public_key {shown} matches reserved entry - moving to offReserved list")
                        else:
                            logger.info(f"Repeater with public_key {shown} matches reserved entry - already in offReserved list")
                    else:
                        updated_reserved_list.append(reserved_node)

                reserved_data['data'] = updated_reserved_list
        except (JsonStoreError, OSError) as e:
            logger.error(f"Skipping reserved-node check: {e}")
        finally:
            # Update known_node_keys and known_nodes_map
            self.known_node_keys = current_node_keys.copy()
            self.known_nodes_map = current_nodes_map.copy()

    def _add_missing_nodes_to_removed(self, missing_keys: Set[str]):
        """Add nodes that are no longer in nodes.json to the removed list"""
        if not missing_keys:
            return

        added = 0
        try:
            with self._update(self.removed_nodes_file) as removed_data:
                removed_list = removed_data['data']
                removed_public_keys = {n.get('public_key', '') for n in removed_list if n.get('public_key')}

                for missing_key in missing_keys:
                    if missing_key in removed_public_keys:
                        continue
                    # Get the full node data from when we last saw it
                    known_node = self.known_nodes_map.get(missing_key)
                    if known_node:
                        removed_list.append({**known_node, "removed_at": utc_now_iso()})
                        logger.info(f"Node with public_key {missing_key[:8]} ({known_node.get('name', 'Unknown')}) is no longer in {self.nodes_file} - adding to removed list")
                    else:
                        removed_list.append({"public_key": missing_key, "name": "Unknown", "removed_at": utc_now_iso()})
                        logger.info(f"Node with public_key {missing_key[:8]} is no longer in {self.nodes_file} - adding to removed list (no previous data)")
                    removed_public_keys.add(missing_key)
                    added += 1
        except (JsonStoreError, OSError) as e:
            logger.error(f"Could not update {self.removed_nodes_file} with missing nodes: {e}")
            return

        if added:
            logger.info(f"Added {added} missing node(s) to {self.removed_nodes_file}")

    def _advertised_since_removal(self, current_node: Dict, removed_node: Dict) -> bool:
        """True if the node was heard after it was removed (and recently).

        Entries without removed_at (written before it existed) fall back to the
        last_seen captured in the removed entry.
        """
        if not self.is_node_recently_seen(current_node):
            return False
        heard = node_heard_ts(current_node)
        if heard is None:
            return False
        removed_at = iso_to_epoch(removed_node.get('removed_at'))
        if removed_at is None:
            removed_at = node_heard_ts(removed_node)
        if removed_at is None:
            return True  # Nothing to compare against: keep the old behaviour
        return heard > removed_at

    def check_removed_nodes_for_recent_activity(self, nodes_data: Dict):
        """Check if any removed nodes have advertised recently and remove them from removed list"""
        # Create a map of current nodes by public_key for quick lookup
        current_nodes_map = {}
        for node in nodes_data.get('data', []):
            public_key = node.get('public_key')
            if public_key and node.get('device_role') == 2:
                current_nodes_map[public_key] = node

        try:
            with self._update(self.removed_nodes_file) as removed_data:
                updated_removed_list = []
                for removed_node in removed_data['data']:
                    current_node = current_nodes_map.get(removed_node.get('public_key', ''))
                    if current_node and self._advertised_since_removal(current_node, removed_node):
                        node_hex = current_node.get('public_key', '')[:self.prefix_length].upper()
                        node_name = current_node.get('name', 'Unknown')
                        logger.info(f"Removed node {node_hex}: {node_name} has advertised since it was removed - removing from removed list")
                        continue  # Drop it from the removed list
                    updated_removed_list.append(removed_node)
                removed_data['data'] = updated_removed_list
        except (JsonStoreError, OSError) as e:
            logger.error(f"Skipping removed-node activity check: {e}")

    def check_nodes_for_removal(self, nodes_data: Dict):
        """Check if repeaters haven't been seen in 14+ days and add them to removedNodes.json"""
        nodes_list = nodes_data.get('data', [])
        if not nodes_list:
            return

        added = 0
        try:
            with self._update(self.removed_nodes_file) as removed_data:
                removed_list = removed_data['data']
                removed_public_keys = {n.get('public_key', '') for n in removed_list if n.get('public_key')}

                for node in nodes_list:
                    public_key = node.get('public_key', '')
                    # Only process repeaters (device_role == 2) not already removed
                    if not public_key or node.get('device_role') != 2 or public_key in removed_public_keys:
                        continue

                    try:
                        last_seen_str = node.get('last_seen', '')
                        if not last_seen_str:
                            continue
                        last_seen = datetime.fromisoformat(last_seen_str.replace('Z', '+00:00'))
                        days_since_seen = (datetime.now(last_seen.tzinfo) - last_seen).days
                    except (ValueError, TypeError) as e:
                        logger.debug(f"Error parsing last_seen timestamp for node {public_key}: {e}")
                        continue

                    if days_since_seen > REMOVAL_THRESHOLD_DAYS:
                        node_hex = public_key[:self.prefix_length].upper() if len(public_key) >= self.prefix_length else ''
                        logger.info(f"Repeater {node_hex}: {node.get('name', 'Unknown')} has not been seen in {days_since_seen} days (>14 days) - adding to removedNodes")
                        removed_list.append({**node, "removed_at": utc_now_iso()})
                        removed_public_keys.add(public_key)  # Avoid duplicates in same batch
                        added += 1
        except (JsonStoreError, OSError) as e:
            logger.error(f"Skipping stale-repeater removal check: {e}")
            return

        if added:
            logger.info(f"Added {added} node(s) to {self.removed_nodes_file}")

    def check(self):
        """Perform a single check of nodes.json"""
        try:
            # Load nodes.json
            nodes_data = self.load_nodes()
            if not nodes_data:
                return

            # Check for new repeaters that match reserved nodes
            self.check_new_repeaters_for_reserved(nodes_data)

            # Check if removed nodes have advertised recently
            self.check_removed_nodes_for_recent_activity(nodes_data)

            # Check if repeaters haven't been seen in 14+ days and add to removedNodes
            self.check_nodes_for_removal(nodes_data)

        except Exception as e:
            logger.error(f"Error in node watcher check: {e}")

    def run(self):
        """Run the watcher continuously"""
        logger.info("Starting node watcher...")

        # Perform initial check
        self.check()

        # Continuous monitoring loop
        while True:
            try:
                current_size = os.path.getsize(self.nodes_file) if os.path.exists(self.nodes_file) else 0
                if current_size > 0:
                    # Process only new data
                    self.check()
                time.sleep(5)  # Check every 5 seconds
            except KeyboardInterrupt:
                logger.info("Node watcher stopped by user")
                break
            except Exception as e:
                logger.error(f"Error in watcher loop: {e}")
                time.sleep(CHECK_INTERVAL)


def create_watchers(config, *, log_creation: bool = False):
    """
    Build NodeWatcher instances from config.

    Returns:
        (from_discord_section, watchers): True when paths come from ``[discord]`` (normal setup).
        If ``[discord]`` is missing, uses the same default filenames and hash_size as ``[discord]`` fallbacks.
    """
    if config.has_section("discord"):
        nodes_file = config.get("discord", "nodes_file", fallback="nodes.json")
        removed_nodes_file = config.get("discord", "removed_nodes_file", fallback="removedNodes.json")
        reserved_nodes_file = config.get("discord", "reserved_nodes_file", fallback="reservedNodes.json")
        owners_file = config.get("discord", "owners_file", fallback="repeaterOwners.json")
        try:
            hash_size = config.getint("discord", "hash_size", fallback=2)
        except (ValueError, TypeError):
            hash_size = 2
        hash_size = max(1, min(3, hash_size))
        prefix_length = hash_size * 2
        return True, [
            NodeWatcher(
                nodes_file,
                reserved_nodes_file,
                removed_nodes_file,
                owners_file=owners_file,
                prefix_length=prefix_length,
            )
        ]

    # No [discord] (unusual); avoid config.get on a missing section
    return True, [
        NodeWatcher(
            "nodes.json",
            "reservedNodes.json",
            "removedNodes.json",
            owners_file="repeaterOwners.json",
            prefix_length=4,
        )
    ]


def run_all_checks_once(config=None):
    """Run ``NodeWatcher.check()``."""
    if config is None:
        config = load_config("config.ini")
    _from_discord, watchers = create_watchers(config, log_creation=False)
    for watcher in watchers:
        watcher.check()


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Node watcher')
    parser.add_argument('--watch', action='store_true', help='Watch nodes.json for changes and update reservedNodes.json and removedNodes.json continuously')

    args = parser.parse_args()

    # Load config
    config = load_config("config.ini")

    _from_discord_section, watchers = create_watchers(config, log_creation=True)
    w0 = watchers[0]
    logger.info("Using [discord] for node files and hash_size (or defaults if section missing).")
    logger.info(f"Using nodes_file: {w0.nodes_file}")
    logger.info(f"Using removed_nodes_file: {w0.removed_nodes_file}")
    logger.info(f"Using reserved_nodes_file: {w0.reserved_nodes_file}")
    logger.info(f"Using owners_file: {w0.owners_file}")
    logger.info(f"Using prefix_length: {w0.prefix_length}")

    if args.watch:
        w0.run()
    else:
        w0.check()


if __name__ == "__main__":
    main()
