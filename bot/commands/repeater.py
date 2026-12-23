"""
Repeater Commands

Commands for viewing and querying repeater information:
- prefix: Check if a hex prefix is available
- stats: Get detailed stats of a repeater by hex prefix
- phash: Count repeaters by hash size (1–3 bytes), or list repeaters for a given size
"""

import json
import os
from datetime import datetime, timezone
import hikari
import lightbulb
from bot.core import client, logger, CHECK, CROSS, RESERVED, category_check
from bot.utils import (
    get_nodes_data_for_context,
    get_removed_nodes_file_for_context,
    get_reserved_nodes_file_for_context,
    is_prefix_available_for_context,
    get_prefix_length_for_context,
    get_category_id_from_context,
    normalize_node,
    is_node_removed,
    area_note,
    validate_hex_prefix_for_category,
    extract_prefix_for_sort,
)
from bot.tasks import send_long_message


def _repeater_seen_within_days(contact: dict, days: int, now: datetime | None = None) -> bool:
    """True if last_seen is in the future, or within the last ``days`` days."""
    if now is None:
        now = datetime.now().astimezone()
    last_seen = contact.get("last_seen")
    if not last_seen:
        return True
    try:
        ls = datetime.fromisoformat(str(last_seen).replace("Z", "+00:00"))
        if ls.tzinfo is None:
            ls = ls.replace(tzinfo=now.tzinfo)
        if ls > now:
            return True
        return (now - ls).days <= days
    except Exception:
        return True


def _format_dt(dt: datetime) -> str:
    return dt.astimezone().strftime("%B %d, %Y %I:%M %p")


def _format_drift(seconds: int) -> str:
    """e.g. 'in sync', '3h 12m ahead', '2d 4h behind'."""
    if abs(seconds) < 60:
        return "in sync"
    direction = "ahead" if seconds > 0 else "behind"
    secs = abs(seconds)
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        text = f"{days}d {hours}h"
    elif hours:
        text = f"{hours}h {minutes}m"
    else:
        text = f"{minutes}m"
    return f"{text} {direction}"


def _advert_time_lines(contact: dict) -> str:
    """'Last Advert' is when we received the advert (our clock); 'Repeater Clock' is the
    time the repeater stamped on it, with how far that clock is off."""
    received = None
    last_seen = contact.get("last_seen")
    if last_seen:
        try:
            received = datetime.fromisoformat(str(last_seen).replace("Z", "+00:00"))
        except ValueError:
            pass
    lines = [f"Last Advert: {_format_dt(received) if received else 'Unknown'}"]

    # device_time: the repeater's clock as a UTC ISO string (MeshMQTT / mqtt.nodes format);
    # device_timestamp (epoch seconds) is what older MeshBuddy builds wrote.
    device_dt = None
    device_time = contact.get("device_time")
    if device_time:
        try:
            device_dt = datetime.fromisoformat(str(device_time).replace("Z", "+00:00"))
            if device_dt.tzinfo is None:
                device_dt = device_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            device_dt = None
    if device_dt is None:
        device_ts = contact.get("device_timestamp")
        if isinstance(device_ts, (int, float)) and device_ts > 0:
            device_dt = datetime.fromtimestamp(device_ts, timezone.utc)
    if device_dt is not None:
        line = f"Repeater Clock: {_format_dt(device_dt)}"
        if received:
            if received.tzinfo is None:
                received = received.astimezone()
            line += f" ({_format_drift(int((device_dt - received).total_seconds()))})"
        lines.append(line)
    return "\n".join(lines) + "\n"


def _repeater_hash_mode_bytes(contact: dict) -> int | None:
    """Return clamped hash size in bytes (1–3) from node hash_mode, or None if missing/invalid."""
    hm = contact.get("hash_mode")
    if hm is None:
        return None
    if hasattr(hm, "value"):
        hm = hm.value
    try:
        n = int(hm)
    except (TypeError, ValueError):
        return None
    if n < 1:
        return 1
    if n > 3:
        return 3
    return n


