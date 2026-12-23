"""
Bot Utilities Module

Contains helper functions for file paths, category management, context helpers,
emoji management, and node utilities.

- get_hash_size_for_category: Get the hash size for a category, clamped to 1-3, defaulting to 2.
- get_prefix_length_for_category: Hex prefix length for a category (hash_size * 2, i.e. 2, 4, or 6).
- get_category_id_from_context: Get the category ID from the context where the command was invoked.
- get_prefix_length_for_context: Get the prefix length for the category where the command was invoked.
- get_messenger_channel_id_from_context: Get the messenger channel ID for the category where the command was invoked.
- get_nodes_file_for_category: Get the nodes file name based on category ID, with config mapping support.
- get_reserved_nodes_file_for_category: Get the reserved nodes file name based on category ID, with config mapping support.
- get_off_reserved_nodes_file_for_category: Get the offReserved nodes file name based on category ID (derived from nodes_file).
- get_removed_nodes_file_for_category: Get the removed nodes file name based on category ID, with config mapping support.
- get_owner_file_for_category: Get the owner file name based on category ID, with config mapping support.
- get_reserved_nodes_file_for_context: Get reserved nodes file name based on the category where the command was invoked.
- get_removed_nodes_file_for_context: Get removed nodes file name based on the category where the command was invoked.
- get_owner_file_for_context: Get owner file name based on the category where the command was invoked.
- get_nodes_data_for_context: Get nodes data based on the category where the command was invoked.
- validate_hex_prefix: Validate hex prefix (2, 4, or 6 chars); returns (ok, normalized_hex or error_msg).
- validate_hex_prefix_for_category: Validate hex length against category hash_size (prefix_length 2/4/6).
- get_repeater_for_context: Get repeater data based on the category where the command was invoked, filtered by prefix (2 or 4 hex chars) and days.
- get_extract_device_types_for_context: Extract device types based on the category where the command was invoked.
- is_prefix_available_for_context: Check whether one prefix is free without listing the key space.
- get_unused_keys_for_context: Get unused keys based on the category where the command was invoked, excluding removed and reserved nodes.
- get_unused_keys_for_1byte: Get available 1-byte prefixes (hash_size=1 view) from the same context; returns (list of 2-char hex, total_key_count).
- initialize_emojis: Pre-load emojis when bot starts, with logging of available emojis for debugging.
- get_server_emoji: Get a Discord server emoji by name, with caching and config override support.
- normalize_node: Normalize node field names to handle both 'role'/'device_role' and 'last_heard'/'last_seen'.
- get_removed_nodes_set: Load removedNodes.json and return a set of (prefix, name) tuples for quick lookup, with retry logic for file access.
- is_node_removed: Check if a contact node has been removed by looking it up in the removed nodes set.
- extract_prefix_for_sort: Extract prefix from line for sorting (e.g., 'A1: Name' -> 'A1'), converting hex to integer for proper sorting.
"""

import math
import json
import os
import time
import logging
from bot.core import bot, config, logger, get_channel
from helpers import load_data_from_json
from helpers.json_store import read_json

logger = logging.getLogger(__name__)


# Category and Context Helpers


def get_hash_size_for_category(category_id: int | None) -> int:
    """Get hash_size (in bytes) for a category, clamped to 1-3, defaulting to 2."""
    if category_id is None:
        return 2
    category_section = str(category_id)
    try:
        hash_size = config.getint(category_section, "hash_size", fallback=2)
    except (ValueError, TypeError):
        hash_size = 2
    # Clamp to supported range 1-3 bytes
    if hash_size < 1:
        hash_size = 1
    elif hash_size > 3:
        hash_size = 3
    return hash_size


def get_prefix_length_for_category(category_id: int | None) -> int:
    """Return prefix length in hex characters for a category."""
    return get_hash_size_for_category(category_id) * 2


def get_area_for_category(category_id: int | None) -> tuple[float, float, float] | None:
    """Return (center_lat, center_lon, radius_miles) limiting a category's alerts, commands and counts.

    None means no limit: the options aren't set, or aren't valid (logged as a warning).
    """
    options = ("center_lat", "center_lon", "radius_miles")
    values = [(config.get(str(category_id), name, fallback=None) or "").strip() for name in options]
    if not any(values):
        return None
    try:
        lat, lon, radius = (float(value) for value in values)
        if -90 <= lat <= 90 and -180 <= lon <= 180 and 0 < radius < math.inf:
            return lat, lon, radius
    except ValueError:
        pass
    logger.warning(
        f"Category {category_id}: center_lat, center_lon and radius_miles must all be set to valid numbers - "
        "not limiting by area"
    )
    return None


