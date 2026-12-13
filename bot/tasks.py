"""
Bot Tasks Module

Contains background tasks and periodic functions:

- update_repeater_channel_name: Periodically updates the name of the repeater channel with counts of online/offline/dead/reserved repeaters.
- periodic_channel_update: Runs the channel update function at regular intervals.
- check_for_new_nodes: Periodically checks for new nodes in category-specific nodes files and sends notifications to the appropriate Discord channels.
- periodic_node_watcher: Runs the new node checker at regular intervals.
- periodic_node_watcher_file_sync: Runs node_watcher.py check logic on an interval (optional replacement for noderemoval.service).
- purge_old_messages_from_channel: Purges messages older than a specified number of days from a given channel, with special handling for forum channels.
- periodic_message_purge: Periodically purges messages older than a specified number of days from all configured messenger channels.
- periodic_purge_stale_nodes: Optionally removes nodes not seen for N days from nodes.json and removedNodes.json files ([stale_nodes_purge] in config.ini).
- send_long_message: Sends a message that may exceed Discord's character limit by splitting into multiple messages.
"""

import json
import os
import asyncio
from datetime import datetime, timedelta
import hikari

from bot.core import bot, config, logger, CHECK, WARN, CROSS, RESERVED, known_node_keys
from bot.utils import normalize_node, get_removed_nodes_set, get_server_emoji, is_node_removed, get_prefix_length_for_channel_id, get_off_reserved_nodes_file_for_channel, is_in_area, filter_to_area
from bot.helpers import check_reserved_repeater_and_add_owner, assign_repeater_owner_role
from helpers import load_data_from_json
from node_watcher import run_all_checks_once
from helpers.stale_nodes import purge_stale_nodes, stale_after_days_from_config


# ============================================================================
# Channel Update Tasks
# ============================================================================

async def update_repeater_channel_name():
    """Update Discord channel name with device counts for the configured repeater status channel"""
    try:
        # Get repeater status channel from [discord] section
        repeater_channel_id = config.get("discord", "repeater_status_channel_id", fallback=None)
        if not repeater_channel_id:
            logger.debug("No repeater_status_channel_id configured, skipping channel update")
            return

        try:
            repeater_channel_id = int(repeater_channel_id)
        except (ValueError, TypeError):
            logger.warning(f"Invalid repeater_status_channel_id: {repeater_channel_id}")
            return

        # Use default file names
        nodes_file = "nodes.json"
        removed_nodes_file = "removedNodes.json"
        reserved_nodes_file = "reservedNodes.json"

        # Load nodes data
        data = load_data_from_json(nodes_file)
        if data is None:
            logger.warning(f"Could not load {nodes_file} - skipping")
            return

        contacts = data.get("data", []) if isinstance(data, dict) else data
        if not isinstance(contacts, list):
            logger.warning(f"Invalid data format in {nodes_file} - skipping")
            return

        # Filter to repeaters only and normalize field names
        repeaters = []
        for contact in contacts:
            if not isinstance(contact, dict):
                continue
            # Normalize field names
            normalize_node(contact)
            # Only include repeaters (device_role == 2)
            if contact.get('device_role') == 2:
                repeaters.append(contact)

        # Filter out removed nodes
        repeaters = [r for r in repeaters if not is_node_removed(r, removed_nodes_file)]
        # Same repeaters as /list: only those in the configured area, if there is one
        repeaters = filter_to_area(repeaters)

        # Categorize repeaters as online/offline based on last_seen
        now = datetime.now().astimezone()
        online_count = 0
        offline_count = 0
        dead_count = 0

        for repeater in repeaters:
            last_seen = repeater.get('last_seen')
            if last_seen:
                try:
                    ls = datetime.fromisoformat(str(last_seen).replace('Z', '+00:00'))
                    days_ago = (now - ls).days
                    if days_ago >= 12:
                        dead_count += 1
                    elif days_ago >= 3:
                        offline_count += 1
                    else:
                        online_count += 1
                except Exception:
                    # If we can't parse the timestamp, count as offline
                    offline_count += 1
            else:
                # No last_seen timestamp, count as offline
                offline_count += 1

        # Count reserved repeaters
        reserved_count = 0
        if os.path.exists(reserved_nodes_file):
            try:
                with open(reserved_nodes_file, 'r') as f:
                    reserved_data = json.load(f)
                    reserved_count = len(reserved_data.get('data', []))
            except Exception as e:
                logger.debug(f"Error reading {reserved_nodes_file}: {e}")

        # Format channel name with counts
        new_channel_name = f"{CHECK} {online_count} {WARN} {offline_count} {CROSS} {dead_count} {RESERVED} {reserved_count}"

        # Check current channel name before updating to avoid unnecessary API calls
        try:
            channel = await bot.rest.fetch_channel(repeater_channel_id)
            current_name = channel.name if hasattr(channel, 'name') else None

            # Only update if the name has changed
            if current_name == new_channel_name:
                logger.debug(f"Channel name unchanged, skipping update: {new_channel_name}")
                return
        except Exception as e:
            logger.debug(f"Could not fetch current channel name, proceeding with update: {e}")

        # Update channel name
        try:
            await bot.rest.edit_channel(repeater_channel_id, name=new_channel_name)
            logger.debug(f"Updated channel {repeater_channel_id} name to: {new_channel_name}")
        except hikari.HTTPResponseError as e:
            # Check if it's a rate limit error (status 429)
            if e.status_code == 429:
                logger.warning("Rate limited when updating channel name (HTTP 429). Skipping this update cycle.")
                # Don't retry immediately, let the next cycle handle it
            else:
                raise  # Re-raise if it's a different HTTP error

    except Exception as e:
        logger.error(f"Error updating channel name: {e}")