@client.register()
class CheckPrefixCommand(lightbulb.SlashCommand, name="prefix",
    description="Check if a hex prefix is available", hooks=[category_check]):

    text = lightbulb.string('hex', 'Hex prefix')
    days = lightbulb.number('days', 'Days to check (default: 14)', default=14)

    @lightbulb.invoke
    async def invoke(self, ctx: lightbulb.Context):
        """Check if a hex prefix is available and list all nodes with that prefix"""
        deferred = False
        try:
            # Check if hex parameter was provided
            if self.text is None:
                await ctx.respond("Please provide a hex prefix (e.g., `/prefix A1` or `/prefix A1B2`)", flags=hikari.MessageFlag.EPHEMERAL)
                return

            prefix_length = await get_prefix_length_for_context(ctx)
            ok, hex_prefix_or_err = validate_hex_prefix_for_category(self.text, prefix_length)
            if not ok:
                await ctx.respond(hex_prefix_or_err, flags=hikari.MessageFlag.EPHEMERAL)
                return
            hex_prefix = hex_prefix_or_err

            # Acknowledge now: Discord drops the command if nothing is sent within 3 seconds
            await ctx.defer()
            deferred = True

            # Collect all nodes with this prefix
            active_nodes = []
            reserved_nodes = []
            plen = len(hex_prefix)

            # Load all repeaters (not filtered by days) to include future timestamps
            data = await get_nodes_data_for_context(ctx)
            if data is not None:
                contacts = data.get("data", []) if isinstance(data, dict) else data
                if isinstance(contacts, list):
                    # Filter to repeaters with matching prefix and normalize field names
                    repeaters = []
                    for contact in contacts:
                        if not isinstance(contact, dict):
                            continue
                        normalize_node(contact)
                        if contact.get('device_role') == 2:
                            pk = (contact.get('public_key') or '').upper()
                            if len(pk) >= plen and pk[:plen] == hex_prefix:
                                repeaters.append(contact)

                    # Filter out removed nodes (category-specific)
                    removed_nodes_file = await get_removed_nodes_file_for_context(ctx)
                    active_nodes = [r for r in repeaters if not is_node_removed(r, removed_nodes_file)]

            # Check reserved nodes file
            reserved_nodes_file = await get_reserved_nodes_file_for_context(ctx)
            if os.path.exists(reserved_nodes_file):
                try:
                    with open(reserved_nodes_file, 'r') as f:
                        reserved_data = json.load(f)
                        if reserved_data and isinstance(reserved_data, dict):
                            data_list = reserved_data.get('data', [])
                            # Ensure data_list is a list (handle case where JSON has "data": null)
                            if not isinstance(data_list, list):
                                data_list = []
                            for node in data_list:
                                if node and isinstance(node, dict):
                                    node_prefix = (node.get('prefix') or '').upper()
                                    # Reserved nodes store full prefix (2, 4, or 6 chars); match if it starts with hex_prefix
                                    if len(node_prefix) >= plen and node_prefix[:plen] == hex_prefix:
                                        reserved_nodes.append(node)
                except Exception as e:
                    logger.debug(f"Error reading reserved nodes file: {e}")

            # Build response message
            message_parts = []

            if active_nodes or reserved_nodes:
                message_parts.append(f"{CROSS} {hex_prefix} is **NOT AVAILABLE**\n")
                # List active nodes
                if active_nodes:
                    # Prefix is in use or reserved
                    message_parts.append(f"Active Repeater(s):")
                    for i, repeater in enumerate(active_nodes, 1):
                        if isinstance(repeater, dict):
                            name = repeater.get('name', 'Unknown')
                            pk = (repeater.get('public_key') or '').upper()
                            key_hex = (
                                pk[:prefix_length]
                                if len(pk) >= prefix_length
                                else pk or "?"
                            )
                            message_parts.append(f"{key_hex}: {name}")
                        else:
                            message_parts.append(f"(data error)")

                # List reserved nodes
                if reserved_nodes:
                    # Prefix is in use or reserved
                    message_parts.append(f"Reserved:")
                    for i, node in enumerate(reserved_nodes, 1):
                        name = node.get('name', 'Unknown')
                        display_name = node.get('display_name', node.get('username', 'Unknown'))
                        node_prefix = (node.get('prefix') or '').upper()
                        key_hex = (
                            node_prefix[:prefix_length]
                            if len(node_prefix) >= prefix_length
                            else node_prefix or "?"
                        )
                        message_parts.append(
                            f"{key_hex}: {name} (reserved by {display_name})"
                        )

                # Summary
                # Ensure both are lists (defensive check)
                active_count = len(active_nodes) if active_nodes else 0
                reserved_count = len(reserved_nodes) if reserved_nodes else 0
                total = active_count + reserved_count
                if total == 0:
                    message_parts.append(f"\n{CHECK} {hex_prefix} is **AVAILABLE** for use!")
            else:
                # Full prefix must be free; a shorter one needs at least one free full prefix under it
                available = bool(await is_prefix_available_for_context(ctx, hex_prefix, days=self.days))
                if available:
                    message_parts.append(f"{CHECK} {hex_prefix} is **AVAILABLE** for use!")
                else:
                    message_parts.append(f"{CROSS} {hex_prefix} is **NOT AVAILABLE** (may be in use or removed)")

            # May be over Discord's 2000 character limit, so split if needed
            await send_long_message(
                ctx, message_parts[0], message_parts[1:], edit_initial_for_first_chunk=True
            )
        except Exception as e:
            logger.error(f"Error in prefix command: {e}")
            try:
                if deferred:
                    await ctx.interaction.edit_initial_response("Error checking prefix availability.")
                else:
                    await ctx.respond("Error checking prefix availability.", flags=hikari.MessageFlag.EPHEMERAL)
            except Exception:
                logger.debug("Could not send prefix command error response", exc_info=True)