def distance_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle (haversine) distance between two points in miles."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin((phi2 - phi1) / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * 3958.8 * math.asin(math.sqrt(min(1.0, a)))


def _is_node_in_area(node: dict, area: tuple[float, float, float] | None) -> bool:
    """Whether a node is within an area from get_area_for_category (None = no limit).

    Nodes that don't report a location always count as in the area, since they can't be ruled out.
    """
    if area is None:
        return True
    center_lat, center_lon, radius = area
    location = node.get('location') if isinstance(node, dict) else None
    if not isinstance(location, dict):
        return True
    try:
        lat = float(location.get('latitude') or 0)
        lon = float(location.get('longitude') or 0)
    except (TypeError, ValueError):
        return True
    if lat == 0 and lon == 0:
        return True  # 0,0 means no location
    return distance_miles(center_lat, center_lon, lat, lon) <= radius


def is_in_category_area(node: dict, category_id: int | None) -> bool:
    """Whether a node is within a category's optional center and radius."""
    return _is_node_in_area(node, get_area_for_category(category_id))


def filter_to_category_area(nodes: list, category_id: int | None) -> list:
    """Only the nodes within a category's optional center and radius (all of them if not set)."""
    area = get_area_for_category(category_id)
    return [node for node in nodes if _is_node_in_area(node, area)]


def area_note(category_id: int | None) -> str:
    """Footer line saying a list is limited to the category's area ('' if it has none)."""
    area = get_area_for_category(category_id)
    if area is None:
        return ""
    return f"\nOnly showing repeaters within {area[2]:g} miles of this region's center, or with no location"


async def get_category_id_from_context(ctx) -> int | None:
    """Get the category ID from the context where the command was invoked"""
    try:
        channel = await get_channel(ctx.channel_id)
        return channel.parent_id
    except Exception as e:
        logger.error(f"Error getting category ID from context: {e}")
        return None


async def get_prefix_length_for_context(ctx) -> int:
    """Get prefix length (in hex characters) for the category where the command was invoked."""
    category_id = await get_category_id_from_context(ctx)
    return get_prefix_length_for_category(category_id)


async def get_prefix_length_for_channel_id(channel_id: int) -> int:
    """Get prefix length (in hex characters) for the category that contains the given channel."""
    try:
        channel = await bot.rest.fetch_channel(channel_id)
        return get_prefix_length_for_category(channel.parent_id)
    except Exception as e:
        logger.debug(f"Error getting prefix length for channel {channel_id}: {e}")
        return 4  # default 2 bytes = 4 hex chars


async def get_messenger_channel_id_from_context(ctx) -> int | None:
    """Get the messenger channel ID from the category where the command was invoked"""
    try:
        category_id = await get_category_id_from_context(ctx)
        if category_id is None:
            return None
        category_section = str(category_id)
        messenger_channel_id = config.get(category_section, "messenger_channel_id", fallback=None)
        if messenger_channel_id:
            return int(messenger_channel_id)
        return None
    except Exception as e:
        logger.error(f"Error getting messenger channel ID from context: {e}")
        return None


# ============================================================================
# File Path Helpers
# ============================================================================

def get_nodes_file_for_category(category_id: int | None) -> str:
    """Get the nodes file name based on category ID.

    Maps category IDs to node file names. If category_id is None or not found,
    defaults to 'nodes.json'.

    You can configure category-to-file mapping in config.ini using sections:
    [1442638798985891940]
    nodes_file = nodes_socal.json
    """
    if category_id is None:
        return "nodes.json"

    # Try to get category-specific node file from config section [category_id]
    category_section = str(category_id)
    nodes_file = config.get(category_section, "nodes_file", fallback=None)

    if nodes_file:
        logger.debug(f"Using category-specific nodes file: {nodes_file} for category {category_id}")
        return nodes_file

    # Default to nodes.json if no mapping found
    logger.debug(f"No category-specific nodes file found for category {category_id}, using default nodes.json")
    return "nodes.json"