async def periodic_channel_update():
    """Periodically update channel name"""
    while True:
        try:
            await update_repeater_channel_name()
            # Update every 20 minutes (1200 seconds)
            await asyncio.sleep(1200)
        except Exception as e:
            logger.error(f"Error in periodic channel update: {e}")
            # Wait 60 seconds before retrying on error
            await asyncio.sleep(60)


# ============================================================================
# Node Watcher Tasks
# ============================================================================

async def check_for_new_nodes():
    """Check nodes file for new nodes and send Discord notifications to the messenger channel"""
    global known_node_keys

    try:
        # Get channels from [discord] section
        messenger_channel_id = config.get("discord", "bot_messenger_channel_id", fallback=None)
        if not messenger_channel_id:
            logger.debug("No bot_messenger_channel_id configured, skipping node watcher")
            return

        try:
            messenger_channel_id = int(messenger_channel_id)
        except (ValueError, TypeError):
            logger.warning(f"Invalid bot_messenger_channel_id: {messenger_channel_id}")
            return

        # Use default file names
        nodes_file = "nodes.json"
        reserved_nodes_file = "reservedNodes.json"
        owner_file = "repeaterOwners.json"

        if not os.path.exists(nodes_file):
            logger.debug(f"{nodes_file} not found - skipping")
            return

        # Retry logic to handle race conditions when file is being written
        max_retries = 3
        retry_delay = 0.5  # seconds
        nodes_data = None

        for attempt in range(max_retries):
            try:
                # Check if file is empty before trying to parse
                if os.path.getsize(nodes_file) == 0:
                    if attempt < max_retries - 1:
                        logger.debug(f"{nodes_file} is empty, retrying in {retry_delay}s...")
                        await asyncio.sleep(retry_delay)
                        continue
                    else:
                        logger.warning(f"{nodes_file} is empty after {max_retries} attempts - skipping")
                        return

                with open(nodes_file, 'r') as f:
                    content = f.read().strip()
                    if not content:
                        if attempt < max_retries - 1:
                            logger.debug(f"{nodes_file} appears empty, retrying in {retry_delay}s...")
                            await asyncio.sleep(retry_delay)
                            continue
                        else:
                            logger.warning(f"{nodes_file} is empty after {max_retries} attempts - skipping")
                            return

                # Parse JSON
                nodes_data = json.loads(content)
                # Normalize field names in all nodes
                if isinstance(nodes_data, dict) and 'data' in nodes_data:
                    for node in nodes_data.get('data', []):
                        normalize_node(node)
                break  # Success, exit retry loop

            except json.JSONDecodeError as e:
                if attempt < max_retries - 1:
                    logger.debug(f"Error parsing {nodes_file} (attempt {attempt + 1}/{max_retries}), retrying in {retry_delay}s: {e}")
                    await asyncio.sleep(retry_delay)
                    continue
                else:
                    logger.error(f"Error parsing {nodes_file}: {e}")
                    return

        if nodes_data is None:
            return

        # Extract all current node keys
        all_current_node_keys = set()
        all_current_nodes_map = {}  # Map public_key to (node_data, messenger_channel_id, reserved_nodes_file, owner_file)

        for node in nodes_data.get('data', []):
            public_key = node.get('public_key')
            if public_key:
                all_current_node_keys.add(public_key)
                # Store node with its channel info
                all_current_nodes_map[public_key] = (node, messenger_channel_id, reserved_nodes_file, owner_file)

        # If this is the first check, initialize known_node_keys
        if not known_node_keys:
            known_node_keys = all_current_node_keys.copy()
            logger.info(f"Initialized node watcher with {len(known_node_keys)} existing nodes")
            return

        # Find new nodes
        new_node_keys = all_current_node_keys - known_node_keys

        if new_node_keys:
            logger.info(f"Found {len(new_node_keys)} new node(s)")

            # Update known_node_keys immediately to prevent duplicate notifications
            # if the function is called again before notifications complete
            known_node_keys.update(new_node_keys)

            # Send notification for each new node to the messenger channel
            for public_key in new_node_keys:
                if public_key not in all_current_nodes_map:
                    continue

                node, messenger_channel_id, reserved_nodes_file, owner_file = all_current_nodes_map[public_key]

                # Format node information
                node_name = node.get('name', 'Unknown')
                prefix_length = await get_prefix_length_for_channel_id(messenger_channel_id)
                prefix = public_key[:prefix_length].upper() if public_key else '????'

                # Fetch server emojis
                emoji_new = await get_server_emoji(int(messenger_channel_id), "meshBuddy_new")
                emoji_salute = await get_server_emoji(int(messenger_channel_id), "meshBuddy_salute")
                emoji_wcmesh = await get_server_emoji(int(messenger_channel_id), "WCMESH")

                if node.get('device_role') == 2:
                    message = f"## {emoji_new}  **NEW REPEATER ALERT**\n**{prefix}: {node_name}** has expanded our mesh!\nThank you for your service {emoji_salute}"

                    # Add location link if node has location data
                    location = node.get('location', {})
                    if isinstance(location, dict):
                        lat = location.get('latitude', 0)
                        lon = location.get('longitude', 0)
                        if lat != 0 and lon != 0:
                            # Get meshmap URL from config
                            meshmap_url = config.get("meshmap", "url", fallback=None)
                            if meshmap_url:
                                # Build URL with location query parameters
                                location_link = f"{meshmap_url}?lat={lat}&long={lon}&zoom=10"
                                message += f" [View on Map]({location_link})"

                    # Check if this repeater matches a reserved node and add to owner file
                    user_id = await check_reserved_repeater_and_add_owner(
                        node, prefix, reserved_nodes_file, owner_file,
                        off_reserved_file=get_off_reserved_nodes_file_for_channel(int(messenger_channel_id)),
                    )

                    # If this was a reserved repeater that became active, assign roles
                    if user_id:
                        try:
                            # Get guild_id from the channel
                            channel = await bot.rest.fetch_channel(messenger_channel_id)
                            guild_id = channel.guild_id if channel.guild_id else None

                            if guild_id:
                                await assign_repeater_owner_role(user_id, guild_id)
                        except Exception as e:
                            logger.error(f"Error assigning roles for reserved repeater: {e}")

                    if not is_in_area(node):
                        logger.info(f"New node {prefix} - {node_name} is outside the configured area - not alerting")
                        continue

                    try:
                        await bot.rest.create_message(messenger_channel_id, content=message)
                        logger.info(f"Sent notification for new node: {prefix} - {node_name} to messenger channel")
                    except Exception as e:
                        logger.error(f"Error sending new node notification: {e}")

                # elif node.get('device_role') == 1:
                #     message = f"## {emoji_new}  **NEW COMPANION ALERT**\nSay hi to **{node_name}** on West Coast Mesh {emoji_wcmesh} 927.875"

        # Update known_node_keys to include all current nodes (in case some were removed)
        known_node_keys = all_current_node_keys.copy()

    except Exception as e:
        logger.error(f"Error checking for new nodes: {e}")