@client.register()
class RepeaterStatsCommand(lightbulb.SlashCommand, name="stats",
    description="Get the stats of a repeater", hooks=[category_check]):

    text = lightbulb.string('hex', 'Hex prefix')
    days = lightbulb.number('days', 'Days to check (default: 14)', default=14)

    @lightbulb.invoke
    async def invoke(self, ctx: lightbulb.Context):
        """Get the stats of a repeater"""
        deferred = False
        try:
            # Check if hex parameter was provided
            if self.text is None:
                await ctx.respond("Please provide a hex prefix (e.g., `/stats A1` or `/stats A1B2`)", flags=hikari.MessageFlag.EPHEMERAL)
                return

            prefix_length = await get_prefix_length_for_context(ctx)
            ok, hex_prefix_or_err = validate_hex_prefix_for_category(self.text, prefix_length)
            if not ok:
                await ctx.respond(hex_prefix_or_err, flags=hikari.MessageFlag.EPHEMERAL)
                return
            hex_prefix = hex_prefix_or_err
            plen = len(hex_prefix)
            days = int(self.days) if self.days is not None else 14

            # Acknowledge now: Discord drops the command if nothing is sent within 3 seconds
            await ctx.defer()
            deferred = True

            data = await get_nodes_data_for_context(ctx)
            if data is None:
                await ctx.interaction.edit_initial_response("Error retrieving repeater stats.")
                return

            contacts = data.get("data", []) if isinstance(data, dict) else data
            if not isinstance(contacts, list):
                await ctx.interaction.edit_initial_response("Error retrieving repeater stats.")
                return

            # Filter to repeaters with matching prefix
            repeaters = []
            for contact in contacts:
                if not isinstance(contact, dict):
                    continue
                normalize_node(contact)
                if contact.get('device_role') == 2:
                    pk = (contact.get('public_key') or '').upper()
                    if len(pk) >= plen and pk[:plen] == hex_prefix:
                        repeaters.append(contact)

            # Filter out removed nodes (category-specific)
            removed_nodes_file = await get_removed_nodes_file_for_context(ctx)
            repeaters = [r for r in repeaters if not is_node_removed(r, removed_nodes_file)]

            # Within the last ``days`` days, or with a future last_seen
            repeaters = [r for r in repeaters if _repeater_seen_within_days(r, days)]

            if repeaters and len(repeaters) > 0:
                if len(repeaters) == 1:
                    # Single repeater - show detailed info
                    repeater = repeaters[0]
                    if not isinstance(repeater, dict):
                        await ctx.interaction.edit_initial_response("Error: Invalid repeater data")
                        return

                    name = repeater.get('name', 'Unknown')
                    public_key = repeater.get('public_key', 'Unknown')
                    pk_u = (public_key or "").strip().upper() if isinstance(public_key, str) else ""
                    display_prefix = (
                        pk_u[:prefix_length] if len(pk_u) >= prefix_length else hex_prefix
                    )
                    location = repeater.get('location', {'latitude': 0, 'longitude': 0}) or {'latitude': 0, 'longitude': 0}
                    lat = location.get('latitude', 0)
                    lon = location.get('longitude', 0)
                    hash_mode = repeater.get('hash_mode')

                    message = f"Repeater {display_prefix}:\nName: {name}\nKey: {public_key}\n{_advert_time_lines(repeater)}Location: {lat}, {lon}\n"

                    if hash_mode is not None:
                        message += f"Hash size: {hash_mode}-byte \n"
                else:
                    # Multiple repeaters - show summary
                    entries = []
                    for i, repeater in enumerate(repeaters, 1):
                        if not isinstance(repeater, dict):
                            continue

                        name = repeater.get('name', 'Unknown')
                        public_key = repeater.get('public_key', 'Unknown')
                        location = repeater.get('location', {'latitude': 0, 'longitude': 0}) or {'latitude': 0, 'longitude': 0}
                        lat = location.get('latitude', 0)
                        lon = location.get('longitude', 0)
                        hash_mode = repeater.get('hash_mode')

                        entry = f"**#{i}:** {name}\nKey: {public_key}\n{_advert_time_lines(repeater)}Location: {lat}, {lon}\n"

                        if hash_mode is not None:
                            entry += f"Hash size: {hash_mode}-byte\n"
                        entries.append(entry)

                    # May be over Discord's 2000 character limit, so split if needed
                    await send_long_message(
                        ctx, f"Found {len(repeaters)} repeater(s) with prefix {hex_prefix}:\n", entries,
                        edit_initial_for_first_chunk=True,
                    )
                    return
            else:
                # No active repeater found - check if it's reserved
                reserved_nodes_file = await get_reserved_nodes_file_for_context(ctx)
                reserved_node = None

                if os.path.exists(reserved_nodes_file):
                    try:
                        with open(reserved_nodes_file, 'r') as f:
                            reserved_data = json.load(f)
                            if reserved_data and isinstance(reserved_data, dict):
                                data_list = reserved_data.get('data', [])
                                # Ensure data_list is a list (handle case where JSON has "data": null)
                                if not isinstance(data_list, list):
                                    data_list = []
                                for node in data_list:
                                    if node and isinstance(node, dict):
                                        node_prefix = (node.get('prefix') or '').upper()
                                        if len(node_prefix) >= plen and node_prefix[:plen] == hex_prefix:
                                            reserved_node = node
                                            break
                    except Exception as e:
                        logger.debug(f"Error reading reserved nodes file: {e}")

                if reserved_node:
                    # Show reserved listing
                    name = reserved_node.get('name', 'Unknown')
                    display_name = reserved_node.get('display_name', reserved_node.get('username', 'Unknown'))
                    reserved_by = reserved_node.get('reserved_by', 'Unknown')
                    timestamp = reserved_node.get('timestamp', 'Unknown')

                    # Format timestamp if available
                    formatted_timestamp = "Unknown"
                    if timestamp != 'Unknown':
                        try:
                            timestamp_dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                            formatted_timestamp = timestamp_dt.strftime("%B %d, %Y %I:%M %p")
                        except Exception:
                            formatted_timestamp = timestamp

                    message = f"{RESERVED} Repeater {hex_prefix} is **RESERVED**\n"
                    message += f"Name: {name}\n"
                    message += f"Reserved by: {display_name}\n"
                    if formatted_timestamp != 'Unknown':
                        message += f"Reserved on: {formatted_timestamp}\n"
                else:
                    message = f"No repeater found with prefix {hex_prefix}."

            await ctx.interaction.edit_initial_response(message)
        except Exception as e:
            logger.error(f"Error in stats command: {e}")
            try:
                if deferred:
                    await ctx.interaction.edit_initial_response("Error retrieving repeater stats.")
                else:
                    await ctx.respond("Error retrieving repeater stats.", flags=hikari.MessageFlag.EPHEMERAL)
            except Exception:
                logger.debug("Could not send stats command error response", exc_info=True)