def get_reserved_nodes_file_for_category(category_id: int | None) -> str:
    """Get the reserved nodes file name based on category ID.

    Maps category IDs to reserved nodes file names. If category_id is None or not found,
    defaults to 'reservedNodes.json'.

    You can configure category-to-file mapping in config.ini using sections:
    [1442638798985891940]
    reserved_nodes_file = reservedNodes_socal.json
    """
    if category_id is None:
        return "reservedNodes.json"

    # Try to get category-specific reserved nodes file from config section [category_id]
    category_section = str(category_id)
    reserved_file = config.get(category_section, "reserved_nodes_file", fallback=None)

    if reserved_file:
        logger.debug(f"Using category-specific reserved nodes file: {reserved_file} for category {category_id}")
        return reserved_file

    # Default to reservedNodes.json if no mapping found
    logger.debug(f"No category-specific reserved nodes file found for category {category_id}, using default reservedNodes.json")
    return "reservedNodes.json"


def get_off_reserved_nodes_file_for_category(category_id: int | None) -> str:
    """Get the offReserved nodes file name based on category ID.

    Derived from nodes_file (e.g. nodes_socal.json -> offReserved_socal.json).
    Matches node_watcher logic. If category_id is None or nodes_file is default,
    returns 'offReserved.json'.
    """
    if category_id is None:
        return "offReserved.json"
    nodes_file = get_nodes_file_for_category(category_id)
    basename = os.path.basename(nodes_file)
    if basename.startswith("nodes_") and basename.endswith(".json"):
        category_name = basename[6:-5]  # strip "nodes_" and ".json"
        return f"offReserved_{category_name}.json"
    return "offReserved.json"


def get_removed_nodes_file_for_category(category_id: int | None) -> str:
    """Get the removed nodes file name based on category ID.

    Maps category IDs to removed nodes file names. If category_id is None or not found,
    defaults to 'removedNodes.json'.

    You can configure category-to-file mapping in config.ini using sections:
    [1442638798985891940]
    removed_nodes_file = removedNodes_socal.json
    """
    if category_id is None:
        return "removedNodes.json"

    # Try to get category-specific removed nodes file from config section [category_id]
    category_section = str(category_id)
    removed_file = config.get(category_section, "removed_nodes_file", fallback=None)

    if removed_file:
        logger.debug(f"Using category-specific removed nodes file: {removed_file} for category {category_id}")
        return removed_file

    # Default to removedNodes.json if no mapping found
    logger.debug(f"No category-specific removed nodes file found for category {category_id}, using default removedNodes.json")
    return "removedNodes.json"


def get_owner_file_for_category(category_id: int | None) -> str:
    """Get the owner file name based on category ID.

    Maps category IDs to owner file names. If category_id is None or not found,
    defaults to 'repeaterOwners.json'.

    You can configure category-to-file mapping in config.ini using sections:
    [1442638798985891940]
    owners_file = repeaterOwners_socal.json
    """
    if category_id is None:
        return "repeaterOwners.json"

    # Try to get category-specific owner file from config section [category_id]
    category_section = str(category_id)
    owner_file = config.get(category_section, "owners_file", fallback=None)

    if owner_file:
        logger.debug(f"Using category-specific owner file: {owner_file} for category {category_id}")
        return owner_file

    # Default to repeaterOwners.json if no mapping found
    logger.debug(f"No category-specific owner file found for category {category_id}, using default repeaterOwners.json")
    return "repeaterOwners.json"


async def get_reserved_nodes_file_for_context(ctx) -> str:
    """Get reserved nodes file name based on the category where the command was invoked"""
    category_id = await get_category_id_from_context(ctx)
    return get_reserved_nodes_file_for_category(category_id)


async def get_removed_nodes_file_for_context(ctx) -> str:
    """Get removed nodes file name based on the category where the command was invoked"""
    category_id = await get_category_id_from_context(ctx)
    return get_removed_nodes_file_for_category(category_id)


async def get_owner_file_for_context(ctx) -> str:
    """Get owner file name based on the category where the command was invoked"""
    category_id = await get_category_id_from_context(ctx)
    return get_owner_file_for_category(category_id)