async def periodic_node_watcher():
    """Periodically check for new nodes in nodes.json"""
    # Wait a bit for the bot to fully start
    await asyncio.sleep(10)

    while True:
        try:
            await check_for_new_nodes()
            # Check every 30 seconds
            await asyncio.sleep(30)
        except Exception as e:
            logger.error(f"Error in periodic node watcher: {e}")
            # Wait 60 seconds before retrying on error
            await asyncio.sleep(60)


def _purge_stale_nodes_thread(stale_after_days: int) -> None:
    """Run stale-node purge (safe for asyncio.to_thread)."""
    purge_stale_nodes(
        stale_after_days=stale_after_days,
        quiet=True,
    )


async def periodic_purge_stale_nodes():
    """
    Periodically drop entries from ``nodes.json`` and ``removedNodes.json`` whose
    ``last_seen`` / ``last_heard`` is at least N days old. Enable with
    ``[stale_nodes_purge] enabled = true``.

    Threshold: ``stale_after_days`` or ``days`` in that section (default 30).
    """
    stale_after_days = stale_after_days_from_config(config, fallback=30)
    interval = 86400
    if config.has_section("stale_nodes_purge"):
        try:
            interval = max(3600, config.getint("stale_nodes_purge", "interval_seconds", fallback=86400))
        except (ValueError, TypeError):
            interval = 86400

    await asyncio.sleep(120)
    while True:
        try:
            await asyncio.to_thread(
                _purge_stale_nodes_thread,
                stale_after_days,
            )
        except Exception as e:
            logger.error(f"Error in periodic stale nodes purge: {e}")
        await asyncio.sleep(interval)