@client.register()
class PhashCommand(lightbulb.SlashCommand, name="phash",
    description="List repeaters by hash size",
    hooks=[category_check]):

    hash_size = lightbulb.integer(
        "hash_size",
        "Hash size in bytes (1–3)",
        default=None,
        min_value=1,
        max_value=3,
    )

    @lightbulb.invoke
    async def invoke(self, ctx: lightbulb.Context):
        """Summarize or list repeaters by hash_mode."""
        phash_deferred = False
        try:
            await ctx.defer()
            phash_deferred = True

            data = await get_nodes_data_for_context(ctx)
            if data is None:
                await ctx.interaction.edit_initial_response("Error loading repeater data.")
                return

            contacts = data.get("data", []) if isinstance(data, dict) else data
            if not isinstance(contacts, list):
                await ctx.interaction.edit_initial_response("Error loading repeater data.")
                return

            repeaters = []
            for contact in contacts:
                if not isinstance(contact, dict):
                    continue
                normalize_node(contact)
                if contact.get("device_role") == 2:
                    repeaters.append(contact)

            removed_nodes_file = await get_removed_nodes_file_for_context(ctx)
            repeaters = [r for r in repeaters if not is_node_removed(r, removed_nodes_file)]
            category_id = await get_category_id_from_context(ctx)

            if self.hash_size is None:
                c1 = c2 = c3 = c_unknown = 0
                for r in repeaters:
                    hm = _repeater_hash_mode_bytes(r)
                    if hm == 1:
                        c1 += 1
                    elif hm == 2:
                        c2 += 1
                    elif hm == 3:
                        c3 += 1
                    else:
                        c_unknown += 1
                total = len(repeaters)
                msg = (
                    "**Repeaters by hash size**\n"
                    f"1-byte: **{c1}**\n"
                    f"2-byte: **{c2}**\n"
                    f"3-byte: **{c3}**\n"
                )
                if c_unknown:
                    msg += f"No hash size reported: **{c_unknown}**\n"
                msg += f"Total repeaters: **{total}**{area_note(category_id)}"
                await ctx.interaction.edit_initial_response(msg)
                return

            hs = int(self.hash_size)
            if hs < 1:
                hs = 1
            elif hs > 3:
                hs = 3

            plen = hs * 2
            matched = []
            for r in repeaters:
                if _repeater_hash_mode_bytes(r) == hs:
                    matched.append(r)

            if not matched:
                await ctx.interaction.edit_initial_response(
                    f"No repeaters with {hs}-byte hash size."
                )
                return

            lines = []
            for contact in matched:
                pk = (contact.get("public_key") or "").strip().upper()
                prefix = pk[:plen] if len(pk) >= plen else (pk or "????")
                name = contact.get("name", "Unknown")
                lines.append(f"{prefix}: {name}")

            lines.sort(key=extract_prefix_for_sort)
            header = f"Repeaters with {hs}-byte hash size:"
            footer = f"Total: {len(matched)}{area_note(category_id)}"
            await send_long_message(
                ctx, header, lines, footer, edit_initial_for_first_chunk=True
            )
        except Exception as e:
            logger.error(f"Error in phash command: {e}")
            try:
                if phash_deferred:
                    await ctx.interaction.edit_initial_response("Error running /phash.")
                else:
                    await ctx.respond(
                        "Error running /phash.",
                        flags=hikari.MessageFlag.EPHEMERAL,
                    )
            except Exception:
                logger.debug("Could not send phash command error response", exc_info=True)