# ============================================================================
# Context Data Helpers
# ============================================================================

async def get_nodes_data_for_context(ctx):
    """Get nodes data based on the category where the command was invoked.

    Limited to the category's area (center and radius) if it has one, so every
    command sees the same nodes. Don't write the result back to the nodes file.
    """
    category_id = await get_category_id_from_context(ctx)
    nodes_file = get_nodes_file_for_category(category_id)
    data = load_data_from_json(nodes_file)
    if isinstance(data, dict) and isinstance(data.get('data'), list):
        return {**data, 'data': filter_to_category_area(data['data'], category_id)}
    if isinstance(data, list):
        return filter_to_category_area(data, category_id)
    return data


def allowed_byte_aligned_prefix_lengths(category_prefix_length: int) -> tuple[int, ...]:
    """Valid user hex lengths (2, 4, or 6) up to the category's full prefix length from hash_size."""
    lengths: list[int] = []
    if category_prefix_length >= 2:
        lengths.append(2)
    if category_prefix_length >= 4:
        lengths.append(4)
    if category_prefix_length >= 6:
        lengths.append(6)
    return tuple(lengths) if lengths else (2,)


def validate_hex_prefix(hex_str: str) -> tuple[bool, str]:
    """Validate hex prefix: 2 chars (00-FF), 4 chars (0000-FFFF), or 6 chars (000000-FFFFFF). Returns (ok, normalized_hex or error_msg)."""
    if not hex_str or not isinstance(hex_str, str):
        return (False, "Please provide a hex prefix.")
    raw = hex_str.strip().upper()
    if len(raw) not in (2, 4, 6):
        return (False, "Invalid hex format. Use 2 (00-FF), 4 (0000-FFFF), or 6 (000000-FFFFFF) characters, e.g. `A1`, `A1B2`, or `A1B2C3`.")
    if not all(c in "0123456789ABCDEF" for c in raw):
        return (False, "Invalid hex format. Use only hex digits (0-9, A-F).")
    return (True, raw)


def validate_hex_prefix_for_category(hex_str: str, category_prefix_length: int) -> tuple[bool, str]:
    """Validate hex for slash commands in a category: length must be byte-aligned (2/4/6) and not exceed full prefix length."""
    if not hex_str or not isinstance(hex_str, str):
        return (False, "Please provide a hex prefix.")
    raw = hex_str.strip().upper()
    allowed = allowed_byte_aligned_prefix_lengths(category_prefix_length)
    if len(raw) not in allowed:
        bits: list[str] = []
        if 2 in allowed:
            bits.append("2 (`A1`)")
        if 4 in allowed:
            bits.append("4 (`A1B2`)")
        if 6 in allowed:
            bits.append("6 (`A1B2C3`)")
        lens = ", ".join(bits)
        return (
            False,
            f"Invalid hex length for this category (full prefix is {category_prefix_length} hex digits). Use {lens}.",
        )
    if not all(c in "0123456789ABCDEF" for c in raw):
        return (False, "Invalid hex format. Use only hex digits (0-9, A-F).")
    return (True, raw)


async def get_repeater_for_context(ctx, prefix: str, days: int = 14):
    """Get repeater data based on the category where the command was invoked"""
    data = await get_nodes_data_for_context(ctx)
    from helpers.device_utils import extract_device_types
    devices = extract_device_types(data=data, device_types=['repeaters'], days=days)
    if devices is None:
        return None
    repeaters = devices.get('repeaters', [])
    plen = len(prefix)
    matching_repeaters = []
    for contact in repeaters:
        pk = (contact.get('public_key') or '').upper()
        if len(pk) >= plen and pk[:plen] == prefix.upper():
            matching_repeaters.append(contact)
    return matching_repeaters if matching_repeaters else None


async def get_extract_device_types_for_context(ctx, device_types=None, days=14):
    """Extract device types based on the category where the command was invoked"""
    data = await get_nodes_data_for_context(ctx)
    from helpers.device_utils import extract_device_types
    return extract_device_types(data=data, device_types=device_types, days=days)


EXCLUDED_FIRST_BYTES = frozenset({"00", "FF"})