async def periodic_node_watcher_file_sync():
    """
    Run reserved/removed-node file maintenance (same as ``node_watcher.py`` without ``--watch``).
    Enable via ``[node_watcher] enabled = true`` in config.ini; disable ``noderemoval.service`` to avoid duplicate work.
    """
    interval = 60
    if config.has_section("node_watcher"):
        try:
            interval = config.getint("node_watcher", "interval_seconds", fallback=60)
        except (ValueError, TypeError):
            interval = 60
    interval = max(15, interval)

    await asyncio.sleep(15)
    while True:
        try:
            await asyncio.to_thread(run_all_checks_once, config)
        except Exception as e:
            logger.error(f"Error in periodic node watcher file sync: {e}")
        await asyncio.sleep(interval)


# ============================================================================
# Utility Functions
# ============================================================================

async def send_long_message(
    ctx,
    header,
    lines,
    footer=None,
    max_length=2000,
    *,
    edit_initial_for_first_chunk: bool = False,
):
    """Send a message that may exceed Discord's character limit by splitting into multiple messages.

    If ``edit_initial_for_first_chunk`` is True, the first chunk is sent with
    ``edit_initial_response`` (use after ``await ctx.defer()`` so Discord's 3s interaction
    window is not exceeded before heavy work finishes).
    """
    if not lines:
        message = header
        if footer:
            message += f"\n\n{footer}"
        if edit_initial_for_first_chunk:
            await ctx.interaction.edit_initial_response(message)
        else:
            await ctx.respond(message)
        return

    footer_len = len(footer) + 2 if footer else 0  # +2 for \n\n before footer

    # Split lines into chunks
    chunks = []
    current_chunk = []
    is_first_chunk = True

    for line in lines:
        # Calculate current chunk length if we were to build the message
        if current_chunk:
            if is_first_chunk:
                current_message = f"{header}\n" + "\n".join(current_chunk)
            else:
                current_message = "\n".join(current_chunk)
        else:
            current_message = ""

        # Calculate what the message would look like with this new line
        if is_first_chunk:
            if current_message:
                test_message = current_message + "\n" + line
            else:
                test_message = f"{header}\n" + line
        else:
            if current_message:
                test_message = current_message + "\n" + line
            else:
                test_message = line

        # Reserve space for footer (conservative: assume this might be last chunk)
        if footer:
            test_length = len(test_message) + footer_len
        else:
            test_length = len(test_message)

        if test_length <= max_length:
            current_chunk.append(line)
        else:
            if current_chunk:
                chunks.append((current_chunk, is_first_chunk))
                is_first_chunk = False
            current_chunk = [line]

    if current_chunk:
        chunks.append((current_chunk, is_first_chunk))

    # Send messages
    footer_added = False
    for i, (chunk, has_header) in enumerate(chunks):
        is_last = (i == len(chunks) - 1)

        if has_header:
            message = f"{header}\n" + "\n".join(chunk)
        else:
            message = "\n".join(chunk)

        # Try to add footer to last chunk
        if footer and is_last:
            test_message = message + f"\n\n{footer}"
            if len(test_message) <= max_length:
                message = test_message
                footer_added = True

        if i == 0:
            if edit_initial_for_first_chunk:
                await ctx.interaction.edit_initial_response(message)
            else:
                await ctx.respond(message)
        else:
            # Send as regular channel messages back to back
            await bot.rest.create_message(
                ctx.channel_id,
                content=message
            )

    # If footer didn't fit in last chunk, send it separately
    if footer and not footer_added:
        if len(footer) <= max_length:
            await bot.rest.create_message(
                ctx.channel_id,
                content=footer
            )