def _read_doc_list(path: str) -> list:
    """Entries from a {"data": [...]} file, or [] if it is missing or unreadable."""
    try:
        doc = read_json(path)
    except Exception as e:
        logger.debug(f"Error reading {path}: {e}")
        return []
    data = doc.get('data', []) if isinstance(doc, dict) else []
    return data if isinstance(data, list) else []


def _collect_taken_prefixes(data, category_id, prefix_length: int):
    """Prefixes in use by repeaters (minus removed ones) and reserved prefixes.

    Returns (used_keys, reserved_set), or (None, None) if the nodes data is unusable.
    """
    contacts = data.get("data", []) if isinstance(data, dict) else data
    if not isinstance(contacts, list):
        return None, None

    removed_set = set()
    for node in _read_doc_list(get_removed_nodes_file_for_category(category_id)):
        node_pk = (node.get('public_key') or '').upper()
        node_name = (node.get('name') or '').strip()
        if node_pk and node_name:
            removed_set.add((node_pk, node_name))

    used_keys = set()
    for contact in contacts:
        if not isinstance(contact, dict):
            continue
        normalize_node(contact)
        if contact.get('device_role') != 2:
            continue
        full_pk = str(contact.get('public_key') or '').strip().upper()
        if full_pk and (full_pk, (contact.get('name') or '').strip()) in removed_set:
            continue
        up = _repeater_used_prefix(contact, prefix_length)
        if up:
            used_keys.add(up)

    reserved_set = set()
    for node in _read_doc_list(get_reserved_nodes_file_for_category(category_id)):
        prefix = (node.get('prefix') or '').upper()
        if prefix:
            reserved_set.add(prefix[:prefix_length])

    return used_keys, reserved_set


def _unused_under(hex_prefix: str, prefix_length: int, taken: set) -> list[str]:
    """Free full-length keys starting with hex_prefix ('' for the whole space), sorted.

    Cost is the size of that subspace, so callers must keep it small.
    """
    suffix_length = prefix_length - len(hex_prefix)
    keys = []
    for i in range(16 ** suffix_length):
        hex_key = hex_prefix + (f"{i:0{suffix_length}X}" if suffix_length else "")
        if hex_key[:2] in EXCLUDED_FIRST_BYTES or hex_key in taken:
            continue
        keys.append(hex_key)
    return keys


async def _taken_for_context(ctx, prefix_length: int | None = None):
    """(taken prefixes, prefix_length) for the invoking category, or (None, None)."""
    data = await get_nodes_data_for_context(ctx)
    if data is None:
        return None, None
    category_id = await get_category_id_from_context(ctx)
    if prefix_length is None:
        prefix_length = get_prefix_length_for_category(category_id)
    used_keys, reserved_set = _collect_taken_prefixes(data, category_id, prefix_length)
    if used_keys is None:
        return None, None
    return used_keys | reserved_set, prefix_length


async def is_prefix_available_for_context(ctx, hex_prefix: str, days=14) -> bool | None:
    """Whether a prefix is free in the invoking category.

    A full-length prefix is available if no active repeater uses it and it isn't
    reserved. A shorter prefix is available if at least one full-length key under
    it is. Counts instead of enumerating, so it's cheap at any hash size.
    Returns None if the nodes data couldn't be loaded.
    """
    taken, prefix_length = await _taken_for_context(ctx)
    if taken is None:
        return None
    hex_prefix = (hex_prefix or '').upper().strip()
    if not hex_prefix or len(hex_prefix) > prefix_length or hex_prefix[:2] in EXCLUDED_FIRST_BYTES:
        return False
    if not all(c in '0123456789ABCDEF' for c in hex_prefix):
        return False
    if len(hex_prefix) == prefix_length:
        return hex_prefix not in taken
    capacity = 16 ** (prefix_length - len(hex_prefix))
    taken_under = sum(1 for k in taken if len(k) == prefix_length and k.startswith(hex_prefix))
    return taken_under < capacity


async def get_unused_keys_for_context(ctx, days=14):
    """All unused keys for the invoking category, sorted.

    This lists the whole key space (16.7M entries at hash_size=3), so prefer
    is_prefix_available_for_context or get_unused_keys_with_prefix.
    """
    taken, prefix_length = await _taken_for_context(ctx)
    if taken is None:
        return None
    return _unused_under("", prefix_length, taken)


async def get_unused_keys_with_prefix(ctx, hex_prefix, days=14):
    """Get unused keys that start with the given hex prefix.
    hex_prefix can be 2, 4, or 6 chars to match hash_size (1, 2, or 3 bytes).
    Only iterates over keys with this prefix.
    Returns list of full unused keys starting with hex_prefix, or None on error.
    """
    taken, prefix_length = await _taken_for_context(ctx)
    if taken is None:
        return None

    hex_prefix = hex_prefix.upper().strip()
    prefix_len = len(hex_prefix)
    if prefix_len not in (2, 4, 6) or prefix_len > prefix_length:
        return []
    if not all(c in '0123456789ABCDEF' for c in hex_prefix):
        return []
    if hex_prefix[:2] in EXCLUDED_FIRST_BYTES:
        return []
    return _unused_under(hex_prefix, prefix_length, taken)


async def get_used_full_prefixes_for_context(ctx, days=14):
    """Full hex prefixes (length = category prefix_length) in use by repeaters, excluding removed.
    Used for /open column occupancy. Returns (used_set, prefix_length) or (None, None)."""
    data = await get_nodes_data_for_context(ctx)
    if data is None:
        return None, None
    category_id = await get_category_id_from_context(ctx)
    prefix_length = get_prefix_length_for_category(category_id)
    used_keys, _ = _collect_taken_prefixes(data, category_id, prefix_length)
    if used_keys is None:
        return None, None
    return used_keys, prefix_length


async def get_unused_keys_for_1byte(ctx, days=14):
    """Unused 1-byte (2 hex char) prefixes for the invoking category."""
    taken, prefix_length = await _taken_for_context(ctx, prefix_length=2)
    if taken is None:
        return None
    return _unused_under("", prefix_length, taken)


# ============================================================================
# Emoji Helpers
# ============================================================================

# Cache for server emojis
server_emojis_cache = {}
emoji_name_to_string = {}  # Cache for formatted emoji strings


async def initialize_emojis(channel_id: int = None):
    """Pre-load emojis when bot starts"""
    global server_emojis_cache, emoji_name_to_string

    try:
        # Get channel ID from config if not provided
        if channel_id is None:
            # Get the first category section that has messenger_channel_id
            channel_id = None
            all_sections = config.sections()
            for section in all_sections:
                try:
                    # Try to convert to int to see if it's a category ID
                    int(section)
                    # Check if it has messenger_channel_id
                    if config.has_option(section, "messenger_channel_id"):
                        channel_id = config.get(section, "messenger_channel_id", fallback=None)
                        break
                except (ValueError, TypeError):
                    # Not a numeric section, skip it
                    continue

        if not channel_id:
            logger.warning("No channel_id available to initialize emojis")
            return

        channel_id_int = int(channel_id)
        channel = await bot.rest.fetch_channel(channel_id_int)
        guild_id = channel.guild_id

        if not guild_id:
            logger.warning(f"Channel {channel_id_int} has no guild_id")
            return

        # Fetch all emojis for the guild
        try:
            emojis = await bot.rest.fetch_guild_emojis(guild_id)
            server_emojis_cache[guild_id] = {emoji.name: emoji for emoji in emojis}

            # Log all available emoji names for debugging
            all_emoji_names = list(server_emojis_cache[guild_id].keys())
            logger.info(f"Available emojis in server ({len(all_emoji_names)} total): {', '.join(all_emoji_names[:50])}")
            if len(all_emoji_names) > 50:
                logger.info(f"... and {len(all_emoji_names) - 50} more")

            # Pre-format emoji strings for known emojis
            emoji_names = ["meshBuddy_new", "meshBuddy_salute", "WCMESH"]
            for name in emoji_names:
                # Try exact match first
                emoji = server_emojis_cache[guild_id].get(name)
                # Try case-insensitive match if exact match fails
                if not emoji:
                    for emoji_name, emoji_obj in server_emojis_cache[guild_id].items():
                        if emoji_name.lower() == name.lower():
                            emoji = emoji_obj
                            logger.info(f"Found emoji '{name}' as '{emoji_name}' (case-insensitive match)")
                            break

                if emoji:
                    # Use proper Discord format: <:name:id> or <a:name:id> for animated
                    if emoji.is_animated:
                        emoji_name_to_string[name] = f"<a:{emoji.name}:{emoji.id}>"
                    else:
                        emoji_name_to_string[name] = f"<:{emoji.name}:{emoji.id}>"
                    logger.info(f"Initialized emoji: {name} -> {emoji_name_to_string[name]}")
                else:
                    logger.warning(f"Emoji '{name}' not found during initialization. Searching emojis with similar names...")
                    # Try to find similar names
                    for emoji_name in all_emoji_names:
                        if 'mesh' in emoji_name.lower() or 'buddy' in emoji_name.lower() or 'new' in emoji_name.lower() or 'salute' in emoji_name.lower() or 'wcmesh' in emoji_name.lower():
                            logger.info(f"  Found similar emoji: '{emoji_name}'")

            logger.info(f"Initialized {len(emojis)} emojis for guild {guild_id}")
        except Exception as e:
            logger.error(f"Error initializing emojis: {e}")
    except Exception as e:
        logger.error(f"Error in initialize_emojis: {e}")


async def get_server_emoji(channel_id: int, emoji_name: str) -> str:
    """Get a Discord server emoji by name, with caching"""
    global server_emojis_cache, emoji_name_to_string

    # Check pre-initialized cache first
    if emoji_name in emoji_name_to_string:
        return emoji_name_to_string[emoji_name]

    # Check config for manual emoji ID override
    config_key = f"emoji_{emoji_name.lower()}_id"
    emoji_id = config.get("discord", config_key, fallback=None)
    if emoji_id:
        # Assume non-animated, can add animated flag to config if needed
        return f"<:{emoji_name}:{emoji_id}>"

    try:
        channel_id_int = int(channel_id)

        # Try to get guild_id from channel (via REST API)
        try:
            channel = await bot.rest.fetch_channel(channel_id_int)
            guild_id = channel.guild_id

            if not guild_id:
                logger.warning(f"Channel {channel_id_int} has no guild_id (might be DM)")
                return f":{emoji_name}:"

            # If not in cache, try REST API
            if guild_id not in server_emojis_cache:
                try:
                    emojis = await bot.rest.fetch_guild_emojis(guild_id)
                    server_emojis_cache[guild_id] = {emoji.name: emoji for emoji in emojis}
                    logger.info(f"Fetched and cached {len(emojis)} emojis for guild {guild_id}")

                    # Cache the formatted string for this emoji
                    emoji = server_emojis_cache[guild_id].get(emoji_name)
                    # Try case-insensitive match if exact match fails
                    if not emoji:
                        for name, emoji_obj in server_emojis_cache[guild_id].items():
                            if name.lower() == emoji_name.lower():
                                emoji = emoji_obj
                                break

                    if emoji:
                        if emoji.is_animated:
                            emoji_name_to_string[emoji_name] = f"<a:{emoji.name}:{emoji.id}>"
                        else:
                            emoji_name_to_string[emoji_name] = f"<:{emoji.name}:{emoji.id}>"
                        return emoji_name_to_string[emoji_name]
                except Exception as e:
                    logger.error(f"Error fetching emojis from REST API: {e}")
                    return f":{emoji_name}:"
            else:
                # Find emoji by name in our cache
                emoji = server_emojis_cache[guild_id].get(emoji_name)
                # Try case-insensitive match if exact match fails
                if not emoji:
                    for name, emoji_obj in server_emojis_cache[guild_id].items():
                        if name.lower() == emoji_name.lower():
                            emoji = emoji_obj
                            break

                if emoji:
                    # Cache the formatted string
                    if emoji.is_animated:
                        emoji_name_to_string[emoji_name] = f"<a:{emoji.name}:{emoji.id}>"
                    else:
                        emoji_name_to_string[emoji_name] = f"<:{emoji.name}:{emoji.id}>"
                    return emoji_name_to_string[emoji_name]

            # Emoji not found - log available ones for debugging
            if guild_id in server_emojis_cache:
                available_names = list(server_emojis_cache[guild_id].keys())
                logger.warning(f"Emoji '{emoji_name}' not found. Available emojis: {', '.join(available_names[:20])}")

            return f":{emoji_name}:"

        except Exception as e:
            logger.error(f"Error getting channel/guild: {e}")
            import traceback
            logger.debug(traceback.format_exc())
            return f":{emoji_name}:"

    except Exception as e:
        logger.error(f"Error getting server emoji '{emoji_name}': {e}")
        import traceback
        logger.debug(traceback.format_exc())
        return f":{emoji_name}:"


# ============================================================================
# Node Utilities
# ============================================================================

def normalize_node(node):
    """Normalize node field names: handle both 'role'/'device_role' and 'last_heard'/'last_seen'"""
    if isinstance(node, dict):
        if 'role' in node and 'device_role' not in node:
            node['device_role'] = node['role']
        if 'last_heard' in node and 'last_seen' not in node:
            node['last_seen'] = node['last_heard']
        # JSON / APIs may send device_role as "2"; repeaters must still match == 2
        dr = node.get('device_role')
        if isinstance(dr, str):
            s = dr.strip()
            if s.isdigit():
                node['device_role'] = int(s)
    return node


def _repeater_used_prefix(contact, prefix_length: int) -> str | None:
    """Uppercase public key prefix of length prefix_length, or None if missing/too short."""
    pk = contact.get('public_key')
    if not pk:
        return None
    s = str(pk).strip().upper()
    if len(s) < prefix_length:
        return None
    return s[:prefix_length]


# Last parsed set per removed nodes file: path -> (file signature, set)
_removed_sets: dict[str, tuple[tuple, set]] = {}


def get_removed_nodes_set(removed_nodes_file="removedNodes.json"):
    """Load removedNodes.json and return a set of (prefix, name) tuples for quick lookup.

    Only parsed again when the file changes, since callers check one node at a
    time and parsing it for each would block the bot. Don't modify the result.
    """
    removed_set = set()

    try:
        st = os.stat(removed_nodes_file)
    except OSError:
        return removed_set
    # Taken before reading: a write during the read just means one extra parse next time
    signature = (st.st_mtime_ns, st.st_size, st.st_ino)
    cached = _removed_sets.get(removed_nodes_file)
    if cached and cached[0] == signature:
        return cached[1]

    # Retry logic to handle race conditions when file is being written
    max_retries = 3
    retry_delay = 0.1  # seconds (shorter delay for synchronous function)

    for attempt in range(max_retries):
        try:
            # Check if file is empty before trying to parse
            if os.path.getsize(removed_nodes_file) == 0:
                if attempt < max_retries - 1:
                    time.sleep(retry_delay)
                    continue
                else:
                    return removed_set

            with open(removed_nodes_file, 'r') as f:
                content = f.read().strip()
                if not content:
                    if attempt < max_retries - 1:
                        time.sleep(retry_delay)
                        continue
                    else:
                        return removed_set

                # Parse JSON from content string
                removed_data = json.loads(content)
                for node in removed_data.get('data', []):
                    node_prefix = node.get('public_key', '').upper() if node.get('public_key') else ''
                    node_name = node.get('name', '').strip()
                    if node_prefix and node_name:
                        removed_set.add((node_prefix, node_name))
                _removed_sets[removed_nodes_file] = (signature, removed_set)
                return removed_set  # Success

        except json.JSONDecodeError as e:
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
                continue
            else:
                logger.debug(f"Error reading removedNodes.json: {e}")
                return removed_set
        except Exception as e:
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
                continue
            else:
                logger.debug(f"Error reading removedNodes.json: {e}")
                return removed_set

    return removed_set


def is_node_removed(contact, removed_nodes_file="removedNodes.json"):
    """Check if a contact node has been removed"""
    removed_set = get_removed_nodes_set(removed_nodes_file)
    prefix = contact.get('public_key', '').upper() if contact.get('public_key') else ''
    name = contact.get('name', '').strip()
    return (prefix, name) in removed_set


def extract_prefix_for_sort(line):
    """Extract prefix from line for sorting (e.g., 'A1: Name' -> 'A1')"""
    try:
        # Split by ": " to separate prefix and name
        parts = line.split(": ", 1)
        if len(parts) >= 1:
            # Get the part before the colon, then split by space to get prefix
            prefix_part = parts[0].split()[-1]  # Last word before colon (the prefix)
            # Convert hex prefix to integer for proper numerical sorting
            return int(prefix_part, 16)
    except (ValueError, IndexError):
        # If prefix extraction fails, return a high value to sort to end
        return 999
    return 999
